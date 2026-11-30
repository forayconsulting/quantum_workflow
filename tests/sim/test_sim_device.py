"""Device mechanics: components, bit order, sampling, caching, errors, performance."""
import itertools
import time

import numpy as np
import pytest
from qiskit import ClassicalRegister, QuantumCircuit, QuantumRegister
from qiskit.quantum_info import Statevector
from qiskit_aer import AerSimulator
from sim_helpers import disjoint_patches, neighbours_of, ramsey_program, ten_patch_circuit

from qattest.canonical import circuit_hash
from qattest.program import assemble, split_counts
from qattest.sim import ComponentTooLargeError, HiddenTruthDevice, UnsupportedCircuitError
from qattest.sim.compiler import compile_circuit
from qattest.types import CircuitResult


@pytest.fixture(scope="module")
def dev():
    return HiddenTruthDevice("fake_torino", 1)


@pytest.fixture(scope="module")
def ideal():
    return HiddenTruthDevice("fake_torino", 0, ideal=True)


def _two_register_circuit():
    """Entangling payload on 0-1-2 (cz, arbitrary 1q gates) plus probe-like bits; 3 registers."""
    q = QuantumRegister(133, "q")
    att, pay, extra = ClassicalRegister(3, "att"), ClassicalRegister(2, "pay"), ClassicalRegister(2, "extra")
    qc = QuantumCircuit(q, pay, att, extra)
    qc.sx(0), qc.rz(0.7, 0), qc.sx(0), qc.sx(1), qc.rz(1.9, 1), qc.sx(1), qc.cz(0, 1)
    qc.sx(1), qc.rz(-0.4, 1), qc.sx(1), qc.sx(2), qc.cz(1, 2), qc.rz(0.9, 2), qc.sx(2)
    qc.x(40), qc.sx(60), qc.rz(2.2, 60), qc.sx(60)
    qc.measure(0, pay[1]), qc.measure(1, pay[0])
    qc.measure(2, att[2]), qc.measure(40, att[0]), qc.measure(60, att[1])
    qc.measure(100, extra[1])  # never acted on: reads 0; extra[0] is never written: reads 0
    return qc


def test_registers_and_joint_follow_qiskit_bit_order(ideal):
    qc = _two_register_circuit()
    shots = 4000
    res = ideal.run([qc], shots, np.random.default_rng(1))[0]
    assert isinstance(res, CircuitResult) and res.circuit_hash == circuit_hash(qc) and res.shots == shots
    assert set(res.registers) == {"pay", "att", "extra"}
    assert all(sum(c.values()) == shots for c in res.registers.values())
    assert sum(res.joint.values()) == shots
    assert set(res.registers["extra"]) == {"00"}
    assert all(len(k) == 3 and k[2] == "1" for k in res.registers["att"])  # att[0] <- x(40): rightmost
    # joint = all clbits in circuit order (pay, att, extra), clbit 0 rightmost, no spaces
    assert all(len(k) == 7 and k[:2] == "00" for k in res.joint)
    assert split_counts(res.joint, 0, 2) == res.registers["pay"]
    assert split_counts(res.joint, 2, 5) == res.registers["att"]

    # exact distribution against Qiskit's own conventions on the same circuit
    exact = ideal.exact(qc)
    small = qc.remove_final_measurements(inplace=False)
    sv = Statevector.from_instruction(_restrict(small, [0, 1, 2, 40, 60]))
    ref = sv.probabilities()  # little-endian over local qubits 0..4 = physical [0, 1, 2, 40, 60]
    assert np.allclose(exact.qubit_marginal([0, 1, 2, 40, 60]), ref, atol=1e-12)
    # register "pay": bit 0 <- qubit 1, bit 1 <- qubit 0
    assert np.allclose(exact.register("pay"), sv.probabilities([1, 0]), atol=1e-12)
    assert np.allclose(exact.register("att"), sv.probabilities([3, 4, 2]), atol=1e-12)
    # sampled frequencies agree with the exact register distribution
    for name in ("pay", "att"):
        p = exact.register(name)
        n = len(exact.registers[name])
        for i, pi in enumerate(p):
            k = res.registers[name].get(format(i, f"0{n}b"), 0)
            assert abs(k - shots * pi) < 5 * np.sqrt(shots * pi * (1 - pi)) + 1e-9


