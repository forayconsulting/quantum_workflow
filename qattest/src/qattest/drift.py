"""Drift of fingerprint parameters between enrollment and attestation (PROTOCOL.md section 7).

Model
-----
Every parameter follows a stationary Ornstein-Uhlenbeck process around its long-run mean, so the
change over an interval of length `age` has variance

    Var[theta(t + age) - theta(t)] = 2 * sigma_c^2 * population_var * (1 - exp(-age / tau_c))

where `sigma_c` is dimensionless (relative to the population standard deviation of the parameter's
kind), `tau_c` is in seconds and `population_var` has the squared unit of the parameter. The class
`c` is a `types.Stability` value. Ages are seconds; a NaN or negative age raises ValueError
(age 0 gives the smallest variance, so a bad age must not be mapped to it silently).

A changed calibration stamp means the device was recalibrated: calibration-epoch parameters (`delta`,
`eps`) are then redrawn, so their prior falls back to the population prior.

The per-class defaults are placeholders from PROTOCOL.md, not measured hardware statistics.
`update_drift_model` re-estimates them from successive enrollments of one device (variogram fit).

This module must not import `qattest.sim`.
"""
from __future__ import annotations

import itertools
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace

import numpy as np

from .types import Fingerprint, Stability, pkind

DAY_S = 86400.0
HOUR_S = 3600.0


@dataclass(frozen=True)
class DriftClass:
    """`sigma_rel`: stationary sd relative to the population sd (dimensionless). `tau_s`: seconds."""

    sigma_rel: float
    tau_s: float

    def __post_init__(self) -> None:
        if not (self.sigma_rel >= 0.0 and math.isfinite(self.sigma_rel)):
            raise ValueError("sigma_rel must be finite and >= 0")
        if not (self.tau_s > 0.0):
            raise ValueError("tau_s must be > 0")


DEFAULT_CLASSES: dict[Stability, DriftClass] = {
    Stability.INTRINSIC: DriftClass(0.02, 30 * DAY_S),
    Stability.CALIBRATION: DriftClass(0.2, 12 * HOUR_S),
    Stability.FLUCTUATING: DriftClass(0.15, 6 * HOUR_S),
}


@dataclass(frozen=True)
class DriftModel:
    """Per-class drift constants, with optional per-kind overrides (kind = "zz", "delta", ...)."""

    classes: Mapping[Stability, DriftClass] = field(default_factory=lambda: dict(DEFAULT_CLASSES))
    by_kind: Mapping[str, DriftClass] = field(default_factory=dict)

    def get(self, stability: Stability | str, kind: str | None = None) -> DriftClass:
        if kind is not None and kind in self.by_kind:
            return self.by_kind[kind]
        return self.classes[Stability(stability)]

    def to_dict(self) -> dict:
        return {
            "classes": {s.value: [c.sigma_rel, c.tau_s] for s, c in self.classes.items()},
            "by_kind": {k: [c.sigma_rel, c.tau_s] for k, c in self.by_kind.items()},
        }

    @classmethod
    def from_dict(cls, d: Mapping) -> DriftModel:
        classes = dict(DEFAULT_CLASSES)
        classes.update({Stability(s): DriftClass(*v) for s, v in d.get("classes", {}).items()})
        return cls(classes=classes, by_kind={k: DriftClass(*v) for k, v in d.get("by_kind", {}).items()})


DEFAULT_MODEL = DriftModel()


def _growth(age_s: float, tau_s: float) -> float:
    """1 - exp(-age/tau), in [0, 1]; 0 for age 0, 1 for infinite age. Raises for NaN or negative age."""
    if not age_s >= 0.0:  # also catches NaN
        raise ValueError(f"age_s must be a number >= 0, got {age_s!r}")
    return 0.0 - math.expm1(-age_s / tau_s)  # 0.0 - x, not -x: age 0 gives 0.0 and not -0.0


