"""Echo-contrast probe: delay sequences in which pi pulses select which hidden term survives.

Circuits on a patch (target t, neighbours idle in |0> unless stated), each followed by the
measurement of the patch:

    free     sx(t) - D D D D - rz(phi)(t) - sx(t)
    hahn     [x(j)] sx(t) - D D - P - D D - rz(phi)(t) - sx(t)
    cpmg     [x(j)] sx(t) - D - P - D D - P - D - rz(phi)(t) - sx(t)
    train    sx(t) - [D - sx(t) sx(t) - D] repeated n_pi times

D is a delay of `seg_dt` on the whole patch. j is one neighbour, the partner. P is `x` on t and
on j in the same moment. [x(j)] is applied, in the moment of the first sx, when `start` = 1.
In train the pi pulse is two `sx`, so that only the `sx` over-rotation `eps` enters
(docs/PROTOCOL.md defines the over-rotation of `x` as 2 eps; train does not rely on it), and
D is TRAIN_SEG_DT, which is 0: the pi pulses follow each other directly.

    mode    survives    what the target carries (ideal pulses, no decay), tau = 4 D
    free    delta       coherence phase delta tau; neighbours in |0>: no ZZ phase
    hahn    zz          coherence phase of size zz tau / 2, sign set by `start`
    cpmg    zz          the same size; the partner is excited first and last (start = 1) or
                        in the middle (start = 0)
    train   eps         rotation by (2 n_pi + 1) eps out of the equator

An `x` on the target reverses the sign with which later idle phases accumulate, which cancels
delta in hahn and cpmg. The ZZ phase is acquired only while j is in |1>; flipping j
together with the target keeps a net ZZ phase of zz tau / 2 whose sign is set by `start`
(`predict` is the reference for the sign conventions).
In train the pi pulses are about the axis of the first `sx`, perpendicular to the state
(Carr-Purcell without the Meiboom-Gill phase), so their over-rotations add up; the target is
measured without a closing `sx`. With D = 0, as set here, train is the built-in `amplify`
sequence of 2 n_pi + 1 `sx` continued to larger n (n_pi from TRAIN_N_MIN to TRAIN_N_MAX,
amplify stops at 10). It is in this family so that the pulse error is covered next to delta
and zz by one family; it adds no new physics. A non-zero TRAIN_SEG_DT gives an echo train with
delays, which refocuses delta. It is not the default: with 16 dt, one evidence evaluation on
sim:fake_torino (harness seed 1) took 44 s instead of 18 s for about the same evidence against
the population (284 and 278 dB, one sample each).

Contrast pair. The two members `start` = 0 and 1 of hahn (or cpmg) at the same delay have the
same pulses on the target, hence the same T2 envelope C and gate errors, and opposite ZZ phase:
p = 1/2 [1 + C cos(phi -+ zz tau / 2)] up to pulse, partner-decay and readout corrections. Their
difference is C sin(phi) sin(zz tau / 2), their sum 1 + C cos(phi) cos(zz tau / 2): a pair fixes
C and the phase together, so an error of the public T2 does not move the ZZ estimate.
Enrollment runs both members at every delay. A challenge draws `start` from the nonce, so a
pair is complete only when both members happen to be drawn; the evidence code treats `t2:t` as
a parameter shared by all statistics of the patch in either case.

Statistic of every mode: "t1", the number of shots in which the target reads 1. The partner's
bit is not used, so its readout errors do not enter.

Every mode has one strong parameter (free: `delta:t`; hahn, cpmg: `zz:t-j`; train: `eps:t`), so
the evidence quadrature is one-dimensional for each probe.

Settings: `mode`, `partner` (neighbour qubit; None for free and train), `start` (0 or 1; 0 for
free and train), `seg_dt` (int, dt), `phi` (rad; 0 for train), `n_pi` (number of pi pulses;
fixed by the mode except for train).

Forward model (`predict`), physics as in docs/PROTOCOL.md section 3:
* sx / x: rx(pi/2 + eps) / rx(pi + 2 eps), then depolarising, then relaxation for the gate time
  (`qattest.model.forward.gate_noise`; the sx error is used for x as well).
* free: `qattest.model.forward.ramsey_p1` (one qubit, no neighbour excited).
* train: product of 4x4 affine maps on the Bloch vector of the target.
* hahn, cpmg: the state is kept as one unnormalised target density matrix per partner state
  (partner in |0> or |1>). A delay on both qubits is cut into slices of at most `IDLE_SLICE_S`;
  per slice relaxation of both, then rz(delta d) and the phase exp(i zz d) on |11>. The target
  coherence of the "partner in |1>" part loses the partner's decay probability per slice to the
  "partner in |0>" part; n slices are summed in closed form (a geometric series). The slice
  order, relaxation before the ZZ phase, is the one of PROTOCOL.md, contract change 7.
  While only one qubit has a gate the other one relaxes for the gate time, without ZZ.
* readout: `qattest.model.readout.flip_marginal` with the target's e0, e1 and the roc of its
  pairs.
Approximation: the coherence of the partner is dropped. The partner is prepared in |0> or |1>
and only flipped, so its coherence is of first order in its over-rotation `eps:j` and reaches
the target's bit in second order; `delta:j` then does not enter. The error this leaves is
measured against the simulated device by a separate script, not here.
Assumption: neighbours other than the partner stay in |0> and do not enter.

This file does not import `qattest.sim`.
"""
from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