def _restrict(circuit, qubits):
    local = {q: i for i, q in enumerate(qubits)}
    out = QuantumCircuit(len(qubits))
    for inst in circuit.data:
        qs = [circuit.find_bit(q).index for q in inst.qubits]
        out.append(inst.operation, [local[q] for q in qs])
    return out


def test_counts_format_matches_aer_on_a_small_circuit(ideal):
    """Same 5-qubit circuit through Aer and through the device: identical key formats."""
    a, b = ClassicalRegister(2, "a"), ClassicalRegister(3, "b")
    qc = QuantumCircuit(QuantumRegister(5), a, b)
    qc.x(0), qc.x(3), qc.measure(0, a[0]), qc.measure(1, a[1]), qc.measure([2, 3, 4], b)
    aer = AerSimulator().run(qc, shots=10).result().get_counts()
    res = ideal.run([qc], 10)[0]
    assert aer == {"010 01": 10}
    assert res.registers == {"a": {"01": 10}, "b": {"010": 10}}
    assert res.joint == {"01001": 10}


def test_idle_qubits_are_not_simulated(dev):
    cal = dev.public_calibration()
    (t, _ns), (t2, ns2) = disjoint_patches(cal, 2)
    qc = QuantumCircuit(133, 2)
    qc.sx(t), qc.sx(t2)
    for q in range(133):
        qc.delay(1000, q, unit="dt")
    qc.sx(t), qc.sx(t2), qc.x(ns2[0])
    qc.measure(t, 0), qc.measure(t2, 1)
    compiled = compile_circuit(qc, dev._base_view())
    comps = {c.qubits for c in compiled.components}
    # t is alone; t2 and ns2[0] are coupled and idle at the same time, so they form one block
    assert comps == {(t,), tuple(sorted((t2, ns2[0])))}
    assert all(c.circuit.num_qubits == len(c.qubits) for c in compiled.components)
    # a block without any measured qubit is dropped entirely
    qc2 = QuantumCircuit(133, 1)
    qc2.sx(t), qc2.sx(t2), qc2.measure(t, 0)
    assert [c.qubits for c in compile_circuit(qc2, dev._base_view()).components] == [(t,)]
    # delays on never-driven neighbours do not change the result
    alone = QuantumCircuit(133, 1)
    alone.sx(t), alone.delay(1000, t, unit="dt"), alone.sx(t), alone.measure(t, 0)
    crowd = QuantumCircuit(133, 1)
    crowd.sx(t)
    for q in range(133):
        crowd.delay(1000, q, unit="dt")
    crowd.sx(t), crowd.measure(t, 0)
    assert np.allclose(dev.exact(alone).marginal([0]), dev.exact(crowd).marginal([0]), atol=1e-14)


def test_slicing_is_converged(dev):
    """Halving the 200 ns slice changes a 20 us conditional Ramsey by far less than 2e-3."""
    cal = dev.public_calibration()
    (t, ns), = disjoint_patches(cal, 1)
    c = assemble([ramsey_program(t, ns, 5000, 0.9, ns[0])], 133, cal.timing).circuit
    fine = HiddenTruthDevice("fake_torino", 1, slice_s=50e-9)
    qs = [t, *ns]
    diff = np.abs(dev.exact(c).qubit_marginal(qs) - fine.exact(c).qubit_marginal(qs)).max()
    print(f"\n200 ns vs 50 ns slices, max |dp| at tau = 20 us: {diff:.2e}")
    assert diff < 2e-4


