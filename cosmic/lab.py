"""Small lab bench for the cosmic ray exploration.

Run with the qattest environment from the repo root:

    set -a && . ./.env && set +a && .venv-qattest/bin/python cosmic/lab.py usage
    ... cosmic/lab.py fetch JOB_ID [JOB_ID ...]

Rules this file enforces:
* No job is submitted above the per-job cap or above the session budget.
* Every result is saved raw (per-shot bits) with a SHA-256 of the saved file.
"""

from __future__ import annotations

import hashlib
import json
import math
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent
RAW = ROOT / "raw"
LEDGER = ROOT / "ledger.jsonl"

PER_JOB_CAP_S = 15.0  # approved by the user on 2026-11-30
SESSION_BUDGET_S = 212.0  # 120 approved 2026-11-30, raised to 190 and then by about 22 more by the user on 2026-12-01
OVERHEAD_S = 2.6  # top of the per-job overhead seen in stored jobs (1.4 to 2.6 s)


def service():
    from qiskit_ibm_runtime import QiskitRuntimeService

    return QiskitRuntimeService(channel="ibm_quantum_platform")


def spent() -> float:
    """Billed seconds this exploration has used so far, from the ledger."""
    if not LEDGER.exists():
        return 0.0
    total = 0.0
    for line in LEDGER.read_text().splitlines():
        rec = json.loads(line)
        total += float(rec.get("billed_s") or rec.get("estimate_s") or 0.0)
    return total


def estimate_s(n_circuits: int, shots: int, circuit_s: float, rep_delay_s: float) -> float:
    """Billed seconds estimate: shot time plus per-job overhead, rounded up."""
    return float(math.ceil(n_circuits * shots * (circuit_s + rep_delay_s) + OVERHEAD_S))


def check_budget(est: float) -> None:
    if est > PER_JOB_CAP_S:
        raise RuntimeError(f"estimate {est:.0f} s is above the per-job cap of {PER_JOB_CAP_S:.0f} s")
    used = spent()
    if used + est > SESSION_BUDGET_S:
        raise RuntimeError(f"estimate {est:.0f} s plus {used:.0f} s used is above {SESSION_BUDGET_S:.0f} s")


def bits_of(bitarray) -> np.ndarray:
    """Per-shot bits as uint8 with shape (shots, num_bits). Column j is classical bit j."""
    arr = np.asarray(bitarray.array)
    shots = bitarray.num_shots
    packed = arr.reshape(shots, -1)
    unpacked = np.unpackbits(packed, axis=1)[:, -bitarray.num_bits :]
    return unpacked[:, ::-1].copy()


def _jsonable(obj):
    try:
        json.dumps(obj)
        return obj
    except TypeError:
        if isinstance(obj, dict):
            return {str(k): _jsonable(v) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [_jsonable(v) for v in obj]
        return repr(obj)


def save_result(job, label: str = "") -> dict:
    """Save every pub's per-shot bits and the job metadata. Returns a summary record."""
    RAW.mkdir(exist_ok=True)
    res = job.result()
    jid = job.job_id()
    arrays = {}
    for i, pub in enumerate(res):
        for name in pub.data.keys():
            arrays[f"pub{i}_{name}"] = bits_of(pub.data[name])
    path = RAW / f"{jid}.npz"
    np.savez_compressed(path, **arrays)
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    metrics = job.metrics()
    meta = {
        "job_id": jid,
        "label": label,
        "backend": job.backend().name if job.backend() else None,
        "pubs": len(res),
        "arrays": {k: list(v.shape) for k, v in arrays.items()},
        "sha256": sha,
        "timestamps": metrics.get("timestamps"),
        "billed_s": (metrics.get("usage") or {}).get("qpu_charge_time_seconds"),
        "result_metadata": _jsonable(res.metadata),
    }
    (RAW / f"{jid}.json").write_text(json.dumps(meta, indent=1, default=repr))
    return meta


def submit(backend_name: str, circuits, shots: int, *, rep_delay: float, init_qubits: bool, label: str, circuit_s: float):
    """Submit circuits unchanged as one sampler job after the budget check. Returns the job."""
    from qiskit_ibm_runtime import SamplerV2

    est = estimate_s(len(circuits), shots, circuit_s, rep_delay)
    check_budget(est)
    svc = service()
    remaining = svc.usage()["usage_remaining_seconds"]
    if est > remaining:
        raise RuntimeError(f"estimate {est:.0f} s is above the {remaining} s IBM says remain")
    b = svc.backend(backend_name)
    sampler = SamplerV2(mode=b)
    sampler.options.default_shots = shots
    sampler.options.dynamical_decoupling.enable = False
    sampler.options.twirling.enable_gates = False
    sampler.options.twirling.enable_measure = False
    sampler.options.execution.rep_delay = rep_delay
    sampler.options.execution.init_qubits = init_qubits
    sampler.options.environment.job_tags = ["cosmic", label[:40]]
    job = sampler.run(list(circuits))
    rec = {"t": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "job_id": job.job_id(), "label": label,
           "backend": backend_name, "shots": shots, "n_circuits": len(circuits), "rep_delay": rep_delay,
           "init_qubits": init_qubits, "estimate_s": est}
    with LEDGER.open("a") as fh:
        fh.write(json.dumps(rec) + "\n")
    return job


def record_billed(job_id: str, billed_s: float) -> None:
    """Replace the estimate with the billed seconds for one ledger line."""
    lines = [json.loads(x) for x in LEDGER.read_text().splitlines()]
    for rec in lines:
        if rec["job_id"] == job_id:
            rec["billed_s"] = billed_s
    LEDGER.write_text("".join(json.dumps(r) + "\n" for r in lines))


if __name__ == "__main__":
    cmd = sys.argv[1]
    if cmd == "usage":
        u = service().usage()
        print({k: u[k] for k in ("usage_consumed_seconds", "usage_remaining_seconds", "usage_period")}, "ledger:", spent())
    elif cmd == "fetch":
        svc = service()
        for jid in sys.argv[2:]:
            try:
                m = save_result(svc.job(jid), label="stored")
                print(jid, m["backend"], m["arrays"], m["billed_s"])
            except Exception as exc:  # noqa: BLE001
                print(jid, "ERR", type(exc).__name__, str(exc)[:160])
