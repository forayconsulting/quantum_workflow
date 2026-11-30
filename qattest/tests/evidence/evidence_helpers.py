"""Synthetic probe families for the evidence tests (no dependency on qattest.probes or qattest.sim).

Units: delta and zz in rad/s, tau in seconds, t2 in seconds, roc and e0 are probabilities.
"""
from __future__ import annotations

import numpy as np

from qattest.interfaces import Statistic
from qattest.types import DeviceTiming, ProbeSpec, pname

TIMING = DeviceTiming(dt=4e-9, sx_dt=8, x_dt=8, cz_dt=17, meas_dt=390)


class _Base:
    def sample(self, patch, drbg, cal):  # not used by the evidence code
        raise NotImplementedError

    def enrollment_specs(self, patch, profile, cal):
        raise NotImplementedError

    def build(self, spec, timing):
        raise NotImplementedError

    def reduce(self, spec, counts):
        n = sum(counts.values())
        ones = sum(c for b, c in counts.items() if b.replace(" ", "")[-1] == "1")
        return [Statistic("t1", ones, n)]

    def weak_params(self, spec):
        return ()


class Fringe(_Base):
    """P = 1/2 (1 + 0.9 cos(phi + delta tau)); one strong parameter delta:t."""

    name = "fringe"

    def strong_params(self, spec):
        return (pname("delta", spec.target),)

    def predict(self, spec, params, timing):
        s = spec.settings
        d = params[pname("delta", spec.target)]
        return [0.5 * (1 + 0.9 * np.cos(s["phi"] + d * s["tau"]))]


class Fringe2(_Base):
    """P = 1/2 (1 + exp(-tau/t2) cos(phi + (delta + zz) tau)); strong delta:t, zz:t-j; weak t2:t."""

    name = "fringe2"

    def strong_params(self, spec):
        return (pname("delta", spec.target), pname("zz", spec.target, spec.settings["j"]))

    def weak_params(self, spec):
        return (pname("t2", spec.target),)

    def predict(self, spec, params, timing):
        s, t = spec.settings, spec.target
        phase = s["phi"] + (params[pname("delta", t)] + params[pname("zz", t, s["j"])]) * s["tau"]
        return [0.5 * (1 + np.exp(-s["tau"] / params[pname("t2", t)]) * np.cos(phase))]


class Low(_Base):
    """Small-count statistics: P(flip) = e0 + roc, P(double flip) = roc + e0^2.
    Strong roc:t-j, weak e0:t."""

    name = "low"

    def strong_params(self, spec):
        return (pname("roc", spec.target, spec.settings["j"]),)

    def weak_params(self, spec):
        return (pname("e0", spec.target),)

    def reduce(self, spec, counts):
        n = sum(counts.values())
        clean = {b.replace(" ", ""): c for b, c in counts.items()}
        flip = sum(c for b, c in clean.items() if b[-1] == "1")
        dflip = sum(c for b, c in clean.items() if b[-1] == "1" and b[-2] == "1")
        return [Statistic("flip", flip, n), Statistic("dflip", dflip, n)]

    def predict(self, spec, params, timing):
        t = spec.target
        roc = params[pname("roc", t, spec.settings["j"])]
        e0 = params[pname("e0", t)]
        return [np.clip(e0 + roc, 0, 1), np.clip(roc + e0 * e0, 0, 1)]


class Prod(_Base):
    """P = 1/2 + 0.45 sin(20 eps) cos(phi + delta tau); strong delta:t and eps:t. The sensitivity
    to delta vanishes at eps = 0."""

    name = "prod"

    def strong_params(self, spec):
        return (pname("delta", spec.target), pname("eps", spec.target))

    def predict(self, spec, params, timing):
        s, t = spec.settings, spec.target
        return [0.5 + 0.45 * np.sin(20 * params[pname("eps", t)]) * np.cos(s["phi"] + params[pname("delta", t)] * s["tau"])]


FAMILIES = {f.name: f for f in (Fringe(), Fringe2(), Low(), Prod())}


def fringe_spec(target: int, tau: float, phi: float) -> ProbeSpec:
    return ProbeSpec(family="fringe", target=target, neighbours=[], qubits=[target], settings={"tau": tau, "phi": phi})


def fringe2_spec(target: int, j: int, tau: float, phi: float) -> ProbeSpec:
    return ProbeSpec(
        family="fringe2", target=target, neighbours=[j], qubits=[target, j], settings={"tau": tau, "phi": phi, "j": j}
    )


def prod_spec(target: int, tau: float, phi: float) -> ProbeSpec:
    return ProbeSpec(family="prod", target=target, neighbours=[], qubits=[target], settings={"tau": tau, "phi": phi})


def low_spec(target: int, j: int) -> ProbeSpec:
    return ProbeSpec(family="low", target=target, neighbours=[j], qubits=[target, j], settings={"j": j})


# --- synthetic fingerprint ------------------------------------------------------------------------

from qattest.types import Fingerprint, ParamEstimate, Patch, PublicCalibration, Stability

POPULATION = {"delta": (0.0, 1e5**2), "zz": (5e4, 3e4**2), "roc": (0.004, 0.002**2)}


def make_public(stamp: str = "cal-1") -> PublicCalibration:
    return PublicCalibration(
        backend="fake_synth",
        num_qubits=2,
        edges=[(0, 1)],
        timing=TIMING,
        stamp=stamp,
        values={"t2:0": 50e-6, "e0:0": 0.01},
    )


def make_fingerprint(
    enrollment_id: str = "enr-A",
    *,
    delta: float = 3e4,
    zz: float = 5e4,
    roc: float = 0.006,
    created_at: float = 1_000_000.0,
    stamp: str = "cal-1",
) -> Fingerprint:
    params = [
        ParamEstimate(name="delta:0", mean=delta, var=400.0**2, stability=Stability.CALIBRATION),
        ParamEstimate(name="zz:0-1", mean=zz, var=600.0**2, stability=Stability.INTRINSIC),
        ParamEstimate(name="roc:0-1", mean=roc, var=0.0005**2, stability=Stability.INTRINSIC),
        ParamEstimate(name="t2:0", mean=48e-6, var=(2e-6) ** 2, stability=Stability.FLUCTUATING),
        ParamEstimate(name="e0:0", mean=0.011, var=0.001**2, stability=Stability.FLUCTUATING),
    ]
    return Fingerprint(
        enrollment_id=enrollment_id,
        backend="fake_synth",
        provider="simulated",
        created_at=created_at,
        calibration_stamp=stamp,
        num_qubits=2,
        patches=[Patch(target=0, neighbours=[1])],
        params=params,
        population=dict(POPULATION),
        discrepancy={"fringe": 0.0, "fringe2": 0.005, "low": 0.0},
        attestability_db=0.0,
        public=make_public(stamp),
    )


TAUS = [(2e-6, 0.0), (7e-6, 1.57), (13e-6, 0.4), (19e-6, 2.0), (4e-6, 3.0), (9e-6, 5.0), (16e-6, 4.0), (11e-6, 1.0)]


def mixed_specs() -> list[ProbeSpec]:
    """3 one-parameter fringes, 4 two-parameter fringes and one small-count probe on patch (0; 1)."""
    return (
        [fringe_spec(0, tau, phi) for tau, phi in TAUS[:3]]
        + [fringe2_spec(0, 1, tau, phi) for tau, phi in [(3e-6, 0.3), (11e-6, 1.0), (17e-6, 2.5), (6e-6, 4.0)]]
        + [low_spec(0, 1)]
    )
