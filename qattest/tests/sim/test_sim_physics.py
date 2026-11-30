"""Hidden physics: ZZ sign, eps accumulation, correlated readout, misspecification."""
import math

import numpy as np
import pytest
from qiskit import QuantumCircuit
from sim_helpers import (
    amplify_program,
    disjoint_patches,
    good,
    neighbours_of,
    p_one,
    ramsey_program,
    tv,
)

from qattest.program import assemble
from qattest.sim import HiddenTruthDevice
from qattest.types import pname


@pytest.fixture(scope="module")
def dev():
    return HiddenTruthDevice("fake_torino", 1)


def _best_zz_pair(dev):
    """(target, neighbour) among well-behaved qubits with the largest zz."""
    cal, truth = dev.public_calibration(), dev.truth()
    nb = neighbours_of(cal)
    best = None
    for a, b in cal.edges:
        if all(good(cal, q) for q in {a, b, *nb[a]}):
            z = truth[pname("zz", a, b)]
            if best is None or z > best[0]:
                best = (z, a, b)
    return best


def test_zz_phase_in_conditional_ramsey_has_the_documented_sign(dev):
    """P(t=1) = 1/2 [1 + C cos(phi + (delta + zz) tau)] with the neighbour in |1> (PROTOCOL 4.1).

    phi is chosen as pi/2 - delta*tau, so the prediction is 1/2 [1 - C sin(zz tau)] for +zz and
    1/2 [1 + C sin(zz tau)] for the opposite sign.
    """
    cal, truth = dev.public_calibration(), dev.truth()
    z, t, j = _best_zz_pair(dev)
    nb = neighbours_of(cal)[t]
    dt = cal.timing.dt
    tau_dt = min(round((math.pi / 4) / z / dt), 5000)
    tau = tau_dt * dt
    delta = truth[f"delta:{t}"]
    phi = math.pi / 2 - delta * tau
    contrast = math.exp(-tau / min(truth[f"t2:{t}"], 2 * truth[f"t1:{t}"]))

    def run(excite):
        c = assemble([ramsey_program(t, nb, tau_dt, phi, excite)], 133, cal.timing).circuit
        return p_one(dev.exact(c, readout=False), t)

    p_excited, p_idle = run(j), run(None)
    plus = 0.5 * (1 - contrast * math.sin(z * tau))
    minus = 0.5 * (1 + contrast * math.sin(z * tau))
    print(f"\nzz/2pi = {z / 2 / math.pi / 1e3:.1f} kHz, tau = {tau * 1e6:.2f} us: "
          f"P1 = {p_excited:.4f}, +zz model {plus:.4f}, -zz model {minus:.4f}, neighbour idle {p_idle:.4f}")
    assert abs(p_excited - plus) < 0.03
    assert abs(p_excited - minus) > 0.2
    assert abs(p_idle - 0.5) < 0.01  # a neighbour in |0> contributes no phase


def test_delta_phase_sign(dev):
    """Without excitation P(t=1) = 1/2 [1 + C cos(phi + delta tau)]."""
    cal, truth = dev.public_calibration(), dev.truth()
    (t, ns), = disjoint_patches(cal, 1)
    dt, tau_dt = cal.timing.dt, 1000
    tau = tau_dt * dt
    c = assemble([ramsey_program(t, ns, tau_dt, 0.3)], 133, cal.timing).circuit
    contrast = math.exp(-tau / min(truth[f"t2:{t}"], 2 * truth[f"t1:{t}"]))
    plus = 0.5 * (1 + contrast * math.cos(0.3 + truth[f"delta:{t}"] * tau))
    minus = 0.5 * (1 + contrast * math.cos(0.3 - truth[f"delta:{t}"] * tau))
    p = p_one(dev.exact(c, readout=False), t)
    assert abs(p - plus) < 0.01
    assert abs(plus - minus) > 0.05 and abs(p - minus) > 0.04


def test_eps_accumulates_over_repeated_sx(dev):
    """P1 = 1/2 + 1/2 (-1)^n D_n sin((2n+1) eps), D_n slightly below 1 (PROTOCOL 4.2)."""
    cal, truth = dev.public_calibration(), dev.truth()
    cands = [q for q in range(133) if good(cal, q) and 0.008 < abs(truth[f"eps:{q}"]) < 0.03]
    q = cands[0]
    eps = truth[f"eps:{q}"]
    signal = []
    for n in range(2, 11):
        c = assemble([amplify_program(q, n)], 133, cal.timing).circuit
        p = p_one(dev.exact(c, readout=False), q)
        s = (2 * p - 1) * (-1) ** n
        signal.append(s)
        assert s == pytest.approx(math.sin((2 * n + 1) * eps), abs=0.012)
        assert abs(s) <= abs(math.sin((2 * n + 1) * eps)) + 1e-9  # noise only reduces the contrast
    mags = np.abs(signal)
    assert np.all(np.diff(mags) > 0)  # grows with the number of repetitions
    assert mags[-1] > 3.5 * mags[0]
    # x over-rotates by 2*eps: a single x leaves the qubit sin^2(eps) short of |1>
    qc = QuantumCircuit(133, 1)
    for _ in range(5):
        qc.x(q)
    qc.measure(q, 0)
    p0 = 1 - p_one(dev.exact(qc, readout=False), q)
    assert p0 == pytest.approx(math.sin(5 * eps) ** 2, abs=3e-3)


