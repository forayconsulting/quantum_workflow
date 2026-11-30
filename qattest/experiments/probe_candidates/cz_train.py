"""CZ copy train: two Ramsey segments on the patch target, joined by a cz that copies the result
of the first segment onto a neighbour.

Circuit on an edge (a, b) of the patch (a: Ramsey qubit, the target; b: copy qubit, a neighbour).
All other patch qubits stay in |0> and are only measured:

    sx(a) - delay tau1 - rz(a, phi1) - [sx(a), sx(b)] - cz(a, b) - [sx(a), sx(b)] - delay tau2
          - rz(a, phi2) - sx(a) - measure

The block [sx, sx] cz [sx, sx] closes the first Ramsey segment on a, writes the complement of
its result into b and opens the second segment on a. During the second delay b is in |0> or |1>
depending on the first result, so a idles next to a spectator whose state differs from shot to
shot, and the shot records which state it was. One circuit therefore gives the detuning fringe
at two delays and the fringe shifted by ZZ at one delay.

What this family does not do, and why (device physics of docs/PROTOCOL.md section 3):
* One cz per circuit. ZZ and detuning act only while both qubits idle in an explicit delay, and
  a cz commutes with both, so more cz gates on the same edge add gate noise and no phase.
* No echo pulse. After the copy an x on b would mix b's coherences into its populations at
  first order in the over-rotation and bring in delta:b; an echo on a alone removes delta and
  zz together.
* Neighbours other than b are not excited: each excited one adds its zz to the strong
  parameters, and the evidence code takes at most 2 per probe.

With `b = None` the probe is a plain Ramsey on `a` (sx - delay tau1 - rz(phi1) - sx); it is
used on patches where no edge has a usable cz.

Settings
* `a`: Ramsey qubit (the patch target); `b`: copy qubit (a neighbour) or None.
* `tau1_dt`, `tau2_dt`: delays in dt; `phi1`, `phi2`: rz angles (rad).
* `sx_s`: [duration of sx on a, duration of sx on b] in seconds.
* `cz`: [first qubit, second qubit, duration in s, reported error] of the cz used.
* `t1`, `t2`, `sxerr`: [value for a, value for b] from the public calibration the spec was
  created with.
`sx_s` and `cz` are public gate properties of the backend (see `public_gates`); they are not in
`PublicCalibration`, so they are copied into the spec when it is created. t1, t2 and sxerr are
copied as well and are not parameters of `predict` (see Limits).

Statistics (with b): "b1": shots with b = 1, out of all shots; "a1|b0": shots with a = 1 out of
the shots with b = 0; "a1|b1": shots with a = 1 out of the shots with b = 1. The product of the
three binomials is the multinomial likelihood of the four outcomes of (a, b), so no shot is
counted twice. Without b: "a1".

Strong parameters: `delta:a` and `zz:a-b` (without b: `delta:a`). To first order
  b1     ~ 1/2 [1 + cos(phi1 + delta tau1)]         (first segment, b still in |0>)
  a1|b0  ~ fringe of phi2 + delta tau2              (b stayed in |0>)
  a1|b1  ~ fringe of phi2 + (delta + zz) tau2       (b in |1>, minus what T1 of b removes)
`predict` follows docs/PROTOCOL.md section 3 step by step in Pauli components of the two qubits:
over-rotation after sx, depolarising error then relaxation after each gate, delays cut into
equal slices of at most 200 ns with relaxation, rz(delta d) and then the phase exp(i zz d) on
|11> in every slice (the n-slice product is summed in closed form).

Sampled settings: tau1, tau2 uniform on the 16 dt grid in [TAU_LO_S, TAU_HI_S]; phi1 in
{0, pi/2, pi, 3pi/2}; phi2 in {0, pi}. The copy qubit is fixed per patch (`copy_edge`).

Limits
* The cz error and the per-qubit sx duration are read from the fake backend named by
  `PublicCalibration.backend`. For a backend without such a table only the plain Ramsey on the
  target is produced.
* The depolarising part of the cz and sx errors is derived from the t1/t2 values in the spec, as
  the built-in model does for sx from its parameters; the simulated device derives it from the
  snapshot values. The two agree while the public t1/t2 equal the snapshot.
* t1, t2 and sxerr of a and b are fixed numbers taken from the public calibration at the time
  the spec is created; the evidence does not integrate over their uncertainty and the enrolled
  t1/t2 estimates are not used. Reason: with them as weak parameters the "population"
  hypothesis had 7 to 9 jointly marginalised parameters on a 300 000 cell grid per patch and
  one evidence evaluation took more than 8 minutes (measured). A probe is therefore only as
  good as the public t1/t2 at challenge time; an error of those values is model error that
  the calibrated `discrepancy` has to cover.
* Every probe of a patch uses the same edge, so of the target's ZZ rates only one is probed.
* "a1|b0" or "a1|b1" has few shots when b is almost always 1 or 0; a statistic with n = 0 is
  returned as (0, 0).
"""
from __future__ import annotations

