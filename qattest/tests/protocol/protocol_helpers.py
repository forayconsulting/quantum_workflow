"""Helpers for the protocol tests (plain module, imported explicitly)."""
from __future__ import annotations

import itertools
import math

import numpy as np
from qiskit import ClassicalRegister, QuantumCircuit

from qattest import topology
from qattest.types import CircuitResult, PublicCalibration, Transcript

NOW = 1_800_000_000.0  # enrollment time used by the fixtures (unix seconds)
HONEST = "sim:fake_torino#3"
SPOOFS = {"stock": "stock:fake_torino", "ideal": "ideal:fake_torino", "other_seed": "sim:fake_torino#4"}


def hadamard(qc: QuantumCircuit, q: int) -> None:
    """H up to a global phase in the native basis: rz(pi/2) sx rz(pi/2)."""
    qc.rz(math.pi / 2, q)
    qc.sx(q)
    qc.rz(math.pi / 2, q)


def chain(cal: PublicCalibration, length: int, start: int = 20, avoid: set[int] = frozenset()) -> list[int]:
    """A path of `length` coupled usable qubits (depth-first search from the first usable qubit >= start)."""
    adj = topology.neighbour_map(cal)
    ok = set(topology.usable_qubits(cal)) - set(avoid)

    def extend(path: list[int]) -> list[int] | None:
        if len(path) == length:
            return path
        for nxt in sorted(adj[path[-1]] & ok - set(path)):
            found = extend(path + [nxt])
            if found:
                return found
        return None

    for first in sorted(q for q in ok if q >= start):
        path = extend([first])
        if path:
            return path
    raise ValueError("no chain found")


def ghz_payload(cal: PublicCalibration, qubits: list[int], name: str = "c", extra_layers: int = 0) -> QuantumCircuit:
    """GHZ state on a chain of coupled physical qubits, native gates, measured into register `name`.

    `extra_layers` appends pairs of x gates (identity up to noise) to lengthen the circuit.
    """
    qc = QuantumCircuit(cal.num_qubits)
    reg = ClassicalRegister(len(qubits), name)
    qc.add_register(reg)
    hadamard(qc, qubits[0])
    for a, b in itertools.pairwise(qubits):
        hadamard(qc, b)  # cx(a, b) = H_b cz H_b
        qc.cz(a, b)
        hadamard(qc, b)
    for _ in range(extra_layers):
        for q in qubits:
            qc.x(q)
            qc.x(q)
    qc.barrier(qubits)
    for i, q in enumerate(qubits):
        qc.measure(q, reg[i])
    return qc


def make_transcript(challenge, handle, results, now: float, **meta) -> Transcript:
    """Transcript of a job. It always names the challenge's backend as the place of execution:
    a responder that answers from another device does not say so (the verifier refuses a
    transcript that reports a different backend)."""
    return Transcript(
        challenge_id=challenge.challenge_id,
        job_id=handle.job_id,
        backend_reported=challenge.backend,
        received_at=now,
        results=list(results),
        job_metadata={"provider": handle.provider, **meta},
    )


def answer(provider, device: str, challenge, circuits, now: float) -> Transcript:
    """Run the challenge circuits on `device` (which may differ from challenge.backend: a spoof)."""
    handle = provider.submit(device, circuits, challenge.shots)
    return make_transcript(challenge, handle, provider.result(handle.job_id), now)


def shots_matrix(joint: dict[str, int]) -> np.ndarray:
    """Joint counts -> array (shots, n_clbits) of bits; column i is clbit i."""
    rows = []
    for bits, c in sorted(joint.items()):
        b = bits.replace(" ", "")
        rows.extend([[int(ch) for ch in b[::-1]]] * c)
    return np.array(rows, dtype=np.uint8)


def counts_of(bits: np.ndarray, cols: list[int]) -> dict[str, int]:
    """Counts of the given columns (first column = rightmost character)."""
    out: dict[str, int] = {}
    for row in bits[:, cols]:
        key = "".join(str(int(v)) for v in row[::-1])
        out[key] = out.get(key, 0) + 1
    return out


def decorrelate(result: CircuitResult, circuit, columns: list[int], rng: np.random.Generator) -> CircuitResult:
    """Permute the shots of `columns` (clbit indices) relative to all other clbits.

    Marginals of both groups are unchanged; any correlation between them is destroyed, as if the
    two groups of bits came from different executions.
    """
    bits = shots_matrix(result.joint)
    bits[:, columns] = bits[rng.permutation(len(bits))][:, columns]
    cindex = {c: i for i, c in enumerate(circuit.clbits)}
    registers = {reg.name: counts_of(bits, [cindex[c] for c in reg]) for reg in circuit.cregs}
    joint = counts_of(bits, list(range(bits.shape[1])))
    return CircuitResult(circuit_hash=result.circuit_hash, shots=result.shots, registers=registers, joint=joint)


def tv_distance(p: np.ndarray, q: np.ndarray) -> float:
    return 0.5 * float(np.abs(np.asarray(p) - np.asarray(q)).sum())


def summary(values) -> dict[str, float]:
    v = np.asarray(list(values), dtype=float)
    return {"n": int(v.size), "median": float(np.median(v)), "p05": float(np.percentile(v, 5)), "min": float(v.min()), "max": float(v.max())}


def l2_site(fp, length: int = 3, rank: int = 0) -> tuple[int, list[int]]:
    """(spectator s, payload chain starting at a neighbour p of s) for L2 tests.

    s is an enrolled target; candidates are ordered by enrolled |zz:s-p|, largest first, and
    `rank` picks one. The chain avoids s and every other neighbour of s, so p is the only payload
    qubit coupled to s.
    """
    cal = fp.public
    adj = topology.neighbour_map(cal)
    ok = set(topology.usable_qubits(cal))
    est = fp.param_map()
    targets = {p.target for p in fp.patches}
    cands = []
    for name, e in est.items():
        if not name.startswith("zz:"):
            continue
        a, b = (int(x) for x in name[3:].split("-"))
        for s, p in ((a, b), (b, a)):
            if s in targets and f"delta:{s}" in est:
                cands.append((-abs(e.mean), s, p))
    found = []
    for _, s, p in sorted(cands):
        banned = {s} | (adj[s] - {p})

        def extend(path):
            if len(path) == length:
                return path
            for nxt in sorted((adj[path[-1]] & ok) - set(path) - banned):
                got = extend(path + [nxt])
                if got:
                    return got
            return None

        path = extend([p]) if p in ok else None
        if path:
            found.append((s, path))
    return found[rank]


def with_claim(transcript: Transcript, snapshot: PublicCalibration, **kinds: float) -> Transcript:
    """`transcript` with a claimed public calibration: the snapshot's, with every value of the
    given kinds replaced (for example e0=0.45, e1=0.45). Same stamp, layout and timing."""
    claim = snapshot.model_dump(mode="json")
    claim["values"] = {k: kinds.get(k.split(":")[0], v) for k, v in claim["values"].items()}
    return transcript.model_copy(update={"job_metadata": {**transcript.job_metadata, "claimed_public": claim}})