import numpy as np

from qattest.drbg import Drbg
from qattest.interfaces import Statistic
from qattest.model import forward
from qattest.model.params import get_param
from qattest.model.readout import flip_marginal
from qattest.probes import base
from qattest.program import Op, PatchProgram
from qattest.types import DeviceTiming, Patch, ProbeSpec, PublicCalibration, pname

NAME = "echo_contrast"

# mode -> number of pi pulses (None: set per spec), partner used, closing rz(phi) and sx.
MODES: dict[str, tuple[int | None, bool, bool]] = {
    "free": (0, False, True),
    "hahn": (1, True, True),
    "cpmg": (2, True, True),
    "train": (None, False, False),
}
N_SEGMENTS = 4  # free, hahn and cpmg have 4 delays D
SEG_GRID_DT = 16  # every delay is a multiple of 16 dt
PHI_STEPS = 16  # phi = 2*pi*k/16
IDLE_SLICE_S = 200e-9  # slice length of the idle physics (PROTOCOL.md section 3)

# Challenge range of the total idle time tau = 4 * seg: [TAU_LOW_FRACTION * tau_max, tau_max].
# tau_max is the smallest of the cap of the mode, TAU_MAX_T2 times the public T2 of the target
# and, with a partner, TAU_MAX_T1_PARTNER times the public T1 of the partner.
# The cap of free is short on purpose. Free evolution is not refocused, so the unmodelled
# quasi-static detuning of a `misspec` device removes contrast that the model keeps. Measured on
# sim:fake_torino with misspec (harness seed 0, quick enrollment of 12 patches): 4 patches pass
# the enrollment fit with a cap of 80 us, 8 with 40 us, 11 with 24 us (11 with the built-in
# families alone). Without misspec a cap of 40 us gave about 2.5 % more evidence against the
# population. hahn and cpmg are refocused and keep the long cap.
TAU_MAX_FREE_S = 24e-6
TAU_MAX_ECHO_S = 120e-6
TAU_MAX_T2 = 0.7
TAU_MAX_T1_PARTNER = 0.8
TAU_LOW_FRACTION = 0.4
TAU_FLOOR_S = 2e-6
# train: delay D between pulse and echo (0: none), and range of the number of pi pulses.
TRAIN_SEG_DT = 0
TRAIN_N_MIN = 12
TRAIN_N_MAX = 32
# Sampling weights (integers, nonce-drawn): free and train once, hahn and cpmg once per neighbour.
WEIGHT_FREE = 3
WEIGHT_TRAIN = 2
WEIGHT_HAHN = 2
WEIGHT_CPMG = 1

