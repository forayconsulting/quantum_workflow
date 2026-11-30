"""Live enrollment and attestation through the feature's own code path, with a QPU budget guard.

Eval harness. It calls `qattest.enroll`, `qattest.protocol` and a `DeviceProvider`, and saves
everything needed to regrade a job later without spending again.

  live.py enroll --backend ibm_fez --out DIR --cap 110 --baseline-used 98
  live.py attest --fp DIR/fingerprint.json --label fez_h1 --out DIR [--run-on ibm_marrakesh] [--others F ...] --cap 110 --baseline-used 98
  live.py collect --out DIR                      # wait for submitted attestations, judge them, write attest_<label>.json
  Add --provider sim for a free dry run (backends like sim:fake_fez#1).
"""
from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path

_sys.path.insert(0, str(_Path(__file__).resolve().parents[2] / "refimpl"))

import argparse
import json
import os
import sys
import time
from pathlib import Path

from qattest_ref.enroll import build_fingerprint, plan_enrollment, with_attestability
from qattest_ref.protocol import issue_challenge, judge
from qattest.types import Challenge, Fingerprint, PublicCalibration, Transcript

SHOTS = 512
ATTEST_WORST_CASE_S = 4.0  # assumed billed seconds of one attestation job, for the cap check


def provider(kind: str):
    if kind == "sim":
        from qattest.providers.sim import SimProvider

        return SimProvider(seed=1), None
    from dotenv import load_dotenv
    from qiskit_ibm_runtime import QiskitRuntimeService

    from qattest_ref.ibm import IBMProvider

    load_dotenv(os.environ["QATTEST_ENV_FILE"])
    svc = QiskitRuntimeService(channel="ibm_quantum_platform")
    return IBMProvider(service=svc), svc


def used_seconds(svc) -> float:
    return 0.0 if svc is None else float(svc.usage().get("usage_consumed_seconds", 0))


def guard(svc, a, need: float) -> None:
    spent = used_seconds(svc) - float(a.baseline_used)
    if spent + need > float(a.cap):
        print(json.dumps({"skipped": True, "reason": "cap", "spent_this_round": spent, "need": need, "cap": a.cap}))
        sys.exit(3)


def wait(prov, job_id: str, timeout: float = 2400.0) -> str:
    end = time.time() + timeout
    st = prov.status(job_id).status
    while st not in ("DONE", "ERROR", "CANCELLED") and time.time() < end:
        time.sleep(15)
        st = prov.status(job_id).status
    return st


def cmd_enroll(a) -> None:
    prov, svc = provider(a.provider)
    out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
    cal = prov.public_calibration(a.backend)
    plan = plan_enrollment(cal, a.profile, SHOTS)
    guard(svc, a, 1.3 * 2 * plan.cost.qpu_seconds)
    handles = [prov.submit(a.backend, plan.circuits, SHOTS, tags=("qattest-spe", a.round, "enroll")) for _ in range(2)]
    print(json.dumps({"submitted": [h.job_id for h in handles], "estimate_s_per_run": plan.cost.qpu_seconds, "stamp": cal.stamp}), flush=True)
    runs, metas = [], []
    for h in handles:
        st = wait(prov, h.job_id)
        if st != "DONE":
            print(json.dumps({"error": f"job {h.job_id} status {st}"})); sys.exit(4)
        runs.append(prov.result(h.job_id)); metas.append(prov.job_metadata(h.job_id))
    fp, report = build_fingerprint(cal, plan, runs, provider=prov.provider_name, job_ids=[h.job_id for h in handles], shots=SHOTS)
    fp = with_attestability(fp, shots=SHOTS)
    (out / "calibration.json").write_text(cal.model_dump_json())
    (out / "enroll_runs.json").write_text(json.dumps([[r.registers["att"] for r in run] for run in runs]))
    (out / "fingerprint.json").write_text(fp.model_dump_json())
    rec = {"backend": a.backend, "report": report, "jobs": metas, "estimate_s_per_run": plan.cost.qpu_seconds,
           "attestability_db": fp.attestability_db, "enrollment_id": fp.enrollment_id, "stamp": cal.stamp,
           "population": fp.population, "circuits": len(plan.circuits)}
    (out / "enroll.json").write_text(json.dumps(rec, indent=1, default=str))
    print(json.dumps({k: rec[k] for k in ("report", "attestability_db", "stamp")}, default=str))
    print(json.dumps({"billed": [m.get("billed_seconds") for m in metas]}))


