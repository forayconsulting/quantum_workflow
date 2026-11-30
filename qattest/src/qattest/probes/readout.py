"""Readout probe: prepare a bit pattern with x gates and measure the patch.

Settings
* `pattern`: list of 0/1, one per `spec.qubits` (1 = apply x).
* `pairs`: at most two neighbours j whose double-flip statistic with the target is reported.
* `nn_pairs` (optional): coupled pairs [a, b] among the neighbours, needed only on devices where
  neighbours of one qubit are coupled to each other (not the case on heavy-hex).

Statistics, in order: "flip:q" for every qubit of the patch (shots in which q, and no other
qubit of the patch, reads the opposite of its prepared bit), then "dflip:t-j" for every j in
`pairs` (shots in which exactly t and j read the opposite of their prepared bits). Each statistic
counts one flip pattern, so no shot is counted in two statistics: the counts are cells of one
multinomial, and the product of their binomial likelihoods has the same likelihood ratios as the
multinomial up to terms of second order in the cell probabilities. (Marginal flip counts, which
include the double flips, would count every double flip three times; with those the expected
Bayes factor under roc = 0 was far above 1.) Shots with any other flip pattern are not used.

Strong parameters: `roc:t-j` for j in `pairs`. Everything else, including the roc of the other
pairs of the patch, is listed as weak.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import numpy as np

from ..drbg import Drbg
from ..interfaces import Statistic
from ..model import forward
from ..model.params import get_param
from ..model.readout import joint_readout
from ..program import Op, PatchProgram
from ..types import DeviceTiming, Patch, ProbeSpec, PublicCalibration, pname
from . import base

MAX_PAIRS = 2


def _settings(patch: Patch, cal: PublicCalibration, pattern: list[int], pairs: list[int]) -> dict[str, Any]:
    s: dict[str, Any] = {"pattern": pattern, "pairs": sorted(pairs)}
    nn = base.nn_pairs(patch, cal)
    if nn:
        s["nn_pairs"] = nn
    return s


class ReadoutProbe:
    name = "readout"

    def sample(self, patch: Patch, drbg: Drbg, cal: PublicCalibration) -> ProbeSpec:
        pattern = [drbg.bit() for _ in base.patch_qubits(patch)]
        pairs = drbg.sample(patch.neighbours, min(MAX_PAIRS, len(patch.neighbours)))
        return base.make_spec(self.name, patch, _settings(patch, cal, pattern, pairs))

    def settings_count(self, patch: Patch, cal: PublicCalibration) -> int:
        """Number of distinct circuits `sample` can produce (all equally likely): the bit patterns.

        The `pairs` choice is not counted: it selects which statistics are reported and does not
        change the circuit.
        """
        return 2 ** (len(patch.neighbours) + 1)

    def enrollment_specs(self, patch: Patch, profile: str, cal: PublicCalibration) -> list[ProbeSpec]:
        nb = list(patch.neighbours)
        d = len(nb)
        patterns = [[0] * (d + 1), [1] * (d + 1), [1] + [0] * d, [0] + [1] * d]
        specs = []
        for i, pattern in enumerate(patterns):
            pairs = list(dict.fromkeys(nb[(i + k) % d] for k in range(min(MAX_PAIRS, d)))) if d else []
            specs.append(base.make_spec(self.name, patch, _settings(patch, cal, pattern, pairs)))
        return specs

    @staticmethod
    def _parse(spec: ProbeSpec) -> tuple[list[int], list[int], list[tuple[int, int]]]:
        s = spec.settings
        pattern = [int(b) for b in s["pattern"]]
        if len(pattern) != len(spec.qubits) or any(b not in (0, 1) for b in pattern):
            raise ValueError("pattern must list one 0/1 per patch qubit")
        pairs = [int(j) for j in s.get("pairs", [])]
        if len(pairs) > MAX_PAIRS or len(set(pairs)) != len(pairs) or any(j not in spec.neighbours for j in pairs):
            raise ValueError("pairs must be at most two distinct neighbours")
        nn = [(int(a), int(b)) for a, b in s.get("nn_pairs", [])]
        if any(a not in spec.neighbours or b not in spec.neighbours for a, b in nn):
            raise ValueError("nn_pairs must be pairs of neighbours")
        return pattern, pairs, nn

    def build(self, spec: ProbeSpec, timing: DeviceTiming) -> PatchProgram:
        base.check_spec(spec, self.name)
        pattern, _, _ = self._parse(spec)
        ops = tuple(Op("x", (q,)) for q, b in zip(spec.qubits, pattern) if b)
        return PatchProgram(qubits=tuple(spec.qubits), moments=(ops,) if ops else ())

    def reduce(self, spec: ProbeSpec, counts: Mapping[str, int]) -> list[Statistic]:
        pattern, pairs, _ = self._parse(spec)
        base.check_counts(spec, counts)
        n = base.total_shots(counts)
        m = len(spec.qubits)
        flips = [0] * m
        dflips = [0] * len(pairs)
        pos = {spec.qubits.index(j): k for k, j in enumerate(pairs)}
        for bits, c in counts.items():
            flipped = [i for i in range(m) if base.bit_of(bits, i) != pattern[i]]
            if len(flipped) == 1:
                flips[flipped[0]] += c
            elif len(flipped) == 2 and flipped[0] == 0 and flipped[1] in pos:
                dflips[pos[flipped[1]]] += c
        out = [Statistic(f"flip:{q}", flips[i], n) for i, q in enumerate(spec.qubits)]
        out += [Statistic(f"dflip:{pname('roc', spec.target, j)[4:]}", dflips[k], n) for k, j in enumerate(pairs)]
        return out

    def _roc_pairs(self, spec: ProbeSpec) -> list[tuple[int, int]]:
        _, _, nn = self._parse(spec)
        return [(spec.target, j) for j in spec.neighbours] + nn

    def strong_params(self, spec: ProbeSpec) -> tuple[str, ...]:
        _, pairs, _ = self._parse(spec)
        return tuple(pname("roc", spec.target, j) for j in pairs)

    def weak_params(self, spec: ProbeSpec) -> tuple[str, ...]:
        pattern, _, _ = self._parse(spec)
        strong = set(self.strong_params(spec))
        names: list[str] = []
        for q, b in zip(spec.qubits, pattern):
            names += [pname("e0", q), pname("e1", q)]
            if b:
                names += [pname(k, q) for k in ("t1", "t2", "sxerr")]
        names += [pname("eps", q) for q, b in zip(spec.qubits, pattern) if b]
        names += [n for n in (pname("roc", a, b) for a, b in self._roc_pairs(spec)) if n not in strong]
        return base.dedupe(names)

    def predict(self, spec: ProbeSpec, params: Mapping[str, Any], timing: DeviceTiming) -> list[np.ndarray]:
        return [np.clip(p, 0.0, 1.0) for p in self.predict_unclipped(spec, params, timing)]

    def predict_unclipped(self, spec: ProbeSpec, params: Mapping[str, Any], timing: DeviceTiming) -> list[np.ndarray]:
        """Model probabilities before the final clip to [0, 1] (for tests of the model itself)."""
        base.check_spec(spec, self.name)
        pattern, pairs, _ = self._parse(spec)
        g = lambda kind, *q: get_param(params, pname(kind, *q))
        x_s = base.x_seconds(timing)
        p1s = [
            forward.x_population(g("eps", q), g("t1", q), g("t2", q), g("sxerr", q), x_s) if b else 0.0
            for q, b in zip(spec.qubits, pattern)
        ]
        idx = {q: i for i, q in enumerate(spec.qubits)}
        flips = [(idx[a], idx[b], g("roc", a, b)) for a, b in self._roc_pairs(spec)]
        joint = joint_readout(p1s, [g("e0", q) for q in spec.qubits], [g("e1", q) for q in spec.qubits], flips)
        prepared = sum(b << i for i, b in enumerate(pattern))  # outcome index with no flip
        out = [joint[prepared ^ (1 << i)] for i in range(len(spec.qubits))]
        out += [joint[prepared ^ (1 | (1 << idx[j]))] for j in pairs]
        return out