# Enrollment: fractions of tau_max per mode, phases, and pulse numbers of train.
ENROLL_FREE_FRACTIONS = (0.3, 0.6, 1.0)
ENROLL_FREE_PHIS = (0.0, 0.5 * math.pi)
ENROLL_HAHN_FRACTIONS = (0.25, 0.6, 1.0)
ENROLL_HAHN_PHI = 0.5 * math.pi  # the two members of a pair have opposite slopes there
ENROLL_TRAIN_N = (6, 12, 22, 32)


def runs_of(mode: str, n_pi: int) -> list[int]:
    """Numbers of consecutive delays D between the gates of the target; a pi pulse follows every
    run but the last."""
    if n_pi == 0:
        return [N_SEGMENTS]
    if mode == "hahn":
        return [2, 2]
    return [1, *([2] * (n_pi - 1)), 1]


# --------------------------------------------------------------------------------------------
# delay grid
# --------------------------------------------------------------------------------------------
def tau_max_s(mode: str, cal: PublicCalibration, target: int, partner: int | None) -> float:
    """Longest total idle time (seconds) of `mode` on this target and partner."""
    top = TAU_MAX_FREE_S if mode == "free" else TAU_MAX_ECHO_S
    limits = [(TAU_MAX_T2, cal.values.get(pname("t2", target)))]
    if partner is not None:
        limits.append((TAU_MAX_T1_PARTNER, cal.values.get(pname("t1", partner))))
    for factor, value in limits:
        if value is not None and math.isfinite(value) and value > 0:
            top = min(top, factor * value)
    return max(top, TAU_FLOOR_S)


def seg_range(mode: str, cal: PublicCalibration, target: int, partner: int | None) -> tuple[int, int]:
    """(lo, hi): challenge segment delays are SEG_GRID_DT * k dt for lo <= k <= hi."""
    step = N_SEGMENTS * SEG_GRID_DT * cal.timing.dt
    top = tau_max_s(mode, cal, target, partner)
    hi = max(1, math.floor(top / step + 1e-9))
    lo = min(hi, max(1, math.ceil(TAU_LOW_FRACTION * top / step - 1e-9)))
    return lo, hi


def snap_seg(tau_s: float, hi: int, timing: DeviceTiming) -> int:
    """Segment delay in dt whose total idle time is nearest to `tau_s`, at most SEG_GRID_DT * hi."""
    k = round(tau_s / (N_SEGMENTS * SEG_GRID_DT * timing.dt))
    return SEG_GRID_DT * min(max(k, 1), hi)


# --------------------------------------------------------------------------------------------
# hahn, cpmg: target density matrix per partner state
# --------------------------------------------------------------------------------------------
def _mul(a, f):
    return None if a is None else a * f


def _add(a, b):
    if a is None:
        return b
    return a if b is None else a + b


def _geometric(r: np.ndarray, r_n: np.ndarray, n: int) -> np.ndarray:
    """sum_{k=0}^{n-1} r^k for complex r, given r_n = r^n; the limit n at r = 1."""
    den = 1.0 - r
    near = np.abs(den) < 1e-12
    return np.where(near, float(n), (1.0 - r_n) / np.where(near, 1.0, den))


def _mix_relax(e0, e1, noise):
    """Depolarising (Bloch scale s) then relaxation (g) of a qubit, applied to the two parts of
    the state that are diagonal in that qubit (e0: its |0><0| part, e1: its |1><1| part)."""
    s, g, _ = noise
    mix = 0.5 * (1.0 - s) * (e0 + e1)
    d1 = s * e1 + mix
    return s * e0 + mix + g * d1, (1.0 - g) * d1


