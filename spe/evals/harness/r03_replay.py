"""Round r03 replay: stored hardware jobs scored by the feature's own enrollment and evidence code.

A trial stands in for one default attestation: 10 patches, 4 probes per patch drawn from the stored
enrollment set (Ramsey twice as likely as amplify, as in `challenge.FAMILY_WEIGHTS`; the readout
family is never drawn because `roc` is not enrolled).

Usage:
  r03_replay.py control   # gates: in-sample data must be accepted, garbage must not be
  r03_replay.py run OUT   # the round's replay metrics, written to OUT/replay.json
"""
from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path

_sys.path.insert(0, str(_Path(__file__).resolve().parents[2] / "refimpl"))

import json
import sys
from pathlib import Path

import numpy as np

from qattest_ref.enroll import build_fingerprint, plan_enrollment, reduce_results
from qattest_ref.evidence import decide, evaluate_groups
from qattest.interfaces import Statistic
from qattest.types import CircuitResult, ProbeSpec, PublicCalibration

ROOT = Path(__file__).resolve().parents[1] / "results"
ROUND = "r03"
TRIALS = 200
SEED = 11
N_PATCH = 10
N_PROBE = 4
JOBS = {
    "fez_A": ("r01", "fez"), "fez_A2": ("r01", "fez"), "fez_B": ("r01", "fez"), "fez_C": ("r02", "fez"),
    "marrakesh": ("r01", "marrakesh"), "marrakesh_C": ("r02", "marrakesh"),
    "kingston": ("r01", "kingston"), "kingston_C": ("r02", "kingston"),
}


def load(label: str):
    rnd, b = JOBS[label]
    d = ROOT / rnd / b
    cal = PublicCalibration(**json.loads((d / "calibration.json").read_text()))
    plan = plan_enrollment(cal, "standard")
    stored = json.loads((d / "layout.json").read_text())["layout"]
    same = all([s.model_dump() for s in specs] == c["specs"] and [list(x) for x in sl] == c["slices"]
               for specs, sl, c in zip(plan.layout, plan.slices, stored)) and len(stored) == len(plan.layout)
    if not same:
        raise SystemExit(f"{label}: plan_enrollment does not reproduce the stored circuit layout")
    rec = json.loads((d / f"job_{label}.json").read_text())
    run = [CircuitResult(circuit_hash="", shots=sum(c.values()), registers={"att": c}) for c in rec["counts"]]
    return cal, plan, run, rec


def fingerprint():
    cal, plan, ra, reca = load("fez_A")
    _, _, rb, recb = load("fez_A2")
    return build_fingerprint(cal, plan, [ra, rb], provider="ibm", job_ids=[reca["job_id"], recb["job_id"]], created_at=recb["submitted_at"])


def relabel(group, src, dst):
    """Statistics of patch `src` presented as if they came from patch `dst` (same shape)."""
    mp = dict(zip([src.target, *src.neighbours], [dst.target, *dst.neighbours]))
    out = []
    for spec, stats in group:
        st = dict(spec.settings)
        if st.get("excite") is not None:
            st["excite"] = mp[st["excite"]]
        if "pairs" in st:  # readout probes name neighbours too (added in r05; r03 and r04 never drew them)
            st["pairs"] = [mp[j] for j in st["pairs"]]
        if "nn_pairs" in st:
            st["nn_pairs"] = [[mp[a], mp[b]] for a, b in st["nn_pairs"]]
        out.append((ProbeSpec(family=spec.family, target=dst.target, neighbours=list(dst.neighbours),
                              qubits=[dst.target, *dst.neighbours], settings=st), stats))
    return out


def draw(rng, group):
    ram = [x for x in group if x[0].family == "ramsey"]
    amp = [x for x in group if x[0].family == "amplify"]
    out, used = [], set()
    while len(out) < N_PROBE:
        pool = ram if rng.random() < 2 / 3 else amp
        i = int(rng.integers(len(pool)))
        if (id(pool), i) in used:
            continue
        used.add((id(pool), i))
        out.append(pool[i])
    return out


