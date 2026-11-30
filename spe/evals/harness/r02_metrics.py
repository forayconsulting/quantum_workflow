"""Round r02 metrics: what survives about 3 hours and several recalibrations. Eval-only, proxy evidence."""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import numpy as np
from scipy.stats import spearmanr

sys.path.insert(0, str(Path(__file__).parent))
import analyze as A  # noqa: E402

C = 10 / math.log(10)
SEED = 3


def fits(d: Path, label: str):
    return json.loads((d / f"fit_{label}.json").read_text())


def vec(f, kind):
    return np.array([v[0] for x in f for nm, v in x["s2"]["params"].items() if nm.startswith(kind + ":")])


def remap_zz(src, dst):
    sq = [src["target"], *src["neighbours"]]; dq = [dst["target"], *dst["neighbours"]]; mp = dict(zip(sq, dq)); out = {}
    for nm, (v, _) in src["params"].items():
        if nm.startswith("zz:"):
            out[A.pname("zz", *[mp[int(q)] for q in nm.split(":")[1].split("-")])] = v
    return out


def zz_only(d_new: Path, label_new: str, enrolled, other_dev=None, keep=None):
    """Score new data: nuisance values from the new job's own fit, ZZ from `enrolled` or an alternative."""
    cal, timing, bt, patches, _ = A.load_stats(d_new, label_new)
    pub = cal["values"]; new = fits(d_new, label_new)
    rng = np.random.default_rng(SEED)
    P = [i for i, p in enumerate(patches) if p["neighbours"]]
    bydeg: dict[int, list[int]] = {}
    for i in P:
        bydeg.setdefault(len(patches[i]["neighbours"]), []).append(i)
    ddeg: dict[int, list] = {}
    for f in other_dev or []:
        ddeg.setdefault(len(f["s2"]["neighbours"]), []).append(f["s2"])
    out = {"full_other_patch": [], "sub_other_patch": [], "full_other_device": [], "sub_other_device": [], "full_zero": [], "sub_zero": [], "idx": []}
    for i in P:
        p = patches[i]
        items = [it for it in bt[p["target"]] if it[0].family == "ramsey" and it[0].settings.get("excite") is not None]
        sub = [items[q] for q in rng.choice(len(items), size=2, replace=False)]
        if keep is not None and i not in keep:
            continue
        base = A.base_params(p, pub); base.update({nm: v[0] for nm, v in new[i]["s2"]["params"].items()})
        enr = dict(base); enr.update({nm: v[0] for nm, v in enrolled[i]["s2"]["params"].items() if nm.startswith("zz:")})
        peers = bydeg[len(p["neighbours"])]
        alts = {"zero": {nm: 0.0 for nm in enr if nm.startswith("zz:")}}
        if len(peers) > 1:
            alts["other_patch"] = remap_zz(enrolled[peers[(peers.index(i) + 1) % len(peers)]]["s2"], p)
        dv = ddeg.get(len(p["neighbours"]), [])
        if dv:
            alts["other_device"] = remap_zz(dv[peers.index(i) % len(dv)], p)
        for tag, its in (("full", items), ("sub", sub)):
            k, n = A.observed(its); le = A.loglik(k, n, A.predict_all(its, enr, timing))
            for nm, al in alts.items():
                q = dict(base); q.update(al)
                out[f"{tag}_{nm}"].append(C * (le - A.loglik(k, n, A.predict_all(its, q, timing))))
        out["idx"].append(i)
    s = {}
    for kk, v in out.items():
        if kk != "idx" and v:
            v = np.array(v)
            s[kk] = {"median": float(np.median(v)), "mean": float(np.mean(v)), "share_le_0": float(np.mean(v <= 0)), "share_ge_30": float(np.mean(v >= 30)), "n": int(len(v))}
    return s