class _State:
    """For partner state b (0 or 1) the unnormalised target matrix:
    pop[a][b]: population of target state a (real);
    coh[b]: target coherence rho_10 = (x + i y) / 2 (complex).
    None stands for a part that is identically zero.
    """

    __slots__ = ("pop", "coh")

    def __init__(self) -> None:
        self.pop = [[np.asarray(1.0), None], [None, None]]
        self.coh = [None, None]

    def gate_target(self, theta: Any, noise) -> None:
        """rx(theta) on the target, then depolarising and relaxation `noise` = (s, g, c)."""
        theta = np.asarray(theta, dtype=float)
        c, s = np.cos(theta), np.sin(theta)
        sc = noise[0] * noise[2]
        for b in range(2):
            p0, p1, w = self.pop[0][b], self.pop[1][b], self.coh[b]
            if p0 is None and p1 is None and w is None:
                continue
            p0 = 0.0 if p0 is None else p0
            p1 = 0.0 if p1 is None else p1
            x = 0.0 if w is None else 2.0 * np.real(w)
            y = 0.0 if w is None else 2.0 * np.imag(w)
            z = p0 - p1
            y2 = y * c - z * s
            z2 = y * s + z * c
            tot = p0 + p1
            self.pop[0][b], self.pop[1][b] = _mix_relax(0.5 * (tot + z2), 0.5 * (tot - z2), noise)
            self.coh[b] = 0.5 * sc * (x + 1j * y2)

    def wait_target(self, relax, phase: Any) -> None:
        """The target idles while the partner has a gate: relaxation (g, c), then rz; `phase` =
        exp(i delta * duration)."""
        g, c = relax
        for b in range(2):
            if self.pop[1][b] is not None:
                self.pop[0][b] = _add(self.pop[0][b], self.pop[1][b] * g)
                self.pop[1][b] = self.pop[1][b] * (1.0 - g)
            self.coh[b] = _mul(self.coh[b], c * phase)

    def flip_partner(self, eps: Any, noise) -> None:
        """`x` on the partner: its two states are exchanged with probability cos^2(eps), the
        population transfer of rx(pi + 2 eps); then depolarising and relaxation. The coherence
        that the over-rotation leaves on the partner is dropped (module docstring)."""
        stay = np.sin(np.asarray(eps, dtype=float)) ** 2
        for pair in (self.pop[0], self.pop[1], self.coh):
            if pair[0] is None and pair[1] is None:
                continue
            e0 = 0.0 if pair[0] is None else pair[0]
            e1 = 0.0 if pair[1] is None else pair[1]
            pair[0], pair[1] = _mix_relax(stay * e0 + (1.0 - stay) * e1, (1.0 - stay) * e0 + stay * e1, noise)

    def wait_partner(self, g: Any) -> None:
        """The partner relaxes with probability g while the target has a gate."""
        for pair in (self.pop[0], self.pop[1], self.coh):
            if pair[1] is not None:
                pair[0] = _add(pair[0], pair[1] * g)
                pair[1] = pair[1] * (1.0 - g)


