"""Figures from a headline `results.json` (matplotlib, static PNG).

    python -m qattest.experiments.figures out/quick/results.json --out out/quick

Files: roc.png, far_frr_vs_shots.png, security_curves.png, drift.png, null_control.png,
far_bound.png. A figure whose section is missing from the results is skipped.

Conventions: evidence in decibans (dB), rates as fractions of trials, error bars are 95 %
Clopper-Pearson intervals over trials. Series are told apart by colour AND marker shape; the
colours are a fixed categorical order checked for colour-vision-deficiency separation, and the
numbers behind every figure are in `table.md`. Evidence axes are symmetric-log (linear within
+-10 dB) because attacker scores reach thousands of dB below zero.
"""
from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
from typing import Any

HONEST = "honest"
SERIES = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17"]  # fixed order, never cycled
MARKERS = ["o", "s", "^", "D", "v", "P"]
SEQUENTIAL = ["#84b9f3", "#519ced", "#257de0", "#1757ac", "#0e3d7e"]  # one hue, light to dark
VERDICTS = [  # status colours, always shown with their label
    ("ACCEPT", "accept", "#0aac23"),
    ("INCONCLUSIVE", "inconclusive", "#fbb315"),
    ("STALE", "stale", "#f18a59"),
    ("REJECT", "reject", "#dc3c3d"),
]
INK, MUTED, GRID = "#191919", "#666666", "#e6e6e6"
HOUR, DAY = 3600.0, 86400.0


def _plt():
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plt.rcParams.update(
        {
            "figure.dpi": 150,
            "savefig.bbox": "tight",
            "font.size": 9,
            "axes.edgecolor": MUTED,
            "axes.labelcolor": INK,
            "axes.titlesize": 10,
            "axes.titleweight": "bold",
            "axes.titlelocation": "left",
            "axes.spines.top": False,
            "axes.spines.right": False,
            "axes.grid": True,
            "grid.color": GRID,
            "grid.linewidth": 0.6,
            "xtick.color": MUTED,
            "ytick.color": MUTED,
            "legend.frameon": False,
            "lines.linewidth": 2.0,
            "lines.markersize": 6,
        }
    )
    return plt


def _age(seconds: float) -> str:
    if seconds == 0:
        return "0"
    return f"{seconds / HOUR:g} h" if seconds < DAY else f"{seconds / DAY:g} d"


def _series(names: list[str]) -> dict[str, tuple[str, str]]:
    """Colour and marker per series name, in fixed order (at most six series)."""
    if len(names) > len(SERIES):
        raise ValueError("more series than palette slots; split the figure")
    return {n: (SERIES[i], MARKERS[i]) for i, n in enumerate(names)}


def _median(row: dict[str, Any] | None) -> float:
    if not row or row["min_db"]["median"] is None:
        return math.nan
    return float(row["min_db"]["median"])


def _threshold(ax, accept_db: float, label: bool = True) -> None:
    ax.axhline(accept_db, color=MUTED, linewidth=1.0, linestyle=(0, (4, 3)))
    if label:
        ax.annotate(f"accept at {accept_db:g} dB", xy=(1.0, accept_db), xycoords=("axes fraction", "data"),
                    xytext=(-2, -10), textcoords="offset points", ha="right", color=MUTED, fontsize=8)