import math
from collections.abc import Mapping
from functools import cache
from typing import Any

import numpy as np

from qattest.drbg import Drbg
from qattest.interfaces import Statistic
from qattest.model import forward
from qattest.model.params import get_param
from qattest.model.readout import flip_marginal
from qattest.probes import base
from qattest.probes.ramsey import TAU_GRID_DT, snap_tau
from qattest.program import Op, PatchProgram
from qattest.types import DeviceTiming, Patch, ProbeSpec, PublicCalibration, pname

# Public-kind values copied from the calibration into the spec, per qubit of (a, b).
FIXED_KINDS = ("t1", "t2", "sxerr")
SLICE_S = 200e-9  # longest delay slice of the device physics (PROTOCOL.md section 3)
CZ_ERROR_MAX = 0.03  # edges with a larger reported cz error are not used
# Sampled delays: multiples of TAU_GRID_DT dt between these limits (seconds).
TAU_LO_S = 10e-6
TAU_HI_S = 20e-6
# Sampled phases (rad). phi1 = 0 or pi and phi2 = 0 or pi put a device without hidden parameters
# near a deterministic outcome; phi1 = +-pi/2 makes "b1" depend on the sign of delta.
PHI1_CHOICES = (0.0, 0.5 * math.pi, math.pi, 1.5 * math.pi)
PHI2_CHOICES = (0.0, math.pi)
# Enrollment settings of the copy circuit: (tau1 s, tau2 s, phi1, phi2).
ENROLL_COPY = (
    (3.9e-6, 9.2e-6, 0.0, 0.5 * math.pi),
    (6.1e-6, 13.6e-6, 0.5 * math.pi, 0.0),
    (13.6e-6, 6.1e-6, 0.0, 0.0),
    (20e-6, 20e-6, 0.5 * math.pi, 0.5 * math.pi),
)


# --- public gate properties -----------------------------------------------------------------------
@cache
def public_gates(backend: str) -> dict[str, dict]:
    """{"cz": {(q0, q1): (duration s, error)}, "sx": {q: duration s}} of a fake backend.

    Read from `qiskit_ibm_runtime.fake_provider` (the published snapshot). Returns empty tables
    when the name is not a fake backend or the backend has no cz.
    """
    out: dict[str, dict] = {"cz": {}, "sx": {}}
    try:
        from qiskit_ibm_runtime import fake_provider
    except ImportError:
        return out
    # Device names may carry a provider prefix and a device suffix ("sim:fake_torino#0?lam=1").
    stem = backend.strip().lower().split(":")[-1].split("#")[0].split("?")[0]
    key = stem.replace("-", "_").removeprefix("fake").lstrip("_").replace("_", "")
    cls = None
    for attr in dir(fake_provider):
        if attr.startswith("Fake") and attr[4:].removesuffix("V2").lower() == key:
            cls = getattr(fake_provider, attr)
            break
    if cls is None:
        return out
    target = cls().target
    names = target.operation_names
    if "sx" in names:
        for qubits, ip in target["sx"].items():
            if qubits is not None and ip is not None and ip.duration:
                out["sx"][int(qubits[0])] = float(ip.duration)
    if "cz" in names:
        for qubits, ip in target["cz"].items():
            if qubits is not None and ip is not None and ip.duration and ip.error is not None:
                out["cz"][(int(qubits[0]), int(qubits[1]))] = (float(ip.duration), float(ip.error))
    return out


