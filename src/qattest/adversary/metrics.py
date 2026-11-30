"""Statistics for the evaluation: binomial intervals, cluster bootstrap, ROC from dB scores.

Scores are identity evidence in decibans (`Evidence.min_db`); a response is accepted at
threshold T when its score is >= T. FAR is the accepted fraction of attacker responses, FRR the
rejected (not accepted) fraction of honest responses.
"""
from __future__ import annotations

import math
from collections.abc import Callable, Sequence

import numpy as np
from scipy.stats import beta


def clopper_pearson(k: int, n: int, confidence: float = 0.95) -> tuple[float, float]:
    """Exact two-sided binomial confidence interval for k successes in n trials.

    Returns (lower, upper) with coverage >= `confidence`. n = 0 gives (0, 1).
    """
    if n < 0 or k < 0 or k > n:
        raise ValueError("need 0 <= k <= n")
    if not 0.0 < confidence < 1.0:
        raise ValueError("confidence must be in (0, 1)")
    if n == 0:
        return 0.0, 1.0
    alpha = 1.0 - confidence
    lo = 0.0 if k == 0 else float(beta.ppf(alpha / 2.0, k, n - k + 1))
    hi = 1.0 if k == n else float(beta.ppf(1.0 - alpha / 2.0, k + 1, n - k))
    return lo, hi


def rate(k: int, n: int, confidence: float = 0.95) -> dict[str, float]:
    """{"k", "n", "rate", "lo", "hi"} with a Clopper-Pearson interval (rate is NaN for n = 0)."""
    lo, hi = clopper_pearson(k, n, confidence)
    return {"k": int(k), "n": int(n), "rate": k / n if n else math.nan, "lo": lo, "hi": hi}


def cluster_bootstrap(
    values: Sequence[float],
    devices: Sequence[int],
    challenges: Sequence[int],
    statistic: Callable[[np.ndarray], float] = np.mean,
    *,
    n_boot: int = 1000,
    confidence: float = 0.95,
    seed: int = 0,
) -> dict[str, float]:
    """Percentile bootstrap interval of `statistic(values)` for a nested design.

    Trials are nested as devices > challenges > resamples. Each replicate draws devices with
    replacement, then, inside every drawn device, its challenges with replacement, and keeps all
    resamples of a drawn challenge. Trials of one device (and of one challenge) therefore stay
    together, so the interval reflects device-to-device and challenge-to-challenge variation and
    not only shot noise. With a single device the device level contributes no variation and the
    interval is too narrow; `n_devices` is returned so that callers can say so.

    Returns {"estimate", "lo", "hi", "n", "n_devices", "n_challenges"}.
    """
    v = np.asarray(values, dtype=float)
    dev = np.asarray(devices)
    ch = np.asarray(challenges)
    if not (v.shape == dev.shape == ch.shape) or v.ndim != 1:
        raise ValueError("values, devices and challenges must be 1-D and of equal length")
    if v.size == 0:
        return {"estimate": math.nan, "lo": math.nan, "hi": math.nan, "n": 0, "n_devices": 0, "n_challenges": 0}
    groups: dict[int, dict[int, np.ndarray]] = {}
    for d in np.unique(dev):
        in_d = dev == d
        groups[int(d)] = {int(c): v[in_d & (ch == c)] for c in np.unique(ch[in_d])}
    ids = sorted(groups)
    rng = np.random.default_rng(seed)
    reps = np.empty(n_boot)
    for b in range(n_boot):
        parts = []
        for d in rng.choice(ids, size=len(ids), replace=True):
            cs = sorted(groups[int(d)])
            for c in rng.choice(cs, size=len(cs), replace=True):
                parts.append(groups[int(d)][int(c)])
        reps[b] = float(statistic(np.concatenate(parts)))
    alpha = 1.0 - confidence
    return {
        "estimate": float(statistic(v)),
        "lo": float(np.nanquantile(reps, alpha / 2.0)),
        "hi": float(np.nanquantile(reps, 1.0 - alpha / 2.0)),
        "n": int(v.size),
        "n_devices": len(ids),
        "n_challenges": int(sum(len(g) for g in groups.values())),
    }


