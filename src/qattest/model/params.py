"""Parameter bookkeeping for the forward model: stability classes, defaults and prior helpers.

Units: t1, t2 in seconds; zz, delta in rad/s; eps in rad; e0, e1, roc, sxerr are probabilities.
The population presets are the placeholders of docs/PROTOCOL.md section 3, not hardware statistics.
"""
from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from typing import Any

import numpy as np

from ..types import HIDDEN_KINDS, PUBLIC_KINDS, PublicCalibration, Stability, pkind, pname

TWO_PI = 2.0 * math.pi

STABILITY_BY_KIND: dict[str, Stability] = {
    "zz": Stability.INTRINSIC,
    "roc": Stability.INTRINSIC,
    "delta": Stability.CALIBRATION,
    "eps": Stability.CALIBRATION,
    "t1": Stability.FLUCTUATING,
    "t2": Stability.FLUCTUATING,
    "e0": Stability.FLUCTUATING,
    "e1": Stability.FLUCTUATING,
    "sxerr": Stability.FLUCTUATING,
}

# Value of each kind on a noiseless device (the "ideal" hypothesis).
IDEAL_VALUE: dict[str, float] = {
    "zz": 0.0,
    "delta": 0.0,
    "eps": 0.0,
    "roc": 0.0,
    "t1": math.inf,
    "t2": math.inf,
    "e0": 0.0,
    "e1": 0.0,
    "sxerr": 0.0,
}


def stability(name_or_kind: str) -> Stability:
    """Stability class of a parameter name ("zz:3-4") or kind ("zz")."""
    return STABILITY_BY_KIND[pkind(name_or_kind)]


def is_hidden(name: str) -> bool:
    return pkind(name) in HIDDEN_KINDS


def is_public(name: str) -> bool:
    return pkind(name) in PUBLIC_KINDS


def get_param(params: Mapping[str, Any], name: str) -> np.ndarray:
    """Value of `name` as a float array. A missing hidden parameter is 0; a missing public one raises."""
    if name in params:
        return np.asarray(params[name], dtype=float)
    if is_hidden(name):
        return np.asarray(0.0)
    raise KeyError(f"forward model needs public parameter {name!r}")


def _lognormal_moments(median: float, log_sigma: float) -> tuple[float, float]:
    mean = median * math.exp(log_sigma**2 / 2.0)
    var = median**2 * math.exp(log_sigma**2) * (math.exp(log_sigma**2) - 1.0)
    return mean, var


def default_population(has_cz: bool = True) -> dict[str, tuple[float, float]]:
    """Placeholder population prior, kind -> (mean, variance), from the PROTOCOL.md presets.

    zz/2pi lognormal with median 8 kHz (cz devices) or 50 kHz (others), log-sigma 0.6;
    delta/2pi normal with sd 15 kHz; eps normal with sd 0.01 rad; roc lognormal with median
    0.003, log-sigma 0.5.
    """
    return {
        "zz": _lognormal_moments(TWO_PI * (8e3 if has_cz else 50e3), 0.6),
        "delta": (0.0, (TWO_PI * 15e3) ** 2),
        "eps": (0.0, 0.01**2),
        "roc": _lognormal_moments(0.003, 0.5),
    }


def public_names(qubit: int) -> tuple[str, ...]:
    """The five public parameter names of a qubit."""
    return tuple(pname(k, qubit) for k in PUBLIC_KINDS)


def params_from_public(names: Iterable[str], cal: PublicCalibration) -> dict[str, float]:
    """Parameters under the "public" picture: hidden ones 0, public ones from `cal`."""
    out: dict[str, float] = {}
    for n in names:
        if is_hidden(n):
            out[n] = 0.0
        elif n in cal.values:
            out[n] = float(cal.values[n])
        else:
            raise KeyError(f"public calibration has no value for {n!r}")
    return out


def ideal_params(names: Iterable[str]) -> dict[str, float]:
    """Parameters of a noiseless device (infinite T1/T2, zero errors, zero hidden terms)."""
    return {n: IDEAL_VALUE[pkind(n)] for n in names}