def _cz_entry(cal: PublicCalibration, a: int, b: int) -> list | None:
    """[q0, q1, duration, error] of a usable cz between a and b, or None."""
    table = public_gates(cal.backend)["cz"]
    for pair in ((a, b), (b, a)):
        if pair in table and table[pair][1] <= CZ_ERROR_MAX:
            return [pair[0], pair[1], table[pair][0], table[pair][1]]
    return None


def _sx_s(cal: PublicCalibration, q: int) -> float:
    return float(public_gates(cal.backend)["sx"].get(q, cal.timing.sx_dt * cal.timing.dt))


def _tau_range(timing: DeviceTiming) -> tuple[int, int]:
    """(lo, hi): sampled delays are TAU_GRID_DT * k dt for lo <= k <= hi."""
    step = TAU_GRID_DT * timing.dt
    lo, hi = math.ceil(TAU_LO_S / step - 1e-9), math.floor(TAU_HI_S / step + 1e-9)
    if hi < lo:
        raise ValueError("dt too coarse for the delay range")
    return lo, hi


def copy_edge(patch: Patch, cal: PublicCalibration) -> tuple[int, list] | None:
    """(b, cz entry): the neighbour of the target with the smallest reported cz error (lowest
    index on a tie), or None when no edge of the patch has a usable cz.

    The copy qubit is a fixed function of the patch, not of the nonce: every probe of this family
    on a patch then has the same two strong parameters (delta of the target, zz of that edge),
    so the evidence integral of the patch stays a two-dimensional table.
    """
    best = None
    for j in sorted(patch.neighbours):
        entry = _cz_entry(cal, patch.target, j)
        if entry is not None and (best is None or entry[3] < best[1][3]):
            best = (j, entry)
    return best


# --- model pieces ---------------------------------------------------------------------------------


def cz_depolarizing_probability(error: Any, ga: Any, ca: Any, gb: Any, cb: Any) -> np.ndarray:
    """Two-qubit depolarising probability of a cz with reported `error`.

    Same formula and clipping as qiskit_aer's device noise model: with F the average fidelity
    of the relaxation of both qubits over the gate, p = 4 (e - (1 - F)) / (4 F - 1), e clipped
    to 4/5, p clipped to 16/15, and p = 0 when e <= 1 - F.
    """
    tr = (2.0 + 2.0 * ca - ga) * (2.0 + 2.0 * cb - gb)
    fid = (tr / 4.0 + 1.0) / 5.0
    e = np.minimum(np.asarray(error, dtype=float), 0.8)
    den = 4.0 * fid - 1.0
    p = np.where(den > 0, 4.0 * (e - (1.0 - fid)) / np.where(den > 0, den, 1.0), 16.0 / 15.0)
    return np.clip(np.where(e > 1.0 - fid, p, 0.0), 0.0, 16.0 / 15.0)


def _delay_kernel(zz: Any, seconds: float, t1_b: Any) -> tuple[np.ndarray, np.ndarray]:
    """(stay, kappa) for a delay during which b relaxes next to a.

    The delay is cut into n equal slices of at most SLICE_S; in every slice b relaxes first
    (probability g) and then a's coherence gets the phase exp(i zz d) if b is still in |1>.
    `stay` = (1 - g)^n is the probability that b is still in |1> at the end; the coherence of a
    in that case carries exp(i zz seconds) (not included here). `kappa` is the factor by which
    the coherence that a had next to b = 1 enters the b = 0 state:
    kappa = g sum_{m=0}^{n-1} ((1 - g) exp(i zz d))^m. Neither includes a's own decay or detuning.
    """
    zz = np.asarray(zz, dtype=float)
    if seconds <= 0:
        return np.ones(np.shape(t1_b)), np.zeros(zz.shape, dtype=complex)
    n = max(1, math.ceil(seconds / SLICE_S - 1e-9))
    d = seconds / n
    rate = forward.decay_rate(t1_b)
    g = -np.expm1(-d * rate)
    stay = np.exp(-seconds * rate)
    den = 1.0 - (1.0 - g) * np.exp(1j * zz * d)
    small = np.abs(den) < 1e-14
    series = np.where(small, n, (1.0 - stay * np.exp(1j * zz * seconds)) / np.where(small, 1.0, den))
    return stay, g * series


