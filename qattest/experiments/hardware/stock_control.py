"""Published-noise control: run a challenge's circuits on AerSimulator.from_backend and write the
counts file that `qattest verify CHALLENGE_ID --counts FILE` accepts (HARDWARE_RUNBOOK.md step 5a).

    ../.venv-qattest/bin/python experiments/hardware/stock_control.py QPY_PATH --backend NAME --out FILE
        [--shots N] [--challenge-json FILE] [--seed S] [--allow-stamp-change]

QPY_PATH is the `circuits_qpy_path` printed by `qattest challenge`. If it lies at
`<home>/work/circuits/<challenge_id>.qpy`, the challenge `<home>/challenges/<challenge_id>.json` is
found there and gives the shots and circuit hashes; otherwise pass `--challenge-json` or `--shots`.

NAME is a fake backend (`fake_torino`, `fake_fez`, ...; for tests) or an IBM backend name. An IBM
backend is read through the saved Qiskit account (`QiskitRuntimeService().backend(NAME)`):
target and calibration only. This script never submits a job to IBM; every circuit runs locally on
Aer.

The circuits are simulated per group of qubits linked by non-barrier operations, all groups of all
circuits in one `AerSimulator.run` call, and the per-shot bitstrings of the groups are OR-ed
together. Running the full circuits directly takes far too long (18 to 20 active noisy qubits per
circuit). The split is exact for the noise model of `AerSimulator.from_backend`, which has no
crosstalk between qubits that share no gate; it is not a model of the chip.

The counts file has no `backend_reported` and no `job_metadata.provider` (the verifier refuses a
backend other than the enrolled one, and the provider must equal the enrollment's). For an IBM
enrollment the certificate written by `qattest verify` therefore says provider "ibm" with
`provider_assumed=true`, although the counts came from a simulator. `job_metadata.control` names
the simulator; it is inside the transcript, whose hash the certificate signs. File such a
certificate as a control, never as a hardware attestation.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import sys
import warnings
from pathlib import Path
from typing import Any

from qiskit import QuantumCircuit, qpy

from qattest.canonical import circuit_hash
from qattest.providers.base import validate_isa, validate_readout


def qubit_groups(circuit: QuantumCircuit) -> list[set[int]]:
    """Sets of qubit indices linked by non-barrier operations (union-find), in first-use order."""
    parent: dict[int, int] = {}

    def find(x: int) -> int:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for inst in circuit.data:
        if inst.operation.name == "barrier":
            continue
        qs = [circuit.find_bit(q).index for q in inst.qubits]
        for q in qs:
            find(q)
        for q in qs[1:]:
            parent[find(q)] = find(qs[0])
    groups: dict[int, set[int]] = {}
    for q in parent:
        groups.setdefault(find(q), set()).add(q)
    return list(groups.values())


def restrict(circuit: QuantumCircuit, group: set[int]) -> QuantumCircuit:
    """Full-width copy of `circuit` holding only the instructions on `group` (barriers trimmed)."""
    sub = QuantumCircuit(*circuit.qregs, *circuit.cregs)
    for inst in circuit.data:
        qs = [circuit.find_bit(q).index for q in inst.qubits]
        if inst.operation.name == "barrier":
            keep = [q for q in qs if q in group]
            if keep:
                sub.barrier(keep)
            continue
        if set(qs) <= group:
            sub.append(inst.operation, inst.qubits, inst.clbits)
        elif set(qs) & group:
            raise ValueError("an instruction spans two qubit groups")
    return sub


def load_backend(name: str) -> Any:
    """A fake backend by its snake-case name, or an IBM backend through the saved account (read only)."""
    if name.startswith("fake_"):
        from qiskit_ibm_runtime import fake_provider

        cls = "Fake" + "".join(w.capitalize() for w in name[5:].split("_"))
        if not hasattr(fake_provider, cls):
            raise SystemExit(f"no fake backend {name!r} ({cls}) in qiskit_ibm_runtime.fake_provider")
        return getattr(fake_provider, cls)()
    from qiskit_ibm_runtime import QiskitRuntimeService

    backend = QiskitRuntimeService().backend(name)
    backend.refresh()  # public target and calibration; no job is created
    return backend


def calibration_stamp(backend: Any) -> str | None:
    try:
        props = backend.properties()
    except Exception:  # noqa: BLE001 - not every backend has properties
        return None
    stamp = getattr(props, "last_update_date", None)
    if stamp is None:
        return None
    return stamp.strftime("%Y-%m-%dT%H:%M:%SZ") if hasattr(stamp, "strftime") else str(stamp)


def find_challenge(qpy_path: Path, explicit: str | None) -> dict | None:
    if explicit:
        return json.loads(Path(explicit).read_text())
    guess = qpy_path.parent.parent.parent / "challenges" / f"{qpy_path.stem}.json"
    return json.loads(guess.read_text()) if guess.is_file() else None


def run_control(
    circuits: list[QuantumCircuit], backend: Any, shots: int, seed: int | None = None
) -> list[dict[str, Any]]:
    """Per circuit {"registers": {name: counts}, "shots": shots, "circuit_hash": ...}."""
    from qiskit_aer import AerSimulator

    sim = AerSimulator.from_backend(backend, seed_simulator=seed)
    subs: list[QuantumCircuit] = []
    owner: list[int] = []
    for i, c in enumerate(circuits):
        for g in qubit_groups(c):
            subs.append(restrict(c, g))
            owner.append(i)
    result = sim.run(subs, shots=shots, memory=True).result()
    merged = [[0] * shots for _ in circuits]
    for k, i in enumerate(owner):
        for s, bits in enumerate(result.get_memory(k)):
            merged[i][s] |= int(bits.replace(" ", ""), 2)
    out = []
    for i, c in enumerate(circuits):
        width = c.num_clbits
        registers: dict[str, dict[str, int]] = {}
        offset = 0
        for reg in c.cregs:  # registers list the clbits in order (validate_readout)
            counts: dict[str, int] = {}
            for value in merged[i]:
                key = format((value >> offset) & ((1 << reg.size) - 1), f"0{reg.size}b")
                counts[key] = counts.get(key, 0) + 1
            registers[reg.name] = counts
            offset += reg.size
        assert offset == width
        out.append({"registers": registers, "shots": shots, "circuit_hash": circuit_hash(c)})
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("qpy_path")
    ap.add_argument("--backend", required=True, help="fake_<name> or an IBM backend name (read only)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--shots", type=int, default=None)
    ap.add_argument("--challenge-json", default=None, help="the challenge JSON (shots and circuit hashes)")
    ap.add_argument("--seed", type=int, default=None, help="Aer seed_simulator")
    ap.add_argument("--stamp", default=None, help="calibration stamp the control must use (default: not checked)")
    ap.add_argument("--allow-stamp-change", action="store_true")
    args = ap.parse_args(argv)
    warnings.filterwarnings("ignore", category=DeprecationWarning)

    qpy_path = Path(args.qpy_path)
    raw = qpy_path.read_bytes()
    circuits = list(qpy.load(io.BytesIO(raw)))
    challenge = find_challenge(qpy_path, args.challenge_json)
    shots = args.shots
    if challenge is not None:
        expected = [p["circuit_hash"] for p in challenge["circuits"]] if "circuits" in challenge and isinstance(
            challenge["circuits"], list
        ) else challenge.get("circuit_hashes")
        if challenge.get("circuits_qpy_sha256") and hashlib.sha256(raw).hexdigest() != challenge["circuits_qpy_sha256"]:
            raise SystemExit("the QPY file differs from the challenge (sha256)")
        if expected is not None and [circuit_hash(c) for c in circuits] != list(expected):
            raise SystemExit("the circuits differ from the challenge (circuit hashes)")
        if shots is not None and shots != int(challenge["shots"]):
            raise SystemExit(f"--shots {shots} differs from the challenge's {challenge['shots']}")
        shots = int(challenge["shots"])
    if shots is None:
        raise SystemExit("give --shots, or --challenge-json, or a QPY path inside a qattest home")

    backend = load_backend(args.backend)
    stamp = calibration_stamp(backend)
    if args.stamp is not None and stamp != args.stamp and not args.allow_stamp_change:
        raise SystemExit(f"the backend's calibration stamp is {stamp!r}, not {args.stamp!r}; pass --allow-stamp-change")
    validate_isa(circuits, target=backend.target)
    validate_readout(circuits)
    import qiskit_aer

    results = run_control(circuits, backend, shots, args.seed)
    cid = (challenge or {}).get("challenge_id", qpy_path.stem)
    doc = {
        "job_id": f"aer-control-{cid}",
        "job_metadata": {
            "control": "AerSimulator.from_backend",
            "control_backend": str(getattr(backend, "name", args.backend)),
            "calibration_stamp": stamp,
            "aer_version": qiskit_aer.__version__,
            "seed": args.seed,
        },
        "results": results,
    }
    Path(args.out).write_text(json.dumps(doc, indent=1))
    print(f"wrote {args.out}: {len(results)} circuits x {shots} shots from AerSimulator.from_backend({doc['job_metadata']['control_backend']})")
    print(
        "WARNING: this is a simulator control. For an IBM enrollment, `qattest verify --counts` writes a certificate "
        "with provider 'ibm' (provider_assumed=true). File it as a control, not as a hardware attestation.",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
