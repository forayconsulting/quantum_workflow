"""Ramsey probe: [x on one neighbour] - sx - delay tau - rz(phi) - sx on the target, measure the patch.

Settings: `tau_dt` (int, delay in dt), `phi` (rad), `excite` (neighbour qubit or None).
Statistic: "t1": number of shots in which the target reads 1.
Strong parameters: `delta:t`, and `zz:t-j` when neighbour j is excited.
"""
from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

import numpy as np

from ..drbg import Drbg
from ..interfaces import Statistic
from ..model import forward
from ..model.params import get_param
from ..model.readout import flip_marginal
from ..program import Op, PatchProgram
from ..types import DeviceTiming, Patch, ProbeSpec, PublicCalibration, pname
from . import base

TAU_MIN_S = 0.5e-6
TAU_MAX_S = 20e-6
TAU_GRID_DT = 16  # delays are multiples of 16 dt (the coarsest pulse granularity of IBM backends)
PHI_STEPS = 16  # phi = 2*pi*k/16
# Enrollment: non-uniform delays (seconds) so that detuning and ZZ are not aliased.
ENROLL_TAUS_S = (0.5e-6, 1.2e-6, 2.3e-6, 3.9e-6, 6.1e-6, 9.2e-6, 13.6e-6, 20e-6)
ENROLL_PHIS = (0.0, 0.5 * math.pi)


def tau_grid(timing: DeviceTiming) -> tuple[int, int]:
    """(lo, hi): allowed delays are TAU_GRID_DT * k dt for lo <= k <= hi."""
    step = TAU_GRID_DT * timing.dt
    lo = math.ceil(TAU_MIN_S / step - 1e-9)
    hi = math.floor(TAU_MAX_S / step + 1e-9)
    if hi < lo:
        raise ValueError("dt too coarse for the Ramsey delay range")
    return lo, hi


def snap_tau(seconds: float, timing: DeviceTiming) -> int:
    """Nearest allowed delay in dt."""
    lo, hi = tau_grid(timing)
    k = round(seconds / (TAU_GRID_DT * timing.dt))
    return TAU_GRID_DT * min(max(k, lo), hi)


class RamseyProbe:
    name = "ramsey"

    # --- specs -----------------------------------------------------------------------------
    def sample(self, patch: Patch, drbg: Drbg, cal: PublicCalibration) -> ProbeSpec:
        lo, hi = tau_grid(cal.timing)
        tau_dt = TAU_GRID_DT * (lo + drbg.randbelow(hi - lo + 1))
        phi = 2.0 * math.pi * drbg.randbelow(PHI_STEPS) / PHI_STEPS
        excite = drbg.choice([None, *patch.neighbours])
        return base.make_spec(self.name, patch, {"tau_dt": tau_dt, "phi": phi, "excite": excite})

    def settings_count(self, patch: Patch, cal: PublicCalibration) -> int:
        """Number of equally likely settings `sample` can return."""
        lo, hi = tau_grid(cal.timing)
        return (hi - lo + 1) * PHI_STEPS * (1 + len(patch.neighbours))

    def enrollment_specs(self, patch: Patch, profile: str, cal: PublicCalibration) -> list[ProbeSpec]:
        taus = list(dict.fromkeys(snap_tau(t, cal.timing) for t in ENROLL_TAUS_S))
        specs = []
        for excite in [None, *patch.neighbours]:
            for phi in ENROLL_PHIS:
                for tau_dt in taus:
                    specs.append(base.make_spec(self.name, patch, {"tau_dt": tau_dt, "phi": phi, "excite": excite}))
        return specs

    @staticmethod
    def _settings(spec: ProbeSpec) -> tuple[int, float, int | None]:
        s = spec.settings
        excite = s.get("excite")
        if excite is not None and excite not in spec.neighbours:
            raise ValueError(f"excite={excite} is not a neighbour of {spec.target}")
        tau_dt = int(s["tau_dt"])
        if tau_dt < 0:
            raise ValueError("tau_dt must be >= 0")
        return tau_dt, float(s["phi"]), excite

    # --- circuit ---------------------------------------------------------------------------
    def build(self, spec: ProbeSpec, timing: DeviceTiming) -> PatchProgram:
        base.check_spec(spec, self.name)
        tau_dt, phi, excite = self._settings(spec)
        t = spec.target
        moments: list[tuple[Op, ...]] = []
        if excite is not None:
            moments.append((Op("x", (excite,)),))
        moments.append((Op("sx", (t,)),))
        moments.append(tuple(Op("delay", (q,), tau_dt) for q in spec.qubits))
        moments.append((Op("rz", (t,), phi),))
        moments.append((Op("sx", (t,)),))
        return PatchProgram(qubits=tuple(spec.qubits), moments=tuple(moments))

    # --- statistics ------------------------------------------------------------------------
    def reduce(self, spec: ProbeSpec, counts: Mapping[str, int]) -> list[Statistic]:
        base.check_counts(spec, counts)
        return [Statistic("t1", base.count_ones(counts, 0), base.total_shots(counts))]

    def strong_params(self, spec: ProbeSpec) -> tuple[str, ...]:
        _, _, excite = self._settings(spec)
        t = spec.target
        return (pname("delta", t),) if excite is None else (pname("delta", t), pname("zz", t, excite))

    def weak_params(self, spec: ProbeSpec) -> tuple[str, ...]:
        _, _, j = self._settings(spec)
        t = spec.target
        names = [pname(k, t) for k in ("t1", "t2", "e0", "e1", "sxerr")]
        if j is not None:
            names += [pname(k, j) for k in ("t1", "t2", "sxerr")]
        names.append(pname("eps", t))
        names += base.target_roc_names(spec)
        if j is not None:
            names.append(pname("eps", j))
        return base.dedupe(names)

    def predict(self, spec: ProbeSpec, params: Mapping[str, Any], timing: DeviceTiming) -> list[np.ndarray]:
        return [np.clip(p, 0.0, 1.0) for p in self.predict_unclipped(spec, params, timing)]

    def predict_unclipped(self, spec: ProbeSpec, params: Mapping[str, Any], timing: DeviceTiming) -> list[np.ndarray]:
        """Model probabilities before the final clip to [0, 1] (for tests of the model itself)."""
        base.check_spec(spec, self.name)
        tau_dt, phi, j = self._settings(spec)
        t = spec.target
        g = lambda kind, *q: get_param(params, pname(kind, *q))
        sx_s, x_s = base.sx_seconds(timing), base.x_seconds(timing)
        t1, t2, err = g("t1", t), g("t2", t), g("sxerr", t)
        kw: dict[str, Any] = {}
        if j is not None:
            # Neighbour: x, then it idles (and relaxes) while the target's first sx runs.
            p_j = forward.x_population(g("eps", j), g("t1", j), g("t2", j), g("sxerr", j), x_s)
            p_j = p_j * np.exp(-sx_s * forward.decay_rate(g("t1", j)))
            kw = {"zz": g("zz", t, j), "neighbour_p1": p_j, "neighbour_t1": g("t1", j)}
        p1 = forward.ramsey_p1(tau_dt * timing.dt, phi, g("delta", t), g("eps", t), t1, t2, err, sx_s, **kw)
        rocs = [get_param(params, n) for n in base.target_roc_names(spec)]
        return [flip_marginal(p1, g("e0", t), g("e1", t), rocs)]