def test_unaligned_delays_only_couple_while_they_overlap(dev):
    """ZZ acts for the overlap of two delays, whichever way the delays are split."""
    cal, _truth = dev.public_calibration(), dev.truth()
    (t, ns), = disjoint_patches(cal, 1)
    j = ns[0]

    def build(split):
        qc = QuantumCircuit(133, 2)
        qc.x(j), qc.sx(t), qc.barrier(t, j)
        if split:
            qc.delay(700, t, unit="dt"), qc.delay(1300, t, unit="dt")
            qc.delay(450, j, unit="dt"), qc.delay(1550, j, unit="dt")
        else:
            qc.delay(2000, t, unit="dt"), qc.delay(2000, j, unit="dt")
        qc.sx(t), qc.measure(t, 0), qc.measure(j, 1)
        return qc

    a, b = dev.exact(build(False)).marginal([0, 1]), dev.exact(build(True)).marginal([0, 1])
    assert np.abs(a - b).max() < 1e-5  # only the slice boundaries differ
    # no overlap at all: the neighbour is excited only after the target's delay has ended
    qc = QuantumCircuit(133, 2)
    qc.sx(t), qc.delay(2000, t, unit="dt"), qc.sx(t), qc.barrier(t, j), qc.x(j)
    qc.measure(t, 0), qc.measure(j, 1)
    lone = QuantumCircuit(133, 1)
    lone.sx(t), lone.delay(2000, t, unit="dt"), lone.sx(t), lone.measure(t, 0)
    assert dev.exact(qc, readout=False).marginal([0]) == pytest.approx(dev.exact(lone, readout=False).marginal([0]), abs=1e-12)


def test_determinism_under_seed():
    cal = HiddenTruthDevice("fake_torino", 5).public_calibration()
    c = ten_patch_circuit(cal, 600)
    runs = []
    for _ in range(2):
        d = HiddenTruthDevice("fake_torino", 5)
        runs.append((d.run([c, c], 256, np.random.default_rng(42)), d.run([c], 256)))
    assert runs[0] == runs[1]
    assert runs[0][0][0] != runs[0][0][1]  # consecutive draws from one stream differ
    other = HiddenTruthDevice("fake_torino", 6).run([c], 256, np.random.default_rng(42))
    assert other != runs[0][0][:1]
    d = HiddenTruthDevice("fake_torino", 5)
    assert d.run([c], 256, np.random.default_rng(42)) != d.run([c], 256, np.random.default_rng(43))


def test_cache_is_keyed_by_state_and_circuit(dev):
    d = HiddenTruthDevice("fake_torino", 1)
    cal = d.public_calibration()
    c = ten_patch_circuit(cal, 300)
    same = ten_patch_circuit(cal, 300)  # a different object with the same hash
    first = d.exact(c)
    assert d.stats == {"simulated": 1, "cache_hits": 0}
    assert d.exact(same) is first and d.stats["cache_hits"] == 1
    d.exact(ten_patch_circuit(cal, 308))
    assert d.stats["simulated"] == 2
    state = d.state_id
    d.advance(3600.0)
    assert d.state_id != state
    second = d.exact(c)
    assert d.stats["simulated"] == 3
    assert max(np.abs(a.probs - b.probs).max() for a, b in zip(first.parts, second.parts)) > 1e-4


def test_component_larger_than_limit_raises_clear_error(dev):
    nb = neighbours_of(dev.public_calibration())

    def path(start, length):
        stack = [[start]]
        while stack:
            p = stack.pop()
            if len(p) == length:
                return p
            stack.extend(p + [n] for n in nb[p[-1]] if n not in p)
        raise AssertionError

    chain = path(0, 11)
    qc = QuantumCircuit(133, 11)
    for q in chain:
        qc.sx(q)
    for a, b in itertools.pairwise(chain):
        qc.cz(a, b)
    qc.measure(chain, range(11))
    with pytest.raises(ComponentTooLargeError, match=r"11 active qubits .* limit of 10 qubits"):
        dev.exact(qc)
    assert issubclass(ComponentTooLargeError, ValueError)
    # ten qubits are fine, and the limit is configurable
    ten = QuantumCircuit(133, 10)
    for q in chain[:10]:
        ten.sx(q)
    for a, b in itertools.pairwise(chain[:10]):
        ten.cz(a, b)
    ten.measure(chain[:10], range(10))
    assert dev.exact(ten).marginal(range(10)).sum() == pytest.approx(1.0)
    with pytest.raises(ComponentTooLargeError):
        HiddenTruthDevice("fake_torino", 1, max_component=4).exact(ten)