def main(root: str, r01: str) -> None:
    root, r01 = Path(root), Path(r01)
    pairs = {"fez": ("fez_A", "fez_C"), "marrakesh": ("marrakesh", "marrakesh_C"), "kingston": ("kingston", "kingston_C")}
    m: dict = {"jobs": {}, "stamps": {}}
    bills, a_all, c_all = [], {"zz": [], "delta": [], "eps": []}, {"zz": [], "delta": [], "eps": []}
    for b, (l0, l1) in pairs.items():
        jp = root / b / f"job_{l1}.json"
        if not jp.exists():
            continue
        rec = json.loads(jp.read_text())
        m["jobs"][l1] = {k: rec.get(k) for k in ("job_id", "status", "billed_s", "estimate_s")}
        if rec.get("billed_s"):
            bills.append(rec["billed_s"] / rec["estimate_s"])
        plan_stamp = json.loads((root / b / "calibration.json").read_text())["stamp"]
        m["stamps"][b] = {"plan": plan_stamp, "after": rec.get("calibration_stamp_after"), "changed": rec.get("calibration_stamp_after") != plan_stamp}
        if rec.get("status") != "DONE":
            continue
        f0, f1 = fits(r01 / b, l0), fits(root / b, l1)
        per = {}
        for kind, sc in (("zz", 2 * math.pi * 1e3), ("delta", 2 * math.pi * 1e3), ("eps", 1.0)):
            x, y = vec(f0, kind) / sc, vec(f1, kind) / sc
            a_all[kind] += list(x); c_all[kind] += list(y)
            per[kind] = {"pearson": float(np.corrcoef(x, y)[0, 1]), "spearman": float(spearmanr(x, y)[0]), "median_abs_diff": float(np.median(np.abs(x - y)))}
        m.setdefault("per_backend", {})[b] = per
    m["jobs_done"] = sum(1 for j in m["jobs"].values() if j["status"] == "DONE")
    m["backends_recalibrated"] = sum(1 for s in m["stamps"].values() if s["changed"])
    m["billed_over_estimate"] = float(np.median(bills)) if bills else None
    m["billed_total_s"] = float(sum(j["billed_s"] or 0 for j in m["jobs"].values()))
    if a_all["zz"]:
        m["zz_repeat_r"] = float(np.corrcoef(a_all["zz"], c_all["zz"])[0, 1])
        m["zz_median_abs_diff_khz"] = float(np.median(np.abs(np.array(a_all["zz"]) - np.array(c_all["zz"]))))
        m["delta_spearman"] = float(spearmanr(a_all["delta"], c_all["delta"])[0])
        m["eps_spearman"] = float(spearmanr(a_all["eps"], c_all["eps"])[0])
    if (root / "fez" / "fit_fez_C.json").exists():
        fa, fa2 = fits(r01 / "fez", "fez_A"), fits(r01 / "fez", "fez_A2")
        bad = []
        for i, (x, y) in enumerate(zip(fa, fa2)):
            t = x["s2"]["target"]
            dd = abs(x["s2"]["params"][f"delta:{t}"][0] - y["s2"]["params"][f"delta:{t}"][0]) / (2 * math.pi * 1e3)
            if dd > 5 or max(x["s2"]["chi2"] / x["s2"]["dof"], y["s2"]["chi2"] / y["s2"]["dof"]) > 5:
                bad.append(i)
        m["unstable_screen"] = {"count": len(bad), "targets": [fa[i]["s2"]["target"] for i in bad]}
        m["unstable_screen_count"] = len(bad)
        keep = set(range(len(fa))) - set(bad)
        fm = fits(r01 / "marrakesh", "marrakesh")
        z = zz_only(root / "fez", "fez_C", fa, fm)
        zs = zz_only(root / "fez", "fez_C", fa, fm, keep=keep)
        m["zz_only_fez"] = z; m["zz_only_fez_screened"] = zs
        m["zz_only_share_le_0_vs_other_patch"] = z["sub_other_patch"]["share_le_0"]
        m["zz_only_share_le_0_vs_other_patch_screened"] = zs["sub_other_patch"]["share_le_0"]
        m["zz_only_ten_patch_db_vs_other_patch"] = 10 * z["sub_other_patch"]["mean"]
        # Full fingerprint (detuning and over-rotation included) against public values.
        cal, timing, bt, patches, _ = A.load_stats(root / "fez", "fez_C"); pub = cal["values"]
        v = []
        for i, p in enumerate(patches):
            items = bt[p["target"]]; k, n = A.observed(items)
            enr = A.base_params(p, pub); enr.update({nm: x[0] for nm, x in fa[i]["s2"]["params"].items()})
            v.append(C * (A.loglik(k, n, A.predict_all(items, enr, timing)) - A.loglik(k, n, A.predict_all(items, A.base_params(p, pub), timing))))
        m["full_model_share_le_0_vs_public"] = float(np.mean(np.array(v) <= 0))
        m["full_model_share_le_0_vs_public_screened"] = float(np.mean(np.array([v[i] for i in sorted(keep)]) <= 0))
    if (root / "marrakesh" / "fit_marrakesh_C.json").exists():
        z = zz_only(root / "marrakesh", "marrakesh_C", fits(r01 / "marrakesh", "marrakesh"), fits(r01 / "fez", "fez_A"))
        m["zz_only_marrakesh"] = z
        m["zz_only_full_set_db_vs_other_device"] = z["full_other_device"]["median"]
        m["zz_only_full_set_share_le_0_vs_other_device"] = z["full_other_device"]["share_le_0"]
    (root / "metrics.json").write_text(json.dumps(m, indent=1))
    print(json.dumps(m, indent=1))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