class _Delay:
    """Both qubits idle for `repeats` consecutive delays of `duration` seconds each, every delay
    cut into equal slices of at most IDLE_SLICE_S; n is the total number of slices, d their length.

    Per slice, after relaxation, the target coherence is multiplied by exp(i delta d), and by
    exp(i zz d) more in the part with the partner in |1>. That part loses the fraction g_j of
    the partner per slice to the part with the partner in |0>; n slices give a geometric series
    with ratio r = (1 - g_j) exp(i zz d). Populations decay independently. The factors are
    computed once and used for every equal run of delays of a sequence.
    """

    def __init__(self, duration: float, repeats: int, target: Mapping[str, Any], partner: Mapping[str, Any], zz: Any):
        per_delay = max(1, math.ceil(duration / IDLE_SLICE_S - 1e-9)) if duration > 0 else 0
        self.n = n = per_delay * repeats
        if n == 0:
            return
        d = duration / per_delay
        g_t, c_t = forward.relaxation_factors(target["t1"], target["t2"], d)
        g_j = forward.relaxation_factors(partner["t1"], np.inf, d)[0]
        zz = np.asarray(zz, dtype=float)
        self.stay_t = (1.0 - g_t) ** n
        self.stay_j = (1.0 - g_j) ** n
        lam = c_t**n * np.exp(1j * (n * d) * np.asarray(target["delta"], dtype=float))
        zz_n = np.exp(1j * (n * d) * zz)
        self.keep0 = lam
        self.keep1 = lam * self.stay_j * zz_n
        self.feed = lam * g_j * _geometric((1.0 - g_j) * np.exp(1j * d * zz), self.stay_j * zz_n, n)

    def apply(self, st: _State) -> None:
        if self.n == 0:
            return
        s_t, s_j = self.stay_t, self.stay_j
        p00, p01, p10, p11 = st.pop[0][0], st.pop[0][1], st.pop[1][0], st.pop[1][1]
        st.pop[1][1] = _mul(p11, s_t * s_j)
        st.pop[1][0] = _add(_mul(p10, s_t), _mul(p11, s_t * (1.0 - s_j)))
        st.pop[0][1] = _add(_mul(p01, s_j), _mul(p11, (1.0 - s_t) * s_j))
        st.pop[0][0] = _add(_add(p00, _mul(p10, 1.0 - s_t)), _add(_mul(p01, 1.0 - s_j), _mul(p11, (1.0 - s_t) * (1.0 - s_j))))
        st.coh[0] = _add(_mul(st.coh[0], self.keep0), _mul(st.coh[1], self.feed))
        st.coh[1] = _mul(st.coh[1], self.keep1)


def echo_p1(
    runs: list[int],
    start: int,
    seg_s: float,
    phi: float,
    sx_s: float,
    x_s: float,
    target: Mapping[str, Any],
    partner: Mapping[str, Any],
    zz: Any,
) -> np.ndarray:
    """P(target = 1) before readout errors for hahn and cpmg.

    `runs` as returned by `runs_of`: an `x` on target and partner follows every run but the last.
    `target` maps "t1", "t2", "sxerr", "eps", "delta" and `partner` maps "t1", "t2", "sxerr",
    "eps" to values (floats or arrays).
    """
    eps_t = np.asarray(target["eps"], dtype=float)
    eps_j = np.asarray(partner["eps"], dtype=float)
    sx_t = forward.gate_noise(target["sxerr"], target["t1"], target["t2"], sx_s)
    x_t = sx_t if x_s == sx_s else forward.gate_noise(target["sxerr"], target["t1"], target["t2"], x_s)
    x_j = forward.gate_noise(partner["sxerr"], partner["t1"], partner["t2"], x_s)
    delays = {r: _Delay(seg_s, r, target, partner, zz) for r in set(runs)}

    st = _State()
    st.gate_target(0.5 * np.pi + eps_t, sx_t)
    if start:  # x on the partner in the moment of the first sx; the shorter gate is followed by a wait
        st.flip_partner(eps_j, x_j)
        if sx_s > x_s:
            st.wait_partner(forward.relaxation_factors(partner["t1"], np.inf, sx_s - x_s)[0])
        elif x_s > sx_s:
            pad = x_s - sx_s
            st.wait_target(forward.relaxation_factors(target["t1"], target["t2"], pad), np.exp(1j * np.asarray(target["delta"], dtype=float) * pad))
    last = len(runs) - 1
    for i, run in enumerate(runs):
        delays[run].apply(st)
        if i < last:
            st.gate_target(np.pi + 2.0 * eps_t, x_t)
            st.flip_partner(eps_j, x_j)
    # Closing rz(phi) and sx on the target. The partner's wait during this sx moves weight
    # between the two parts only and does not change the target's bit.
    phase = np.exp(1j * float(phi))
    st.coh = [_mul(w, phase) for w in st.coh]
    st.gate_target(0.5 * np.pi + eps_t, sx_t)
    return np.asarray(_add(st.pop[1][0], st.pop[1][1]), dtype=float)