def test_correlated_readout_double_flip_rate(dev):
    cal, truth = dev.public_calibration(), dev.truth()
    a, b = next((a, b) for a, b in cal.edges if good(cal, a) and good(cal, b))
    roc = truth[pname("roc", a, b)]
    e0a, e0b = truth[f"e0:{a}"], truth[f"e0:{b}"]
    qc = QuantumCircuit(133, 2)
    qc.id(a), qc.id(b), qc.measure(a, 0), qc.measure(b, 1)
    p = dev.exact(qc).marginal([0, 1])
    pre = dev.exact(qc, readout=False).marginal([0, 1])
    assert pre[0] > 0.999
    indep = e0a * e0b
    assert roc > 5 * indep  # the correlated term dominates the independent product
    assert p[3] == pytest.approx((1 - roc) * indep + roc * (1 - e0a) * (1 - e0b), abs=2e-5)
    assert p[3] - p[1] * p[2] / p[0] == pytest.approx(roc, rel=0.1)
    # sampled double-flip rate agrees with the exact one
    shots = 400_000
    res = dev.run([qc], shots, np.random.default_rng(5))[0]
    k = res.registers["c"].get("11", 0)
    assert abs(k - shots * p[3]) < 5 * math.sqrt(shots * p[3])
    # a single measured qubit has no partner: only the independent flip remains
    q1 = QuantumCircuit(133, 1)
    q1.id(a), q1.measure(a, 0)
    assert dev.exact(q1).marginal([0])[1] == pytest.approx(e0a, abs=2e-4)


def test_true_readout_errors_differ_from_public_by_the_hidden_perturbation(dev):
    cal, truth = dev.public_calibration(), dev.truth()
    q = next(q for q in range(133) if good(cal, q))
    qc = QuantumCircuit(133, 1)
    qc.x(q), qc.measure(q, 0)
    p0 = dev.exact(qc).marginal([0])[0]
    assert p0 == pytest.approx(truth[f"e1:{q}"], abs=5e-4)
    assert abs(truth[f"e1:{q}"] - cal.values[f"e1:{q}"]) > 1e-5


def test_lam_interpolates_between_stock_and_full_device():
    cal = HiddenTruthDevice("fake_torino", 1).public_calibration()
    (t, ns), = disjoint_patches(cal, 1)
    c = assemble([ramsey_program(t, ns, 2500, 0.2, ns[0])], 133, cal.timing).circuit
    ps = [p_one(HiddenTruthDevice("fake_torino", 1, lam=lam).exact(c), t) for lam in (0.0, 0.01, 1.0)]
    assert abs(ps[1] - ps[0]) < 0.02 < abs(ps[2] - ps[0])


def test_misspec_adds_unmodelled_physics_but_keeps_the_hidden_parameters():
    base = HiddenTruthDevice("fake_torino", 1)
    mis = HiddenTruthDevice("fake_torino", 1, misspec=True)
    assert base.truth() == mis.truth() and base.state_id != mis.state_id
    cal = base.public_calibration()
    (t, ns), = disjoint_patches(cal, 1)
    qs = [t, *ns]
    ramsey = assemble([ramsey_program(t, ns, 2500, 0.2, ns[0])], 133, cal.timing).circuit
    amp = assemble([amplify_program(t, 8)], 133, cal.timing).circuit
    d_ramsey = tv(base.exact(ramsey).qubit_marginal(qs), mis.exact(ramsey).qubit_marginal(qs))
    d_amp = abs(p_one(base.exact(amp), t) - p_one(mis.exact(amp), t))
    print(f"\nmisspec shift: ramsey TV {d_ramsey:.4f}, amplify |dP1| {d_amp:.4f}")
    assert 1e-3 < d_ramsey < 0.3
    assert d_amp < 0.05  # detuning during a 32 ns gate is a second-order effect on repeated sx
    # deterministic (the jitter average uses a stream keyed by the circuit hash)
    again = HiddenTruthDevice("fake_torino", 1, misspec=True)
    assert np.array_equal(again.exact(ramsey).register("att"), mis.exact(ramsey).register("att"))
    # x over-rotation is no longer 2*eps
    qc = QuantumCircuit(133, 1)
    for _ in range(9):
        qc.x(t)
    qc.measure(t, 0)
    assert abs(p_one(base.exact(qc, readout=False), t) - p_one(mis.exact(qc, readout=False), t)) > 1e-4
    # state-dependent readout crosstalk: exciting a neighbour changes the target's flip rate
    q0 = QuantumCircuit(133, 2)
    q0.id(t), q0.x(ns[0]), q0.measure(t, 0), q0.measure(ns[0], 1)
    assert mis.exact(q0).marginal([0])[1] - base.exact(q0).marginal([0])[1] > 5e-4


def test_ideal_device_is_noiseless(dev):
    ideal = HiddenTruthDevice("fake_torino", 9, ideal=True)
    cal = ideal.public_calibration()
    (t, ns), = disjoint_patches(cal, 1)
    c = assemble([ramsey_program(t, ns, 2500, 0.2, ns[0])], 133, cal.timing).circuit
    p = ideal.exact(c).qubit_marginal([t, ns[0]])
    want = 0.5 * (1 + math.cos(0.2))
    assert p[0b11] == pytest.approx(want, abs=1e-12) and p[0b10] == pytest.approx(1 - want, abs=1e-12)
