"""Readout-correlation probe with over-rotation amplification ("rxtalk").

Circuit (one patch of at most 4 qubits, native gates and explicit delays only)
-----------------------------------------------------------------------------
The patch qubits are partitioned into blocks of at most two: [target, first neighbour] and
[the other neighbours]. The nonce picks one block; its qubits are amplified, the others carry a
bit pattern.

* amplified qubits (`amp`, one or two): `sx` applied 2n+1 times, n chosen per qubit. The qubit ends
  near the equator and P(1) = 1/2 + 1/2 (-1)^n D_n sin((2n+1) eps), which is linear in eps.
* pattern qubits (all others): prepared in a nonce-chosen bit with one `x` (bit 1) or nothing
  (bit 0). The `x` is placed in the last moment, so a prepared |1> does not idle before the
  measurement. A shorter `sx` train starts later, so every train ends in the last moment and a
  qubit only idles while it is still in |0>.

No delay follows a gate on any qubit, so the hidden idle physics (detuning, ZZ) acts on |0> only
and the state before measurement is a product state. The whole patch is measured.

Statistics, in order
--------------------
1. "amp:q" for every amplified qubit: shots in which q reads 1 (any value of the other bits).
2. "flip:q" for every pattern qubit: shots in which q is the only pattern qubit that reads the
   opposite of its prepared bit (bits of amplified qubits are ignored).
3. "dflip:a-b" for every coupled pair of pattern qubits: shots in which exactly a and b are
   the flipped pattern qubits. With independent flips this cell has probability about
   e_a * e_b (1e-4 to 1e-3), so it isolates the pair term roc:a-b (preset median 3e-3).
The cells of 2 and 3 are disjoint cells of one multinomial, as in the built-in readout family.

Parameters
----------
Strong: `eps:q` of the amplified qubits (at most 2). Weak: t1, t2, e0, e1, sxerr of the amplified
qubits; e0, e1 of the pattern qubits and t1, t2, sxerr, eps of those prepared in 1; then roc of
every coupled pair of the patch. roc is listed as weak because a probe has at most 2 strong
parameters; under the "public" hypothesis it is fixed at 0, so the dflip cells still count there.

Forward model
-------------
Per qubit P(1) before readout from the Bloch recursion of `qattest.model.forward` (rx(pi/2+eps)
per sx, rx(pi+2 eps) per x, then depolarising and thermal relaxation per gate), then the joint
readout distribution of the patch (independent e0/e1 flips, then pair double flips) from
`qattest.model.readout.joint_readout`, summed over the outcomes of each statistic. At most
16 outcomes. Nothing here imports `qattest.sim`.

Enrollment specs
----------------
For every patch qubit and every n in `ENROLL_NS`: that qubit amplified alone (one strong
parameter, so the enrollment periodogram can scan it), the others in a pattern that changes from
spec to spec. The roc parameters of the patch are fitted at enrollment only if another registered
family lists them as strong (the built-in readout family does).
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import numpy as np

from qattest.drbg import Drbg
from qattest.interfaces import Statistic
from qattest.model import forward
from qattest.model.params import get_param
from qattest.model.readout import joint_readout
from qattest.probes import base
from qattest.program import Op, PatchProgram
from qattest.types import DeviceTiming, Patch, ProbeSpec, PublicCalibration, pname

N_MIN = 20  # smallest n of a challenge probe (2n+1 = 41 sx gates)
N_MAX = 32  # largest n (2n+1 = 65 sx gates, 2.1 us at 32 ns per gate)
MAX_AMP = 2
ENROLL_NS = (2, 4, 7, 11, 16, 23, 32)


def _coupled_pairs(patch: Patch, cal: PublicCalibration) -> list[list[int]]:
    """Coupled pairs among the neighbours of the patch (empty on heavy-hex devices)."""
    return base.nn_pairs(patch, cal)


class ReadoutXtalkProbe:
    name = "rxtalk"

    # --- settings -------------------------------------------------------------------------------

    @staticmethod
    def _make(patch: Patch, cal: PublicCalibration, amp: list[int], ns: list[int], pattern: list[int]) -> ProbeSpec:
        order = sorted(range(len(amp)), key=lambda i: amp[i])
        s: dict[str, Any] = {"amp": [amp[i] for i in order], "n": [ns[i] for i in order], "pattern": pattern}
        nn = _coupled_pairs(patch, cal)
        if nn:
            s["nn_pairs"] = nn
        return base.make_spec(ReadoutXtalkProbe.name, patch, s)

    @staticmethod
    def _amp_choices(patch: Patch, cal: PublicCalibration) -> list[list[int]]:
        """Sets of amplified qubits a challenge may use: a fixed partition of the patch qubits.

        [target, first neighbour] and [the other neighbours] (a patch of 1 or 2 qubits is one
        block). The blocks are disjoint, so two probes of one patch either share both strong
        parameters or none, and the evidence grid of a patch never exceeds two dimensions per
        block. With the second block amplified, the target and its first neighbour are pattern
        qubits and the probe has their double-flip cell.
        """
        qubits = base.patch_qubits(patch)
        return [b for b in (qubits[:MAX_AMP], qubits[MAX_AMP : 2 * MAX_AMP]) if b]

    def sample(self, patch: Patch, drbg: Drbg, cal: PublicCalibration) -> ProbeSpec:
        qubits = base.patch_qubits(patch)
        amp = list(drbg.choice(self._amp_choices(patch, cal)))
        ns = [N_MIN + drbg.randbelow(N_MAX - N_MIN + 1) for _ in amp]
        pattern = [0 if q in amp else drbg.bit() for q in qubits]
        return self._make(patch, cal, amp, ns, pattern)

    def settings_count(self, patch: Patch, cal: PublicCalibration) -> int:
        """Number of distinct settings `sample` can return. They are equally likely within one
        block; the block itself is chosen uniformly, so settings of a smaller block are more likely."""
        m = len(patch.neighbours) + 1
        return sum((N_MAX - N_MIN + 1) ** len(b) * 2 ** (m - len(b)) for b in self._amp_choices(patch, cal))

    def enrollment_specs(self, patch: Patch, profile: str, cal: PublicCalibration) -> list[ProbeSpec]:
        qubits = base.patch_qubits(patch)
        specs = []
        for i, q in enumerate(qubits):
            for k, n in enumerate(ENROLL_NS):
                c = i + k
                # Patterns cycle through all-0, all-1 and the two alternating ones.
                pattern = [0 if p == q else ((c >> 1) ^ (j & (c & 1))) & 1 for j, p in enumerate(qubits)]
                specs.append(self._make(patch, cal, [q], [n], pattern))
        return specs

    @staticmethod
    def _parse(spec: ProbeSpec) -> tuple[list[int], list[int], list[int], list[tuple[int, int]]]:
        """(amplified qubits, their n, pattern per patch qubit, coupled pairs of the patch)."""
        s = spec.settings
        amp = [int(q) for q in s["amp"]]
        ns = [int(n) for n in s["n"]]
        pattern = [int(b) for b in s["pattern"]]
        if not 1 <= len(amp) <= MAX_AMP or len(set(amp)) != len(amp) or any(q not in spec.qubits for q in amp):
            raise ValueError(f"amp must list 1 to {MAX_AMP} distinct patch qubits")
        if len(ns) != len(amp) or any(n < 0 for n in ns):
            raise ValueError("n must list one non-negative integer per amplified qubit")
        if len(pattern) != len(spec.qubits) or any(b not in (0, 1) for b in pattern):
            raise ValueError("pattern must list one 0/1 per patch qubit")
        if any(pattern[spec.qubits.index(q)] for q in amp):
            raise ValueError("pattern must be 0 on amplified qubits")
        nn = [(int(a), int(b)) for a, b in s.get("nn_pairs", [])]
        if any(a not in spec.neighbours or b not in spec.neighbours for a, b in nn):
            raise ValueError("nn_pairs must be pairs of neighbours")
        pairs = [(spec.target, j) for j in spec.neighbours] + nn
        return amp, ns, pattern, pairs

    @staticmethod
    def _pattern_pairs(spec: ProbeSpec, amp: list[int], pairs: list[tuple[int, int]]) -> list[tuple[int, int]]:
        """Coupled pairs whose two qubits are both pattern qubits, as (a, b) with a < b."""
        return [(min(a, b), max(a, b)) for a, b in pairs if a not in amp and b not in amp]

    # --- circuit --------------------------------------------------------------------------------

    def build(self, spec: ProbeSpec, timing: DeviceTiming) -> PatchProgram:
        base.check_spec(spec, self.name)
        amp, ns, pattern, _ = self._parse(spec)
        if timing.x_dt > timing.sx_dt:
            raise ValueError("the x gate is longer than sx: a prepared |1> would not end with the sx trains")
        lengths = {q: 2 * n + 1 for q, n in zip(amp, ns)}
        total = max(lengths.values())
        moments = []
        for m in range(total):
            ops = [Op("sx", (q,)) for q in amp if m >= total - lengths[q]]
            if m == total - 1:
                ops += [Op("x", (q,)) for q, b in zip(spec.qubits, pattern) if b]
            moments.append(tuple(ops))
        return PatchProgram(qubits=tuple(spec.qubits), moments=tuple(moments))

    # --- statistics -----------------------------------------------------------------------------

    def reduce(self, spec: ProbeSpec, counts: Mapping[str, int]) -> list[Statistic]:
        amp, _, pattern, pairs = self._parse(spec)
        base.check_counts(spec, counts)
        n = base.total_shots(counts)
        idx = {q: i for i, q in enumerate(spec.qubits)}
        pat_pos = [i for i, q in enumerate(spec.qubits) if q not in amp]
        ppairs = self._pattern_pairs(spec, amp, pairs)
        ones = {q: 0 for q in amp}
        flips = {i: 0 for i in pat_pos}
        dflips = {(idx[a], idx[b]): 0 for a, b in ppairs}
        for bits, c in counts.items():
            for q in amp:
                if base.bit_of(bits, idx[q]):
                    ones[q] += c
            flipped = [i for i in pat_pos if base.bit_of(bits, i) != pattern[i]]
            if len(flipped) == 1:
                flips[flipped[0]] += c
            elif len(flipped) == 2:
                key = (flipped[0], flipped[1])
                key = key if key in dflips else (flipped[1], flipped[0])
                if key in dflips:
                    dflips[key] += c
        out = [Statistic(f"amp:{q}", ones[q], n) for q in amp]
        out += [Statistic(f"flip:{spec.qubits[i]}", flips[i], n) for i in pat_pos]
        out += [Statistic(f"dflip:{a}-{b}", dflips[(idx[a], idx[b])], n) for a, b in ppairs]
        return out

    def strong_params(self, spec: ProbeSpec) -> tuple[str, ...]:
        amp, _, _, _ = self._parse(spec)
        return tuple(pname("eps", q) for q in amp)

    def weak_params(self, spec: ProbeSpec) -> tuple[str, ...]:
        amp, _, pattern, pairs = self._parse(spec)
        names: list[str] = []
        for q in amp:
            names += [pname(k, q) for k in ("t1", "t2", "e0", "e1", "sxerr")]
        excited = [q for q, b in zip(spec.qubits, pattern) if b]
        for q in spec.qubits:
            if q not in amp:
                names += [pname("e0", q), pname("e1", q)]
                if q in excited:
                    names += [pname(k, q) for k in ("t1", "t2", "sxerr")]
        names += [pname("eps", q) for q in excited]
        names += [pname("roc", a, b) for a, b in pairs]
        return base.dedupe(names)

    # --- forward model --------------------------------------------------------------------------

    def predict(self, spec: ProbeSpec, params: Mapping[str, Any], timing: DeviceTiming) -> list[np.ndarray]:
        return [np.clip(p, 0.0, 1.0) for p in self.predict_unclipped(spec, params, timing)]

    def joint(self, spec: ProbeSpec, params: Mapping[str, Any], timing: DeviceTiming) -> np.ndarray:
        """Read-out distribution of the patch, shape (2**m, *S); bit i of the index is spec.qubits[i]."""
        base.check_spec(spec, self.name)
        amp, ns, pattern, pairs = self._parse(spec)
        g = lambda kind, *q: get_param(params, pname(kind, *q))
        sx_s, x_s = base.sx_seconds(timing), base.x_seconds(timing)
        n_of = dict(zip(amp, ns))
        p1s: list[Any] = []
        for q, b in zip(spec.qubits, pattern):
            if q in n_of:
                p1s.append(forward.amplify_p1(2 * n_of[q] + 1, g("eps", q), g("t1", q), g("t2", q), g("sxerr", q), sx_s))
            elif b:
                p1s.append(forward.x_population(g("eps", q), g("t1", q), g("t2", q), g("sxerr", q), x_s))
            else:
                p1s.append(0.0)
        idx = {q: i for i, q in enumerate(spec.qubits)}
        flips = [(idx[a], idx[b], g("roc", a, b)) for a, b in pairs]
        return joint_readout(p1s, [g("e0", q) for q in spec.qubits], [g("e1", q) for q in spec.qubits], flips)

    def predict_unclipped(self, spec: ProbeSpec, params: Mapping[str, Any], timing: DeviceTiming) -> list[np.ndarray]:
        """Model probabilities before the final clip to [0, 1] (for tests of the model itself)."""
        amp, _, pattern, pairs = self._parse(spec)
        joint = self.joint(spec, params, timing)
        m = len(spec.qubits)
        idx = {q: i for i, q in enumerate(spec.qubits)}
        outcomes = np.arange(1 << m)
        pat_pos = [i for i, q in enumerate(spec.qubits) if q not in amp]
        pat_mask = sum(1 << i for i in pat_pos)
        prepared = sum(pattern[i] << i for i in pat_pos)
        flipped = (outcomes ^ prepared) & pat_mask  # flipped pattern bits of every outcome
        out = [joint[((outcomes >> idx[q]) & 1) == 1].sum(axis=0) for q in amp]
        out += [joint[flipped == (1 << i)].sum(axis=0) for i in pat_pos]
        out += [joint[flipped == ((1 << idx[a]) | (1 << idx[b]))].sum(axis=0) for a, b in self._pattern_pairs(spec, amp, pairs)]
        return out


FAMILY = ReadoutXtalkProbe()


def make_family() -> ReadoutXtalkProbe:
    return FAMILY