def fig_roc(results: dict[str, Any], path: Path) -> bool:
    rocs = [r for r in results.get("roc", []) if r["curve"]["far"]]
    if not rocs:
        return False
    plt = _plt()
    fig, ax = plt.subplots(figsize=(4.4, 4.0))
    shades = SEQUENTIAL[-len(rocs):] if len(rocs) <= len(SEQUENTIAL) else SEQUENTIAL
    for i, r in enumerate(rocs):
        curve = r["curve"]
        far = [*curve["far"], 1.0]
        tar = [*curve["tar"], 1.0]
        auc = r["auc"]
        ax.step(far, tar, where="post", color=shades[i % len(shades)], marker=MARKERS[i % len(MARKERS)], markevery=[0, len(far) - 1],
                label=f"{r['shots']} shots (AUC {auc:.3f}, n = {r['n_honest']} / {r['n_attacker']})")
    ax.plot([0, 1], [0, 1], color=GRID, linewidth=1.0)
    ax.set_xlim(-0.02, 1.02)
    ax.set_ylim(-0.02, 1.02)
    ax.set_xlabel("False-accept rate (fraction of attacker responses)")
    ax.set_ylabel("True-accept rate (fraction of honest responses)")
    ax.set_title("ROC of the identity evidence, all reference attackers pooled")
    ax.legend(title="shots per circuit (n honest / attacker)", loc="lower right", fontsize=7.5, title_fontsize=7.5)
    fig.text(0.01, -0.04, "Curves that coincide are drawn on top of each other (complete separation: AUC 1).",
             color=MUTED, fontsize=7.5)
    fig.savefig(path)
    plt.close(fig)
    return True


def fig_far_frr(results: dict[str, Any], path: Path) -> bool:
    cells = results["sections"].get("shots")
    if not cells:
        return False
    plt = _plt()
    names = [HONEST] + list(dict.fromkeys(n for c in cells for n in c["responders"] if n != HONEST))
    style = _series(names)
    fig, ax = plt.subplots(figsize=(6.4, 3.8))
    xs = [c["key"]["shots"] for c in cells]
    for j, name in enumerate(names):
        rate, lo, hi = [], [], []
        for c in cells:
            a = (c["responders"].get(name) or {}).get("accept") or {}
            n, k = a.get("n") or 0, a.get("k") or 0
            if name == HONEST:  # FRR = not accepted
                r = (n - k) / n if n else math.nan
                l, h = (1 - a["hi"], 1 - a["lo"]) if n else (math.nan, math.nan)
            else:
                r, l, h = (k / n, a["lo"], a["hi"]) if n else (math.nan, math.nan, math.nan)
            rate.append(r)
            lo.append(r - l)
            hi.append(h - r)
        offset = 1.0 + 0.035 * (j - (len(names) - 1) / 2)  # side-by-side so that equal rates stay visible
        colour, marker = style[name]
        ax.errorbar([x * offset for x in xs], rate, yerr=[lo, hi], color=colour, marker=marker, capsize=2, elinewidth=1.0,
                    label="FRR honest device" if name == HONEST else f"FAR {name}")
    ax.set_xscale("log", base=2)
    ax.set_xticks(xs, [str(x) for x in xs])
    ax.set_ylim(-0.03, 1.03)
    ax.set_xlabel("Shots per challenge circuit")
    ax.set_ylabel("Rate (fraction of trials)")
    ax.set_title("False-reject and false-accept rate against shots")
    ax.legend(loc="center left", bbox_to_anchor=(1.01, 0.5), fontsize=8)
    fig.text(0.01, -0.07, "Bars: 95 % Clopper-Pearson interval over trials. Points are offset sideways for legibility.",
             color=MUTED, fontsize=7.5)
    fig.savefig(path)
    plt.close(fig)
    return True


def _curve_panel(ax, cell: dict[str, Any], prefix: str, xlabel: str, accept_db: float, colour: str, marker: str) -> None:
    pts = []
    for name, row in cell["responders"].items():
        if name.startswith(prefix):
            pts.append((int(name[len(prefix):]), _median(row), row["accept"]))
    pts.sort()
    ax.plot([p[0] for p in pts], [p[1] for p in pts], color=colour, marker=marker, label="attacker, median")
    for x, y, a in pts:
        if a.get("n"):
            ax.annotate(f"{a['k']}/{a['n']}", (x, y), xytext=(0, -13), textcoords="offset points", ha="center", color=INK, fontsize=7.5)
    honest = _median(cell["responders"].get(HONEST))
    if not math.isnan(honest):
        ax.axhline(honest, color=SERIES[0], linewidth=1.2)
        ax.annotate("honest device, median", xy=(0.0, honest), xycoords=("axes fraction", "data"), xytext=(2, 3),
                    textcoords="offset points", color=MUTED, fontsize=8)
    _threshold(ax, accept_db)
    ax.set_xscale("log")
    ax.set_xticks([p[0] for p in pts], [f"{p[0]:,}" for p in pts])
    ax.minorticks_off()
    ax.set_yscale("symlog", linthresh=10.0)
    ax.set_xlabel(xlabel)