def _readout(p00, p01, p10, p11, e0a, e1a, e0b, e1b, roc_ab, flips_a):
    """Read-out probabilities (p00, p01, p10, p11), index = (b, a): independent flips, the
    double flip of the pair (a, b), and single flips of a that come from its double flips with
    other measured qubits (`flips_a`: their roc values)."""
    p00, p01 = (1.0 - e0a) * p00 + e1a * p01, e0a * p00 + (1.0 - e1a) * p01
    p10, p11 = (1.0 - e0a) * p10 + e1a * p11, e0a * p10 + (1.0 - e1a) * p11
    p00, p10 = (1.0 - e0b) * p00 + e1b * p10, e0b * p00 + (1.0 - e1b) * p10
    p01, p11 = (1.0 - e0b) * p01 + e1b * p11, e0b * p01 + (1.0 - e1b) * p11
    r = roc_ab
    p00, p01, p10, p11 = p00 + r * (p11 - p00), p01 + r * (p10 - p01), p10 + r * (p01 - p10), p11 + r * (p00 - p11)
    for r in flips_a:
        p00, p01, p10, p11 = p00 + r * (p01 - p00), p01 + r * (p00 - p01), p10 + r * (p11 - p10), p11 + r * (p10 - p11)
    return p00, p01, p10, p11


def _ratio(num: np.ndarray, den: np.ndarray) -> np.ndarray:
    ok = den > 1e-300
    return np.where(ok, num / np.where(ok, den, 1.0), 0.5)


