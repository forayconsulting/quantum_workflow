"""Patch fit on data sampled from the forward model itself (no simulator): periodogram
initialisation, calibration of the reported variances, failure handling, and the helpers."""
from __future__ import annotations

import math

import numpy as np
import pytest
from enroll_helpers import (
    TWO_PI,
    star_patch,
    star_public,
    star_truth,
    summary,
    synthetic_observations,
)

from qattest import enroll
from qattest.types import pkind, pname


def test_large_frequencies_are_not_aliased():
    """Detuning and ZZ far outside the population scale but inside the prior range."""
    cal = star_public(3, seed=1)
    patch = star_patch(cal)
    rng = np.random.default_rng(5)
    cases = [
        {"delta:0": TWO_PI * 310e3, "zz:0-1": -TWO_PI * 140e3, "zz:0-2": TWO_PI * 95e3, "zz:0-3": TWO_PI * 3e3, "eps:0": 0.03},
        {"delta:0": -TWO_PI * 455e3, "zz:0-1": TWO_PI * 480e3, "zz:0-2": -TWO_PI * 20e3, "zz:0-3": TWO_PI * 260e3, "eps:0": -0.12},
        {"delta:0": TWO_PI * 0.4e3, "zz:0-1": TWO_PI * 0.3e3, "zz:0-2": -TWO_PI * 471e3, "zz:0-3": TWO_PI * 52e3, "eps:0": 0.17},
    ]
    for fixed in cases:
        truth = star_truth(cal, rng, **fixed)
        fit = enroll.fit_patch(patch, synthetic_observations(patch, cal, truth, 1024, rng), cal)
        assert fit.ok, fit.reason
        for name in fixed:
            i = fit.names.index(name)
            assert abs(fit.mean[i] - truth[name]) < 5.0 * fit.sd(name), name
            if pkind(name) != "eps":
                assert fit.sd(name) < TWO_PI * 1.5e3


def test_variances_are_calibrated_on_model_data():
    """z = (estimate - truth) / sd over 40 random patches is close to standard normal."""
    rng = np.random.default_rng(17)
    z: dict[str, list[float]] = {}
    attempts = 0
    for i in range(40):
        cal = star_public(1 + i % 3, seed=100 + i)
        patch = star_patch(cal)
        truth = star_truth(cal, rng)
        fit = enroll.fit_patch(patch, synthetic_observations(patch, cal, truth, 1024, rng), cal)
        assert fit.ok, fit.reason
        attempts += fit.attempts
        for j, name in enumerate(fit.names):
            if pkind(name) not in ("t1", "t2"):
                z.setdefault(pkind(name), []).append((fit.mean[j] - truth[name]) / fit.sd(name))
    print()
    for kind, v in sorted(z.items()):
        print(f"[fit/model data] {kind:5s} {summary(np.array(v))}")
    pooled = np.concatenate([np.array(v) for k, v in z.items() if k in ("delta", "zz", "eps", "roc")])
    print(f"[fit/model data] hidden {summary(pooled)}; least-squares runs per patch: {attempts / 40:.2f}")
    assert abs(pooled.mean()) < 0.2
    assert 0.85 < pooled.std(ddof=1) < 1.15
    assert 0.92 <= np.mean(np.abs(pooled) < 1.96) <= 0.98
    assert attempts == 40  # the first periodogram candidate was always right


def test_frequency_outside_the_prior_range_is_dropped():
    cal = star_public(2, seed=3)
    patch = star_patch(cal)
    rng = np.random.default_rng(9)
    truth = star_truth(cal, rng, **{"delta:0": TWO_PI * 800e3})
    fit = enroll.fit_patch(patch, synthetic_observations(patch, cal, truth, 1024, rng), cal)
    assert not fit.ok
    assert "bad residuals" in fit.reason or "prior bound" in fit.reason
    assert fit.attempts > 1  # other periodogram candidates were tried before giving up
    print(f"\n[fit] delta/2pi = 800 kHz (outside +-500 kHz): dropped, reason: {fit.reason}")


def test_garbage_data_is_dropped_and_no_data_is_reported():
    cal = star_public(2, seed=4)
    patch = star_patch(cal)
    rng = np.random.default_rng(10)
    obs = synthetic_observations(patch, cal, star_truth(cal, rng), 1024, rng)
    garbage = [(spec, [type(s)(s.label, int(rng.integers(0, s.n + 1)), s.n) for s in stats]) for spec, stats in obs]
    fit = enroll.fit_patch(patch, garbage, cal)
    assert not fit.ok and fit.reason
    empty = enroll.fit_patch(patch, [], cal)
    assert not empty.ok and empty.reason == "no data"


def test_public_kind_estimates_are_prior_dominated_for_t1():
    cal = star_public(2, seed=6)
    patch = star_patch(cal)
    rng = np.random.default_rng(11)
    truth = star_truth(cal, rng)
    truth["t2:0"] = 0.7 * cal.values["t2:0"]  # the device's T2 has drifted from the public value
    fit = enroll.fit_patch(patch, synthetic_observations(patch, cal, truth, 4096, rng), cal)
    assert fit.ok, fit.reason
    prior_rel = enroll.PUBLIC_PRIOR_REL_SD
    assert fit.sd("t1:0") / cal.values["t1:0"] > 0.9 * prior_rel  # nothing learned about T1
    assert fit.sd("t2:0") / cal.values["t2:0"] < 0.6 * prior_rel  # T2 is constrained by the Ramsey contrast
    i = fit.names.index("t2:0")
    assert abs(fit.mean[i] - truth["t2:0"]) < abs(cal.values["t2:0"] - truth["t2:0"])  # moved towards the truth
    for q in (0, 1, 2):
        for k in ("e0", "e1"):
            j = fit.names.index(pname(k, q))
            assert abs(fit.mean[j] - truth[pname(k, q)]) < 4.0 * fit.sd(pname(k, q))


def test_estimate_population():
    rng = np.random.default_rng(0)
    true_mean, true_sd, noise_sd = 5.0, 2.0, 1.0
    x = true_mean + true_sd * rng.standard_normal(4000) + noise_sd * rng.standard_normal(4000)
    mean, var = enroll.estimate_population(x, np.full(4000, noise_sd**2))
    assert mean == pytest.approx(true_mean, abs=0.15)
    assert math.sqrt(var) == pytest.approx(true_sd, rel=0.08)
    # Pure noise: the variance is floored, not negative.
    y = noise_sd * rng.standard_normal(50)
    _, v0 = enroll.estimate_population(y, np.full(50, 4.0 * noise_sd**2))
    assert v0 == pytest.approx(4.0 * math.sqrt(2.0 / 50))
    with pytest.raises(ValueError):
        enroll.estimate_population([1.0], [1.0])


def test_calibrate_discrepancy():
    rng = np.random.default_rng(1)
    n, shots, extra = 3000, 1024, 0.01
    p = rng.uniform(0.2, 0.8, n)
    var = p * (1 - p) / shots
    k = rng.binomial(shots, np.clip(p + extra * rng.standard_normal(n), 0, 1))
    r2 = (k / shots - p) ** 2
    s = enroll.calibrate_discrepancy(r2, var)
    assert s == pytest.approx(extra, rel=0.15)
    assert np.mean(r2 / (var + s * s)) == pytest.approx(1.0, abs=1e-6)
    k0 = rng.binomial(shots, p)
    assert enroll.calibrate_discrepancy(0.5 * (k0 / shots - p) ** 2, var) == 0.0
    assert enroll.calibrate_discrepancy(np.zeros(0), np.zeros(0)) == 0.0