def test_unsupported_circuits_raise(dev):
    qc = QuantumCircuit(133, 2)
    qc.sx(1), qc.measure(1, 0), qc.sx(1), qc.measure(1, 1)
    with pytest.raises(UnsupportedCircuitError, match="mid-circuit"):
        dev.exact(qc)
    qc = QuantumCircuit(133, 1)
    qc.sx(1), qc.measure(1, 0)
    with qc.if_test((qc.clbits[0], 1)):
        qc.x(2)
    with pytest.raises(UnsupportedCircuitError, match="control flow"):
        dev.exact(qc)
    qc = QuantumCircuit(133, 1)
    qc.measure(1, 0), qc.measure(2, 0)
    with pytest.raises(UnsupportedCircuitError, match="written more than once"):
        dev.exact(qc)
    with pytest.raises(UnsupportedCircuitError, match="qubits"):
        dev.exact(QuantumCircuit(200, 1))
    with pytest.raises(ValueError):
        dev.run([QuantumCircuit(133, 1)], 0)


def test_non_native_gates_run_without_noise(ideal):
    qc = QuantumCircuit(133, 2)
    qc.h(3), qc.cx(3, 4), qc.measure(3, 0), qc.measure(4, 1)
    assert ideal.exact(qc).marginal([0, 1]) == pytest.approx([0.5, 0, 0, 0.5], abs=1e-12)
    from qiskit.circuit.library import CCXGate, UnitaryGate

    qc = QuantumCircuit(133, 3)
    qc.x(3), qc.x(4), qc.append(CCXGate(), [3, 4, 5]), qc.append(UnitaryGate([[0, 1], [1, 0]], label="u"), [3])
    qc.measure([3, 4, 5], [0, 1, 2])
    assert ideal.exact(qc).marginal([0, 1, 2])[0b110] == pytest.approx(1.0)


def test_empty_and_measure_only_circuits(dev):
    res = dev.run([QuantumCircuit(133), QuantumCircuit(133, 2)], 7)
    assert res[0].registers == {} and res[0].joint == {"": 7}
    assert res[1].registers == {"c": {"00": 7}} and res[1].joint == {"00": 7}


def test_performance_ten_patch_probe_circuit():
    d = HiddenTruthDevice("fake_torino", 1)
    cal = d.public_calibration()
    d.exact(ten_patch_circuit(cal, 96))  # warm-up: imports, Aer start-up, gate-noise cache
    rows = []
    for tau_dt in (250, 1250, 5000):  # 1, 5, 20 us
        circuits = [ten_patch_circuit(cal, tau_dt + 16 * k) for k in range(4)]
        t0 = time.perf_counter()
        for c in circuits:
            d.run([c], 512)
        new = (time.perf_counter() - t0) / len(circuits)
        t0 = time.perf_counter()
        for _ in range(5):
            for c in circuits:
                d.run([c], 512)
        cached = (time.perf_counter() - t0) / (5 * len(circuits))
        rows.append((tau_dt * cal.timing.dt * 1e6, new, cached))
    print()
    for tau, new, cached in rows:
        print(f"10-patch ramsey, tau = {tau:5.1f} us: new {new * 1e3:7.1f} ms ({1 / new:6.1f} circuits/s), "
              f"cached {cached * 1e3:5.2f} ms ({1 / cached:7.0f} circuits/s)")
    assert max(r[1] for r in rows) < 1.0
    assert max(r[2] for r in rows) < 0.05


def _coupled_path(device, length):
    nb = neighbours_of(device.public_calibration())
    stack = [[0]]
    while stack:
        p = stack.pop()
        if len(p) == length:
            return p
        stack.extend(p + [n] for n in nb[p[-1]] if n not in p)
    raise AssertionError