def fig_security(results: dict[str, Any], path: Path) -> bool:
    a6 = results["sections"].get("a6_budget")
    a7 = results["sections"].get("a7_m")
    if not a6 and not a7:
        return False
    plt = _plt()
    panels = [p for p in ((a6, "A6_B", "Oracle budget of attacker A6 (total shots on the real device)", "Informed attacker A6"),
                          (a7, "A7_M", "Honest attestations observed by attacker A7 (M)", "Eavesdropper A7")) if p[0]]
    fig, axes = plt.subplots(1, len(panels), figsize=(5.2 * len(panels), 3.8), squeeze=False, sharey=True)
    for i, (ax, (cells, prefix, xlabel, title)) in enumerate(zip(axes[0], panels)):
        _curve_panel(ax, cells[0], prefix, xlabel, results["accept_db"], SERIES[1], MARKERS[1])
        ax.set_title(f"{title} ({cells[0]['key']['shots']} shots per circuit)")
        if i == 0:
            ax.set_ylabel("Identity evidence min_db (dB, symmetric log)")
    fig.text(0.01, -0.07, "Labels: accepted responses / trials.", color=MUTED, fontsize=7.5)
    fig.savefig(path)
    plt.close(fig)
    return True


def fig_drift(results: dict[str, Any], path: Path) -> bool:
    cells = results["sections"].get("drift")
    if not cells:
        return False
    plt = _plt()
    groups = [(False, "No recalibration"), (True, "Recalibrated at the end")]
    fig, axes = plt.subplots(1, 2, figsize=(8.6, 3.6), sharey=True)
    for ax, (recal, title) in zip(axes, groups):
        rows = [c for c in cells if bool(c["key"]["recalibrate"]) == recal and c["responders"].get(HONEST)]
        xs = list(range(len(rows)))
        bottom = [0.0] * len(rows)
        for key, label, colour in VERDICTS:
            frac = []
            for c in rows:
                h = c["responders"][HONEST]
                n = sum(h["verdicts"].values()) or 1
                frac.append(h["verdicts"].get(key, 0) / n)
            ax.bar(xs, frac, bottom=bottom, width=0.62, color=colour, edgecolor="white", linewidth=1.5, label=label)
            bottom = [b + f for b, f in zip(bottom, frac)]
        ax.set_xticks(xs, [_age(c["key"]["age_s"]) for c in rows])
        ax.set_xlabel("Device time since enrollment")
        ax.set_title(title)
        ax.grid(axis="x", visible=False)
        ax.set_axisbelow(True)
    axes[0].set_ylabel("Fraction of honest attestations")
    axes[0].set_ylim(0, 1)
    axes[1].legend(title="verdict", loc="center left", bbox_to_anchor=(1.01, 0.5))
    fig.suptitle("Honest device after drift (verdict fractions)", x=0.01, y=1.06, ha="left", fontsize=10, fontweight="bold")
    fig.savefig(path)
    plt.close(fig)
    return True


