"""Round r04 replay: the same stored jobs and reference evidence code as r03, with different challenge designs.

  r04_replay.py OUT   # writes OUT/replay.json
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
import r03_replay as R  # noqa: E402

from qattest_ref.evidence import decide, evaluate_groups  # noqa: E402

ROUND = "r04"
LONG_S = 9e-6


def paired(rng, group, timing, long_only: bool):
    """One delay, phases 0 and pi/2, without and with one neighbour excited."""
    ram = [x for x in group if x[0].family == "ramsey"]
    taus = sorted({x[0].settings["tau_dt"] for x in ram})
    if long_only:
        taus = [t for t in taus if t * timing.dt >= LONG_S]
    tau = taus[int(rng.integers(len(taus)))]
    nbrs = group[0][0].neighbours
    at = [x for x in ram if x[0].settings["tau_dt"] == tau]
    out = [x for x in at if x[0].settings.get("excite") is None]
    if nbrs:
        j = nbrs[int(rng.integers(len(nbrs)))]
        out += [x for x in at if x[0].settings.get("excite") == j]
    else:
        amp = [x for x in group if x[0].family == "amplify"]
        out += [amp[int(i)] for i in rng.choice(len(amp), size=2, replace=False)]
    assert len(out) == 4, len(out)
    return out


DESIGNS = {
    "c0_default": (R.N_PATCH, lambda rng, g, t: R.draw(rng, g)),
    "c1_paired_10": (R.N_PATCH, lambda rng, g, t: paired(rng, g, t, False)),
    "c2_paired_all": (None, lambda rng, g, t: paired(rng, g, t, False)),
    "c3_paired_all_long": (None, lambda rng, g, t: paired(rng, g, t, True)),
}


def trials(fp, source, design, *, age_s, n=R.TRIALS, seed=R.SEED):
    n_patch, draw = DESIGNS[design]
    rng = np.random.default_rng(seed)
    rows = []
    for k in range(n):
        m = len(fp.patches) if n_patch is None else min(n_patch, len(fp.patches))
        idx = rng.choice(len(fp.patches), size=m, replace=False)
        groups = {}
        for i in idx:
            p = fp.patches[int(i)]
            groups[p.target] = draw(rng, source(p, k), fp.public.timing)
        ev, det = evaluate_groups(fp, groups, age_s=age_s, stamp_changed=True)
        worst_t = min(det["per_group_db"], key=lambda t: det["per_group_db"][t]["population"])
        rows.append({"verdict": decide(ev).value, "min_db": ev.min_db, "gof": ev.gof_pvalue, "worst": det["worst"], "junk": det["junk_groups"],
                     "worst_patch": int(worst_t), "worst_patch_db": det["per_group_db"][worst_t]["population"],
                     **{f"db_{a}": v for a, v in ev.identity_db.items()}})
    return rows


def main(out_dir: str) -> None:
    fp, report = R.fingerprint()
    sources = {
        "honest_B": R.honest_source("fez_B"), "honest_C": R.honest_source("fez_C"),
        "impostor_marrakesh": R.impostor_source("marrakesh_C"), "impostor_kingston": R.impostor_source("kingston_C"),
        "impostor_shuffled": R.impostor_source("fez_C", shift=1),
    }
    m: dict = {"round": ROUND, "patches": len(fp.patches)}
    for design in DESIGNS:
        m[design] = {}
        for name, (src, rec) in sources.items():
            rows = trials(fp, src, design, age_s=max(0.0, rec["submitted_at"] - fp.created_at))
            s = R.summarise(rows)
            if name.startswith("honest"):
                bad = [r for r in rows if r["verdict"] == "REJECT"]
                costly: dict[int, int] = {}
                for r in rows:
                    if r["worst_patch_db"] < -15:
                        costly[r["worst_patch"]] = costly.get(r["worst_patch"], 0) + 1
                s["rejected_trials"] = len(bad)
                s["patches_costing_over_15_db"] = dict(sorted(costly.items(), key=lambda kv: -kv[1])[:6])
            m[design][name] = s
            print(design, name, json.dumps({k: round(s[k], 3) for k in ("share_accept", "share_reject", "share_inconclusive", "gof_pass_share")}),
                  "pop_db", [round(s["db_population"][q]) for q in ("p05", "median", "p95")], flush=True)
    out = Path(out_dir); out.mkdir(parents=True, exist_ok=True)
    (out / "replay.json").write_text(json.dumps(m, indent=1))


if __name__ == "__main__":
    main(sys.argv[1])
