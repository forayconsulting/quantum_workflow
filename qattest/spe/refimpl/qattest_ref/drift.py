"""Drift model (docs/PROTOCOL.md section 7): how far a parameter may have moved since enrollment.

Var[theta(t) - theta(0)] = 2 * sigma_c^2 * (1 - exp(-age / tau_c)).

* For hidden kinds sigma_c is relative to the population standard deviation of the kind.
* For public kinds (t1, t2, e0, e1, sxerr) there is no population, so sigma_c is relative to the
  value itself. Readout errors also get an absolute floor, because a 15 percent relative change of
  a 0.5 percent error is far smaller than the changes seen on hardware.

A changed calibration stamp resets `calibration_epoch` parameters to the population prior. On IBM
Heron backends the stamp changed every 1 to 3 hours (measured 2026-11-29), so detuning and
over-rotation are identity evidence only until the next calibration.
"""
from __future__ import annotations

import math

from qattest.model.params import is_hidden, stability
from qattest.types import Stability

HOUR = 3600.0
DAY = 24 * HOUR

# class -> (relative sigma, correlation time in seconds)
DRIFT: dict[Stability, tuple[float, float]] = {
    Stability.INTRINSIC: (0.02, 30 * DAY),
    Stability.CALIBRATION: (0.2, 12 * HOUR),
    Stability.FLUCTUATING: (0.15, 6 * HOUR),
}
# Absolute stationary sigma added for readout errors (probability units).
READOUT_ABS_SIGMA = 0.005


def drift_fraction(age_s: float, tau_s: float) -> float:
    """2 * (1 - exp(-age / tau)): the factor that multiplies sigma^2."""
    return 2.0 * (1.0 - math.exp(-max(0.0, float(age_s)) / tau_s))


def drift_var(name: str, age_s: float, *, pop_var: float = 0.0, value: float = 0.0) -> float:
    """Variance of the change of parameter `name` over `age_s` seconds.

    `pop_var` is the population variance of the kind (used for hidden kinds). `value` is the
    parameter's own value (used for public kinds).
    """
    cls = stability(name)
    sigma_rel, tau = DRIFT[cls]
    frac = drift_fraction(age_s, tau)
    if is_hidden(name):
        return frac * sigma_rel**2 * max(0.0, float(pop_var))
    if not math.isfinite(value):
        return 0.0
    var = frac * (sigma_rel * float(value)) ** 2
    if name.startswith(("e0:", "e1:")):
        var += frac * READOUT_ABS_SIGMA**2
    return var


def resets_on_recalibration(name: str) -> bool:
    return stability(name) is Stability.CALIBRATION
