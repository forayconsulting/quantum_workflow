"""Round r05 live run: the build session's own IBMProvider, enrollment fit, Verifier and paired challenge.

Each command runs in one process from submission to verdict and saves raw counts, so any job can be
regraded later without spending again. The Verifier home (signing key, registry) lives outside the
repository, at the path given by --home.

  r05_live.py enroll --backend ibm_fez --out DIR --home HOME --cap 70 --baseline-used 98
  r05_live.py attest --out DIR --home HOME --honest 3 --cross ibm_marrakesh ibm_kingston --cap 70 --baseline-used 98
  Add --provider sim for a free dry run (backends like sim:fake_fez#1).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import warnings
from pathlib import Path

from qattest import enroll as CE
from qattest import protocol as CP
from qattest.certificate import sign_fingerprint
from qattest.types import Transcript

ROUND = os.environ.get("SPE_ROUND", "r05")
ATTEST_WORST_CASE_S = 8.0
warnings.simplefilter("ignore")


def make_provider(kind: str, max_qpu: float):
    if kind == "sim":
        from qattest.providers.sim import SimProvider

        return SimProvider(seed=1), None
    from dotenv import load_dotenv
    from qiskit_ibm_runtime import QiskitRuntimeService

    from qattest.providers.ibm import IBMProvider

    load_dotenv(os.environ["QATTEST_ENV_FILE"])
    svc = QiskitRuntimeService(channel="ibm_quantum_platform")
    return IBMProvider(service=svc, max_qpu_seconds=max_qpu), svc


def used(svc) -> float:
    return 0.0 if svc is None else float(svc.usage().get("usage_consumed_seconds", 0))


def guard(svc, a, need: float) -> None:
    spent = used(svc) - float(a.baseline_used)
    if spent + need > float(a.cap):
        print(json.dumps({"skipped": True, "reason": "cap", "spent_this_round": spent, "need": need, "cap": a.cap}))
        sys.exit(3)


def submit(prov, backend, circuits, shots, tags):
    try:
        return prov.submit(backend, circuits, shots, tags=tags, confirm=True)
    except TypeError:
        return prov.submit(backend, circuits, shots, tags=tags)


def wait(prov, job_id: str, timeout: float = 3000.0) -> str:
    end = time.time() + timeout
    st = prov.status(job_id).status
    while st not in ("DONE", "ERROR", "CANCELLED") and time.time() < end:
        time.sleep(15)
        st = prov.status(job_id).status
    return st


def meta_of(prov, job_id):
    try:
        return prov.job_metadata(job_id) if hasattr(prov, "job_metadata") else {}
    except Exception as exc:  # noqa: BLE001
        return {"metadata_error": repr(exc)}


def cmd_enroll(a) -> None:
    prov, svc = make_provider(a.provider, 40.0)
    out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
    v = CP.Verifier(a.home)
    cal = prov.public_calibration(a.backend)
    plan = CE.plan_enrollment(cal, a.profile)
    print(json.dumps({"plan": {"circuits": len(plan.circuits), "shots": plan.shots, "patches": len(plan.patches), "estimate_s": plan.cost.qpu_seconds}, "stamp": cal.stamp}), flush=True)
    guard(svc, a, 1.3 * plan.cost.qpu_seconds)
    h = submit(prov, a.backend, plan.circuits, plan.shots, ("qattest-spe", ROUND, "enroll"))
    print(json.dumps({"submitted": h.job_id}), flush=True)
    st = wait(prov, h.job_id)
    if st != "DONE":
        print(json.dumps({"error": f"job {h.job_id} status {st}"})); sys.exit(4)
    results = prov.result(h.job_id)
    meta = meta_of(prov, h.job_id)
    (out / "enroll_raw.json").write_text(json.dumps({
        "job_id": h.job_id, "calibration": json.loads(cal.model_dump_json()), "roles": plan.roles,
        "plans": [json.loads(p.model_dump_json()) for p in plan.plans], "counts": [r.registers["att"] for r in results], "meta": meta,
    }, default=str))
    stamp_after = prov.public_calibration(a.backend).stamp
    t0 = time.time()
    fit = CE.fit_enrollment(cal, plan, results)
    now = time.time()
    fp = CE._fingerprint(cal, fit, enrollment_id=f"spe-{ROUND}-{a.backend.replace(':', '-').replace('#', '-')}-{int(now)}", provider=prov.provider_name,
                         created_at=now, job_ids=[h.job_id])
    fp = sign_fingerprint(fp, v.keys)
    v.registry.save_fingerprint(fp)
    (out / "fingerprint.json").write_text(fp.model_dump_json())
    rec = {"backend": a.backend, "job_id": h.job_id, "enrollment_id": fp.enrollment_id, "estimate_s": plan.cost.qpu_seconds, "meta": meta,
           "stamp_before": cal.stamp, "stamp_after": stamp_after, "run_enrollment_would_raise": stamp_after != cal.stamp,
           "patches_measured": len(plan.patches), "patches_kept": len(fit.patches), "dropped": {str(k): val for k, val in fit.dropped.items()},
           "discrepancy": fit.discrepancy, "attestability_db": fit.attestability_db, "population": fit.population,
           "diagnostics": fit.diagnostics, "fit_seconds": round(now - t0, 1), "used_after": used(svc)}
    (out / "enroll.json").write_text(json.dumps(rec, indent=1, default=str))
    print(json.dumps({k: rec[k] for k in ("enrollment_id", "patches_kept", "dropped", "discrepancy", "attestability_db", "stamp_before", "stamp_after", "used_after")}, default=str))
    print(json.dumps({"job_meta": meta}, default=str)[:1500])


def cmd_attest(a) -> None:
    prov, svc = make_provider(a.provider, 10.0)
    out = Path(a.out)
    v = CP.Verifier(a.home)
    eid = a.enrollment_id or json.loads((out / "enroll.json").read_text())["enrollment_id"]
    fp = v.fingerprint(eid)
    runs = [("honest", fp.backend)] * a.honest + [("cross", b) for b in (a.cross or [])]
    public = prov.public_calibration(fp.backend)
    jobs = []
    for i, (kind, target) in enumerate(runs):
        guard(svc, a, ATTEST_WORST_CASE_S)
        ch, circuits = v.create_challenge(eid, profile=a.profile, public=public, shots=a.shots)
        label = f"{a.tag}{kind}{i}_{target.replace('ibm_', '').replace(':', '-').replace('#', '-')}"
        if kind == "honest":
            h = v.submit(prov, ch, circuits, confirm=True)
        else:
            h = submit(prov, target, circuits, ch.shots, ("qattest-spe", ROUND, label))
        est = prov.estimate(target, circuits, ch.shots).qpu_seconds if hasattr(prov, "estimate") else ch.est_qpu_seconds
        jobs.append({"label": label, "kind": kind, "run_on": target, "job_id": h.job_id, "challenge": ch, "estimate_s": est,
                     "challenge_est_s": ch.est_qpu_seconds, "expected_db": ch.expected_db, "stale": ch.stale,
                     "specs_per_circuit": [len(p.specs) for p in ch.circuits]})
        print(json.dumps({k: jobs[-1][k] for k in ("label", "job_id", "estimate_s", "challenge_est_s", "expected_db", "stale", "specs_per_circuit")}), flush=True)
    for j in jobs:
        st = wait(prov, j["job_id"])
        ch = j.pop("challenge")
        rec = {**j, "challenge": json.loads(ch.model_dump_json()), "status": st}
        if st == "DONE":
            if j["kind"] == "honest":
                tr = v.fetch_transcript(prov, ch, j["job_id"])
            else:
                results = prov.result(j["job_id"])
                tr = Transcript(challenge_id=ch.challenge_id, job_id=j["job_id"], backend_reported=fp.backend, received_at=time.time(), results=list(results),  # an impostor reports the claimed name
                                job_metadata={CP.PROVIDER_KEY: prov.provider_name, CP.CLAIMED_PUBLIC_KEY: prov.public_calibration(fp.backend).model_dump(mode="json")})
            rec["counts"] = [r.registers["att"] for r in tr.results]
            rec["meta"] = meta_of(prov, j["job_id"])
            try:
                t0 = time.time()
                asm = v.assess(ch, tr)
                rec.update({"verdict": asm.verdict.value, "evidence": json.loads(asm.evidence.model_dump_json()), "stamp_changed": asm.stamp_changed,
                            "claim_used": asm.claim_used, "assess_seconds": round(time.time() - t0, 1)})
            except Exception as exc:  # noqa: BLE001
                rec.update({"verdict": "ERROR", "error": f"{type(exc).__name__}: {exc}"[:500]})
        (out / f"attest_{j['label']}.json").write_text(json.dumps(rec, default=str))
        ev = rec.get("evidence") or {}
        print(json.dumps({"label": j["label"], "status": st, "verdict": rec.get("verdict"), "min_db": ev.get("min_db"), "identity_db": ev.get("identity_db"),
                          "gof": ev.get("gof_pvalue"), "expected_db": j["expected_db"], "stamp_changed": rec.get("stamp_changed"),
                          "billed": (rec.get("meta") or {}).get("usage_seconds", (rec.get("meta") or {}).get("billed_seconds")), "error": rec.get("error")}, default=str), flush=True)
    print(json.dumps({"used_after": used(svc)}))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--provider", default="ibm")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("enroll", "attest"):
        p = sub.add_parser(name)
        p.add_argument("--out", required=True); p.add_argument("--home", required=True)
        p.add_argument("--cap", type=float, default=0.0); p.add_argument("--baseline-used", type=float, default=0.0)
        if name == "enroll":
            p.add_argument("--backend", required=True); p.add_argument("--profile", default="quick")
        else:
            p.add_argument("--honest", type=int, default=3); p.add_argument("--cross", nargs="*"); p.add_argument("--profile", default="paired")
            p.add_argument("--tag", default=""); p.add_argument("--enrollment-id", default=""); p.add_argument("--shots", type=int, default=512)
    a = ap.parse_args()
    {"enroll": cmd_enroll, "attest": cmd_attest}[a.cmd](a)


if __name__ == "__main__":
    main()