# --- the family -----------------------------------------------------------------------------------
class CzTrainProbe:
    name = "cz_train"

    # --- specs -----------------------------------------------------------------------------
    @staticmethod
    def _spec(patch: Patch, cal: PublicCalibration, a: int, b: int | None, tau1: int, tau2: int, phi1: float, phi2: float, cz=None) -> ProbeSpec:
        qs = [a] if b is None else [a, b]
        s: dict[str, Any] = {"a": a, "b": b, "tau1_dt": tau1, "tau2_dt": tau2 if b is not None else 0, "phi1": phi1,
                             "phi2": phi2 if b is not None else 0.0, "sx_s": [_sx_s(cal, q) for q in qs]}
        for kind in FIXED_KINDS:
            s[kind] = [float(cal.values[pname(kind, q)]) for q in qs]
        if b is not None:
            s["cz"] = list(cz)
        return base.make_spec(CzTrainProbe.name, patch, s)

    def sample(self, patch: Patch, drbg: Drbg, cal: PublicCalibration) -> ProbeSpec:
        lo, hi = _tau_range(cal.timing)
        tau1 = TAU_GRID_DT * (lo + drbg.randbelow(hi - lo + 1))
        tau2 = TAU_GRID_DT * (lo + drbg.randbelow(hi - lo + 1))
        phi1 = PHI1_CHOICES[drbg.randbelow(len(PHI1_CHOICES))]
        phi2 = PHI2_CHOICES[drbg.randbelow(len(PHI2_CHOICES))]
        edge = copy_edge(patch, cal)
        if edge is None:
            return self._spec(patch, cal, patch.target, None, tau1, 0, phi1, 0.0)
        return self._spec(patch, cal, patch.target, edge[0], tau1, tau2, phi1, phi2, edge[1])

    def settings_count(self, patch: Patch, cal: PublicCalibration) -> int:
        """Number of equally likely settings `sample` can return."""
        lo, hi = _tau_range(cal.timing)
        n_tau, n1, n2 = hi - lo + 1, len(PHI1_CHOICES), len(PHI2_CHOICES)
        return (n_tau**2) * n1 * n2 if copy_edge(patch, cal) is not None else n_tau * n1

    def enrollment_specs(self, patch: Patch, profile: str, cal: PublicCalibration) -> list[ProbeSpec]:
        edge = copy_edge(patch, cal)
        if edge is None:
            return []  # the built-in Ramsey probes already enrol delta of the target
        return [
            self._spec(patch, cal, patch.target, edge[0], snap_tau(t1, cal.timing), snap_tau(t2, cal.timing), phi1, phi2, edge[1])
            for t1, t2, phi1, phi2 in ENROLL_COPY
        ]

    @staticmethod
    def _settings(spec: ProbeSpec) -> dict[str, Any]:
        s = spec.settings
        a = int(s["a"])
        b = None if s.get("b") is None else int(s["b"])
        if a != spec.target:
            raise ValueError("a must be the patch target")
        if b is not None and b not in spec.neighbours:
            raise ValueError("b must be a neighbour of the patch target or None")
        tau1, tau2 = int(s["tau1_dt"]), int(s.get("tau2_dt", 0))
        if tau1 < 0 or tau2 < 0:
            raise ValueError("delays must be >= 0")
        sx_s = [float(v) for v in s["sx_s"]]
        cz = None
        if b is not None:
            q0, q1, dur, err = s["cz"]
            if {int(q0), int(q1)} != {a, b}:
                raise ValueError("cz entry does not belong to the edge (a, b)")
            cz = (int(q0), int(q1), float(dur), float(err))
        out = {"a": a, "b": b, "tau1": tau1, "tau2": tau2, "phi1": float(s["phi1"]), "phi2": float(s.get("phi2", 0.0)), "sx_s": sx_s, "cz": cz}
        for kind in FIXED_KINDS:
            out[kind] = [float(v) for v in s[kind]]
            if len(out[kind]) != len(sx_s):
                raise ValueError(f"{kind} must list one value per qubit of (a, b)")
        return out

    # --- circuit ---------------------------------------------------------------------------
    def build(self, spec: ProbeSpec, timing: DeviceTiming) -> PatchProgram:
        base.check_spec(spec, self.name)
        s = self._settings(spec)
        a, b = s["a"], s["b"]
        everyone = lambda dt: tuple(Op("delay", (q,), dt) for q in spec.qubits)
        moments: list[tuple[Op, ...]] = [(Op("sx", (a,)),), everyone(s["tau1"]), (Op("rz", (a,), s["phi1"]),)]
        if b is None:
            moments.append((Op("sx", (a,)),))
        else:
            both = (Op("sx", (a,)), Op("sx", (b,)))
            moments += [both, (Op("cz", (s["cz"][0], s["cz"][1])),), both, everyone(s["tau2"]), (Op("rz", (a,), s["phi2"]),), (Op("sx", (a,)),)]
        return PatchProgram(qubits=tuple(spec.qubits), moments=tuple(moments))

    # --- statistics ------------------------------------------------------------------------
    def reduce(self, spec: ProbeSpec, counts: Mapping[str, int]) -> list[Statistic]:
        s = self._settings(spec)
        base.check_counts(spec, counts)
        ia = spec.qubits.index(s["a"])
        if s["b"] is None:
            return [Statistic("a1", base.count_ones(counts, ia), base.total_shots(counts))]
        ib = spec.qubits.index(s["b"])
        n = [[0, 0], [0, 0]]  # n[b][a]
        for bits, c in counts.items():
            n[base.bit_of(bits, ib)][base.bit_of(bits, ia)] += c
        return [
            Statistic("b1", n[1][0] + n[1][1], n[0][0] + n[0][1] + n[1][0] + n[1][1]),
            Statistic("a1|b0", n[0][1], n[0][0] + n[0][1]),
            Statistic("a1|b1", n[1][1], n[1][0] + n[1][1]),
        ]

    def strong_params(self, spec: ProbeSpec) -> tuple[str, ...]:
        s = self._settings(spec)
        if s["b"] is None:
            return (pname("delta", s["a"]),)
        return (pname("delta", s["a"]), pname("zz", s["a"], s["b"]))

    @staticmethod
    def _roc_others(spec: ProbeSpec, b: int | None) -> list[str]:
        """roc of the measured pairs (target, j) with j other than b. A double flip of such a
        pair flips a; b is in no measured pair other than (a, b)."""
        return [pname("roc", spec.target, j) for j in spec.neighbours if j != b]

    def weak_params(self, spec: ProbeSpec) -> tuple[str, ...]:
        s = self._settings(spec)
        a, b = s["a"], s["b"]
        names = [pname(k, a) for k in ("e0", "e1")]
        if b is not None:
            names += [pname(k, b) for k in ("e0", "e1")]
        names.append(pname("eps", a))
        if b is not None:
            names += [pname("eps", b), pname("roc", a, b)]
        names += self._roc_others(spec, b)
        return base.dedupe(names)

    def predict(self, spec: ProbeSpec, params: Mapping[str, Any], timing: DeviceTiming) -> list[np.ndarray]:
        return [np.clip(p, 0.0, 1.0) for p in self.predict_unclipped(spec, params, timing)]

    def predict_unclipped(self, spec: ProbeSpec, params: Mapping[str, Any], timing: DeviceTiming) -> list[np.ndarray]:
        """Model probabilities before the final clip to [0, 1]."""
        base.check_spec(spec, self.name)
        s = self._settings(spec)
        a, b = s["a"], s["b"]
        g = lambda kind, *q: get_param(params, pname(kind, *q))
        if b is not None:
            return self._copy_predict(spec, s, params, timing)
        p1 = forward.ramsey_p1(s["tau1"] * timing.dt, s["phi1"], g("delta", a), g("eps", a), s["t1"][0], s["t2"][0], s["sxerr"][0], s["sx_s"][0])
        rocs = [get_param(params, n) for n in self._roc_others(spec, None)]
        return [flip_marginal(p1, g("e0", a), g("e1", a), rocs)]

    def _copy_predict(self, spec: ProbeSpec, s: dict[str, Any], params: Mapping[str, Any], timing: DeviceTiming) -> list[np.ndarray]:
        """Copy circuit in Pauli components.

        Up to the cz the two qubits are in a product state: Bloch vectors (xa, ya, za) and
        (0, yb, zb). The cz maps Pauli products to Pauli products; of the 16 components only
        those with I, Y or Z on b can reach the outcome probabilities, and ten of them are
        non-zero. After the second sx on b only the parts with I or Z on b matter; they are
        written as two unnormalised states of a, one for b = 0 and one for b = 1, each
        (w, x, y, z) with w its probability. The second delay moves weight from the b = 1 state
        to the b = 0 state at the rate 1/T1 of b, with the coherence factors of `_delay_kernel`.
        """
        a, b = s["a"], s["b"]
        g = lambda kind, *q: get_param(params, pname(kind, *q))
        tau1, tau2 = s["tau1"] * timing.dt, s["tau2"] * timing.dt
        delta, zz = g("delta", a), g("zz", a, b)
        (t1a, t1b), (t2a, t2b) = s["t1"], s["t2"]
        noise_a = forward.gate_noise(s["sxerr"][0], t1a, t2a, s["sx_s"][0])
        noise_b = forward.gate_noise(s["sxerr"][1], t1b, t2b, s["sx_s"][1])
        th_a, th_b = 0.5 * np.pi + g("eps", a), 0.5 * np.pi + g("eps", b)
        cos_a, sin_a, cos_b, sin_b = np.cos(th_a), np.sin(th_a), np.cos(th_b), np.sin(th_b)
        sa, ga, ca = noise_a
        sb, gb, _ = noise_b

        # First segment on a (b in |0>), closing sx on a, first sx on b.
        st = forward.apply_noise(forward.apply_rx(forward.ground_state(), th_a), noise_a)
        st = forward.apply_idle(st, t1a, t2a, tau1, delta * tau1 + s["phi1"])
        xa, ya, za = forward.apply_noise(forward.apply_rx(st, th_a), noise_a)
        _, yb, zb = forward.apply_noise(forward.apply_rx(forward.ground_state(), th_b), noise_b)

        # cz, two-qubit depolarising error, relaxation of both qubits over the gate.
        # Rows: Pauli on b (I, Z, Y); entries: Pauli on a in the order (I, X, Y, Z).
        cz_s, cz_err = s["cz"][2], s["cz"][3]
        ga_c, ca_c = forward.relaxation_factors(t1a, t2a, cz_s)
        gb_c, cb_c = forward.relaxation_factors(t1b, t2b, cz_s)
        q = 1.0 - cz_depolarizing_probability(cz_err, ga_c, ca_c, gb_c, cb_c)
        row_i = [1.0, q * zb * xa * ca_c, q * zb * ya * ca_c, (1.0 - ga_c) * q * za + ga_c]
        row_z = [q * zb, q * xa * ca_c, q * ya * ca_c, (1.0 - ga_c) * q * zb * za + ga_c * q * zb]
        row_y = [q * yb * za, (1.0 - ga_c) * q * yb + ga_c * q * yb * za]  # (I, Z); X and Y are 0
        row_z = [(1.0 - gb_c) * z + gb_c * i for z, i in zip(row_z, row_i)]
        row_y = [cb_c * v for v in row_y]

        # Second sx on a (opens the second segment), then second sx on b.
        def sx_on_a(w, x, y, z):
            return w, sa * ca * x, sa * ca * (y * cos_a - z * sin_a), (1.0 - ga) * sa * (y * sin_a + z * cos_a) + ga * w

        row_i = sx_on_a(*row_i)
        row_z = sx_on_a(*row_z)
        row_y = sx_on_a(row_y[0], 0.0, 0.0, row_y[1])
        row_z = [(1.0 - gb) * sb * (y * sin_b + z * cos_b) + gb * i for i, z, y in zip(row_i, row_z, row_y)]
        w0, x0, y0, z0 = (0.5 * (i + z) for i, z in zip(row_i, row_z))  # b = 0
        w1, x1, y1, z1 = (0.5 * (i - z) for i, z in zip(row_i, row_z))  # b = 1

        # Second delay.
        big_ga, big_ca = forward.relaxation_factors(t1a, t2a, tau2)
        stay, kappa = _delay_kernel(zz, tau2, t1b)
        big_gb = 1.0 - stay
        phase = np.exp(1j * (delta * tau2 + s["phi2"]))  # includes rz(phi2)
        y0, y1 = (
            (big_ca * phase * ((x0 + 1j * y0) + kappa * (x1 + 1j * y1))).imag,
            (big_ca * stay * phase * np.exp(1j * zz * tau2) * (x1 + 1j * y1)).imag,
        )
        z0, z1 = (1.0 - big_ga) * (z0 + big_gb * z1) + big_ga * (w0 + big_gb * w1), stay * ((1.0 - big_ga) * z1 + big_ga * w1)
        w0, w1 = w0 + big_gb * w1, stay * w1

        # Last sx on a; b idles (padding delay of one nominal sx length) meanwhile.
        z0 = (1.0 - ga) * sa * (y0 * sin_a + z0 * cos_a) + ga * w0
        z1 = (1.0 - ga) * sa * (y1 * sin_a + z1 * cos_a) + ga * w1
        g_pad = forward.relaxation_factors(t1b, t2b, timing.sx_dt * timing.dt)[0]
        w0, z0, w1, z1 = w0 + g_pad * w1, z0 + g_pad * z1, (1.0 - g_pad) * w1, (1.0 - g_pad) * z1

        p00, p01, p10, p11 = _readout(
            0.5 * (w0 + z0), 0.5 * (w0 - z0), 0.5 * (w1 + z1), 0.5 * (w1 - z1),
            g("e0", a), g("e1", a), g("e0", b), g("e1", b), g("roc", a, b),
            [get_param(params, n) for n in self._roc_others(spec, b)],
        )
        pb1 = p10 + p11
        return [pb1, _ratio(p01, p00 + p01), _ratio(p11, pb1)]


FAMILY = CzTrainProbe()


def make_family() -> CzTrainProbe:
    return FAMILY
