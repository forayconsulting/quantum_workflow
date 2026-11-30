"""Simultaneous two-qubit Ramsey probes read out through the correlation of the two bits.

A patch is a target t and its neighbours. Each probe drives t and one neighbour j; the other
qubits of the patch idle in |0> and are measured. Native gates (sx, x, rz) and explicit delays
only; `program.PatchProgram` pads every moment, so nothing depends on a scheduler or transpiler.

Mode "D" (heralded, one delay; default for patches with a neighbour).  Strong: delta:t, zz:t-j.

    sx t, sx j | delay tau | rz(phi) t, sx t

  j is in a superposition during the delay and is measured in the Z basis, so its bit says which
  ZZ branch t saw: the fringe of t has phase phi + delta_t tau when j reads 0 and
  phi + (delta_t + zz) tau when j reads 1. One circuit gives both fringes; the detuning of j does
  not enter (its coherence is never turned into population).
  Statistics: "s1|h0", "s1|h1": t = 1 among the shots with j = 0, and among those with j = 1.
  The two use disjoint shots and each is binomial given its n, so their product is the exact
  likelihood of t's bits given j's bits. The marginal of j (which depends on eps of j at first
  order) is not used.
  Information per shot is the same as for the built-in ramsey probe with a random `excite`
  (one informative bit); the difference is that both fringes come from the same circuit.

Mode "C" (chained; optional, `pair_mode = "C"`).  Strong: delta:t, zz:t-j.

    sx j | delay T | sx t | delay tau/2 | x j | delay tau/2 | rz(phi_t) t, sx t | delay T | rz(phi_j) j, sx j

  * t runs a Ramsey sequence of length tau in the middle. j is in a superposition during it, and
    the x on j at the midpoint makes the ZZ phase on t the same for both states of j: the fringe
    of t has phase phi_t + delta_t tau + zz tau / 2.
  * j runs an echo sequence around it. Its own detuning cancels (equal idle time before and after
    the x). The ZZ phase it collects while t is in a superposition also cancels (same state of t
    on both sides of the x). What remains is the last delay T, in which t is in the state it is
    then measured in: the fringe of j has phase phi_j when t reads 0 and phi_j shifted by zz T
    when t reads 1.
  Every shot therefore gives one bit about delta_t (and zz) and one bit about zz. The second is
  visible only in the correlation of the two bits; the marginal of j alone shows zz as a loss of
  contrast.
  Statistics: "t1" (shots with t = 1, all shots), "j1|t0" (shots with j = 1 and t = 0, shots with
  t = 0), "j1|t1" likewise. This is the chain rule P(t) P(j | t): the three binomial likelihoods
  multiply to the exact multinomial likelihood of the two bits.

Mode "solo": Ramsey on t alone (patches without a neighbour).  Strong: delta:t.  Statistic "s1".

Conditional statistics have n below the shot count, and n is random. Code that takes n = shots
for every statistic (grid planning in `evidence`, `evidence.simulate_statistics`) overstates them.

Forward model (written from docs/PROTOCOL.md section 3; it does not import the simulator)
* "C": the 4x4 density matrix of (t, j) is propagated through the sequence. Gates: rx(pi/2 + eps)
  for sx and rx(pi + 2 eps) for x, then depolarising, then relaxation over the gate
  (`qattest.model.forward.gate_noise`); the other qubit idles for the gate duration (relaxation
  and rz(delta d), no ZZ, because ZZ acts only while both qubits are in a delay).
  Delays: the device cuts a delay into n = ceil(D / 200 ns) slices and applies per slice the
  relaxation of both qubits, then rz(delta d) on each, then the ZZ phase (Contract change 7).
  n slices are applied in closed form: every matrix element is multiplied by its decay and
  phase over D, and the elements that relaxation feeds (those with one qubit in |0><0|) get the
  geometric sum g (q^n - 1) / (q - 1) of the feeding element, q = (1 - g) e^{+-i zz d}, with g
  the per-slice decay probability of the relaxing qubit.
* "D", "solo": the same physics reduced to real closed-form expressions (`heralded_joint`).
* Readout: independent flips of both bits, the joint flip of the pair (roc:t-j), and for every
  other neighbour k of t a flip of t's bit with probability roc:t-k (k is not reported).

Limits
* Neighbours of one target are assumed not to be coupled to each other (true on heavy-hex).
* One sx duration and one x duration per device, as in the built-in families.
* Cost in `qattest.evidence` (measured with `python -m qattest.experiments.probe_score`, 48
  probes, 512 shots, fake_torino): the herald's readout errors and T1 become shared weak
  parameters, so "D" with delays up to 20 us took 544 s against 154 s for the built-in ramsey
  probe. The delay range of "D" is cut at 13 us for that reason (358 s; run time grows roughly
  with the square of the delay; 8 to 24 us gave more evidence and needed about 3 times as long).
  "C" has three statistics per probe and the public parameters of both qubits shared: one
  honest and one stock evaluation did not finish in 570 s, which is why it is not the default.
* Measured evidence of "D" is close to the built-in ramsey probe's, not above it: zz is small
  against delta, so the second fringe adds little against the public alternative.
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

GRID_DT = 16  # all delays are multiples of 16 dt
PHI_STEPS = 16  # phases are 2*pi*k/16
SLICE_S = 200e-9  # the device slices delays into pieces of at most this length (PROTOCOL.md section 3)
TAU_MIN_S = 2e-6  # Ramsey delay of t ("C": both halves together)
TAU_MAX_S = 13e-6
T_MIN_S = 2e-6  # "C": each of the two outer delays of j
T_MAX_S = 6e-6
T2_FRACTION = 0.25  # "C": T is at most this fraction of the public T2 of j (j is coherent for 2 T + tau)
MODES = ("C", "D", "solo")


def _grid(lo_s: float, hi_s: float, timing: DeviceTiming, unit_dt: int = GRID_DT) -> tuple[int, int]:
    """(lo, hi) in units of `unit_dt` dt; at least one unit, hi >= lo."""
    step = unit_dt * timing.dt
    lo = max(1, math.ceil(lo_s / step - 1e-9))
    return lo, max(lo, math.floor(hi_s / step + 1e-9))


def _slices(delay_dt: int, timing: DeviceTiming) -> int:
    """Number of slices the device uses for a delay of `delay_dt` (integer attoseconds, as the device)."""
    d_as = round(delay_dt * timing.dt * 1e18)
    s_as = max(1, round(SLICE_S * 1e18))
    return max(1, -(-d_as // s_as))


# --- two-qubit density matrix: rho[a, b, c, d] = <a b| rho |c d>, first index of a pair = t ----------

def _view(rho: np.ndarray, q: int) -> np.ndarray:
    """rho with the ket and bra index of qubit q moved to the front: v[a, c, ...]."""
    return np.moveaxis(rho, (q, 2 + q), (0, 1))


def _apply_gate(rho: np.ndarray, q: int, theta: Any, noise: tuple[Any, Any, Any]) -> None:
    """In place: rx(theta) on qubit q, then depolarising (Bloch scale s), then relaxation (g, c)."""
    v = _view(rho, q)
    v00, v01, v10, v11 = v[0, 0].copy(), v[0, 1].copy(), v[1, 0].copy(), v[1, 1].copy()
    cs, sn = np.cos(0.5 * np.asarray(theta, dtype=float)), np.sin(0.5 * np.asarray(theta, dtype=float))
    cc, ss, ics = cs * cs, sn * sn, 1j * cs * sn
    n00 = cc * v00 + ics * (v01 - v10) + ss * v11
    n11 = ss * v00 - ics * (v01 - v10) + cc * v11
    n01 = ics * (v00 - v11) + cc * v01 + ss * v10
    n10 = -ics * (v00 - v11) + ss * v01 + cc * v10
    s, g, c = noise
    half = 0.5 * (1.0 - s) * (n00 + n11)
    n00, n11 = s * n00 + half, s * n11 + half
    v[0, 0] = n00 + g * n11
    v[1, 1] = (1.0 - g) * n11
    v[0, 1] = (s * c) * n01
    v[1, 0] = (s * c) * n10


def _idle_one(rho: np.ndarray, q: int, t1: Any, t2: Any, delta: Any, duration: float) -> None:
    """In place: qubit q idles alone for `duration` (relaxation and rz(delta * duration))."""
    v = _view(rho, q)
    g, c = forward.relaxation_factors(t1, t2, duration)
    ph = c * np.exp(1j * np.asarray(delta, dtype=float) * duration)
    v[0, 0] += g * v[1, 1]
    v[1, 1] *= 1.0 - g
    v[1, 0] *= ph
    v[0, 1] *= np.conj(ph)


def _feed(g_slice: Any, g_total: Any, zz: np.ndarray, d: float, duration: float, n: int) -> np.ndarray:
    """g (q^n - 1) / (q - 1) with q = (1 - g) e^{i zz d}: weight with which an element whose
    relaxing qubit is in |1><1| arrives in the element with that qubit in |0><0| after n slices."""
    q = (1.0 - g_slice) * np.exp(1j * zz * d)
    qn = (1.0 - g_total) * np.exp(1j * zz * duration)
    den = q - 1.0
    ok = np.abs(den) > 1e-300
    return g_slice * np.where(ok, (qn - 1.0) / np.where(ok, den, 1.0), float(n))


def _idle_both(rho: np.ndarray, duration: float, n: int, rel_t, rel_j, delta_t: Any, delta_j: Any, zz: Any) -> np.ndarray:
    """Both qubits idle for `duration`, cut into n slices (relaxation, rz, ZZ phase per slice)."""
    d = duration / n
    (t1a, t2a), (t1b, t2b) = rel_t, rel_j
    ga, _ = forward.relaxation_factors(t1a, t2a, d)
    gb, _ = forward.relaxation_factors(t1b, t2b, d)
    big_ga, ca = forward.relaxation_factors(t1a, t2a, duration)
    big_gb, cb = forward.relaxation_factors(t1b, t2b, duration)
    zz = np.asarray(zz, dtype=float)
    ea = np.exp(1j * np.asarray(delta_t, dtype=float) * duration)
    eb = np.exp(1j * np.asarray(delta_j, dtype=float) * duration)
    ez = np.exp(1j * zz * duration)
    ra = ((1.0, ca), (ca, 1.0 - big_ga))
    rb = ((1.0, cb), (cb, 1.0 - big_gb))
    pw = lambda e, k: e if k == 1 else (np.conj(e) if k == -1 else 1.0)
    out = np.empty_like(rho)
    for a in (0, 1):
        for b in (0, 1):
            for c in (0, 1):
                for dd in (0, 1):
                    if a == c and b == dd:
                        continue
                    f = ra[a][c] * rb[b][dd] * pw(ea, a - c) * pw(eb, b - dd) * pw(ez, a * b - c * dd)
                    out[a, b, c, dd] = f * rho[a, b, c, dd]
    # elements fed by relaxation of t (t in |0><0|, j coherent) and of j (j in |0><0|, t coherent)
    fa = _feed(ga, big_ga, zz, d, duration, n)
    fb = _feed(gb, big_gb, zz, d, duration, n)
    out[0, 1, 0, 0] = cb * eb * (rho[0, 1, 0, 0] + fa * rho[1, 1, 1, 0])
    out[0, 0, 0, 1] = cb * np.conj(eb) * (rho[0, 0, 0, 1] + np.conj(fa) * rho[1, 0, 1, 1])
    out[1, 0, 0, 0] = ca * ea * (rho[1, 0, 0, 0] + fb * rho[1, 1, 0, 1])
    out[0, 0, 1, 0] = ca * np.conj(ea) * (rho[0, 0, 1, 0] + np.conj(fb) * rho[0, 1, 1, 1])
    # populations: independent decay of both qubits
    p00, p01, p10, p11 = rho[0, 0, 0, 0], rho[0, 1, 0, 1], rho[1, 0, 1, 0], rho[1, 1, 1, 1]
    out[1, 1, 1, 1] = (1.0 - big_ga) * (1.0 - big_gb) * p11
    out[1, 0, 1, 0] = (1.0 - big_ga) * (p10 + big_gb * p11)
    out[0, 1, 0, 1] = (1.0 - big_gb) * (p01 + big_ga * p11)
    out[0, 0, 0, 0] = p00 + big_ga * p10 + big_gb * p01 + big_ga * big_gb * p11
    return out


def chained_joint(
    t_dt: int,
    half_dt: int,
    phi_t: float,
    phi_j: float,
    zz: Any,
    qt: tuple[Any, Any, Any, Any, Any],
    qj: tuple[Any, Any, Any, Any, Any],
    timing: DeviceTiming,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """True (before readout) probabilities (P[t=0,j=0], P[t=0,j=1], P[t=1,j=0], P[t=1,j=1]) of mode "C".

    `qt`, `qj`: (delta, eps, t1, t2, sx error) of t and j; `t_dt`, `half_dt`: the outer delay T
    and half of the Ramsey delay of t, in dt.
    """
    (dt_, et, t1t, t2t, errt), (dj, ej, t1j, t2j, errj) = qt, qj
    zz = np.asarray(zz, dtype=float)
    shape = np.broadcast_shapes(*(np.shape(v) for v in (*qt, *qj, zz)))
    rho = np.zeros((2, 2, 2, 2, *shape), dtype=complex)
    rho[0, 0, 0, 0] = 1.0
    sx_s, x_s = timing.sx_dt * timing.dt, timing.x_dt * timing.dt
    n_sx_t, n_sx_j = forward.gate_noise(errt, t1t, t2t, sx_s), forward.gate_noise(errj, t1j, t2j, sx_s)
    n_x_j = forward.gate_noise(errj, t1j, t2j, x_s)
    th_t, th_j = 0.5 * np.pi + np.asarray(et, dtype=float), 0.5 * np.pi + np.asarray(ej, dtype=float)
    rel_t, rel_j = (t1t, t2t), (t1j, t2j)
    big_t, half = t_dt * timing.dt, half_dt * timing.dt
    idle = lambda r, dur, dt_count: _idle_both(r, dur, _slices(dt_count, timing), rel_t, rel_j, dt_, dj, zz)

    _apply_gate(rho, 1, th_j, n_sx_j)  # sx j (t is still in |0>)
    rho = idle(rho, big_t, t_dt)
    _apply_gate(rho, 0, th_t, n_sx_t)  # sx t
    _idle_one(rho, 1, t1j, t2j, dj, sx_s)
    rho = idle(rho, half, half_dt)
    _apply_gate(rho, 1, 2.0 * th_j, n_x_j)  # x j = rx(pi + 2 eps)
    _idle_one(rho, 0, t1t, t2t, dt_, x_s)
    rho = idle(rho, half, half_dt)
    _view(rho, 0)[1, 0] *= np.exp(1j * phi_t)  # rz(phi_t) on t
    _view(rho, 0)[0, 1] *= np.exp(-1j * phi_t)
    _apply_gate(rho, 0, th_t, n_sx_t)  # sx t
    _idle_one(rho, 1, t1j, t2j, dj, sx_s)
    rho = idle(rho, big_t, t_dt)
    _view(rho, 1)[1, 0] *= np.exp(1j * phi_j)  # rz(phi_j) on j
    _view(rho, 1)[0, 1] *= np.exp(-1j * phi_j)
    _apply_gate(rho, 1, th_j, n_sx_j)  # sx j
    _idle_one(rho, 0, t1t, t2t, dt_, sx_s)
    return rho[0, 0, 0, 0].real, rho[0, 1, 0, 1].real, rho[1, 0, 1, 0].real, rho[1, 1, 1, 1].real


def _read_chain(p00, p01, p10, p11, e_t, e_j, roc_pair) -> list[np.ndarray]:
    """[P(t reads 1), P(j reads 1 | t reads 0), P(j reads 1 | t reads 1)] from the true joint P[t, j].

    `e_t`, `e_j`: (e0, e1) of each bit with flips of one bit alone folded in (`_fold`).
    """
    (e0t, e1t), (e0j, e1j) = e_t, e_j
    # flips of t: a[x][b] = P(t reads x, true j = b)
    a1 = (e0t * p00 + (1.0 - e1t) * p10, e0t * p01 + (1.0 - e1t) * p11)
    a0 = (p00 + p10 - a1[0], p01 + p11 - a1[1])
    # flips of j
    r01 = e0j * a0[0] + (1.0 - e1j) * a0[1]
    r11 = e0j * a1[0] + (1.0 - e1j) * a1[1]
    r00 = a0[0] + a0[1] - r01
    r10 = a1[0] + a1[1] - r11
    r = np.asarray(roc_pair, dtype=float)
    q01 = r01 + r * (r10 - r01)
    q11 = r11 + r * (r00 - r11)
    q00 = r00 + r * (r11 - r00)
    q10 = r10 + r * (r01 - r10)
    tiny = 1e-300
    return [q10 + q11, q01 / np.maximum(q00 + q01, tiny), q11 / np.maximum(q10 + q11, tiny)]


def heralded_joint(
    tau: float,
    n_slices: int,
    phi: Any,
    delta: Any,
    zz: Any,
    sig: tuple[Any, Any, Any, Any],
    her: tuple[Any, Any, Any, Any] | None,
    sx_duration: float,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """True (before readout) joint probabilities (P[s=1,h=0], P[s=1,h=1], P[h=0], P[h=1]).

    `sig` and `her` are (eps, t1, t2, sx error) of the signal and the herald qubit; `her=None`
    means the second qubit gets no gate and stays in |0> (isolated Ramsey), in which case
    P[h=1] = 0. `delta` is the signal qubit's detuning, `zz` the pair's ZZ rate.

    With a = delta tau + phi and y0 the signal's Bloch y after its first sx, the signal coherence
    x + i y is i y0 C e^{i a} times a factor per herald block, so only cos and sin of a, zz tau
    and zz d are needed (real arithmetic throughout).
    """
    eps_s, t1_s, t2_s, err_s = sig
    s_dep, g_gate, c_gate = forward.gate_noise(err_s, t1_s, t2_s, sx_duration)
    theta = 0.5 * np.pi + np.asarray(eps_s, dtype=float)
    sin_t, cos_t = np.sin(theta), np.cos(theta)
    # Signal after the first sx: Bloch vector (0, y0, z0).
    y0 = -s_dep * c_gate * sin_t
    z0 = (1.0 - g_gate) * s_dep * cos_t + g_gate
    big_g_s, big_c_s = forward.relaxation_factors(t1_s, t2_s, tau)
    k = (1.0 - g_gate) * s_dep
    amp = k * sin_t * y0 * big_c_s  # weight of the fringe in the final Bloch z
    off = k * cos_t * ((1.0 - big_g_s) * z0 + big_g_s) + g_gate  # final Bloch z without the fringe
    a = np.asarray(delta, dtype=float) * tau + np.asarray(phi, dtype=float)
    cos_a = np.cos(a)
    if her is None:
        p1 = 0.5 * (1.0 - off - amp * cos_a)
        zero = np.zeros_like(p1)
        return p1, zero, np.ones_like(p1), zero
    sin_a = np.sin(a)
    eps_h, t1_h, t2_h, err_h = her
    sh, gh, _ = forward.gate_noise(err_h, t1_h, t2_h, sx_duration)
    theta_h = 0.5 * np.pi + np.asarray(eps_h, dtype=float)
    p_h1 = 0.5 * (1.0 - ((1.0 - gh) * sh * np.cos(theta_h) + gh))  # herald population after its sx
    d = tau / n_slices
    g_slice, _ = forward.relaxation_factors(t1_h, t2_h, d)
    big_g_h, _ = forward.relaxation_factors(t1_h, t2_h, tau)
    zz = np.asarray(zz, dtype=float)
    # geo = (q^n - 1) / (q - 1), q = (1 - g_slice) e^{i zz d}, q^n = (1 - big_g_h) e^{i zz tau}
    cb, sb = np.cos(zz * tau), np.sin(zz * tau)
    nr, ni = (1.0 - big_g_h) * cb - 1.0, (1.0 - big_g_h) * sb
    dr, di = (1.0 - g_slice) * np.cos(zz * d) - 1.0, (1.0 - g_slice) * np.sin(zz * d)
    den = dr * dr + di * di
    ok = den > 1e-300
    safe = np.where(ok, den, 1.0)
    geo_r = np.where(ok, (nr * dr + ni * di) / safe, float(n_slices))
    geo_i = np.where(ok, (ni * dr - nr * di) / safe, 0.0)
    pi1 = (1.0 - big_g_h) * p_h1
    pi0 = 1.0 - pi1
    feed = g_slice * p_h1
    # Im of the coherence per herald block, divided by y0 C: block 1 cos(a + zz tau) pi1,
    # block 0 (1 - p_h1) cos a + feed Re(geo e^{i a}).
    f1 = pi1 * (cos_a * cb - sin_a * sb)
    f0 = ((1.0 - p_h1) + feed * geo_r) * cos_a - (feed * geo_i) * sin_a
    j1_h1 = 0.5 * (pi1 * (1.0 - off) - amp * f1)
    j1_h0 = 0.5 * (pi0 * (1.0 - off) - amp * f0)
    # The herald relaxes while the last sx on the signal qubit runs.
    g_last, _ = forward.relaxation_factors(t1_h, t2_h, sx_duration)
    p11 = (1.0 - g_last) * j1_h1
    p10 = j1_h0 + g_last * j1_h1
    ph1 = (1.0 - g_last) * pi1
    return p10, p11, 1.0 - ph1, ph1


def _fold(e0: Any, e1: Any, flips) -> tuple[np.ndarray, np.ndarray]:
    """(e0, e1) of asymmetric flips followed by symmetric flips with the given probabilities."""
    e0, e1 = np.asarray(e0, dtype=float), np.asarray(e1, dtype=float)
    for f in flips:
        f = np.asarray(f, dtype=float)
        e0, e1 = e0 + f * (1.0 - 2.0 * e0), e1 + f * (1.0 - 2.0 * e1)
    return e0, e1


def _read_conditionals(p10, p11, ph0, ph1, e_s, e_h, roc_pair) -> tuple[np.ndarray, np.ndarray]:
    """(P[s reads 1 | h reads 0], P[s reads 1 | h reads 1]) from the true joint.

    `e_s`, `e_h`: (e0, e1) of each bit, with flips of one bit alone already folded in (`_fold`;
    they commute with the pair flip); `roc_pair`: probability that both bits flip together.
    """
    e0s, e1s = e_s
    e0h, e1h = e_h
    ms = 1.0 - e0s - e1s
    a0 = e0s * ph0 + ms * p10  # s reads 1 and true h = 0
    a1 = e0s * ph1 + ms * p11  # s reads 1 and true h = 1
    mh = 1.0 - e0h - e1h
    r11 = e0h * a0 + (1.0 - e1h) * a1
    r10 = a0 + a1 - r11
    rh1 = e0h * ph0 + (1.0 - e1h) * ph1  # h reads 1
    r = np.asarray(roc_pair, dtype=float)
    r01, r00 = rh1 - r11, (1.0 - rh1) - r10
    q10 = r10 + r * (r01 - r10)
    q11 = r11 + r * (r00 - r11)
    qh1 = rh1 + r * (1.0 - 2.0 * rh1)
    tiny = 1e-300
    return q10 / np.maximum(1.0 - qh1, tiny), q11 / np.maximum(qh1, tiny)


class SimultaneousProbe:
    name = "simul"
    pair_mode = "D"  # mode sampled for patches with a neighbour: "D" or "C"

    # --- specs -----------------------------------------------------------------------------
    def sample(self, patch: Patch, drbg: Drbg, cal: PublicCalibration) -> ProbeSpec:
        timing = cal.timing
        phi = 2.0 * math.pi * drbg.randbelow(PHI_STEPS) / PHI_STEPS
        if not patch.neighbours or self.pair_mode == "D":
            lo, hi = _grid(TAU_MIN_S, TAU_MAX_S, timing)
            tau_dt = GRID_DT * (lo + drbg.randbelow(hi - lo + 1))
            if not patch.neighbours:
                return base.make_spec(self.name, patch, {"mode": "solo", "tau_dt": tau_dt, "phi": phi})
            j = drbg.choice(list(patch.neighbours))
            return base.make_spec(self.name, patch, {"mode": "D", "j": j, "tau_dt": tau_dt, "phi": phi})
        j = drbg.choice(list(patch.neighbours))
        lo, hi = _grid(0.5 * TAU_MIN_S, 0.5 * TAU_MAX_S, timing)
        half_dt = GRID_DT * (lo + drbg.randbelow(hi - lo + 1))
        t2_j = float(cal.values.get(pname("t2", j), math.inf))
        lo, hi = _grid(T_MIN_S, min(T_MAX_S, T2_FRACTION * t2_j), timing)
        t_dt = GRID_DT * (lo + drbg.randbelow(hi - lo + 1))
        phi_j = 2.0 * math.pi * drbg.randbelow(PHI_STEPS) / PHI_STEPS
        return base.make_spec(self.name, patch, {"mode": "C", "j": j, "t_dt": t_dt, "half_dt": half_dt, "phi": phi, "phi_j": phi_j})

    def enrollment_specs(self, patch: Patch, profile: str, cal: PublicCalibration) -> list[ProbeSpec]:
        """None: the strong parameters (delta:t, zz:t-j) are enrolled by the built-in ramsey probe."""
        return []

    @staticmethod
    def _parse(spec: ProbeSpec) -> tuple[str, int | None]:
        mode = spec.settings["mode"]
        if mode not in MODES:
            raise ValueError(f"unknown mode {mode!r}")
        j = None if mode == "solo" else spec.settings.get("j")
        if mode != "solo" and j not in spec.neighbours:
            raise ValueError(f"j={j} is not a neighbour of {spec.target}")
        keys = ("t_dt", "half_dt") if mode == "C" else ("tau_dt",)
        if any(int(spec.settings[k]) <= 0 for k in keys):
            raise ValueError("delays must be > 0")
        return mode, j

    # --- circuit ---------------------------------------------------------------------------
    def build(self, spec: ProbeSpec, timing: DeviceTiming) -> PatchProgram:
        base.check_spec(spec, self.name)
        mode, j = self._parse(spec)
        t, s = spec.target, spec.settings
        wait = lambda n: tuple(Op("delay", (q,), int(n)) for q in spec.qubits)
        if mode == "C":
            moments = (
                (Op("sx", (j,)),),
                wait(s["t_dt"]),
                (Op("sx", (t,)),),
                wait(s["half_dt"]),
                (Op("x", (j,)),),
                wait(s["half_dt"]),
                (Op("rz", (t,), float(s["phi"])),),
                (Op("sx", (t,)),),
                wait(s["t_dt"]),
                (Op("rz", (j,), float(s["phi_j"])),),
                (Op("sx", (j,)),),
            )
        else:
            first = (Op("sx", (t,)), Op("sx", (j,))) if mode == "D" else (Op("sx", (t,)),)
            moments = (first, wait(s["tau_dt"]), (Op("rz", (t,), float(s["phi"])),), (Op("sx", (t,)),))
        return PatchProgram(qubits=tuple(spec.qubits), moments=moments)

    # --- statistics ------------------------------------------------------------------------
    def reduce(self, spec: ProbeSpec, counts: Mapping[str, int]) -> list[Statistic]:
        base.check_counts(spec, counts)
        mode, j = self._parse(spec)
        if mode == "solo":
            return [Statistic("s1", base.count_ones(counts, 0), base.total_shots(counts))]
        i_j = spec.qubits.index(j)
        cell = [[0, 0], [0, 0]]  # cell[t bit][j bit]
        for bits, c in counts.items():
            cell[base.bit_of(bits, 0)][base.bit_of(bits, i_j)] += c
        if mode == "D":  # t given j
            return [
                Statistic("s1|h0", cell[1][0], cell[0][0] + cell[1][0]),
                Statistic("s1|h1", cell[1][1], cell[0][1] + cell[1][1]),
            ]
        n0, n1 = sum(cell[0]), sum(cell[1])
        return [Statistic("t1", n1, n0 + n1), Statistic("j1|t0", cell[0][1], n0), Statistic("j1|t1", cell[1][1], n1)]

    def strong_params(self, spec: ProbeSpec) -> tuple[str, ...]:
        mode, j = self._parse(spec)
        t = spec.target
        return (pname("delta", t),) if mode == "solo" else (pname("delta", t), pname("zz", t, j))

    def weak_params(self, spec: ProbeSpec) -> tuple[str, ...]:
        mode, j = self._parse(spec)
        t = spec.target
        names = [pname(k, t) for k in ("t1", "t2", "e0", "e1", "sxerr")]
        if j is not None:
            names += [pname(k, j) for k in ("t1", "t2", "e0", "e1", "sxerr")]
        names.append(pname("eps", t))
        if j is not None:
            names.append(pname("eps", j))
        if mode == "C":
            names.append(pname("delta", j))  # cancels up to the over-rotation of the x on j
        names += base.target_roc_names(spec)
        return base.dedupe(names)

    def predict(self, spec: ProbeSpec, params: Mapping[str, Any], timing: DeviceTiming) -> list[np.ndarray]:
        return [np.clip(p, 0.0, 1.0) for p in self.predict_unclipped(spec, params, timing)]

    def predict_unclipped(self, spec: ProbeSpec, params: Mapping[str, Any], timing: DeviceTiming) -> list[np.ndarray]:
        """Model probabilities before the final clip to [0, 1]."""
        base.check_spec(spec, self.name)
        mode, j = self._parse(spec)
        t, s = spec.target, spec.settings
        g = lambda kind, *q: get_param(params, pname(kind, *q))
        sx_s = base.sx_seconds(timing)
        qubit = lambda q: (g("eps", q), g("t1", q), g("t2", q), g("sxerr", q))
        if mode == "solo":
            tau = int(s["tau_dt"]) * timing.dt
            p1, _, _, _ = heralded_joint(tau, 1, float(s["phi"]), g("delta", t), 0.0, qubit(t), None, sx_s)
            return [flip_marginal(p1, g("e0", t), g("e1", t), [get_param(params, n) for n in base.target_roc_names(spec)])]
        e_t = _fold(g("e0", t), g("e1", t), [g("roc", t, k) for k in spec.neighbours if k != j])
        e_j = _fold(g("e0", j), g("e1", j), ())
        if mode == "D":
            tau_dt = int(s["tau_dt"])
            true = heralded_joint(tau_dt * timing.dt, _slices(tau_dt, timing), float(s["phi"]), g("delta", t), g("zz", t, j), qubit(t), qubit(j), sx_s)
            return list(_read_conditionals(*true, e_t, e_j, g("roc", t, j)))
        true = chained_joint(
            int(s["t_dt"]), int(s["half_dt"]), float(s["phi"]), float(s["phi_j"]), g("zz", t, j),
            (g("delta", t), *qubit(t)), (g("delta", j), *qubit(j)), timing,
        )
        return _read_chain(*true, e_t, e_j, g("roc", t, j))


FAMILY = SimultaneousProbe()


def make_family() -> SimultaneousProbe:
    return FAMILY
