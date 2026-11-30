"""Unit tests of the evaluation metrics."""
from __future__ import annotations

import math

import numpy as np
import pytest
from scipy.stats import binom

from qattest.adversary import metrics


def test_clopper_pearson_known_values():
    lo, hi = metrics.clopper_pearson(0, 10)
    assert lo == 0.0 and hi == pytest.approx(1 - 0.025 ** (1 / 10))  # 0.3085
    lo, hi = metrics.clopper_pearson(10, 10)
    assert hi == 1.0 and lo == pytest.approx(0.025 ** (1 / 10))
    lo, hi = metrics.clopper_pearson(5, 10)
    assert (lo, hi) == pytest.approx((0.1871, 0.8129), abs=2e-4)
    assert metrics.clopper_pearson(0, 0) == (0.0, 1.0)


def test_clopper_pearson_defining_property():
    # The bounds are the p at which the observed count has tail probability alpha / 2.
    k, n = 3, 40
    lo, hi = metrics.clopper_pearson(k, n, 0.9)
    assert binom.sf(k - 1, n, lo) == pytest.approx(0.05, abs=1e-9)
    assert binom.cdf(k, n, hi) == pytest.approx(0.05, abs=1e-9)


def test_clopper_pearson_coverage_and_errors():
    rng = np.random.default_rng(0)
    p, n = 0.07, 60
    hits = 0
    for k in rng.binomial(n, p, size=2000):
        lo, hi = metrics.clopper_pearson(int(k), n)
        hits += lo <= p <= hi
    assert hits / 2000 >= 0.95
    with pytest.raises(ValueError):
        metrics.clopper_pearson(5, 4)
    with pytest.raises(ValueError):
        metrics.clopper_pearson(1, 4, confidence=1.0)


def test_rate():
    row = metrics.rate(2, 8)
    assert row["rate"] == 0.25 and row["lo"] < 0.25 < row["hi"]
    assert math.isnan(metrics.rate(0, 0)["rate"])


def test_cluster_bootstrap_sees_device_level_variation():
    # Two designs with the same pooled mean and the same number of trials. In A every device
    # is all-0 or all-1 (variation between devices); in B every challenge of every device has the same mean.
    devices = np.repeat(np.arange(10), 20)
    challenges = np.tile(np.repeat(np.arange(4), 5), 10)
    a = np.repeat(np.arange(10) % 2, 20).astype(float)
    b = np.tile([0.0, 1.0, 0.0, 1.0, 0.5], 40)  # every challenge has mean 0.5
    ra = metrics.cluster_bootstrap(a, devices, challenges, n_boot=400, seed=1)
    rb = metrics.cluster_bootstrap(b, devices, challenges, n_boot=400, seed=1)
    assert ra["estimate"] == rb["estimate"] == 0.5
    assert ra["n_devices"] == 10 and ra["n_challenges"] == 40 and ra["n"] == 200
    assert (ra["hi"] - ra["lo"]) > 2 * (rb["hi"] - rb["lo"])
    assert ra["lo"] <= 0.5 <= ra["hi"]
    again = metrics.cluster_bootstrap(a, devices, challenges, n_boot=400, seed=1)
    assert again == ra  # deterministic for a fixed seed


def test_cluster_bootstrap_edge_cases():
    empty = metrics.cluster_bootstrap([], [], [])
    assert empty["n"] == 0 and math.isnan(empty["estimate"])
    one = metrics.cluster_bootstrap([1.0, 1.0], [0, 0], [0, 0], n_boot=50)
    assert one["lo"] == one["hi"] == 1.0
    med = metrics.cluster_bootstrap([1, 2, 30], [0, 1, 2], [0, 0, 0], np.median, n_boot=50)
    assert med["estimate"] == 2.0
    with pytest.raises(ValueError):
        metrics.cluster_bootstrap([1.0], [0, 1], [0])


def test_roc_perfect_separation_and_chance():
    perfect = metrics.roc_curve([40, 55, 70], [-900, -20, 5])
    assert perfect["auc"] == pytest.approx(1.0)
    assert perfect["far"][0] == 0.0 and perfect["tar"][0] == 0.0
    assert perfect["far"][-1] == 1.0 and perfect["tar"][-1] == 1.0
    same = metrics.roc_curve([1, 2, 3, 4], [1, 2, 3, 4])
    assert same["auc"] == pytest.approx(0.5)
    inverted = metrics.roc_curve([-5, -4], [10, 20])
    assert inverted["auc"] == pytest.approx(0.0)


def test_roc_matches_rank_statistic():
    rng = np.random.default_rng(3)
    h = rng.normal(1.0, 1.0, 200)
    a = rng.normal(0.0, 1.0, 300)
    auc = metrics.roc_curve(h, a)["auc"]
    mann_whitney = np.mean(h[:, None] > a[None, :])
    assert auc == pytest.approx(mann_whitney, abs=1e-9)


def test_roc_nan_scores_are_never_accepted():
    curve = metrics.roc_curve([50.0, math.nan], [math.nan, -10.0])
    # the refused honest response caps the true-accept rate at 1/2 for every finite threshold
    assert max(t for t, thr in zip(curve["tar"], curve["threshold_db"]) if math.isfinite(thr)) == 0.5
    assert metrics.roc_curve([], [1.0])["far"] == []


def test_far_frr_and_thresholds():
    far, frr = metrics.far_frr([10, 40, 50, math.nan], [-5, 31, math.nan, 2], 30.0)
    assert far == 0.25 and frr == 0.5
    rows = metrics.far_vs_threshold([-50, -1, 4, 12], [0, 10, 30])
    assert [r["k"] for r in rows] == [2, 1, 0]
    assert [r["bound"] for r in rows] == pytest.approx([1.0, 0.1, 0.001])
    assert not any(r["exceeds_bound"] for r in rows)
    bad = metrics.far_vs_threshold([25.0] * 50, [20])
    assert bad[0]["exceeds_bound"]  # 50/50 accepted against a bound of 0.01


def test_markov_bound_and_summary():
    assert metrics.markov_bound(30) == pytest.approx(1e-3)
    assert metrics.markov_bound(-5) == 1.0
    s = metrics.summary([1.0, 2.0, 3.0, math.nan])
    assert s["n"] == 3 and s["median"] == 2.0 and s["min"] == 1.0 and s["max"] == 3.0
    assert metrics.summary([])["n"] == 0
