"""Eval-only runner: build qattest enrollment probe circuits for a real IBM backend and run them.

This is SPE harness code. It is not the feature's IBM provider. It uses the feature's own
`topology`, `probes`, and `program.assemble` so the circuits are the ones the protocol specifies.

Usage:
  ibm_runner.py plan   --backend ibm_fez --out DIR            # free: calibration, patches, circuits, estimate
  ibm_runner.py local  --plan DIR                             # free: run the plan on the matching fake backend
  ibm_runner.py submit --plan DIR --label fez_A --cap 120     # paid: one job, refuses if over the cap
  ibm_runner.py fetch  --plan DIR --label fez_A               # free: wait for the job and save counts
"""
from __future__ import annotations

import argparse
import json
import os
import pickle
import sys
import time
from pathlib import Path

import numpy as np

from qattest import probes  # noqa: F401  registers built-in families
from qattest.probes import registry
from qattest.program import assemble, program_duration
from qattest.timing import timing_from_target
from qattest.topology import greedy_select, make_patches
from qattest.types import PublicCalibration, pname

SHOTS = 512
REP_DELAY = 250e-6
FAMILIES = ("ramsey", "amplify", "readout")


def service():
    from dotenv import load_dotenv
    from qiskit_ibm_runtime import QiskitRuntimeService

    load_dotenv(os.environ["QATTEST_ENV_FILE"])
    return QiskitRuntimeService(channel="ibm_quantum_platform")


def public_calibration(backend) -> tuple[PublicCalibration, dict]:
    """Build a PublicCalibration from a backend. Returns it plus notes on what was missing."""
    props = backend.properties()
    n = backend.num_qubits
    values: dict[str, float] = {}
    missing: dict[str, list[int]] = {}

    def grab(kind: str, q: int, fn) -> None:
        try:
            v = fn()
            if v is None or not np.isfinite(v):
                raise ValueError("not finite")
            values[pname(kind, q)] = float(v)
        except Exception:
            missing.setdefault(kind, []).append(q)

    for q in range(n):
        grab("t1", q, lambda: props.t1(q))
        grab("t2", q, lambda: props.t2(q))
        grab("e0", q, lambda: props.qubit_property(q, "prob_meas1_prep0")[0])
        grab("e1", q, lambda: props.qubit_property(q, "prob_meas0_prep1")[0])
        grab("sxerr", q, lambda: props.gate_error("sx", q))
    edges = sorted({(min(a, b), max(a, b)) for a, b in backend.coupling_map.get_edges()})
    cal = PublicCalibration(
        backend=backend.name,
        num_qubits=n,
        edges=edges,
        timing=timing_from_target(backend.target),
        stamp=str(props.last_update_date),
        values=values,
    )
    tgt = backend.target
    per_qubit_sx = sorted({round(p.duration / tgt.dt) for p in tgt["sx"].values() if p and p.duration})
    notes = {"missing": missing, "sx_dt_distinct": per_qubit_sx}
    return cal, notes


def build_plan(cal: PublicCalibration) -> dict:
    """Greedy conflict-free patch set, then circuit i carries enrollment spec i of every patch."""
    patches = greedy_select(make_patches(cal), cal)
    per_patch = []
    for p in patches:
        specs = []
        for fam in FAMILIES:
            specs += registry.get(fam).enrollment_specs(p, "standard", cal)
        per_patch.append(specs)
    n_circ = max(len(s) for s in per_patch)
    circuits, layout = [], []
    longest = 0
    for i in range(n_circ):
        specs = [s[i] for s in per_patch if i < len(s)]
        progs = [registry.get(s.family).build(s, cal.timing) for s in specs]
        longest = max(longest, max(program_duration(p, cal.timing) for p in progs))
        a = assemble(progs, cal.num_qubits, cal.timing)
        circuits.append(a.circuit)
        layout.append({"specs": [s.model_dump() for s in specs], "slices": a.slices, "att_bits": a.att_bits})
    per_shot = REP_DELAY + (longest + cal.timing.meas_dt) * cal.timing.dt
    return {
        "patches": [p.model_dump() for p in patches],
        "layout": layout,
        "circuits": circuits,
        "estimate_s": n_circ * SHOTS * per_shot,
        "n_circuits": n_circ,
    }


def cmd_plan(a) -> None:
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    svc = service()
    backend = svc.backend(a.backend)
    cal, notes = public_calibration(backend)
    plan = build_plan(cal)
    (out / "calibration.json").write_text(cal.model_dump_json())
    (out / "notes.json").write_text(json.dumps(notes))
    (out / "layout.json").write_text(json.dumps({k: plan[k] for k in ("patches", "layout", "estimate_s", "n_circuits")}))
    with open(out / "circuits.pkl", "wb") as f:
        pickle.dump(plan["circuits"], f)
    st = backend.status()
    print(json.dumps({
        "backend": a.backend, "stamp": cal.stamp, "patches": len(plan["patches"]),
        "qubits_used": sum(1 + len(p["neighbours"]) for p in plan["patches"]),
        "circuits": plan["n_circuits"], "estimate_s": round(plan["estimate_s"], 2),
        "pending_jobs": st.pending_jobs, "operational": st.operational, "notes": notes,
        "timing": cal.timing.model_dump(),
    }))