def trials(fp, source, *, age_s, stamp_changed, n=TRIALS, seed=SEED, garbage=False):
    """`source(dst_patch, k) -> group` gives the data presented for a fingerprint patch in trial k."""
    rng = np.random.default_rng(seed)
    rows = []
    for k in range(n):
        idx = rng.choice(len(fp.patches), size=min(N_PATCH, len(fp.patches)), replace=False)
        groups = {}
        for i in idx:
            p = fp.patches[int(i)]
            g = draw(rng, source(p, k))
            if garbage:
                g = [(s, [Statistic(x.label, int(rng.integers(0, x.n + 1)), x.n) for x in st]) for s, st in g]
            groups[p.target] = g
        ev, det = evaluate_groups(fp, groups, age_s=age_s, stamp_changed=stamp_changed)
        rows.append({"verdict": decide(ev).value, "min_db": ev.min_db, "gof": ev.gof_pvalue, "worst": det["worst"],
                     "junk": det["junk_groups"], **{f"db_{a}": v for a, v in ev.identity_db.items()}})
    return rows


def summarise(rows):
    v = [r["verdict"] for r in rows]
    out = {"n": len(rows), **{f"share_{x.lower()}": float(np.mean([y == x for y in v])) for x in ("ACCEPT", "REJECT", "INCONCLUSIVE")}}
    out["gof_pass_share"] = float(np.mean([r["gof"] >= 1e-4 for r in rows]))
    out["junk_groups_median"] = float(np.median([r["junk"] for r in rows]))
    for a in ("population", "public", "ideal"):
        x = np.array([r[f"db_{a}"] for r in rows])
        out[f"db_{a}"] = {"p05": float(np.percentile(x, 5)), "median": float(np.median(x)), "p95": float(np.percentile(x, 95))}
    out["min_db"] = {"p05": float(np.percentile([r["min_db"] for r in rows], 5)), "median": float(np.median([r["min_db"] for r in rows])),
                     "p95": float(np.percentile([r["min_db"] for r in rows], 95))}
    w = [r["worst"] for r in rows]
    out["worst_alternative"] = {a: w.count(a) for a in sorted(set(w))}
    return out


def honest_source(label):
    _, plan, run, rec = load(label)
    g = reduce_results(plan, run)
    return (lambda p, k: g[p.target]), rec


def impostor_source(label, shift=0):
    """Data of another patch of the same shape: from another device, or from ibm_fez itself."""
    _, plan, run, rec = load(label)
    g = reduce_results(plan, run)
    by_deg: dict[int, list] = {}
    for p in plan.patches:
        by_deg.setdefault(len(p.neighbours), []).append(p)

    def src(dst, k):
        pool = [p for p in by_deg.get(len(dst.neighbours), []) if not (shift and p.target == dst.target)]
        s = pool[(dst.target + k + shift) % len(pool)]
        return relabel(g[s.target], s, dst)

    return src, rec


def control() -> None:
    fp, report = fingerprint()
    src, _ = honest_source("fez_A2")
    good = summarise(trials(fp, src, age_s=0.0, stamp_changed=False, n=30))
    bad = summarise(trials(fp, src, age_s=0.0, stamp_changed=False, n=30, garbage=True))
    ok = good["share_accept"] >= 0.9 and good["share_reject"] == 0 and bad["share_accept"] == 0
    print(json.dumps({"in_sample": good, "garbage": bad}, indent=1))
    print("CONTROL", "PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


def run(out_dir: str) -> None:
    fp, report = fingerprint()
    m = {"round": ROUND, "enroll": {**report, "population_khz": {k: [v[0] / 6283.185, v[1] ** 0.5 / 6283.185] for k, v in fp.population.items() if k != "eps"},
                                    "population_eps": fp.population.get("eps")}}
    cells = {
        "replay_honest_B": (honest_source("fez_B"), True),
        "replay_honest_C": (honest_source("fez_C"), True),
        "replay_impostor_marrakesh": (impostor_source("marrakesh_C"), True),
        "replay_impostor_kingston": (impostor_source("kingston_C"), True),
        "replay_impostor_shuffled": (impostor_source("fez_C", shift=1), True),
    }
    for name, ((src, rec), changed) in cells.items():
        age = max(0.0, rec["submitted_at"] - fp.created_at)
        rows = trials(fp, src, age_s=age, stamp_changed=changed)
        m[name] = {"age_s": age, "stamp_changed": changed, **summarise(rows)}
        print(name, json.dumps({k: m[name][k] for k in ("share_accept", "share_reject", "share_inconclusive", "gof_pass_share")}), flush=True)
    out = Path(out_dir); out.mkdir(parents=True, exist_ok=True)
    (out / "replay.json").write_text(json.dumps(m, indent=1))
    fp_path = out / "fingerprint_fez_replay.json"
    fp_path.write_text(fp.model_dump_json())
    print(json.dumps(m["enroll"], indent=1))


if __name__ == "__main__":
    control() if sys.argv[1] == "control" else run(sys.argv[2])
