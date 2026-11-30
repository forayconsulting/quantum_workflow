"""Patch-wide probe: every qubit of the patch returns one informative bit per shot.

Circuit (native sx / rz / delay only, explicit moments, no transpiler involved)
-------------------------------------------------------------------------------
"Ramsey qubits": a set of patch qubits that are not coupled to each other, either the target
alone or one or two neighbours. They run sx - delay tau - rz(phi_j) - sx and then wait.
"Train qubits": every other qubit of the patch. Each stays in |0> until the Ramsey sequence is
over and then runs N_q consecutive sx gates (N_q odd); all trains end together, directly
before the measurement.

    Ramsey qubit j : sx | delay tau | rz(phi_j) | sx | pad ... pad            (N_max sx durations)
    train qubit q  : -  | delay tau |     -     | -  | (idle in |0>) sx ... sx  (N_q gates)

Why the statistics are independent
----------------------------------
Hidden ZZ acts only while both qubits of a coupled pair are in a delay. A train qubit is in
|0> whenever it is in a delay (its train is contiguous and ends at the measurement), Ramsey
qubits are not coupled to each other, and qubits outside the patch stay in |0>. So no ZZ phase
reaches any qubit and the state before readout is a product state. The only correlation between
the measured bits is the correlated readout flip `roc` (measured: total variation between the
exact joint distribution and the product of the predicted marginals at most 6e-3).
The trains come after the Ramsey sequence, not during its delay, so that a Ramsey qubit holds
no coherence that matters while a coupled qubit is driven: on a device where ZZ also acts
during gates, a z-phase on the waiting Ramsey qubit does not change its measured bit. The price
is relaxation of the Ramsey qubit over the wait (N_max * t_sx, about 2 us), which is modelled.

Statistics, in the order of `spec.qubits` restricted to the active qubits:
  "r:q"  shots in which Ramsey qubit q reads 1; depends on `delta:q`
         (P1 = 1/2 [1 + C cos(phi + delta tau)] before gate noise, the wait and readout),
  "a:q"  shots in which train qubit q reads 1; depends on `eps:q`
         (P1 = 1/2 + 1/2 (-1)^n D sin(N eps), N = 2n + 1).

Strong parameters (at most 2): `delta:j` of the Ramsey qubits (of the ones listed in
`strong_delta` when that setting is given), then `eps:q` of the train qubits listed in
`strong_eps`. The eps of every other train qubit is a weak parameter.

What `sample` draws (roles from the nonce, then tau, one phi per Ramsey qubit, one N per train)
  no neighbour     the target runs Ramsey (delta strong), or a long train with eps strong
                   (N in [N_STRONG_LO, N_STRONG_HI]: N * sd(eps) above 1 rad for the 0.01 rad
                   population preset);
  one neighbour    the target or the neighbour runs Ramsey, the other one a short train;
  more neighbours  one or two neighbours of the first group of uncoupled neighbours run Ramsey,
                   the target and the remaining neighbours run short trains.
Short trains have N in [N_WEAK_LO, N_WEAK_HI] = [41, 61]. Their eps is a weak parameter, which the
evidence code integrates assuming one Gaussian-like mode: P1 is monotonic in eps for
|eps| < pi / (2 N), i.e. 0.038 rad (N = 41) to 0.026 rad (N = 61), which is 3.8 to 2.6 sd of the
0.01 rad population preset. A device population with a wider eps needs shorter trains.
tau is drawn from [TAU_LO_S, TAU_HI_S] = [5, 9] us. Over the +-6 sd range of the population
prior of delta (sd 2 pi * 10 to 15 kHz) a fringe then has at most about two periods, so a
delta seen by a single statistic has few aliases. The evidence code integrates every alias
separately, together with the shared weak parameters (T2, e0, e1, eps), and that dominates
its computing time. Measured with `experiments.probe_score` on fake_torino (4 rounds, 512
shots): delays of 8 to 32 us gave 0.0215 dB per probe-shot against "population" in 592 s
(seed 0); 6 to 14 us gave 0.0192, 0.0221, 0.0195 in 307, 542, 680 s (seeds 0, 1, 2); the range
used here gave 0.0183, 0.0211, 0.0185 in 285, 381, 511 s (see "Measured" below).
Why roles alternate: the evidence against "population" grows with the number of distinct hidden
parameters that the transcript pins down (about ln(prior sd / posterior sd) each) and only
logarithmically with repeated statistics on one parameter. Alternation spreads the rounds over
delta and eps of every patch qubit.

Settings (JSON scalars and lists)
  tau_dt        Ramsey delay in dt (multiple of 16; absent without Ramsey qubits)
  ramsey        list of Ramsey qubits (the target alone, or at most 2 uncoupled neighbours)
  phis          list of rz angles (rad), one per Ramsey qubit
  train         list of train qubits
  train_n       list of sx counts (odd), one per train qubit
  strong_eps    list of train qubits whose eps is a strong parameter
  strong_delta  optional sub-list of `ramsey` whose delta is strong (default: all of them).
                Enrollment specs name one qubit so that the enrollment periodogram, which only
                uses probes with a single unknown strong parameter, can scan it.
  nn_pairs      coupled pairs among the neighbours (empty on heavy-hex devices)

Forward model (single-qubit Bloch vectors, Aer's depolarising + relaxation noise after each
gate as in `qattest.model.forward`, whose `gate_noise` and `relaxation_factors` are used):
`ramsey_p1` and `train_p1` below, then `qattest.model.readout.flip_marginal` for readout. A train
qubit that starts its train later than another idles in |0>, which the model treats as no change.

Not covered: the unmodelled terms of `misspec` devices (ZZ during gates between two coupled
train qubits, per-shot detuning jitter during the Ramsey delay, an x over-rotation that is
independent of sx, readout crosstalk). Qubits whose sx duration differs from the device-wide value are modelled with the
device-wide value (as in the built-in families).

Measured (simulated fake_torino, `python -m qattest.experiments.probe_score`, 4 rounds, 512
shots, 8 resamples, quick enrollment with 12 patches of 1 to 3 qubits, seeds 0, 1, 2)
  evidence against "population": 0.0183, 0.0211, 0.0185 dB per probe-shot (the built-in ramsey
      family alone: 0.0096 on seed 0); against "public": 0.69, 0.77, 0.67;
  honest responses accepted 8 of 8 on every seed, none failed the goodness-of-fit test; stock
      simulator accepted 0 of 8; calibrated discrepancy 0.001, 0.0049, 0.001;
  forward model against the device's exact probabilities: at most 1.4e-9 per statistic over
      96 sampled and 832 enrollment specs (misspec off); with misspec on, up to 0.035
      (median 0.002);
  run time of the score: 285 to 511 s per seed, against about 150 s for the built-in ramsey
      family. Most of it is the evidence code's integral for "population" (see above).
The enrollment specs add 16 train circuits and 32 Ramsey circuits per group of neighbours to
the quick enrollment (about 100 circuits in total with the built-in families).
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
from qattest.probes.ramsey import ENROLL_TAUS_S, TAU_GRID_DT, snap_tau
from qattest.program import Op, PatchProgram
from qattest.types import DeviceTiming, Patch, ProbeSpec, PublicCalibration, pname

NAME = "patchwide"

TAU_LO_S = 5e-6  # challenge range of the Ramsey delay
TAU_HI_S = 9e-6
PHI_STEPS = 16  # phi = 2*pi*k/16
N_WEAK_LO, N_WEAK_HI = 41, 61  # train length (odd) when eps is a weak parameter
N_STRONG_LO, N_STRONG_HI = 101, 141  # train length (odd) when eps is a strong parameter
MAX_RAMSEY = 2
MAX_STRONG = 2
ENROLL_TRAIN_NS = (5, 9, 15, 25, 41, 71, 121, 141)
ENROLL_TRAIN_REPEATS = 2
ENROLL_PHIS = (0.0, 0.5 * math.pi, math.pi, 1.5 * math.pi)


def _edge_set(cal: PublicCalibration) -> set[tuple[int, int]]:
    return {(min(a, b), max(a, b)) for a, b in cal.edges}


def _settings(tau_dt: int, ramsey, phis, train, train_n, strong_eps, nn, strong_delta=None) -> dict[str, Any]:
    s: dict[str, Any] = {
        "ramsey": [int(q) for q in ramsey],
        "phis": [float(p) for p in phis],
        "train": [int(q) for q in train],
        "train_n": [int(n) for n in train_n],
        "strong_eps": [int(q) for q in strong_eps],
    }
    if ramsey:
        s["tau_dt"] = int(tau_dt)
    if strong_delta is not None:
        s["strong_delta"] = [int(q) for q in strong_delta]
    if nn:
        s["nn_pairs"] = [[int(a), int(b)] for a, b in nn]
    return s


def _odd_between(drbg: Drbg, lo: int, hi: int) -> int:
    return lo + 2 * drbg.randbelow((hi - lo) // 2 + 1)


_NOISE_MEMO: dict[tuple[float, float, float, float], tuple[float, float, float]] = {}
_MEMO_MAX = 4096


def _gate_noise(gate_error: Any, t1: Any, t2: Any, duration: float):
    """`forward.gate_noise`, with results for scalar arguments kept in a small table (the evidence
    code calls `predict` many times with the public parameters fixed)."""
    if np.ndim(gate_error) or np.ndim(t1) or np.ndim(t2):
        return forward.gate_noise(gate_error, t1, t2, duration)
    key = (float(gate_error), float(t1), float(t2), float(duration))
    hit = _NOISE_MEMO.get(key)
    if hit is None:
        if len(_NOISE_MEMO) >= _MEMO_MAX:
            _NOISE_MEMO.clear()
        a, b, c = forward.gate_noise(*key)
        hit = _NOISE_MEMO[key] = (float(a), float(b), float(c))
    return hit


def _one_gate(eps: Any, t1: Any, t2: Any, gate_error: Any, sx_duration: Any):
    """One noisy sx on the Bloch components (y, z) as an affine map v -> A v + (0, g).

    The gate is rx(pi/2 + eps), then a depolarising scale s, then relaxation (g, c)
    (`forward.gate_noise`); x stays 0 for a qubit that starts in |0>. Returns
    (a11, a12, a21, a22, g, sin(theta), cos(theta)).
    """
    s, g, c = _gate_noise(gate_error, t1, t2, sx_duration)
    theta = 0.5 * np.pi + np.asarray(eps, dtype=float)
    ct, st = np.cos(theta), np.sin(theta)
    sc, sg = s * c, (1.0 - g) * s
    return sc * ct, -sc * st, sg * st, sg * ct, g, st, ct


def _train_by_squaring(n_gates: int, a11, a12, a21, a22, g) -> np.ndarray:
    """z after n_gates gates from (y, z) = (0, 1), by repeated squaring of the affine map."""

    def compose(m2, m1):  # map m2 after map m1
        p11, p12, p21, p22, q1, q2 = m2
        r11, r12, r21, r22, u1, u2 = m1
        return (p11 * r11 + p12 * r21, p11 * r12 + p12 * r22, p21 * r11 + p22 * r21, p21 * r12 + p22 * r22,
                p11 * u1 + p12 * u2 + q1, p21 * u1 + p22 * u2 + q2)

    result = None
    power = (a11, a12, a21, a22, 0.0 * np.asarray(g), g)
    k = int(n_gates)
    while k:
        if k & 1:
            result = power if result is None else compose(power, result)
        k >>= 1
        if k:
            power = compose(power, power)
    if result is None:
        raise ValueError("n_gates must be positive")
    return result[3] + result[5]


def train_p1(n_gates: int, eps: Any, t1: Any, t2: Any, gate_error: Any, sx_duration: Any) -> np.ndarray:
    """P(1) after `n_gates` >= 1 consecutive sx gates on |0>; the same quantity as
    `forward.amplify_p1` (difference below 1e-12 in the test script).

    With the one-gate map v -> A v + b of `_one_gate` and v0 = (0, 1):

        v_n = A^n v0 + (I - A^n) (I - A)^-1 b,     A^n = alpha_n A - det(A) alpha_{n-1} I,
        alpha_n = (l1^n - l2^n) / (l1 - l2),       l1, l2 the eigenvalues of A (complex in general).

    Where the eigenvalues coincide or A has an eigenvalue 1 (no such case for physical noise
    and theta near pi/2) the whole call falls back to repeated squaring of the affine map.
    """
    n = int(n_gates)
    if n < 1:
        raise ValueError("n_gates must be >= 1")
    a11, a12, a21, a22, g, _, _ = _one_gate(eps, t1, t2, gate_error, sx_duration)
    half_tr = 0.5 * (a11 + a22)
    det = a11 * a22 - a12 * a21
    root = np.sqrt(half_tr * half_tr - det + 0j)
    det_m = (1.0 - a11) * (1.0 - a22) - a12 * a21
    if not (np.all(np.abs(root) > 1e-9) and np.all(np.abs(det_m) > 1e-12)):
        return 0.5 * (1.0 - _train_by_squaring(n, a11, a12, a21, a22, g))
    l1, l2 = half_tr + root, half_tr - root
    l1m, l2m = l1 ** (n - 1), l2 ** (n - 1)
    alpha_n = ((l1m * l1 - l2m * l2) / (2.0 * root)).real
    alpha_m = ((l1m - l2m) / (2.0 * root)).real
    an21 = alpha_n * a21
    an22 = alpha_n * a22 - det * alpha_m
    w1 = a12 * g / det_m
    w2 = (1.0 - a11) * g / det_m
    z = an22 + w2 - an21 * w1 - an22 * w2
    return 0.5 * (1.0 - z)


def ramsey_p1(tau: Any, phi: Any, delta: Any, eps: Any, t1: Any, t2: Any, gate_error: Any, sx_duration: Any) -> np.ndarray:
    """P(1) after sx, delay tau, rz(phi), sx on |0> with no excited neighbour; the same quantity
    as `forward.ramsey_p1` without its neighbour arguments, written out for one qubit.

    After the first gate (y, z) = A (0, 1) + (0, g). The delay multiplies the coherence x + i y
    by c_tau exp(i (phi + delta tau)) and relaxes z; the second gate maps (y, z) once more.
    """
    _, a12, a21, a22, g, _, _ = _one_gate(eps, t1, t2, gate_error, sx_duration)
    g_tau, c_tau = forward.relaxation_factors(t1, t2, tau)
    y = a12 * c_tau * np.cos(np.asarray(delta, dtype=float) * np.asarray(tau, dtype=float) + phi)
    z = (1.0 - g_tau) * (a22 + g) + g_tau
    return 0.5 * (1.0 - (a21 * y + a22 * z + g))


class PatchwideProbe:
    name = NAME

    def __init__(self) -> None:
        self._plans: dict[int, tuple] = {}

    # --- specs -----------------------------------------------------------------------------
    @staticmethod
    def _tau_range(timing: DeviceTiming) -> tuple[int, int]:
        step = TAU_GRID_DT * timing.dt
        lo = math.ceil(TAU_LO_S / step - 1e-9)
        hi = math.floor(TAU_HI_S / step + 1e-9)
        if hi < lo:
            raise ValueError("dt too coarse for the Ramsey delay range")
        return lo, hi

    @staticmethod
    def _neighbour_groups(patch: Patch, cal: PublicCalibration) -> list[list[int]]:
        """Neighbours split into groups of at most MAX_RAMSEY mutually uncoupled qubits."""
        edges = _edge_set(cal)
        groups: list[list[int]] = []
        for j in patch.neighbours:
            for g in groups:
                if len(g) < MAX_RAMSEY and not any((min(j, c), max(j, c)) in edges for c in g):
                    g.append(j)
                    break
            else:
                groups.append([j])
        return groups

    def sample(self, patch: Patch, drbg: Drbg, cal: PublicCalibration) -> ProbeSpec:
        t, nb = patch.target, list(patch.neighbours)
        role = drbg.child("role")
        strong_train = False
        if not nb:
            # Target alone: Ramsey (delta strong) or a long train (eps strong).
            ramsey, strong_train = ([t], False) if role.randbelow(2) else ([], True)
        elif len(nb) == 1:
            # One neighbour: the target or the neighbour runs Ramsey, the other a short train.
            ramsey = [t] if role.randbelow(2) else [nb[0]]
        else:
            # Two or more neighbours: a non-empty subset of the first group of uncoupled
            # neighbours runs Ramsey; the target and all other neighbours run short trains.
            group = self._neighbour_groups(patch, cal)[0]
            k = 1 + role.randbelow(2 ** len(group) - 1)
            ramsey = [q for i, q in enumerate(group) if (k >> i) & 1]
        ramsey.sort()
        lo, hi = self._tau_range(cal.timing)
        tau_dt = TAU_GRID_DT * (lo + drbg.child("tau").randbelow(hi - lo + 1)) if ramsey else 0
        phis = [2.0 * math.pi * drbg.child(f"phi/{j}").randbelow(PHI_STEPS) / PHI_STEPS for j in ramsey]
        train = [q for q in base.patch_qubits(patch) if q not in ramsey]
        strong_eps = train if strong_train else []
        train_n = [
            _odd_between(drbg.child(f"n/{q}"), N_STRONG_LO, N_STRONG_HI)
            if q in strong_eps
            else _odd_between(drbg.child(f"n/{q}"), N_WEAK_LO, N_WEAK_HI)
            for q in train
        ]
        return base.make_spec(self.name, patch, _settings(tau_dt, ramsey, phis, train, train_n, sorted(strong_eps), base.nn_pairs(patch, cal)))

    def enrollment_specs(self, patch: Patch, profile: str, cal: PublicCalibration) -> list[ProbeSpec]:
        qubits = base.patch_qubits(patch)
        nn = base.nn_pairs(patch, cal)
        specs: list[ProbeSpec] = []
        # sx trains of equal length on every qubit of the patch; the strong place rotates over
        # the qubits so that each eps has probes in which it is the only strong parameter.
        k = 0
        for _ in range(ENROLL_TRAIN_REPEATS):
            for n in ENROLL_TRAIN_NS:
                owner = qubits[k % len(qubits)]
                specs.append(base.make_spec(self.name, patch, _settings(0, [], [], qubits, [n] * len(qubits), [owner], nn)))
                k += 1
        # Ramsey on the target alone, then on the neighbours, two at a time when they are not
        # coupled to each other. The strong place alternates so that each owner has all phases.
        taus = list(dict.fromkeys(snap_tau(s, cal.timing) for s in ENROLL_TAUS_S))
        for g in [[patch.target], *self._neighbour_groups(patch, cal)]:
            for i_phi, phi in enumerate(ENROLL_PHIS):
                for i_tau, tau_dt in enumerate(taus):
                    owner = g[(i_phi + i_tau) % len(g)]
                    specs.append(base.make_spec(self.name, patch, _settings(tau_dt, g, [phi] * len(g), [], [], [], nn, [owner])))
        return specs

    @staticmethod
    def _parse(spec: ProbeSpec):
        s = spec.settings
        tau_dt = int(s.get("tau_dt", 0))
        ramsey = [int(q) for q in s.get("ramsey", [])]
        phis = [float(p) for p in s.get("phis", [])]
        train = [int(q) for q in s.get("train", [])]
        train_n = [int(n) for n in s.get("train_n", [])]
        strong_eps = [int(q) for q in s.get("strong_eps", [])]
        strong_delta = [int(q) for q in s.get("strong_delta", ramsey)]
        nn = {(min(int(a), int(b)), max(int(a), int(b))) for a, b in s.get("nn_pairs", [])}
        if len(phis) != len(ramsey) or any(q not in spec.qubits for q in ramsey):
            raise ValueError("ramsey must list patch qubits with one phi each")
        if spec.target in ramsey:
            if len(ramsey) != 1:
                raise ValueError("the target can only be the single Ramsey qubit (it is coupled to all neighbours)")
        elif len(ramsey) > MAX_RAMSEY or (len(ramsey) == 2 and (min(ramsey), max(ramsey)) in nn):
            raise ValueError("Ramsey qubits must be at most two neighbours that are not coupled to each other")
        if len(train) != len(train_n) or any(q not in spec.qubits for q in train):
            raise ValueError("train must list patch qubits with one sx count each")
        active = ramsey + train
        if len(set(active)) != len(active):
            raise ValueError("a qubit is a Ramsey qubit or a train qubit, and listed once")
        if any(n < 1 or n % 2 == 0 for n in train_n):
            raise ValueError("train_n must be odd and positive")
        if tau_dt < 0 or (not ramsey and tau_dt):
            raise ValueError("tau_dt must be >= 0, and 0 without Ramsey qubits")
        if any(q not in train for q in strong_eps) or any(q not in ramsey for q in strong_delta):
            raise ValueError("strong_eps must list train qubits and strong_delta Ramsey qubits")
        if len(strong_eps) + len(strong_delta) > MAX_STRONG:
            raise ValueError("at most two strong parameters")
        return tau_dt, ramsey, phis, train, train_n, strong_eps, strong_delta

    # --- circuit ---------------------------------------------------------------------------
    def build(self, spec: ProbeSpec, timing: DeviceTiming) -> PatchProgram:
        base.check_spec(spec, self.name)
        tau_dt, ramsey, phis, train, train_n, _, _ = self._parse(spec)
        n_max = max(train_n, default=0)
        moments: list[tuple[Op, ...]] = []
        if ramsey:
            moments.append(tuple(Op("sx", (j,)) for j in ramsey))
            if tau_dt > 0:
                moments.append(tuple(Op("delay", (q,), tau_dt) for q in spec.qubits))
            moments.append(tuple(Op("rz", (j,), phi) for j, phi in zip(ramsey, phis)))
            moments.append(tuple(Op("sx", (j,)) for j in ramsey))
        # Train moment k of n_max: a train of N gates takes part in the last N moments. Qubits
        # without an op in a moment get an explicit delay of one sx from emit_program.
        for k in range(n_max):
            moments.append(tuple(Op("sx", (q,)) for q, n in zip(train, train_n) if n >= n_max - k))
        return PatchProgram(qubits=tuple(spec.qubits), moments=tuple(moments))

    # --- statistics ------------------------------------------------------------------------
    def _active(self, spec: ProbeSpec) -> list[tuple[int, str]]:
        """(qubit, role) of every active qubit in the order of spec.qubits; role "r" or "a"."""
        _, ramsey, _, train, _, _, _ = self._parse(spec)
        return [(q, "r" if q in ramsey else "a") for q in spec.qubits if q in ramsey or q in train]

    def reduce(self, spec: ProbeSpec, counts: Mapping[str, int]) -> list[Statistic]:
        base.check_counts(spec, counts)
        n = base.total_shots(counts)
        return [Statistic(f"{role}:{q}", base.count_ones(counts, spec.qubits.index(q)), n) for q, role in self._active(spec)]

    def strong_params(self, spec: ProbeSpec) -> tuple[str, ...]:
        _, _, _, _, _, strong_eps, strong_delta = self._parse(spec)
        return tuple([pname("delta", j) for j in strong_delta] + [pname("eps", q) for q in strong_eps])

    def _rocs(self, spec: ProbeSpec, q: int) -> list[str]:
        """roc parameters of the measured coupled pairs that contain q."""
        if q == spec.target:
            return [pname("roc", q, j) for j in spec.neighbours]
        names = [pname("roc", spec.target, q)]
        for a, b in spec.settings.get("nn_pairs", []):
            if q in (int(a), int(b)):
                names.append(pname("roc", int(a), int(b)))
        return names

    def weak_params(self, spec: ProbeSpec) -> tuple[str, ...]:
        strong = set(self.strong_params(spec))
        active = self._active(spec)
        names = [pname(k, q) for q, _ in active for k in ("t1", "t2", "e0", "e1", "sxerr")]
        names += [pname("delta", q) for q, role in active if role == "r"]
        names += [pname("eps", q) for q, _ in active]
        names += [r for q, _ in active for r in self._rocs(spec, q)]
        return tuple(n for n in base.dedupe(names) if n not in strong)

    def predict(self, spec: ProbeSpec, params: Mapping[str, Any], timing: DeviceTiming) -> list[np.ndarray]:
        return [np.clip(p, 0.0, 1.0) for p in self.predict_unclipped(spec, params, timing)]

    def _plan(self, spec: ProbeSpec):
        """Per active qubit: (role, qubit, phi or N, parameter names). Kept per spec object and
        rebuilt when the settings differ from the ones it was built from."""
        key = id(spec)
        hit = self._plans.get(key)
        if hit is not None and hit[0] is spec and hit[1] == spec.settings and hit[2] == spec.qubits:
            return hit[3], hit[4]
        base.check_spec(spec, self.name)
        tau_dt, ramsey, phis, train, train_n, _, _ = self._parse(spec)
        setting = {**dict(zip(ramsey, phis)), **dict(zip(train, train_n))}
        wait_gates = max(train_n, default=0)  # sx durations a Ramsey qubit idles before readout
        rows = []
        for q, role in self._active(spec):
            names = tuple(pname(k, q) for k in ("delta", "eps", "t1", "t2", "sxerr", "e0", "e1"))
            rows.append((role, setting[q], names, tuple(self._rocs(spec, q))))
        if len(self._plans) >= _MEMO_MAX:
            self._plans.clear()
        self._plans[key] = (spec, {k: (list(v) if isinstance(v, list) else v) for k, v in spec.settings.items()}, list(spec.qubits), (tau_dt, wait_gates), rows)
        return (tau_dt, wait_gates), rows

    def predict_unclipped(self, spec: ProbeSpec, params: Mapping[str, Any], timing: DeviceTiming) -> list[np.ndarray]:
        """Model probabilities before the final clip to [0, 1]."""
        if spec.family != self.name:
            raise ValueError(f"spec of family {spec.family!r} given to {self.name!r}")
        (tau_dt, wait_gates), rows = self._plan(spec)
        sx_s = timing.sx_dt * timing.dt
        tau = tau_dt * timing.dt
        wait = wait_gates * sx_s
        out = []
        for role, setting, (n_delta, n_eps, n_t1, n_t2, n_err, n_e0, n_e1), rocs in rows:
            eps, t1, t2, err = get_param(params, n_eps), params[n_t1], params[n_t2], params[n_err]
            if role == "r":
                p1 = ramsey_p1(tau, setting, get_param(params, n_delta), eps, t1, t2, err, sx_s)
                if wait_gates:
                    # idle after the closing sx: only relaxation changes P1, P1 -> P1 exp(-wait / T1)
                    p1 = p1 * np.exp(-wait * forward.decay_rate(t1))
            else:
                p1 = train_p1(setting, eps, t1, t2, err, sx_s)
            out.append(flip_marginal(p1, params[n_e0], params[n_e1], [get_param(params, r) for r in rocs]))
        return out


FAMILY = PatchwideProbe()


def make_family() -> PatchwideProbe:
    return FAMILY
