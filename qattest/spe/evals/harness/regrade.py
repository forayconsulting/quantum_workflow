"""Free regrade of every stored live attestation, with and without the reset mixture.

  regrade.py OUT HOME_R05 HOME_R07      # writes OUT/regrade.json

legacy: one enrolled hypothesis, reset or not as the calibration stamp said at the time.
mixture: `protocol.assess` as it is in the working tree.
"""
from __future__ import annotations

import glob
import json
import sys
import time
import warnings
from datetime import datetime
from pathlib import Path

warnings.simplefilter("ignore")

from qattest import evidence as EV
from qattest import protocol as CP
from qattest.types import Challenge, CircuitResult, Transcript

ROOT = Path(__file__).resolve().parents[1] / "results"


def epoch(rec) -> float:
    ts = (((rec.get("meta") or {}).get("metrics") or {}).get("timestamps") or {}).get("running")
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp() if ts else float(rec.get("submitted_at", 0))


def one(v, path: str) -> dict:
    rec = json.load(open(path))
    ch = Challenge(**rec["challenge"])
    fp = v.fingerprint(ch.enrollment_id)
    fams = CP.default_families()
    now = epoch(rec) or fp.created_at + 600
    changed = bool(rec.get("stamp_changed"))
    claim = fp.public.model_copy(update={"stamp": fp.public.stamp + "+changed"}) if changed else fp.public
    tr = Transcript(challenge_id=ch.challenge_id, job_id=rec["job_id"], backend_reported=fp.backend, received_at=now,
                    results=[CircuitResult(circuit_hash=p.circuit_hash, shots=ch.shots, registers={"att": c}) for p, c in zip(ch.circuits, rec["counts"])],
                    job_metadata={CP.PROVIDER_KEY: "ibm", CP.CLAIMED_PUBLIC_KEY: claim.model_dump(mode="json")})
    others = v.others_for(fp)
    age = max(0.0, now - fp.created_at)
    obs = EV.observations(ch, tr, fams)
    hyps = EV.build_hypotheses(fp, None, age, others, changed, now=now)
    leg = EV.compute_evidence(obs, hyps, fams, fp.public.timing, fp.discrepancy)
    t0 = time.time()
    a = CP.assess(ch, tr, fp, now=now, others=others)
    return {"label": rec["label"], "file": str(Path(path).resolve().relative_to(ROOT.parents[2])), "kind": "cross" if "cross" in rec["label"] else "honest", "backend": fp.backend,
            "run_on": rec["run_on"], "profile": ch.profile, "patches": len({s.target for p in ch.circuits for s in p.specs}),
            "age_min": round(age / 60, 1), "stamp_changed": changed,
            "legacy": {"verdict": EV.decide(leg).value, "min_db": leg.min_db, "population_db": leg.identity_db["population"], "gof": leg.gof_pvalue},
            "mixture": {"verdict": a.verdict.value, "min_db": a.evidence.min_db, "population_db": a.evidence.identity_db["population"], "gof": a.evidence.gof_pvalue,
                        "recalibration_inferred": a.recalibration_inferred, "groups": a.groups, "groups_reset": a.groups_reset, "groups_junk": a.groups_junk, "seconds": round(time.time() - t0, 1)}}


def main(out: str, home5: str, home7: str) -> None:
    sets = [(home5, sorted(glob.glob(str(ROOT / "r05" / "live" / "attest_*.json")) + glob.glob(str(ROOT / "r06" / "attest_*.json")))),
            (home7, sorted(glob.glob(str(ROOT / "r07" / "*" / "attest_*.json"))))]
    done = {}
    op = Path(out) / "regrade.json"
    if op.exists():
        done = {r["file"]: r for r in json.loads(op.read_text())}
    rows = []
    only = sys.argv[4] if len(sys.argv) > 4 else ""
    sets = [(h, [f for f in fs if only in f]) for h, fs in sets]
    for home, files in sets:
        v = CP.Verifier(home)
        for f in files:
            r = done.get(f) or one(v, f)
            rows.append(r)
            print(r["label"], r["backend"][4:], "age", r["age_min"], "sc", r["stamp_changed"], "| legacy", r["legacy"]["verdict"], round(r["legacy"]["min_db"]),
                  "| mixture", r["mixture"]["verdict"], round(r["mixture"]["min_db"]), "gof %.1e" % r["mixture"]["gof"],
                  "reset", r["mixture"]["groups_reset"], "junk", r["mixture"].get("groups_junk"), "/", r["mixture"]["groups"], "recal" if r["mixture"]["recalibration_inferred"] else "", flush=True)
            Path(out).mkdir(parents=True, exist_ok=True)
            op.write_text(json.dumps(rows, indent=1))


if __name__ == "__main__":
    main(*sys.argv[1:4])