def train_p1(n_pi: int, seg_s: float, sx_s: float, target: Mapping[str, Any]) -> np.ndarray:
    """P(target = 1) before readout errors after sx - [D - sx sx - D] * n_pi, without a partner.

    4x4 affine maps on the Bloch vector (x, y, z, 1). Without delay the sequence is 2 n_pi + 1
    equal gates, one matrix power. With a delay the n_pi - 1 identical periods "sx, sx, then
    2 D" are one matrix power; for one qubit relaxation and rz commute, so a delay needs no
    slicing.
    """
    t1, t2 = target["t1"], target["t2"]
    eps = np.asarray(target["eps"], dtype=float)
    delta = np.asarray(target["delta"], dtype=float)
    shape = np.broadcast_shapes(*(np.shape(v) for v in (t1, t2, eps, delta, target["sxerr"])))

    def gate(theta, duration) -> np.ndarray:
        s, g, c = forward.gate_noise(target["sxerr"], t1, t2, duration)
        ct, st = np.cos(theta), np.sin(theta)
        m = np.zeros((*shape, 4, 4))
        m[..., 0, 0] = s * c
        m[..., 1, 1] = s * c * ct
        m[..., 1, 2] = -s * c * st
        m[..., 2, 1] = (1.0 - g) * s * st
        m[..., 2, 2] = (1.0 - g) * s * ct
        m[..., 2, 3] = g
        m[..., 3, 3] = 1.0
        return m

    def idle(duration) -> np.ndarray:
        g, c = forward.relaxation_factors(t1, t2, duration)
        a = delta * duration
        m = np.zeros((*shape, 4, 4))
        m[..., 0, 0] = c * np.cos(a)
        m[..., 0, 1] = -c * np.sin(a)
        m[..., 1, 0] = c * np.sin(a)
        m[..., 1, 1] = c * np.cos(a)
        m[..., 2, 2] = 1.0 - g
        m[..., 2, 3] = g
        m[..., 3, 3] = 1.0
        return m

    sx_gate = gate(0.5 * np.pi + eps, sx_s)
    if seg_s <= 0:  # no delay: 2 n_pi + 1 equal gates
        total = np.linalg.matrix_power(sx_gate, 2 * n_pi + 1)
        return 0.5 * (1.0 - (total[..., 2, 2] + total[..., 2, 3]))
    pi_pulse = sx_gate @ sx_gate
    half = idle(seg_s)
    total = half @ sx_gate
    if n_pi > 1:
        total = np.linalg.matrix_power(idle(2.0 * seg_s) @ pi_pulse, n_pi - 1) @ total
    total = half @ pi_pulse @ total
    z = total[..., 2, 2] + total[..., 2, 3]  # the start is (0, 0, 1, 1)
    return 0.5 * (1.0 - z)


