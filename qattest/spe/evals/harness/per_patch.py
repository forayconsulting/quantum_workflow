"""Free regrade of stored live attestations: evidence against `population` per target patch.

  per_patch.py HOME FILE [FILE ...]
"""
from __future__ import annotations

import json
import sys
import warnings

warnings.simplefilter("ignore")

from qattest import evidence as EV
from qattest import protocol as CP
from qattest.types import Challenge, CircuitResult, PublicCalibration, Transcript


def per_patch(home: str, path: str, drop=(), force_reset=None):
    rec = json.load(open(path))
    v = CP.Verifier(home)
    ch = Challenge(**rec["challenge"])
    fp = v.fingerprint(ch.enrollment_id)
    fams = CP.default_families()
    tr = Transcript(challenge_id=ch.challenge_id, job_id=rec["job_id"], backend_reported=fp.backend, received_at=fp.created_at + 600,
                    results=[CircuitResult(circuit_hash=p.circuit_hash, shots=ch.shots, registers={"att": c}) for p, c in zip(ch.circuits, rec["counts"])])
    obs = EV.observations(ch, tr, fams)
    changed = bool(rec.get("stamp_changed")) if force_reset is None else force_reset
    hyps = EV.build_hypotheses(fp, None, 600.0, (), changed)
    by_t: dict[int, list] = {}
    for o in obs:
        by_t.setdefault(o.spec.target, []).append(o)
    rows = {}
    for t, os_ in sorted(by_t.items()):
        ev = EV.compute_evidence(os_, hyps, fams, fp.public.timing, fp.discrepancy)
        rows[t] = (round(ev.identity_db["population"], 1), ev.gof_pvalue)
    keep = [o for o in obs if o.spec.target not in drop]
    total = EV.compute_evidence(keep, hyps, fams, fp.public.timing, fp.discrepancy)
    return rec, rows, total


if __name__ == "__main__":
    import os
    force = {"1": True, "0": False}.get(os.environ.get("FORCE_RESET", ""))
    for path in sys.argv[2:]:
        rec, rows, total = per_patch(sys.argv[1], path, force_reset=force)
        vals = sorted(rows.items(), key=lambda kv: kv[1][0])
        print(rec["label"], rec.get("verdict"), "stamp_changed", rec.get("stamp_changed"), "total", round(total.identity_db["population"]), "gof %.1e" % total.gof_pvalue)
        print("  worst:", [(t, v[0], "%.0e" % v[1]) for t, v in vals[:7]])
        print("  best :", [(t, v[0]) for t, v in vals[-4:]], " n_patches", len(vals), " positive", sum(v[0] > 0 for _, v in vals), " sum_of_rest", round(sum(v[0] for _, v in vals[3:])))