def test_uncorrelated_devices_do_not_join_coupled_qubits(ideal):
    """Regression: measured or idle coupled qubits were joined even with zz = roc = 0, so stock:
    and ideal: devices rejected circuits whose qubits never interact."""
    stock = HiddenTruthDevice("fake_torino", 0, lam=0.0)
    lam0_misspec = HiddenTruthDevice("fake_torino", 0, lam=0.0, misspec=True)
    chain = _coupled_path(stock, 12)

    # x and measure on 12 qubits along a coupled path, with overlapping delays
    qc = QuantumCircuit(133, 12)
    for q in chain:
        qc.x(q), qc.delay(400, q, unit="dt")
    qc.measure(chain, range(12))
    assert ideal.exact(qc).marginal(range(12))[(1 << 12) - 1] == pytest.approx(1.0)
    for d in (stock, lam0_misspec):
        dist = d.exact(qc)
        assert [p.qubits for p in dist.parts] == [(q,) for q in sorted(chain)]
        e1 = d.truth()
        for j, q in enumerate(chain):  # each bit is the single-qubit result
            single = QuantumCircuit(133, 1)
            single.x(q), single.delay(400, q, unit="dt"), single.measure(q, 0)
            assert dist.marginal([j]) == pytest.approx(d.exact(single).marginal([0]), abs=1e-14)
            assert dist.marginal([j])[0] > 0.5 * e1[f"e1:{q}"]
    assert sum(stock.run([qc], 50)[0].joint.values()) == 50

    # six independent sx+cz pairs on the same path: components are the pairs
    pairs = QuantumCircuit(133, 12)
    for a, b in zip(chain[0::2], chain[1::2]):
        pairs.sx(a), pairs.sx(b), pairs.cz(a, b), pairs.sx(b)
    pairs.measure(chain, range(12))
    assert sorted(len(p.qubits) for p in stock.exact(pairs).parts) == [2] * 6

    # a device with hidden correlations still needs the whole path in one block
    with pytest.raises(ComponentTooLargeError, match="correlated readout"):
        HiddenTruthDevice("fake_torino", 1).exact(qc)


def test_measure_all_on_the_full_ideal_device(ideal):
    qc = QuantumCircuit(133)
    qc.x(7)
    qc.measure_all()
    res = ideal.run([qc], 20)[0]
    assert res.joint == {"0" * 125 + "1" + "0" * 7: 20}


def test_composite_and_crz_gates(ideal):
    """Regression: an opaque composite gate raised a qiskit CircuitError and crz an Aer RuntimeError."""
    inner = QuantumCircuit(2, name="blk")
    inner.h(0), inner.cx(0, 1)
    qc = QuantumCircuit(133, 2)
    qc.append(inner.to_gate(), [3, 4])
    qc.measure([3, 4], [0, 1])
    assert ideal.exact(qc).marginal([0, 1]) == pytest.approx([0.5, 0, 0, 0.5], abs=1e-12)

    qc = QuantumCircuit(133, 2)
    qc.x(3), qc.h(4), qc.crz(np.pi, 3, 4), qc.h(4), qc.measure([3, 4], [0, 1])
    assert ideal.exact(qc).marginal([0, 1])[0b11] == pytest.approx(1.0)

    from qiskit.circuit import Gate

    qc = QuantumCircuit(133, 1)
    qc.append(Gate("mystery", 1, []), [3])
    qc.measure(3, 0)
    with pytest.raises(UnsupportedCircuitError, match="mystery"):
        ideal.exact(qc)


def test_cache_distinguishes_gates_that_share_a_name(ideal):
    """circuit_hash records custom gates by name only; the cache key adds their matrices."""

    def circuit(flip):
        inner = QuantumCircuit(1, name="blk")
        inner.x(0) if flip else inner.id(0)
        qc = QuantumCircuit(133, 1)
        qc.append(inner.to_gate(), [3])
        qc.measure(3, 0)
        return qc

    a, b = circuit(False), circuit(True)
    assert circuit_hash(a) == circuit_hash(b)
    da, db = ideal.exact_many([a, b])
    assert da.marginal([0])[0] == pytest.approx(1.0) and db.marginal([0])[1] == pytest.approx(1.0)
    hits = ideal.stats["cache_hits"]
    assert ideal.exact(b).marginal([0])[1] == pytest.approx(1.0) and ideal.stats["cache_hits"] == hits + 1


def test_cached_distributions_are_read_only(dev):
    cal = dev.public_calibration()
    (t, ns), = disjoint_patches(cal, 1)
    c = assemble([ramsey_program(t, ns, 200, 0.3)], 133, cal.timing).circuit
    for readout in (True, False):
        dist = dev.exact(c, readout=readout)
        before = dist.parts[0].probs.copy()
        with pytest.raises(ValueError, match="read-only"):
            dist.parts[0].probs[0] = 0.5
        assert np.array_equal(dev.exact(c, readout=readout).parts[0].probs, before)
