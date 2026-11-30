"""Free diagnostic: refit stored enrollment data under different values of enroll.FIT_MODEL_SD.

  refit_screen.py            # prints patches kept per value for the live r05 job and the stored fez_A job
"""
from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
warnings.simplefilter("ignore")

from qattest import enroll as CE  # noqa: E402
from qattest.types import CircuitPlan, CircuitResult, CostEstimate, Patch, PublicCalibration  # noqa: E402

ROOT = Path(__file__).resolve().parents[1] / "results"


def live_plan(path: Path):
    raw = json.loads(path.read_text())
    cal = PublicCalibration(**raw["calibration"])
    plans = [CircuitPlan(**p) for p in raw["plans"]]
    targets = sorted({(s.target, tuple(s.neighbours)) for p in plans for s in p.specs})
    patches = [Patch(target=t, neighbours=list(n)) for t, n in targets]
    results = [CircuitResult(circuit_hash=p.circuit_hash, shots=sum(c.values()), registers={"att": c}) for p, c in zip(plans, raw["counts"])]
    plan = CE.EnrollmentPlan(profile="quick", shots=results[0].shots, patches=patches, circuits=[None] * len(plans), plans=plans, roles=raw["roles"],
                             cost=CostEstimate(circuits=len(plans), shots=results[0].shots, qpu_seconds=0.0))
    return cal, plan, results


def main() -> None:
    import r05_replay as X

    cal, plan, results = live_plan(ROOT / "r05" / "live" / "enroll_raw.json")
    for sd in (0.002, 0.005, 0.01, 0.015, 0.02):
        CE.FIT_MODEL_SD = sd
        fit = CE.fit_enrollment(cal, plan, results, attestability_sims=0)
        print(json.dumps({"data": "live_r05_1024_shots", "fit_model_sd": sd, "kept": [p.target for p in fit.patches],
                          "dropped": {k: v[:60] for k, v in fit.dropped.items()}, "discrepancy": {k: round(v, 4) for k, v in fit.discrepancy.items()}}), flush=True)
    for sd in (0.002, 0.01, 0.02):
        CE.FIT_MODEL_SD = sd
        fp, rep = X.cloud_fit("same_job")
        print(json.dumps({"data": "fez_A_512_shots", "fit_model_sd": sd, "kept": rep["patches_kept"], "unstable_kept": rep["unstable_targets_kept"],
                          "dropped": sorted(rep["dropped"])}), flush=True)


def fingerprint(home: str, out: str, sd: float = 0.01) -> None:
    """Refit the live r05 enrollment job with the given allowance, sign it and store it in `home`."""
    from qattest import protocol as CP
    from qattest.certificate import sign_fingerprint

    live = ROOT / "r05" / "live"
    old = json.loads((live / "enroll.json").read_text())
    base = CP.Verifier(home).fingerprint(old["enrollment_id"])
    cal, plan, results = live_plan(live / "enroll_raw.json")
    CE.FIT_MODEL_SD = sd
    fit = CE.fit_enrollment(cal, plan, results)
    v = CP.Verifier(home)
    fp = CE._fingerprint(cal, fit, enrollment_id=old["enrollment_id"] + "-b", provider=base.provider, created_at=base.created_at, job_ids=list(base.job_ids))
    fp = sign_fingerprint(fp, v.keys)
    v.registry.save_fingerprint(fp)
    o = Path(out); o.mkdir(parents=True, exist_ok=True)
    (o / "fingerprint_b.json").write_text(fp.model_dump_json())
    rec = {"enrollment_id": fp.enrollment_id, "fit_model_sd": sd, "patches_kept": [p.target for p in fit.patches], "dropped": fit.dropped,
           "discrepancy": fit.discrepancy, "attestability_db": fit.attestability_db, "population": fit.population}
    (o / "enroll_b.json").write_text(json.dumps(rec, indent=1, default=str))
    print(json.dumps(rec, default=str)[:900])


if __name__ == "__main__":
    fingerprint(sys.argv[2], sys.argv[3]) if len(sys.argv) > 1 and sys.argv[1] == "fingerprint" else main()
