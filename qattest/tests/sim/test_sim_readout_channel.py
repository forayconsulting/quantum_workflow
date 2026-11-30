"""Readout channel on probability vectors."""
import numpy as np
import pytest

from qattest.sim.readout_channel import (
    apply_crosstalk,
    apply_independent_flips,
    apply_pair_flips,
    apply_readout,
)


def _random_p(m, seed):
    p = np.random.default_rng(seed).random(1 << m)
    return p / p.sum()


def test_independent_flips_match_kronecker_product():
    m = 4
    p = _random_p(m, 0)
    e0 = [0.01, 0.03, 0.0, 0.10]
    e1 = [0.02, 0.05, 0.07, 0.0]
    full = np.ones((1, 1))
    for j in range(m):  # bit 0 is least significant, so it is the last Kronecker factor
        full = np.kron(np.array([[1 - e0[j], e1[j]], [e0[j], 1 - e1[j]]]), full) if j else np.array(
            [[1 - e0[0], e1[0]], [e0[0], 1 - e1[0]]]
        )
    out = apply_independent_flips(p, e0, e1)
    assert np.allclose(out, full @ p, atol=1e-15)
    assert out.sum() == pytest.approx(1.0)


def test_single_bit_convention():
    # prepared |01> on bits (bit0=1, bit1=0): index 1
    p = np.zeros(4)
    p[1] = 1.0
    out = apply_independent_flips(p, [0.1, 0.2], [0.3, 0.4])
    # bit0 is 1 -> reads 0 with e1[0]=0.3; bit1 is 0 -> reads 1 with e0[1]=0.2
    assert out == pytest.approx([0.3 * 0.8, 0.7 * 0.8, 0.3 * 0.2, 0.7 * 0.2])


def test_pair_double_flip_rate():
    p = np.zeros(8)
    p[0b000] = 1.0
    out = apply_pair_flips(p, [(0, 2, 0.004)])
    assert out[0b101] == pytest.approx(0.004) and out[0b000] == pytest.approx(0.996)
    # two pairs sharing a bit, applied in order
    out = apply_pair_flips(p, [(0, 1, 0.01), (1, 2, 0.02)])
    assert out[0b011] == pytest.approx(0.01 * 0.98)
    assert out[0b110] == pytest.approx(0.99 * 0.02)
    assert out[0b101] == pytest.approx(0.01 * 0.02)
    assert out.sum() == pytest.approx(1.0)


def test_full_channel_double_flip_excess():
    """P(both flip) = independent product + roc * (1 - e_a - e_b) + O(roc e^2)-free exact form."""
    e0, r = [0.02, 0.03], 0.005
    p = np.array([1.0, 0, 0, 0])
    out = apply_readout(p, e0, [0.04, 0.05], [(0, 1, r)])
    indep = e0[0] * e0[1]
    exact = (1 - r) * indep + r * (1 - e0[0]) * (1 - e0[1])
    assert out[3] == pytest.approx(exact, abs=1e-15)
    assert out[3] - indep == pytest.approx(r, rel=0.06)


def test_crosstalk_is_conditional_on_the_neighbour():
    p = np.array([0.5, 0.0, 0.5, 0.0])  # bit1 is 0 or 1, bit0 always 0
    out = apply_crosstalk(p, [(0, 1, 0.1)])  # bit0 flips with 0.1 when bit1 == 1
    assert out == pytest.approx([0.5, 0.0, 0.45, 0.05])


def test_zero_parameters_are_identity_and_shapes_are_checked():
    p = _random_p(3, 1)
    assert np.array_equal(apply_readout(p, [0, 0, 0], [0, 0, 0], [(0, 1, 0.0)]), p)
    with pytest.raises(ValueError):
        apply_independent_flips(p, [0.1], [0.1])
    with pytest.raises(ValueError):
        apply_independent_flips(np.ones(3) / 3, [0.1], [0.1])
