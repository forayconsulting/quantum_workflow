"""Closed-form limits, Aer consistency of the gate-noise derivation, and broadcasting properties."""
from __future__ import annotations

import math

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from qattest.model import forward
from qattest.model.params import (
    default_population,
    get_param,
    ideal_params,
    params_from_public,
    stability,
)
from qattest.model.readout import event_probability, flip_marginal, joint_readout
from qattest.types import Stability

INF = math.inf


def test_ramsey_ideal_limit_and_signs():
    tau = np.linspace(0.5e-6, 20e-6, 7)
    delta, phi, zz = 2 * math.pi * 11e3, 0.7, 2 * math.pi * 9e3
    p = forward.ramsey_p1(tau, phi, delta, 0.0, INF, INF, 0.0, 32e-9)
    assert np.allclose(p, 0.5 * (1 + np.cos(phi + delta * tau)), atol=1e-12)
    # an excited, non-decaying neighbour adds +zz*tau to the phase
    p = forward.ramsey_p1(tau, phi, delta, 0.0, INF, INF, 0.0, 32e-9, zz=zz, neighbour_p1=1.0, neighbour_t1=INF)
    assert np.allclose(p, 0.5 * (1 + np.cos(phi + (delta + zz) * tau)), atol=1e-12)


def test_ramsey_contrast_decays_with_t2():
    tau, t1, t2 = 10e-6, 200e-6, 60e-6
    hi = forward.ramsey_p1(tau, 0.0, 0.0, 0.0, t1, t2, 0.0, 0.0)
    lo = forward.ramsey_p1(tau, math.pi, 0.0, 0.0, t1, t2, 0.0, 0.0)
    assert hi - lo == pytest.approx(math.exp(-tau / t2), abs=1e-12)


def test_zz_kernel_limits():
    assert forward.zz_kernel(0.0, 5e-6, INF) == pytest.approx(1.0)
    assert forward.zz_kernel(0.0, 5e-6, 50e-6) == pytest.approx(1.0)  # no ZZ: decay is invisible
    z, tau = 2 * math.pi * 8e3, 7e-6
    assert forward.zz_kernel(z, tau, INF) == pytest.approx(np.exp(1j * z * tau))
    # neighbour decays almost immediately: almost no phase
    assert abs(forward.zz_kernel(z, tau, 1e-9) - 1.0) < 1e-3
    # numerical integration of E[exp(i z min(s, tau))], s ~ Exp(1/T1)
    t1 = 40e-6
    s = np.linspace(0.0, tau, 200001)
    f = np.exp(-s / t1) / t1 * np.exp(1j * z * s)
    integral = np.sum(0.5 * (f[1:] + f[:-1]) * np.diff(s)) + math.exp(-tau / t1) * np.exp(1j * z * tau)
    assert forward.zz_kernel(z, tau, t1) == pytest.approx(integral, abs=1e-9)


def test_amplify_ideal_limit():
    eps = np.linspace(-0.03, 0.03, 9)
    for n in range(2, 11):
        p = forward.amplify_p1(2 * n + 1, eps, INF, INF, 0.0, 32e-9)
        assert np.allclose(p, 0.5 + 0.5 * (-1) ** n * np.sin((2 * n + 1) * eps), atol=1e-12)


def test_x_population_ideal():
    eps = 0.02
    assert forward.x_population(eps, INF, INF, 0.0, 32e-9) == pytest.approx(math.cos(eps) ** 2)