def drift_variance(
    stability: Stability | str,
    age_s: float,
    population_var: float,
    model: DriftModel | None = None,
    kind: str | None = None,
) -> float:
    """Variance (parameter unit squared) of the change of a parameter over `age_s` seconds.

    Non-decreasing in `age_s`, 0 at age 0, and bounded by `stationary_variance`.
    """
    if population_var < 0.0:
        raise ValueError("population_var must be >= 0")
    c = (model or DEFAULT_MODEL).get(stability, kind)
    return 2.0 * c.sigma_rel**2 * population_var * _growth(age_s, c.tau_s)


def stationary_variance(
    stability: Stability | str, population_var: float, model: DriftModel | None = None, kind: str | None = None
) -> float:
    """Limit of `drift_variance` for infinite age: 2 sigma_c^2 population_var."""
    return drift_variance(stability, math.inf, population_var, model, kind)


def resets_on_stamp_change(stability: Stability | str) -> bool:
    """True for the class whose parameters are redrawn by a recalibration."""
    return Stability(stability) == Stability.CALIBRATION


def drifted_prior(
    mean: float,
    var: float,
    stability: Stability | str,
    age_s: float,
    population: tuple[float, float],
    *,
    stamp_changed: bool = False,
    model: DriftModel | None = None,
    kind: str | None = None,
) -> tuple[float, float]:
    """Prior (mean, var) of a parameter `age_s` seconds after it was estimated as (mean, var).

    `population` is (mean, var) of the parameter's kind. With `stamp_changed` a calibration-epoch
    parameter gets the population prior; otherwise the mean is kept and the drift variance is
    added. (The mean is not relaxed towards the population mean: for the default constants the
    shift is small against the added variance, and keeping the mean keeps the prior centred on
    what was measured.)
    """
    if stamp_changed and resets_on_stamp_change(stability):
        return float(population[0]), float(population[1])
    return float(mean), float(var) + drift_variance(stability, age_s, population[1], model, kind)


# --- learning the constants from successive enrollments ----------------------------------------


@dataclass(frozen=True)
class VariogramPoint:
    """One parameter seen in two enrollments.

    `value` = ((m2 - m1)^2 - var1 - var2) / population_var: an unbiased estimate of
    2 sigma^2 (1 - exp(-lag/tau)); it can be negative because the estimation noise is subtracted.
    """

    name: str
    stability: Stability
    lag_s: float
    value: float


def variogram_points(fingerprints: Sequence[Fingerprint], *, all_pairs: bool = False) -> list[VariogramPoint]:
    """Variogram points from enrollments of the same backend.

    Fingerprints are sorted by `created_at`. Consecutive pairs are used (every pair if
    `all_pairs`). Calibration-epoch parameters are skipped for a pair whose calibration stamps
    differ, because a recalibration is a redraw, not drift. Parameters whose kind has no positive
    population variance in the earlier fingerprint are normalised by the squared earlier estimate
    instead, and skipped if that is zero too.
    """
    fps = sorted(fingerprints, key=lambda f: f.created_at)
    if len({f.backend for f in fps}) > 1:
        raise ValueError("variogram needs enrollments of a single backend")
    pairs = (
        [(a, b) for i, a in enumerate(fps) for b in fps[i + 1 :]]
        if all_pairs
        else list(itertools.pairwise(fps))
    )
    out: list[VariogramPoint] = []
    for a, b in pairs:
        lag = b.created_at - a.created_at
        if not lag > 0.0:
            continue
        stamp_changed = a.calibration_stamp != b.calibration_stamp
        later = b.param_map()
        for pa in a.params:
            pb = later.get(pa.name)
            if pb is None:
                continue
            if stamp_changed and resets_on_stamp_change(pa.stability):
                continue
            scale = population_scale(a.population, pa.name, pa.mean)
            if not scale > 0.0:
                continue
            value = ((pb.mean - pa.mean) ** 2 - pa.var - pb.var) / scale
            out.append(VariogramPoint(pa.name, pa.stability, lag, value))
    return out