def _load(plan_dir: Path):
    with open(plan_dir / "circuits.pkl", "rb") as f:
        circuits = pickle.load(f)
    return circuits, json.loads((plan_dir / "layout.json").read_text())


def _counts(pub_result) -> dict[str, int]:
    return pub_result.data.att.get_counts()


def cmd_local(a) -> None:
    """Positive control: the same circuits through SamplerV2 in local mode on a fake backend."""
    from qiskit_aer.primitives import SamplerV2 as AerSampler

    # 156 qubits do not fit a statevector. The probe circuits have no entangling gates, so MPS is exact.
    circuits, layout = _load(Path(a.plan))
    sampler = AerSampler(options={"backend_options": {"method": "matrix_product_state"}})
    res = sampler.run(circuits[: a.n], shots=64).result()
    widths = [len(next(iter(_counts(r)))) for r in res]
    ok = widths == [len(l["att_bits"]) for l in layout["layout"][: a.n]]
    # Noiseless check: circuit 0 is ramsey tau_min, phi=0, no neighbour. sx-delay-sx gives the target 1.
    c0 = _counts(res[0])
    specs0, slices0 = layout["layout"][0]["specs"], layout["layout"][0]["slices"]
    from qattest.program import split_counts
    fam = registry.get(specs0[0]["family"])
    from qattest.types import ProbeSpec
    st = fam.reduce(ProbeSpec(**specs0[0]), split_counts(c0, *slices0[0]))[0]
    print(json.dumps({"ran": len(res), "att_widths_ok": ok, "first_spec": specs0[0]["settings"], "target_ones": [st.k, st.n]}))


def cmd_submit(a) -> None:
    from qiskit_ibm_runtime import SamplerV2

    plan_dir = Path(a.plan)
    circuits, layout = _load(plan_dir)
    cal = json.loads((plan_dir / "calibration.json").read_text())
    svc = service()
    usage = svc.usage()
    used = float(usage.get("usage_consumed_seconds", 0))
    base = float(a.baseline_used)
    est = float(layout["estimate_s"])
    if (used - base) + 1.6 * est > float(a.cap):
        print(json.dumps({"skipped": True, "reason": "cap", "used_this_round": used - base, "estimate_s": est, "cap": a.cap}))
        sys.exit(3)
    backend = svc.backend(cal["backend"])
    sampler = SamplerV2(mode=backend)
    o = sampler.options
    o.default_shots = SHOTS
    o.dynamical_decoupling.enable = False
    o.twirling.enable_gates = False
    o.twirling.enable_measure = False
    o.execution.rep_delay = REP_DELAY
    o.execution.init_qubits = True
    o.environment.job_tags = ["qattest-spe", a.label]
    o.max_execution_time = max(60, int(4 * est))
    job = sampler.run(circuits)
    rec = {"label": a.label, "job_id": job.job_id(), "backend": cal["backend"], "submitted_at": time.time(),
           "estimate_s": est, "usage_before": used}
    (plan_dir / f"job_{a.label}.json").write_text(json.dumps(rec))
    print(json.dumps(rec))


def cmd_fetch(a) -> None:
    plan_dir = Path(a.plan)
    rec = json.loads((plan_dir / f"job_{a.label}.json").read_text())
    svc = service()
    job = svc.job(rec["job_id"])
    deadline = time.time() + float(a.wait)
    status = str(job.status())
    while status not in ("DONE", "ERROR", "CANCELLED") and time.time() < deadline:
        time.sleep(20)
        status = str(job.status())
    rec["status"] = status
    if status == "DONE":
        res = job.result()
        rec["counts"] = [_counts(r) for r in res]
        try:
            rec["billed_s"] = float(job.usage())
        except Exception as e:  # noqa: BLE001
            rec["billed_s"] = None
            rec["usage_error"] = repr(e)
        m = job.metrics()
        rec["metrics"] = {k: m.get(k) for k in ("timestamps", "usage", "qiskit_version") if k in m}
        rec["calibration_stamp_after"] = str(svc.backend(rec["backend"]).properties().last_update_date)
    elif status == "ERROR":
        rec["error"] = job.error_message()
    (plan_dir / f"job_{a.label}.json").write_text(json.dumps(rec))
    print(json.dumps({k: rec.get(k) for k in ("label", "job_id", "status", "billed_s", "estimate_s", "error", "calibration_stamp_after")}))


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan"); p.add_argument("--backend", required=True); p.add_argument("--out", required=True)
    p = sub.add_parser("local"); p.add_argument("--plan", required=True); p.add_argument("--n", type=int, default=3)
    p = sub.add_parser("submit"); p.add_argument("--plan", required=True); p.add_argument("--label", required=True)
    p.add_argument("--cap", type=float, required=True); p.add_argument("--baseline-used", type=float, default=0.0)
    p = sub.add_parser("fetch"); p.add_argument("--plan", required=True); p.add_argument("--label", required=True)
    p.add_argument("--wait", type=float, default=540)
    a = ap.parse_args()
    {"plan": cmd_plan, "local": cmd_local, "submit": cmd_submit, "fetch": cmd_fetch}[a.cmd](a)


if __name__ == "__main__":
    main()