@pytest.mark.parametrize("err,t1,t2,dur", [(3e-4, 150e-6, 90e-6, 32e-9), (1e-3, 40e-6, 100e-6, 64e-9), (1e-6, 30e-6, 25e-6, 32e-9)])
def test_gate_noise_matches_aer_device_model(err, t1, t2, dur):
    """(s, g, c) must reproduce Aer's depolarising-then-relaxation error for a device gate."""
    import qiskit.quantum_info as qi
    from qiskit_aer.noise.device.models import (
        _combine_depol_and_relax_error,
        _device_depolarizing_error,
        _device_thermal_relaxation_error,
    )

    relax = _device_thermal_relaxation_error([0], dur, {0: (t1, t2, None)}, 0)
    depol = _device_depolarizing_error([0], err, relax)
    chan = qi.SuperOp(_combine_depol_and_relax_error(depol, relax))
    s, g, c = forward.gate_noise(err, t1, t2, dur)
    for bloch in [(0.3, -0.5, 0.6), (0.0, 0.0, -1.0), (1.0, 0.0, 0.0)]:
        x, y, z = bloch
        rho = qi.DensityMatrix(0.5 * np.array([[1 + z, x - 1j * y], [x + 1j * y, 1 - z]]))
        out = rho.evolve(chan).data
        got = (2 * out[1, 0].real, 2 * out[1, 0].imag, (out[0, 0] - out[1, 1]).real)
        want = forward.apply_noise(tuple(np.asarray(v) for v in bloch), (s, g, c))
        assert np.allclose(got, want, atol=1e-12)
    if depol is None:
        assert s == pytest.approx(1.0)
    else:
        assert 1 - qi.average_gate_fidelity(chan) == pytest.approx(err, rel=1e-9)


def test_flip_marginal_matches_joint():
    rng = np.random.default_rng(3)
    p1 = rng.uniform(0, 1, 3)
    e0 = rng.uniform(0, 0.05, 3)
    e1 = rng.uniform(0, 0.08, 3)
    r01, r02 = 0.004, 0.007
    joint = joint_readout(list(p1), list(e0), list(e1), [(0, 1, r01), (0, 2, r02)])
    assert joint.sum() == pytest.approx(1.0)
    assert event_probability(joint, {0: 1}) == pytest.approx(flip_marginal(p1[0], e0[0], e1[0], [r01, r02]))
    assert event_probability(joint, {1: 1}) == pytest.approx(flip_marginal(p1[1], e0[1], e1[1], [r01]))


def test_joint_readout_double_flip_value():
    # both prepared 0, no single flips: the only way to read 11 is the pair flip
    joint = joint_readout([0.0, 0.0], [0.0, 0.0], [0.0, 0.0], [(0, 1, 0.01)])
    assert np.allclose(joint, [0.99, 0.0, 0.0, 0.01])
    joint = joint_readout([0.0, 0.0], [0.02, 0.03], [0.0, 0.0], [(0, 1, 0.01)])
    assert joint[3] == pytest.approx(0.99 * 0.02 * 0.03 + 0.01 * 0.98 * 0.97)


def test_params_helpers(synth):
    assert stability("zz:1-2") is Stability.INTRINSIC
    assert stability("roc") is Stability.INTRINSIC
    assert stability("delta:3") is Stability.CALIBRATION and stability("eps:3") is Stability.CALIBRATION
    assert all(stability(k) is Stability.FLUCTUATING for k in ("t1", "t2", "e0", "e1", "sxerr"))
    names = ["delta:1", "zz:1-2", "t1:1", "e0:1"]
    pub = params_from_public(names, synth)
    assert pub["delta:1"] == 0.0 and pub["zz:1-2"] == 0.0 and pub["t1:1"] == synth.values["t1:1"]
    ideal = ideal_params(names)
    assert ideal["t1:1"] == math.inf and ideal["e0:1"] == 0.0
    assert get_param({}, "roc:1-2") == 0.0
    with pytest.raises(KeyError):
        get_param({}, "t1:1")
    pop = default_population(True)
    assert pop["zz"][0] > 2 * math.pi * 8e3 and pop["delta"][0] == 0.0
    assert default_population(False)["zz"][0] > pop["zz"][0]


# --- property tests -----------------------------------------------------------------------------
times = st.floats(20e-6, 500e-6)
probs_small = st.floats(0.0, 0.1)


@settings(max_examples=150, deadline=None)
@given(
    tau=st.floats(0.0, 40e-6),
    phi=st.floats(-10, 10),
    delta=st.floats(-1e6, 1e6),
    eps=st.floats(-0.2, 0.2),
    t1=times,
    t2=times,
    err=st.floats(0.0, 0.05),
    zz=st.floats(-3e6, 3e6),
    pn=st.floats(0.0, 1.0),
    t1n=times,
)
def test_ramsey_probability_bounds(tau, phi, delta, eps, t1, t2, err, zz, pn, t1n):
    p = forward.ramsey_p1(tau, phi, delta, eps, t1, t2, err, 32e-9, zz=zz, neighbour_p1=pn, neighbour_t1=t1n)
    assert -1e-12 <= float(p) <= 1 + 1e-12