def population_scale(population: Mapping[str, tuple[float, float]], name: str, value: float) -> float:
    """Variance scale that `sigma_rel` refers to: the population variance of the parameter's kind,
    or `value`^2 when the fingerprint has no positive population variance for that kind."""
    pop = population.get(pkind(name))
    if pop is not None and pop[1] > 0.0:
        return float(pop[1])
    return float(value) ** 2


def fit_drift_class(
    lags_s: Iterable[float],
    values: Iterable[float],
    prior: DriftClass,
    *,
    prior_weight: float = 20.0,
    fit_tau: bool | None = None,
) -> DriftClass:
    """Least-squares fit of 2 sigma^2 (1 - exp(-lag/tau)) to variogram points.

    `prior_weight` pseudo-observations at the prior curve shrink the result towards `prior` (0
    disables shrinkage). `tau` is searched on a log grid within a factor 30 of the prior value,
    and only if the data contain at least 3 distinct lags spanning a factor >= 4 (or `fit_tau` is
    True); otherwise `tau` stays at the prior value and only `sigma` is fitted. For a given `tau`
    the optimum of sigma^2 is closed form and is clipped at 0.
    """
    lag = np.asarray(list(lags_s), dtype=float)
    y = np.asarray(list(values), dtype=float)
    if lag.shape != y.shape:
        raise ValueError("lags and values must have equal length")
    ok = np.isfinite(lag) & np.isfinite(y) & (lag > 0)
    lag, y = lag[ok], y[ok]
    if lag.size == 0:
        return prior
    distinct = np.unique(lag)
    if fit_tau is None:
        fit_tau = distinct.size >= 3 and distinct.max() / distinct.min() >= 4.0
    taus = prior.tau_s * np.logspace(-math.log10(30), math.log10(30), 61) if fit_tau else np.array([prior.tau_s])

    prior_s2 = prior.sigma_rel**2
    best: tuple[float, float, float] | None = None
    for tau in taus:
        g = 2.0 * -np.expm1(-lag / tau)
        # Pseudo-observations: `prior_weight` points with the data's own mean design value whose
        # targets lie on the prior curve, i.e. a ridge penalty pulling sigma^2 to the prior.
        gp2 = prior_weight * float(np.mean(g**2))
        denom = float(np.sum(g * g)) + gp2
        s2 = max(0.0, (float(np.sum(g * y)) + gp2 * prior_s2) / denom) if denom > 0 else prior_s2
        loss = float(np.sum((y - s2 * g) ** 2)) + gp2 * (s2 - prior_s2) ** 2
        # Mild penalty on moving tau away from the prior, in units of the residual scale.
        loss += prior_weight * float(np.var(y) + 1e-300) * (math.log(tau / prior.tau_s) / math.log(30)) ** 2 / 4
        if best is None or loss < best[0]:
            best = (loss, s2, float(tau))
    assert best is not None
    return DriftClass(math.sqrt(best[1]), best[2])


def update_drift_model(
    model: DriftModel | None,
    fingerprints: Sequence[Fingerprint],
    *,
    prior_weight: float = 20.0,
    min_points: int = 8,
    all_pairs: bool = False,
) -> DriftModel:
    """Re-estimate the per-class constants from successive enrollments of one device.

    Classes with fewer than `min_points` variogram points keep their current constants.
    Per-kind overrides are left untouched.
    """
    model = model or DEFAULT_MODEL
    pts = variogram_points(fingerprints, all_pairs=all_pairs)
    classes = dict(model.classes)
    for stab in Stability:
        sel = [p for p in pts if p.stability == stab]
        if len(sel) < min_points:
            continue
        classes[stab] = fit_drift_class(
            [p.lag_s for p in sel], [p.value for p in sel], classes[stab], prior_weight=prior_weight
        )
    return replace(model, classes=classes)