def cmd_attest(a) -> None:
    prov, svc = provider(a.provider)
    out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
    fp = Fingerprint.model_validate_json(Path(a.fp).read_text())
    guard(svc, a, ATTEST_WORST_CASE_S)
    public_now = prov.public_calibration(fp.backend)
    changed = public_now.stamp != fp.calibration_stamp
    kw = {"max_patches": a.max_patches} if a.max_patches else {}
    ch, circuits = issue_challenge(fp, shots=SHOTS, stamp_changed=changed, **kw)
    target = a.run_on or fp.backend
    est = prov.estimate(target, circuits, SHOTS).qpu_seconds if hasattr(prov, "estimate") else ch.est_qpu_seconds
    h = prov.submit(target, circuits, SHOTS, tags=("qattest-spe", a.round, a.label))
    rec = {"label": a.label, "job_id": h.job_id, "claimed": fp.backend, "run_on": target, "fp": str(a.fp), "others": a.others or [],
           "challenge": json.loads(ch.model_dump_json()), "public_now": json.loads(public_now.model_dump_json()),
           "stamp_changed": changed, "estimate_s": est, "submitted_at": time.time(), "status": "SUBMITTED"}
    (out / f"attest_{a.label}.json").write_text(json.dumps(rec))
    print(json.dumps({k: rec[k] for k in ("label", "job_id", "run_on", "stamp_changed", "estimate_s")} | {"expected_db": ch.expected_db, "stale": ch.stale}))


def cmd_collect(a) -> None:
    prov, _ = provider(a.provider)
    out = Path(a.out)
    for path in sorted(out.glob("attest_*.json")):
        rec = json.loads(path.read_text())
        if rec.get("status") == "JUDGED" and not a.rejudge:
            continue
        if "counts" not in rec:
            st = wait(prov, rec["job_id"])
            if st != "DONE":
                rec["status"] = st; path.write_text(json.dumps(rec)); print(json.dumps({"label": rec["label"], "status": st})); continue
            res = prov.result(rec["job_id"])
            rec["counts"] = [r.registers["att"] for r in res]
            rec["meta"] = prov.job_metadata(rec["job_id"]) if hasattr(prov, "job_metadata") else {}
            rec["received_at"] = time.time()
        fp = Fingerprint.model_validate_json(Path(rec["fp"]).read_text())
        others = [Fingerprint.model_validate_json(Path(p).read_text()) for p in rec["others"]]
        ch = Challenge(**rec["challenge"])
        from qattest.types import CircuitResult

        tr = Transcript(challenge_id=ch.challenge_id, job_id=rec["job_id"], backend_reported=rec["run_on"], received_at=rec["received_at"],
                        results=[CircuitResult(circuit_hash=p.circuit_hash, shots=SHOTS, registers={"att": c}) for p, c in zip(ch.circuits, rec["counts"])])
        att = judge(fp, ch, tr, public_now=PublicCalibration(**rec["public_now"]), others=others)
        rec["verdict"] = att.verdict.value
        rec["evidence"] = json.loads(att.evidence.model_dump_json())
        rec["details"] = {k: v for k, v in att.details.items() if k not in ("per_group_db", "p_junk")}
        rec["per_group_db_population"] = {str(t): v["population"] for t, v in att.details["per_group_db"].items()}
        rec["status"] = "JUDGED"
        path.write_text(json.dumps(rec))
        print(json.dumps({"label": rec["label"], "run_on": rec["run_on"], "claimed": rec["claimed"], "verdict": rec["verdict"],
                          "min_db": round(att.evidence.min_db, 1), "population_db": round(att.evidence.identity_db["population"], 1),
                          "expected_db": round(ch.expected_db, 1), "stale": ch.stale, "gof": att.evidence.gof_pvalue,
                          "junk": att.details["junk_groups"], "groups": att.details["groups"], "stamp_changed": rec["stamp_changed"],
                          "billed": (rec.get("meta") or {}).get("billed_seconds"), "estimate_s": round(rec["estimate_s"], 2)}), flush=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--provider", default="ibm")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("enroll", "attest", "collect"):
        p = sub.add_parser(name)
        p.add_argument("--out", required=True); p.add_argument("--round", default="r03")
        p.add_argument("--cap", type=float, default=0.0); p.add_argument("--baseline-used", type=float, default=0.0)
        if name == "enroll":
            p.add_argument("--backend", required=True); p.add_argument("--profile", default="standard")
        if name == "attest":
            p.add_argument("--fp", required=True); p.add_argument("--label", required=True); p.add_argument("--run-on")
            p.add_argument("--others", nargs="*"); p.add_argument("--max-patches", type=int, default=0)
        if name == "collect":
            p.add_argument("--rejudge", action="store_true")
    a = ap.parse_args()
    {"enroll": cmd_enroll, "attest": cmd_attest, "collect": cmd_collect}[a.cmd](a)


if __name__ == "__main__":
    main()