@settings(max_examples=100, deadline=None)
@given(n=st.integers(0, 25), eps=st.floats(-0.3, 0.3), t1=times, t2=times, err=st.floats(0.0, 0.05))
def test_amplify_probability_bounds(n, eps, t1, t2, err):
    p = forward.amplify_p1(n, eps, t1, t2, err, 32e-9)
    assert -1e-12 <= float(p) <= 1 + 1e-12


@settings(max_examples=100, deadline=None)
@given(
    p1=st.lists(st.floats(0, 1), min_size=3, max_size=3),
    e0=st.lists(probs_small, min_size=3, max_size=3),
    e1=st.lists(probs_small, min_size=3, max_size=3),
    r=st.lists(st.floats(0, 0.25), min_size=2, max_size=2),
)
def test_joint_readout_is_a_distribution(p1, e0, e1, r):
    joint = joint_readout(p1, e0, e1, [(0, 1, r[0]), (0, 2, r[1])])
    assert joint.min() >= -1e-15 and joint.sum() == pytest.approx(1.0)


def test_forward_broadcasts_like_scalar_loops():
    rng = np.random.default_rng(0)
    delta = rng.normal(0, 1e5, (5, 1))
    zz = rng.uniform(0, 2e5, (1, 4))
    t2 = rng.uniform(30e-6, 200e-6, (3, 1, 1))
    out = forward.ramsey_p1(8e-6, 0.4, delta, 0.01, 150e-6, t2, 3e-4, 32e-9, zz=zz, neighbour_p1=0.97, neighbour_t1=120e-6)
    assert out.shape == (3, 5, 4)
    for i in range(3):
        for j in range(5):
            for k in range(4):
                one = forward.ramsey_p1(8e-6, 0.4, delta[j, 0], 0.01, 150e-6, t2[i, 0, 0], 3e-4, 32e-9, zz=zz[0, k], neighbour_p1=0.97, neighbour_t1=120e-6)
                assert out[i, j, k] == pytest.approx(float(one), abs=1e-14)
    eps = rng.normal(0, 0.01, 6)
    amp = forward.amplify_p1(9, eps, 150e-6, 80e-6, 3e-4, 32e-9)
    assert amp.shape == (6,)
    assert np.allclose(amp, [float(forward.amplify_p1(9, e, 150e-6, 80e-6, 3e-4, 32e-9)) for e in eps])


def test_non_physical_times_are_floored_without_warnings():
    """T1/T2 <= 0 (possible from a caller's grid or finite-difference step) evaluate as complete
    relaxation: finite probabilities, no numpy warnings, never a plausible mid-range value."""
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        rates = forward.decay_rate(np.array([np.inf, 1e-4, 0.0, -1e-4]))
        assert list(rates) == [0.0, 1e4, 1.0 / forward.T_FLOOR_S, 1.0 / forward.T_FLOOR_S]
        for t1 in (0.0, -1e-4, np.array([0.0, -3.0])):
            for t2 in (1e-4, 0.0, -1.0):
                for err in (1e-3, 0.6):
                    vals = [
                        forward.ramsey_p1(5e-6, 0.3, 1e4, 0.01, t1, t2, err, 3.2e-8),
                        forward.ramsey_p1(0.0, 0.3, 1e4, 0.01, t1, t2, err, 3.2e-8, zz=1e5, neighbour_p1=0.9, neighbour_t1=t1),
                        forward.amplify_p1(7, 0.01, t1, t2, err, 3.2e-8),
                        forward.x_population(0.01, t1, t2, err, 3.2e-8),
                    ]
                    assert all(np.all(np.abs(v) < 1e-9) for v in vals)  # relaxed to |0> after the last gate
        assert float(forward.depolarizing_probability(0.6, 1.0, 0.0)) == pytest.approx(4.0 / 3.0)
        assert float(forward.depolarizing_probability(0.4, 1.0, 0.0)) == 0.0