def fig_null(results: dict[str, Any], path: Path) -> bool:
    cells = [c for c in results["sections"].get("null", []) if c["responders"]]
    if not cells:
        return False
    plt = _plt()
    names = [HONEST] + list(dict.fromkeys(n for c in cells for n in c["responders"] if n != HONEST))
    style = _series(names)
    fig, ax = plt.subplots(figsize=(5.4, 3.8))
    xs = list(range(len(cells)))
    for name in names:
        colour, marker = style[name]
        ys = [_median(c["responders"].get(name)) for c in cells]
        ax.plot(xs, ys, color=colour, marker=marker, label="honest device" if name == HONEST else name)
        for x, c in zip(xs, cells):
            a = (c["responders"].get(name) or {}).get("accept") or {}
            if a.get("n"):
                ax.annotate(f"{a['k']}/{a['n']}", (x, _median(c["responders"].get(name))), xytext=(0, -13),
                            textcoords="offset points", ha="center", color=INK, fontsize=7.5)
    _threshold(ax, results["accept_db"])
    ax.set_yscale("symlog", linthresh=10.0)
    ax.set_xticks(xs, [f"{c['key']['lam']:g}" for c in cells])
    ax.set_xlabel("Scale of hidden physics, lam (0 = stock public model)")
    ax.set_ylabel("Median identity evidence min_db (dB, symmetric log)")
    ax.set_title("Null control: no hidden physics, no evidence")
    ax.legend(loc="center left", bbox_to_anchor=(1.01, 0.5))
    fig.text(0.01, -0.07, "Labels: accepted responses / trials.", color=MUTED, fontsize=7.5)
    fig.savefig(path)
    plt.close(fig)
    return True


def fig_far_bound(results: dict[str, Any], path: Path) -> bool:
    fb = {k: v for k, v in (results.get("far_bound") or {}).items() if k != "honest_min_db"}
    if not fb:
        return False
    plt = _plt()
    names = list(fb)
    style = _series(["_bound", *names])
    fig, ax = plt.subplots(figsize=(5.8, 3.8))
    ts = [row["threshold_db"] for row in fb[names[0]]["vs_alternative"]]
    ax.plot(ts, [10 ** (-t / 10) for t in ts], color=INK, linewidth=1.5, label="bound 10^(-T/10)")
    floor = None
    for j, name in enumerate(names):
        rows = fb[name]["vs_alternative"]
        n = rows[0]["n"]
        floor = 0.3 / n if floor is None else min(floor, 0.3 / n)
        rate = [max(r["rate"], 0.3 / n) for r in rows]  # zero counts are drawn at the bottom of the axis
        lo = [max(v - max(r["lo"], 0.3 / n), 0.0) for v, r in zip(rate, rows)]
        hi = [max(r["hi"] - v, 0.0) for v, r in zip(rate, rows)]
        colour, marker = style[name]
        ax.errorbar([t + 0.35 * (j - (len(names) - 1) / 2) for t in ts], rate, yerr=[lo, hi], color=colour, marker=marker,
                    linestyle="none", capsize=2, elinewidth=1.0,
                    label=f"{name} vs \"{fb[name]['alternative']}\" (n = {n})")
    ax.set_yscale("log")
    ax.set_xlabel("Threshold T on the Bayes factor (dB)")
    ax.set_ylabel("False-accept rate (fraction of attacker responses)")
    ax.set_title("Measured false-accept rate against the Markov bound")
    ax.legend(loc="center left", bbox_to_anchor=(1.01, 0.5), fontsize=8)
    fig.text(0.01, -0.07, "Bars: 95 % Clopper-Pearson interval. A point at the bottom of the axis is a count of zero.",
             color=MUTED, fontsize=7.5)
    fig.savefig(path)
    plt.close(fig)
    return True


FIGURES = {
    "roc.png": fig_roc,
    "far_frr_vs_shots.png": fig_far_frr,
    "security_curves.png": fig_security,
    "drift.png": fig_drift,
    "null_control.png": fig_null,
    "far_bound.png": fig_far_bound,
}


def make_figures(results_path: str | os.PathLike, out_dir: str | os.PathLike | None = None) -> list[Path]:
    """Write every figure the results allow; returns the paths written."""
    results_path = Path(results_path)
    results = json.loads(results_path.read_text())
    out = Path(out_dir) if out_dir is not None else results_path.parent
    out.mkdir(parents=True, exist_ok=True)
    written = []
    for name, fn in FIGURES.items():
        if fn(results, out / name):
            written.append(out / name)
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Figures from a qattest headline results.json")
    parser.add_argument("results")
    parser.add_argument("--out", default=None)
    args = parser.parse_args(argv)
    for path in make_figures(args.results, args.out):
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