def far_frr(honest_db: Sequence[float], attacker_db: Sequence[float], threshold_db: float) -> tuple[float, float]:
    """(FAR, FRR) at one threshold. NaN scores (refused responses) count as not accepted."""
    h = np.asarray(honest_db, dtype=float)
    a = np.asarray(attacker_db, dtype=float)
    far = float(np.mean(np.nan_to_num(a, nan=-np.inf) >= threshold_db)) if a.size else math.nan
    frr = float(np.mean(~(np.nan_to_num(h, nan=-np.inf) >= threshold_db))) if h.size else math.nan
    return far, frr


def roc_curve(honest_db: Sequence[float], attacker_db: Sequence[float]) -> dict[str, list[float] | float]:
    """ROC of the score "identity evidence in dB" (accept when score >= threshold).

    Thresholds are every distinct finite score plus +inf, in descending order, so the curve runs
    from (FAR 0, TAR 0) to (FAR 1, TAR 1) when all scores are finite. NaN scores are never
    accepted. `auc` is the trapezoidal area under TAR(FAR), extended to FAR = 1.
    Returns {"threshold_db", "far", "frr", "tar", "auc"}.
    """
    h = np.nan_to_num(np.asarray(honest_db, dtype=float), nan=-np.inf)
    a = np.nan_to_num(np.asarray(attacker_db, dtype=float), nan=-np.inf)
    if h.size == 0 or a.size == 0:
        return {"threshold_db": [], "far": [], "frr": [], "tar": [], "auc": math.nan}
    scores = np.concatenate([h, a])
    finite = np.unique(scores[np.isfinite(scores)])[::-1]
    thresholds = np.concatenate([[np.inf], finite])
    far = np.array([np.mean(a >= t) for t in thresholds])
    tar = np.array([np.mean(h >= t) for t in thresholds])
    x = np.concatenate([far, [1.0]])
    y = np.concatenate([tar, [tar[-1] if far[-1] >= 1.0 else 1.0]])
    auc = float(np.sum(np.diff(x) * (y[1:] + y[:-1]) / 2.0))
    return {
        "threshold_db": [float(t) for t in thresholds],
        "far": [float(f) for f in far],
        "frr": [float(1.0 - t) for t in tar],
        "tar": [float(t) for t in tar],
        "auc": auc,
    }


def markov_bound(threshold_db: float) -> float:
    """Upper bound 10^(-T/10) (capped at 1) on P(Bayes factor >= T dB) under the alternative."""
    return min(1.0, 10.0 ** (-float(threshold_db) / 10.0))


def far_vs_threshold(
    attacker_db: Sequence[float], thresholds_db: Sequence[float], confidence: float = 0.95
) -> list[dict[str, float]]:
    """Measured false-accept rate at each threshold next to the Markov bound.

    Each row: {"threshold_db", "k", "n", "rate", "lo", "hi", "bound", "exceeds_bound"};
    `exceeds_bound` is True only when the lower end of the Clopper-Pearson interval lies above
    the bound, i.e. the data contradict it at that confidence.
    """
    a = np.nan_to_num(np.asarray(attacker_db, dtype=float), nan=-np.inf)
    out = []
    for t in thresholds_db:
        row = rate(int(np.sum(a >= t)), int(a.size), confidence)
        bound = markov_bound(t)
        out.append({"threshold_db": float(t), **row, "bound": bound, "exceeds_bound": bool(row["lo"] > bound)})
    return out


def summary(values: Sequence[float]) -> dict[str, float]:
    """{"n", "median", "p05", "p95", "min", "max"} of the finite values (NaN entries when none)."""
    v = np.asarray(values, dtype=float)
    v = v[np.isfinite(v)]
    if v.size == 0:
        return {"n": 0, "median": math.nan, "p05": math.nan, "p95": math.nan, "min": math.nan, "max": math.nan}
    return {
        "n": int(v.size),
        "median": float(np.median(v)),
        "p05": float(np.percentile(v, 5)),
        "p95": float(np.percentile(v, 95)),
        "min": float(v.min()),
        "max": float(v.max()),
    }


__all__ = [
    "clopper_pearson",
    "cluster_bootstrap",
    "far_frr",
    "far_vs_threshold",
    "markov_bound",
    "rate",
    "roc_curve",
    "summary",
]
