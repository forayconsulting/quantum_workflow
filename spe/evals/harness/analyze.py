"""Eval-only analysis of real-hardware probe data with the feature's own forward model.

Stage 1 fit: hidden parameters free (delta, eps, zz, roc), public values fixed at the public calibration.
Stage 2 fit: also frees the target's T2 and every patch qubit's e0 and e1.

The identity numbers are a PROXY: plain binomial log-likelihood ratios at point estimates, with no
marginalisation. The feature's `evidence.py` did not exist when this was written.

Usage:
  analyze.py fit --plan DIR --label fez_A            # writes DIR/fit_<label>.json
  analyze.py selftest                                # simulated truth: recover planted values, reject wrong ones
  analyze.py metrics --root spe/evals/results/r01    # writes metrics.json and prints the table
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

import numpy as np
from scipy.optimize import least_squares

from qattest import probes  # noqa: F401
from qattest.probes import registry
from qattest.program import split_counts
from qattest.types import DeviceTiming, ProbeSpec, pname

TWO_PI = 2 * math.pi


# ---------------------------------------------------------------- data
def load_stats(plan_dir: Path, label: str):
    """-> (calibration dict, timing, {target: [(spec, [Statistic...])]}, patches)"""
    cal = json.loads((plan_dir / "calibration.json").read_text())
    layout = json.loads((plan_dir / "layout.json").read_text())
    rec = json.loads((plan_dir / f"job_{label}.json").read_text())
    timing = DeviceTiming(**cal["timing"])
    by_target: dict[int, list] = {}
    for circ, counts in zip(layout["layout"], rec["counts"]):
        for sd, (a, b) in zip(circ["specs"], circ["slices"]):
            spec = ProbeSpec(**sd)
            stats = registry.get(spec.family).reduce(spec, split_counts(counts, a, b))
            by_target.setdefault(spec.target, []).append((spec, stats))
    return cal, timing, by_target, layout["patches"], rec


def predict_all(items, params, timing):
    out = []
    for spec, stats in items:
        ps = registry.get(spec.family).predict(spec, params, timing)
        out += [float(np.asarray(p)) for p in ps]
    return np.array(out)


def observed(items):
    k = np.array([s.k for _, stats in items for s in stats], dtype=float)
    n = np.array([s.n for _, stats in items for s in stats], dtype=float)
    return k, n


def std_resid(k, n, p):
    p = np.clip(p, 0.5 / n, 1 - 0.5 / n)
    return (k / n - p) / np.sqrt(p * (1 - p) / n)


def loglik(k, n, p):
    p = np.clip(p, 1e-6, 1 - 1e-6)
    return float(np.sum(k * np.log(p) + (n - k) * np.log(1 - p)))


# ---------------------------------------------------------------- fit
def base_params(patch, pub):
    qs = [patch["target"], *patch["neighbours"]]
    return {pname(k, q): pub[pname(k, q)] for q in qs for k in ("t1", "t2", "e0", "e1", "sxerr")}


def fit_patch(patch, items, pub, timing, stage: int):
    t, nbrs = patch["target"], patch["neighbours"]
    qs = [t, *nbrs]
    fixed = base_params(patch, pub)
    k, n = observed(items)
    names = [pname("delta", t), pname("eps", t)] + [pname("zz", t, j) for j in nbrs] + [pname("roc", t, j) for j in nbrs]
    lo = [-TWO_PI * 300e3, -0.3] + [-TWO_PI * 300e3] * len(nbrs) + [0.0] * len(nbrs)
    hi = [TWO_PI * 300e3, 0.3] + [TWO_PI * 300e3] * len(nbrs) + [0.2] * len(nbrs)
    scale = [TWO_PI * 1e3, 1e-3] + [TWO_PI * 1e3] * len(nbrs) + [1e-3] * len(nbrs)
    if stage == 2:
        names += [pname("t2", t)] + [pname("e0", q) for q in qs] + [pname("e1", q) for q in qs]
        lo += [1e-6] + [0.0] * (2 * len(qs))
        hi += [2 * fixed[pname("t1", t)]] + [0.3] * (2 * len(qs))
        scale += [1e-5] + [1e-3] * (2 * len(qs))
    lo, hi, scale = np.array(lo), np.array(hi), np.array(scale)

    def to_params(x):
        p = dict(fixed)
        p.update({nm: float(v) for nm, v in zip(names, x * scale)})
        return p

    def resid(x):
        return std_resid(k, n, predict_all(items, to_params(x), timing))

    # Grid initialisation for the oscillating parameters, on the Ramsey points only.
    ram0 = [(s, st) for s, st in items if s.family == "ramsey" and s.settings.get("excite") is None]
    k0, n0 = observed(ram0)
    grid = TWO_PI * np.linspace(-150e3, 150e3, 1201)
    x0 = {nm: 0.0 for nm in names}
    if stage == 2:
        x0[pname("t2", t)] = min(fixed[pname("t2", t)], 2 * fixed[pname("t1", t)])
        for q in qs:
            x0[pname("e0", q)] = fixed[pname("e0", q)]
            x0[pname("e1", q)] = fixed[pname("e1", q)]

    def grid_best(sub, name):
        ks, ns = observed(sub)
        best, best_v = None, None
        for g in grid:
            p = dict(fixed); p.update(x0); p[name] = g
            c = float(np.sum(std_resid(ks, ns, predict_all(sub, p, timing)) ** 2))
            if best is None or c < best:
                best, best_v = c, g
        return best_v

    if len(k0):
        x0[pname("delta", t)] = grid_best(ram0, pname("delta", t))
    for j in nbrs:
        sub = [(s, st) for s, st in items if s.family == "ramsey" and s.settings.get("excite") == j]
        if sub:
            x0[pname("zz", t, j)] = grid_best(sub, pname("zz", t, j))
    start = np.clip(np.array([x0[nm] for nm in names]) / scale, lo / scale, hi / scale)
    sol = least_squares(resid, start, bounds=(lo / scale, hi / scale), x_scale=1.0)
    chi2 = float(np.sum(sol.fun ** 2))
    dof = len(k) - len(names)
    try:
        cov = np.linalg.pinv(sol.jac.T @ sol.jac)
        se = np.sqrt(np.clip(np.diag(cov), 0, None)) * scale
    except Exception:  # noqa: BLE001
        se = np.full(len(names), float("nan"))
    vals = sol.x * scale
    return {
        "target": t, "neighbours": nbrs, "stage": stage, "chi2": chi2, "dof": dof, "n_stats": int(len(k)),
        "params": {nm: [float(v), float(s)] for nm, v, s in zip(names, vals, se)},
    }


def cmd_fit(a) -> None:
    plan_dir = Path(a.plan)
    cal, timing, by_target, patches, rec = load_stats(plan_dir, a.label)
    out = []
    for patch in patches:
        items = by_target[patch["target"]]
        out.append({"s1": fit_patch(patch, items, cal["values"], timing, 1), "s2": fit_patch(patch, items, cal["values"], timing, 2)})
    (plan_dir / f"fit_{a.label}.json").write_text(json.dumps(out))
    r1 = [f["s1"]["chi2"] / f["s1"]["dof"] for f in out]
    r2 = [f["s2"]["chi2"] / f["s2"]["dof"] for f in out]
    print(json.dumps({"label": a.label, "patches": len(out), "s1_redchi_median": round(float(np.median(r1)), 2),
                      "s2_redchi_median": round(float(np.median(r2)), 2)}))


# ---------------------------------------------------------------- selftest
def cmd_selftest(a) -> None:
    """Oracle: data sampled from the forward model with planted values. The fit must recover them,
    the planted values must beat the public-only values, and wrong values must lose."""
    rng = np.random.default_rng(7)
    timing = DeviceTiming(dt=4e-9, sx_dt=6, x_dt=6, cz_dt=17, meas_dt=415)
    from qattest.types import Patch, PublicCalibration
    patch = Patch(target=1, neighbours=[0, 2])
    pub = {}
    for q in (0, 1, 2):
        pub.update({pname("t1", q): 120e-6, pname("t2", q): 90e-6, pname("e0", q): 0.01, pname("e1", q): 0.02, pname("sxerr", q): 3e-4})
    cal = PublicCalibration(backend="selftest", num_qubits=3, edges=[(0, 1), (1, 2)], timing=timing, stamp="x", values=pub)
    truth = dict(pub)
    planted = {pname("delta", 1): TWO_PI * 7e3, pname("eps", 1): 0.006, pname("zz", 0, 1): TWO_PI * 4e3,
               pname("zz", 1, 2): -TWO_PI * 2e3, pname("roc", 0, 1): 0.004, pname("roc", 1, 2): 0.0}
    truth.update(planted)
    from qattest.interfaces import Statistic
    items = []
    for fam in ("ramsey", "amplify", "readout"):
        f = registry.get(fam)
        for spec in f.enrollment_specs(patch, "standard", cal):
            ps = f.predict(spec, truth, timing)
            labels = [s.label for s in f.reduce(spec, {"0" * 3: 1})]
            items.append((spec, [Statistic(l, int(rng.binomial(4096, float(np.asarray(p)))), 4096) for l, p in zip(labels, ps)]))
    pd = patch.model_dump()
    fit = fit_patch(pd, items, pub, timing, 1)
    ok = True
    for nm, v in planted.items():
        est, se = fit["params"][nm]
        tol = max(5 * se, 1e-3 if nm.startswith(("eps", "roc")) else TWO_PI * 300)
        good = abs(est - v) <= tol
        ok &= good
        print(f"  {nm}: planted {v:.4g} fitted {est:.4g} se {se:.2g} {'ok' if good else 'MISS'}")
    k, n = observed(items)
    enrolled = dict(pub); enrolled.update({nm: v[0] for nm, v in fit["params"].items()})
    wrong = dict(enrolled); wrong[pname("delta", 1)] = TWO_PI * 1e3
    db = lambda p: 10 / math.log(10) * loglik(k, n, predict_all(items, p, timing))  # noqa: E731
    d_pub, d_wrong = db(enrolled) - db(pub), db(enrolled) - db(wrong)
    red = fit["chi2"] / fit["dof"]
    print(f"  reduced chi2 {red:.2f}; enrolled vs public {d_pub:.0f} dB; enrolled vs wrong delta {d_wrong:.0f} dB")
    ok &= 0.5 < red < 1.7 and d_pub > 30 and d_wrong > 30
    # Negative control: public-only data must NOT favour a fingerprint over public by a wide margin.
    items0 = []
    for spec, stats in items:
        f = registry.get(spec.family)
        ps = f.predict(spec, pub, timing)
        items0.append((spec, [Statistic(s.label, int(rng.binomial(4096, float(np.asarray(p)))), 4096) for s, p in zip(stats, ps)]))
    k0, n0 = observed(items0)
    d0 = 10 / math.log(10) * (loglik(k0, n0, predict_all(items0, enrolled, timing)) - loglik(k0, n0, predict_all(items0, pub, timing)))
    print(f"  public-only data, planted fingerprint vs public: {d0:.0f} dB (must be below -30)")
    ok &= d0 < -30
    print("SELFTEST", "PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


# ---------------------------------------------------------------- metrics
def _hidden(fit):
    return {nm: v for nm, v in fit["params"].items() if nm.split(":")[0] in ("delta", "eps", "zz", "roc")}


def _pearson(x, y):
    x, y = np.asarray(x), np.asarray(y)
    return float(np.corrcoef(x, y)[0, 1]) if len(x) > 2 else float("nan")


def cmd_metrics(a) -> None:
    root = Path(a.root)
    labels = {"fez_A": "fez", "fez_A2": "fez", "fez_B": "fez", "marrakesh": "marrakesh", "kingston": "kingston"}
    fits, data = {}, {}
    for lab, d in labels.items():
        fp = root / d / f"fit_{lab}.json"
        if fp.exists():
            fits[lab] = json.loads(fp.read_text())
            data[lab] = load_stats(root / d, lab)
    m: dict = {"labels_present": sorted(fits)}
    first = [l for l in ("fez_A", "marrakesh", "kingston") if l in fits]

    def pool(stage, fn):
        return [fn(f[stage]) for l in first for f in fits[l]]

    r1 = pool("s1", lambda f: f["chi2"] / f["dof"]); r2 = pool("s2", lambda f: f["chi2"] / f["dof"])
    m["stage1_fit_share"] = float(np.mean(np.array(r1) < 2)); m["stage2_fit_share"] = float(np.mean(np.array(r2) < 2))
    m["stage1_redchi_median"] = float(np.median(r1)); m["stage2_redchi_median"] = float(np.median(r2))
    ratios, kinds = [], {"delta": [], "zz": [], "eps": [], "roc": []}
    sig = {"zz": [], "roc": [], "delta": [], "eps": []}
    for l in first:
        pub = data[l][0]["values"]
        for f in fits[l]:
            s2 = f["s2"]; t = s2["target"]
            ratios.append(s2["params"][pname("t2", t)][0] / min(pub[pname("t2", t)], 2 * pub[pname("t1", t)]))
            for nm, (v, se) in _hidden(s2).items():
                kind = nm.split(":")[0]
                kinds[kind].append(abs(v)); sig[kind].append(abs(v) > 3 * se if se > 0 else False)
    m["t2star_over_public_t2"] = float(np.median(ratios))
    m["delta_median_khz"] = float(np.median(kinds["delta"]) / TWO_PI / 1e3)
    m["delta_sd_khz"] = float(np.sqrt(np.mean(np.square(kinds["delta"]))) / TWO_PI / 1e3)
    m["zz_median_khz"] = float(np.median(kinds["zz"]) / TWO_PI / 1e3)
    m["eps_median_rad"] = float(np.median(kinds["eps"])); m["eps_sd_rad"] = float(np.sqrt(np.mean(np.square(kinds["eps"]))))
    m["roc_median"] = float(np.median(kinds["roc"]))
    for kd in sig:
        m[f"{kd}_significant_share"] = float(np.mean(sig[kd]))
    m["per_backend"] = {}
    for l in first:
        vals = {"delta": [], "zz": [], "eps": [], "roc": []}
        for f in fits[l]:
            for nm, (v, se) in _hidden(f["s2"]).items():
                vals[nm.split(":")[0]].append(abs(v))
        m["per_backend"][l] = {"delta_median_khz": float(np.median(vals["delta"]) / TWO_PI / 1e3),
                               "zz_median_khz": float(np.median(vals["zz"]) / TWO_PI / 1e3),
                               "eps_median_rad": float(np.median(vals["eps"])), "roc_median": float(np.median(vals["roc"])),
                               "s1_share": float(np.mean([f["s1"]["chi2"] / f["s1"]["dof"] < 2 for f in fits[l]])),
                               "s2_share": float(np.mean([f["s2"]["chi2"] / f["s2"]["dof"] < 2 for f in fits[l]]))}

    def repeat(l1, l2, kind):
        if l1 not in fits or l2 not in fits:
            return None
        xs, ys = [], []
        for f1, f2 in zip(fits[l1], fits[l2]):
            for nm, (v, _) in _hidden(f1["s2"]).items():
                if nm.startswith(kind + ":"):
                    xs.append(v); ys.append(f2["s2"]["params"][nm][0])
        return {"r": _pearson(xs, ys), "n": len(xs), "rms_diff": float(np.sqrt(np.mean((np.array(xs) - np.array(ys)) ** 2)))}

    for kind in ("delta", "eps", "zz", "roc"):
        m[f"repeat_{kind}_back_to_back"] = repeat("fez_A", "fez_A2", kind)
        m[f"repeat_{kind}_40min"] = repeat("fez_A", "fez_B", kind)

    # Proxy identity evidence: later fez data scored under fez_A stage-2 values against alternatives.
    def identity(test_label):
        if "fez_A" not in fits or test_label not in fits:
            return None
        cal, timing, by_target, patches, _ = data[test_label]
        pub = cal["values"]
        enrolled_fits = fits["fez_A"]
        other_dev = fits.get("marrakesh")
        res = {"public": [], "other_patch": [], "other_device": [], "resid": [], "subset_public": [], "subset_other_patch": []}
        rng = np.random.default_rng(1)
        by_deg: dict[int, list[int]] = {}
        for i, p in enumerate(patches):
            by_deg.setdefault(len(p["neighbours"]), []).append(i)
        dev_by_deg: dict[int, list] = {}
        if other_dev:
            for f in other_dev:
                dev_by_deg.setdefault(len(f["s2"]["neighbours"]), []).append(f["s2"])

        def remap(src, dst_patch):
            """Hidden values of fit `src` placed on the qubits of `dst_patch`, by position."""
            sq = [src["target"], *src["neighbours"]]; dq = [dst_patch["target"], *dst_patch["neighbours"]]
            mp = dict(zip(sq, dq)); out = {}
            for nm, (v, _) in _hidden(src).items():
                kind, qs = nm.split(":"); out[pname(kind, *[mp[int(q)] for q in qs.split("-")])] = v
            return out

        for i, patch in enumerate(patches):
            items = by_target[patch["target"]]
            k, n = observed(items)
            own = enrolled_fits[i]["s2"]
            enrolled = base_params(patch, pub); enrolled.update({nm: v[0] for nm, v in own["params"].items()})
            pe = predict_all(items, enrolled, timing)
            le = loglik(k, n, pe)
            res["resid"] += list(std_resid(k, n, pe))
            c = 10 / math.log(10)
            alt_pub = base_params(patch, pub)
            res["public"].append(c * (le - loglik(k, n, predict_all(items, alt_pub, timing))))
            peers = by_deg[len(patch["neighbours"])]
            alt_patch = None
            if len(peers) > 1:
                j = peers[(peers.index(i) + 1) % len(peers)]
                alt_patch = dict(enrolled); alt_patch.update(remap(enrolled_fits[j]["s2"], patch))
                res["other_patch"].append(c * (le - loglik(k, n, predict_all(items, alt_patch, timing))))
            dv = dev_by_deg.get(len(patch["neighbours"]), [])
            if dv:
                alt = dict(enrolled); alt.update(remap(dv[peers.index(i) % len(dv)], patch))
                res["other_device"].append(c * (le - loglik(k, n, predict_all(items, alt, timing))))
            # A default attestation gives each patch about 4 probe circuits, not the full enrollment set.
            idx = rng.choice(len(items), size=4, replace=False)
            sub = [items[q] for q in idx]
            ks, ns = observed(sub)
            ls = loglik(ks, ns, predict_all(sub, enrolled, timing))
            res["subset_public"].append(c * (ls - loglik(ks, ns, predict_all(sub, alt_pub, timing))))
            if alt_patch is not None:
                res["subset_other_patch"].append(c * (ls - loglik(ks, ns, predict_all(sub, alt_patch, timing))))
        out = {kk: {"median": float(np.median(v)), "min": float(np.min(v)), "share_ge_30": float(np.mean(np.array(v) >= 30)),
                    "share_le_0": float(np.mean(np.array(v) <= 0)), "n": len(v)} for kk, v in res.items() if kk != "resid" and v}
        out["enrolled_residual_variance"] = float(np.var(res["resid"]))
        out["enrolled_abs_resid_p99"] = float(np.percentile(np.abs(res["resid"]), 99))
        for kk in ("subset_public", "subset_other_patch"):
            if res[kk]:
                # 10 disjoint groups of patches stand in for 10-patch default attestations
                v = np.array(res[kk]); g = [float(np.sum(v[s::max(1, len(v) // 3)][:10])) for s in range(3)]
                out[kk]["ten_patch_sums"] = g
        return out

    m["identity_A2_under_A"] = identity("fez_A2")
    m["identity_B_under_A"] = identity("fez_B")
    bills = []
    m["jobs"] = {}
    for lab, d in labels.items():
        jp = root / d / f"job_{lab}.json"
        if jp.exists():
            r = json.loads(jp.read_text())
            m["jobs"][lab] = {k: r.get(k) for k in ("job_id", "status", "billed_s", "estimate_s", "calibration_stamp_after")}
            if r.get("billed_s"):
                bills.append(r["billed_s"] / r["estimate_s"])
    m["jobs_done"] = sum(1 for j in m["jobs"].values() if j["status"] == "DONE")
    m["billed_over_estimate"] = float(np.median(bills)) if bills else None
    m["billed_total_s"] = float(sum(j["billed_s"] or 0 for j in m["jobs"].values()))
    (root / "metrics.json").write_text(json.dumps(m, indent=1))
    print(json.dumps(m, indent=1))


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("fit"); p.add_argument("--plan", required=True); p.add_argument("--label", required=True)
    sub.add_parser("selftest")
    p = sub.add_parser("metrics"); p.add_argument("--root", required=True)
    a = ap.parse_args()
    {"fit": cmd_fit, "selftest": cmd_selftest, "metrics": cmd_metrics}[a.cmd](a)


if __name__ == "__main__":
    main()
