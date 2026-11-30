"""Over-rotation amplification probe: sx applied 2n+1 times on the target, measure the patch.

Settings: `n` (int, 2..10). Statistic: "t1": number of shots in which the target reads 1.
Strong parameter: `eps:t`. Ideal response: 1/2 + 1/2 (-1)^n sin((2n+1) eps).
"""
from __future__ import annotations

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

N_MIN = 2
N_MAX = 10
ENROLL_NS = (2, 3, 5, 7, 10)


class AmplifyProbe:
    name = "amplify"

    def sample(self, patch: Patch, drbg: Drbg, cal: PublicCalibration) -> ProbeSpec:
        return base.make_spec(self.name, patch, {"n": N_MIN + drbg.randbelow(N_MAX - N_MIN + 1)})

    def settings_count(self, patch: Patch, cal: PublicCalibration) -> int:
        """Number of equally likely settings `sample` can return."""
        return N_MAX - N_MIN + 1

    def enrollment_specs(self, patch: Patch, profile: str, cal: PublicCalibration) -> list[ProbeSpec]:
        return [base.make_spec(self.name, patch, {"n": n}) for n in ENROLL_NS]

    @staticmethod
    def _n(spec: ProbeSpec) -> int:
        n = int(spec.settings["n"])
        if n < 0:
            raise ValueError("n must be >= 0")
        return n

    def build(self, spec: ProbeSpec, timing: DeviceTiming) -> PatchProgram:
        base.check_spec(spec, self.name)
        t = spec.target
        moments = tuple((Op("sx", (t,)),) for _ in range(2 * self._n(spec) + 1))
        return PatchProgram(qubits=tuple(spec.qubits), moments=moments)

    def reduce(self, spec: ProbeSpec, counts: Mapping[str, int]) -> list[Statistic]:
        base.check_counts(spec, counts)
        return [Statistic("t1", base.count_ones(counts, 0), base.total_shots(counts))]

    def strong_params(self, spec: ProbeSpec) -> tuple[str, ...]:
        return (pname("eps", spec.target),)

    def weak_params(self, spec: ProbeSpec) -> tuple[str, ...]:
        t = spec.target
        return base.dedupe([*(pname(k, t) for k in ("t1", "t2", "e0", "e1", "sxerr")), *base.target_roc_names(spec)])

    def predict(self, spec: ProbeSpec, params: Mapping[str, Any], timing: DeviceTiming) -> list[np.ndarray]:
        return [np.clip(p, 0.0, 1.0) for p in self.predict_unclipped(spec, params, timing)]

    def predict_unclipped(self, spec: ProbeSpec, params: Mapping[str, Any], timing: DeviceTiming) -> list[np.ndarray]:
        """Model probabilities before the final clip to [0, 1] (for tests of the model itself)."""
        base.check_spec(spec, self.name)
        t = spec.target
        g = lambda kind: get_param(params, pname(kind, t))
        p1 = forward.amplify_p1(2 * self._n(spec) + 1, g("eps"), g("t1"), g("t2"), g("sxerr"), base.sx_seconds(timing))
        rocs = [get_param(params, n) for n in base.target_roc_names(spec)]
        return [flip_marginal(p1, g("e0"), g("e1"), rocs)]