# --------------------------------------------------------------------------------------------
# family
# --------------------------------------------------------------------------------------------
class EchoContrastProbe:
    name = NAME

    # --- specs -----------------------------------------------------------------------------
    def _spec(self, patch: Patch, mode: str, partner, start: int, seg_dt: int, phi: float, n_pi: int | None = None) -> ProbeSpec:
        n_pi = MODES[mode][0] if n_pi is None else int(n_pi)
        settings = {"mode": mode, "partner": partner, "start": int(start), "seg_dt": int(seg_dt), "phi": float(phi), "n_pi": n_pi}
        return base.make_spec(self.name, patch, settings)

    @staticmethod
    def _choices(patch: Patch) -> list[tuple[str, int | None, int]]:
        """(mode, partner, weight) of every circuit kind of the patch."""
        out: list[tuple[str, int | None, int]] = [("free", None, WEIGHT_FREE), ("train", None, WEIGHT_TRAIN)]
        for j in patch.neighbours:
            out.append(("hahn", j, WEIGHT_HAHN))
            out.append(("cpmg", j, WEIGHT_CPMG))
        return [c for c in out if c[2] > 0]

    def sample(self, patch: Patch, drbg: Drbg, cal: PublicCalibration) -> ProbeSpec:
        choices = self._choices(patch)
        r = drbg.randbelow(sum(w for _, _, w in choices))
        mode, partner = choices[-1][:2]
        for m, j, w in choices:
            if r < w:
                mode, partner = m, j
                break
            r -= w
        if mode == "train":
            n_pi = TRAIN_N_MIN + drbg.randbelow(TRAIN_N_MAX - TRAIN_N_MIN + 1)
            return self._spec(patch, mode, None, 0, TRAIN_SEG_DT, 0.0, n_pi)
        lo, hi = seg_range(mode, cal, patch.target, partner)
        seg_dt = SEG_GRID_DT * (lo + drbg.randbelow(hi - lo + 1))
        phi = 2.0 * math.pi * drbg.randbelow(PHI_STEPS) / PHI_STEPS
        start = drbg.randbelow(2) if partner is not None else 0
        return self._spec(patch, mode, partner, start, seg_dt, phi)

    def settings_count(self, patch: Patch, cal: PublicCalibration) -> int:
        """Number of distinct settings `sample` can return (they are not equally likely)."""
        total = 0
        for mode, partner, _ in self._choices(patch):
            if mode == "train":
                total += TRAIN_N_MAX - TRAIN_N_MIN + 1
                continue
            lo, hi = seg_range(mode, cal, patch.target, partner)
            total += (hi - lo + 1) * PHI_STEPS * (1 if partner is None else 2)
        return total

    def enrollment_specs(self, patch: Patch, profile: str, cal: PublicCalibration) -> list[ProbeSpec]:
        specs = []
        t = patch.target
        _, hi = seg_range("free", cal, t, None)
        top = tau_max_s("free", cal, t, None)
        for seg in dict.fromkeys(snap_seg(f * top, hi, cal.timing) for f in ENROLL_FREE_FRACTIONS):
            for phi in ENROLL_FREE_PHIS:
                specs.append(self._spec(patch, "free", None, 0, seg, phi))
        for n_pi in ENROLL_TRAIN_N:
            specs.append(self._spec(patch, "train", None, 0, TRAIN_SEG_DT, 0.0, n_pi))
        for j in patch.neighbours:
            _, hi = seg_range("hahn", cal, t, j)
            top = tau_max_s("hahn", cal, t, j)
            for seg in dict.fromkeys(snap_seg(f * top, hi, cal.timing) for f in ENROLL_HAHN_FRACTIONS):
                for start in (0, 1):  # the contrast pair
                    specs.append(self._spec(patch, "hahn", j, start, seg, ENROLL_HAHN_PHI))
        return specs

    @staticmethod
    def _settings(spec: ProbeSpec) -> tuple[int | None, str, int, int, float, int]:
        s = spec.settings
        partner = s.get("partner")
        mode = str(s["mode"])
        seg_dt = int(s["seg_dt"])
        start = int(s.get("start", 0))
        if mode not in MODES:
            raise ValueError(f"unknown mode {mode!r}; known: {sorted(MODES)}")
        fixed, with_partner, _ = MODES[mode]
        n_pi = int(s.get("n_pi", 0 if fixed is None else fixed))
        if seg_dt < 0:
            raise ValueError("seg_dt must be >= 0")
        if (fixed is not None and n_pi != fixed) or (fixed is None and n_pi < 1):
            raise ValueError(f"n_pi={n_pi} is not allowed for mode {mode!r}")
        if start not in (0, 1):
            raise ValueError("start must be 0 or 1")
        if with_partner and partner is None:
            raise ValueError(f"mode {mode!r} needs a partner")
        if not with_partner and (partner is not None or start):
            raise ValueError(f"mode {mode!r} takes no partner and start = 0")
        if partner is not None and partner not in spec.neighbours:
            raise ValueError(f"partner={partner} is not a neighbour of {spec.target}")
        return partner, mode, start, seg_dt, float(s.get("phi", 0.0)), n_pi

    # --- circuit ---------------------------------------------------------------------------
    def build(self, spec: ProbeSpec, timing: DeviceTiming) -> PatchProgram:
        base.check_spec(spec, self.name)
        partner, mode, start, seg_dt, phi, n_pi = self._settings(spec)
        t = spec.target
        runs = runs_of(mode, n_pi)
        if mode == "train":
            pi_pulse = [(Op("sx", (t,)),), (Op("sx", (t,)),)]
        else:
            pi_pulse = [(Op("x", (t,)), Op("x", (partner,)))]
        first = [Op("sx", (t,))]
        if start:
            first.append(Op("x", (partner,)))
        moments: list[tuple[Op, ...]] = [tuple(first)]
        for i, run in enumerate(runs):
            for _ in range(run):
                moments.append(tuple(Op("delay", (q,), seg_dt) for q in spec.qubits))
            if i < len(runs) - 1:
                moments.extend(pi_pulse)
        if MODES[mode][2]:
            moments.append((Op("rz", (t,), phi),))
            moments.append((Op("sx", (t,)),))
        return PatchProgram(qubits=tuple(spec.qubits), moments=tuple(moments))

    # --- statistics ------------------------------------------------------------------------
    def reduce(self, spec: ProbeSpec, counts: Mapping[str, int]) -> list[Statistic]:
        base.check_counts(spec, counts)
        return [Statistic("t1", base.count_ones(counts, 0), base.total_shots(counts))]

    def strong_params(self, spec: ProbeSpec) -> tuple[str, ...]:
        partner, mode = self._settings(spec)[:2]
        t = spec.target
        if mode == "free":  # target not refocused, neighbours in |0>: the detuning phase
            return (pname("delta", t),)
        if mode == "train":  # refocused, no partner: the accumulated over-rotation
            return (pname("eps", t),)
        return (pname("zz", t, partner),)  # refocused together with the partner: the ZZ phase

    def weak_params(self, spec: ProbeSpec) -> tuple[str, ...]:
        partner, mode = self._settings(spec)[:2]
        t = spec.target
        names = [pname(k, t) for k in ("t1", "t2", "e0", "e1", "sxerr")]
        if partner is not None:
            names += [pname(k, partner) for k in ("t1", "t2", "sxerr")]
        if mode != "train":
            names.append(pname("eps", t))
        if partner is not None or (mode == "train" and int(spec.settings["seg_dt"]) > 0):
            names.append(pname("delta", t))  # what the refocusing leaves (pulse errors)
        names += base.target_roc_names(spec)
        if partner is not None:
            names.append(pname("eps", partner))
        return base.dedupe(names)

    def predict(self, spec: ProbeSpec, params: Mapping[str, Any], timing: DeviceTiming) -> list[np.ndarray]:
        return [np.clip(p, 0.0, 1.0) for p in self.predict_unclipped(spec, params, timing)]

    def predict_unclipped(self, spec: ProbeSpec, params: Mapping[str, Any], timing: DeviceTiming) -> list[np.ndarray]:
        """Model probabilities before the final clip to [0, 1]."""
        base.check_spec(spec, self.name)
        partner, mode, start, seg_dt, phi, n_pi = self._settings(spec)
        t = spec.target
        g = lambda kind, *q: get_param(params, pname(kind, *q))
        tgt = {k: g(k, t) for k in ("t1", "t2", "sxerr", "eps", "delta")}
        seg_s, sx_s, x_s = seg_dt * timing.dt, base.sx_seconds(timing), base.x_seconds(timing)
        if mode == "train":
            p1 = train_p1(n_pi, seg_s, sx_s, tgt)
        elif mode == "free":
            p1 = forward.ramsey_p1(N_SEGMENTS * seg_s, phi, tgt["delta"], tgt["eps"], tgt["t1"], tgt["t2"], tgt["sxerr"], sx_s)
        else:
            par = {k: g(k, partner) for k in ("t1", "t2", "sxerr", "eps")}
            p1 = echo_p1(runs_of(mode, n_pi), start, seg_s, phi, sx_s, x_s, tgt, par, g("zz", t, partner))
        rocs = [get_param(params, n) for n in base.target_roc_names(spec)]
        return [flip_marginal(p1, g("e0", t), g("e1", t), rocs)]


FAMILY = EchoContrastProbe()


def make_family() -> EchoContrastProbe:
    return FAMILY
