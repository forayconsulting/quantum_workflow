"""Single-qubit Bloch-vector forward model for the probe sequences.

Conventions
-----------
* Times and durations are seconds, angular rates are rad/s, angles are rad.
* A qubit state is a Bloch vector (x, y, z) with z = +1 for |0>; P(1) = (1 - z) / 2.
* rz(lam) = exp(-i lam Z / 2) multiplies the coherence x + i*y by exp(+i lam); idle detuning
  `delta` over a time D is rz(delta * D); a neighbour in |1> under the ZZ phase exp(i zz D) on
  |11> acts on this qubit as rz(zz * D).
* rx(theta) = exp(-i theta X / 2); sx is rx(pi/2) up to a global phase.
* Noise attached to a gate follows Aer's `NoiseModel.from_backend`: after the ideal gate (and the
  hidden over-rotation) a depolarising channel rho -> (1-p) rho + p I/2, then thermal relaxation
  to |0> for the gate duration with T2 truncated to 2*T1. The depolarising probability p is the
  one that makes the average gate infidelity of (depolarising, then relaxation) equal to the
  reported gate error; it is 0 when relaxation alone already exceeds the reported error.
* Every argument may be a float or a numpy array; all functions broadcast.
* Domain: T1 and T2 are positive (seconds, inf allowed). A value at or below `T_FLOOR_S`,
  including 0 and negative values that a caller's grid or finite-difference step may produce, is
  evaluated at `T_FLOOR_S`, i.e. as complete relaxation within any gate. NaN stays NaN.

The functions return probabilities *before* readout errors; see `qattest.model.readout`.
"""
from __future__ import annotations

from typing import Any

import numpy as np

Bloch = tuple[Any, Any, Any]


def _arr(v: Any) -> np.ndarray:
    return np.asarray(v, dtype=float)


T_FLOOR_S = 1e-12  # smallest T1/T2 the model evaluates; smaller (or negative) values are raised to it


def decay_rate(t: Any) -> np.ndarray:
    """1/t in 1/s; an infinite time gives rate 0, t <= T_FLOOR_S gives 1/T_FLOOR_S."""
    return 1.0 / np.maximum(_arr(t), T_FLOOR_S)


def effective_t2(t1: Any, t2: Any) -> np.ndarray:
    """T2 truncated to 2*T1 (seconds), as Aer does for physicality."""
    return np.minimum(_arr(t2), 2.0 * np.maximum(_arr(t1), T_FLOOR_S))


def relaxation_factors(t1: Any, t2: Any, duration: Any) -> tuple[np.ndarray, np.ndarray]:
    """(g, c) for thermal relaxation over `duration`: z -> (1-g) z + g, coherence -> c * coherence."""
    d = _arr(duration)
    g = -np.expm1(-d * decay_rate(t1))
    c = np.exp(-d * decay_rate(effective_t2(t1, t2)))
    return g, c


def relaxation_infidelity(g: Any, c: Any) -> np.ndarray:
    """Average gate infidelity of the relaxation channel with factors (g, c)."""
    return (2.0 - 2.0 * _arr(c) + _arr(g)) / 6.0


def depolarizing_probability(gate_error: Any, g: Any, c: Any) -> np.ndarray:
    """Depolarising probability p of a 1-qubit gate with reported error `gate_error`.

    Same formula and clipping as qiskit_aer.noise.device.models._device_depolarizing_error:
    p = 2 (e - r) / (2 (1 - r) - 1) with r the relaxation infidelity, e clipped to 2/3,
    p clipped to [0, 4/3]; p = 0 when e <= r. At complete relaxation (r = 1/2) the denominator
    is 0; a reported error above 1/2 then gives the upper limit 4/3.
    """
    r = relaxation_infidelity(g, c)
    e = np.minimum(_arr(gate_error), 2.0 / 3.0)
    den = 2.0 * (1.0 - r) - 1.0
    p = np.where(den > 0, 2.0 * (e - r) / np.where(den > 0, den, 1.0), 4.0 / 3.0)
    return np.clip(np.where(e > r, p, 0.0), 0.0, 4.0 / 3.0)


def gate_noise(gate_error: Any, t1: Any, t2: Any, duration: Any) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(s, g, c): Bloch scale s = 1 - p of the depolarising part, then relaxation factors (g, c)."""
    g, c = relaxation_factors(t1, t2, duration)
    return 1.0 - depolarizing_probability(gate_error, g, c), g, c


def ground_state() -> Bloch:
    return (np.asarray(0.0), np.asarray(0.0), np.asarray(1.0))


def apply_rx(state: Bloch, theta: Any) -> Bloch:
    x, y, z = state
    ct, st = np.cos(theta), np.sin(theta)
    return (x, y * ct - z * st, y * st + z * ct)


def apply_noise(state: Bloch, noise: tuple[Any, Any, Any]) -> Bloch:
    """Depolarising scale then relaxation; `noise` = (s, g, c) from `gate_noise`."""
    x, y, z = state
    s, g, c = noise
    return (s * c * x, s * c * y, (1.0 - g) * s * z + g)


def apply_idle(state: Bloch, t1: Any, t2: Any, duration: Any, angle: Any = 0.0, kernel: Any = 1.0) -> Bloch:
    """Idle for `duration`: relaxation, z-rotation by `angle`, and an extra complex factor
    `kernel` on the coherence x + i*y (e.g. `zz_kernel`)."""
    x, y, z = state
    g, c = relaxation_factors(t1, t2, duration)
    w = (x + 1j * y) * c * np.exp(1j * _arr(angle)) * kernel
    return (w.real, w.imag, (1.0 - g) * z + g)


def population(state: Bloch) -> np.ndarray:
    """P(1) of a Bloch vector."""
    return 0.5 * (1.0 - state[2])


def _phi1(w: np.ndarray) -> np.ndarray:
    """(1 - exp(-w)) / w for complex w, with the limit 1 - w/2 near 0."""
    small = np.abs(w) < 1e-6
    safe = np.where(small, 1.0, w)
    return np.where(small, 1.0 - 0.5 * w, -np.expm1(-safe) / safe)


def zz_kernel(zz: Any, tau: Any, t1_neighbour: Any) -> np.ndarray:
    """Coherence factor K of a qubit whose neighbour starts the delay in |1>.

    The neighbour decays at rate gamma = 1/T1; while it is excited the qubit acquires phase at
    rate zz. K = E[exp(i zz s)] with s the time the neighbour stays excited, capped at tau:
    K = exp(-(gamma - i zz) tau) + gamma (1 - exp(-(gamma - i zz) tau)) / (gamma - i zz).
    This is the continuous-time result; a simulator that slices the delay differs by about
    gamma * tau * zz * slice / 4 in probability.
    """
    gamma = decay_rate(t1_neighbour)
    tau = _arr(tau)
    w = (gamma - 1j * _arr(zz)) * tau
    return np.exp(-w) + gamma * tau * _phi1(w)


def x_population(eps: Any, t1: Any, t2: Any, gate_error: Any, x_duration: Any) -> np.ndarray:
    """P(1) after one `x` on |0>: rx(pi + 2*eps), depolarising, relaxation over the gate."""
    state = apply_rx(ground_state(), np.pi + 2.0 * _arr(eps))
    return population(apply_noise(state, gate_noise(gate_error, t1, t2, x_duration)))


def ramsey_p1(
    tau: Any,
    phi: Any,
    delta: Any,
    eps: Any,
    t1: Any,
    t2: Any,
    gate_error: Any,
    sx_duration: Any,
    *,
    zz: Any = 0.0,
    neighbour_p1: Any = 0.0,
    neighbour_t1: Any = np.inf,
) -> np.ndarray:
    """P(target = 1) after sx, delay tau, rz(phi), sx, starting from |0>.

    `neighbour_p1` is the excited-state population of the one excited neighbour at the start of
    the delay (0 if none), `zz` its ZZ rate with the target and `neighbour_t1` its T1.
    Ideal limit: 1/2 [1 + cos(phi + delta tau)]; with the neighbour excited the phase is
    phi + (delta + zz) tau.
    """
    noise = gate_noise(gate_error, t1, t2, sx_duration)
    theta = 0.5 * np.pi + _arr(eps)
    state = apply_noise(apply_rx(ground_state(), theta), noise)
    p_n = _arr(neighbour_p1)
    kernel = (1.0 - p_n) + p_n * zz_kernel(zz, tau, neighbour_t1)
    angle = _arr(delta) * _arr(tau) + _arr(phi)
    state = apply_idle(state, t1, t2, tau, angle, kernel)
    state = apply_noise(apply_rx(state, theta), noise)
    return population(state)


def amplify_p1(n_gates: int, eps: Any, t1: Any, t2: Any, gate_error: Any, sx_duration: Any) -> np.ndarray:
    """P(1) after `n_gates` consecutive sx gates on |0>.

    For n_gates = 2n+1 and small noise this is 1/2 + 1/2 (-1)^n D_n sin((2n+1) eps) plus a small
    relaxation offset; here the gate-by-gate recursion is evaluated exactly.
    """
    noise = gate_noise(gate_error, t1, t2, sx_duration)
    theta = 0.5 * np.pi + _arr(eps)
    state = ground_state()
    for _ in range(int(n_gates)):
        state = apply_noise(apply_rx(state, theta), noise)
    return population(state)
