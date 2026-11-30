"""lam = 0 must reproduce the stock fake backend simulated with its public noise model.

Reference: AerSimulator(density_matrix) with NoiseModel.from_backend(backend, readout_error=False)
run on the full-width circuit. Readout is compared separately because from_backend builds a
symmetric readout error from the target, while the protocol uses the public asymmetric e0/e1.
"""
import numpy as np
import pytest
from qiskit import ClassicalRegister, QuantumCircuit
from qiskit.quantum_info import SuperOp
from qiskit_aer import AerSimulator
from qiskit_aer.noise import NoiseModel, ReadoutError
from sim_helpers import amplify_program, disjoint_patches, ramsey_program, tv

from qattest.program import assemble
from qattest.sim import HiddenTruthDevice, load_snapshot
from qattest.sim.compiler import CompactNoise

# Required agreement. These fixed circuits reach about 1e-15. Other circuits can differ from the
# Aer reference by up to about 1e-8 (seen: 7.6e-9 for a single cz on Torino qubits 69-70) although
# every gate error superoperator equals Aer's to 1e-12 (test_gate_error_superoperators_equal_aer);
# the residue comes from how Aer executes a QuantumError with many small-probability terms.
TOL = 1e-9


@pytest.fixture(scope="module")
def torino_noise():
    from qiskit_ibm_runtime.fake_provider import FakeTorino

    return NoiseModel.from_backend(FakeTorino(), readout_error=False)


@pytest.fixture(scope="module")
def stock():
    return HiddenTruthDevice("fake_torino", 0, lam=0.0)


def _measured(circuit):
    qi = {q: i for i, q in enumerate(circuit.qubits)}
    return sorted(qi[inst.qubits[0]] for inst in circuit.data if inst.operation.name == "measure")


def _reference(noise_model, circuits):
    sim = AerSimulator(method="density_matrix", noise_model=noise_model)
    refs = []
    for c in circuits:
        ref = c.remove_final_measurements(inplace=False)
        ref.save_probabilities(_measured(c))
        refs.append(ref)
    result = sim.run(refs, shots=1).result()
    assert result.success
    return [np.asarray(result.data(i)["probabilities"]) for i in range(len(refs))]


def _torino_circuits(cal):
    tm = cal.timing
    (t, ns), (t2, ns2) = disjoint_patches(cal, 2)
    out = []
    # 1. conditional Ramsey with a neighbour excited, plus an unconditional one on another patch
    out.append(assemble([ramsey_program(t, ns, 1500, 0.7, ns[0]), ramsey_program(t2, ns2, 400, 2.1)], 133, tm).circuit)
    # 2. repeated sx
    out.append(assemble([amplify_program(t, 5), amplify_program(t2, 2)], 133, tm).circuit)
    # 3. payload-like: unaligned delays, cz in both directions, x, id, reset, two registers.
    #    Qubit 23 has T2 > 2*T1 (truncation path), qubit 86 has T1 = 4 us.
    a, b, c3 = 22, 23, 24
    qc = QuantumCircuit(133)
    qc.add_register(ClassicalRegister(2, "pay"))
    qc.add_register(ClassicalRegister(2, "att"))
    qc.sx(a), qc.sx(b), qc.rz(0.4, b), qc.cz(a, b), qc.delay(300, a, unit="dt"), qc.x(b), qc.id(c3)
    qc.sx(c3), qc.cz(c3, b), qc.delay(0.6, c3, unit="us"), qc.delay(137, b, unit="dt"), qc.sx(b), qc.sx(a)
    qc.reset(c3), qc.sx(c3), qc.rz(-1.1, c3), qc.sx(c3)
    qc.sx(86), qc.delay(500, 86, unit="dt"), qc.sx(86)
    qc.measure(a, 0), qc.measure(b, 1), qc.measure(c3, 2), qc.measure(86, 3)
    out.append(qc)
    # 4. idle spectators: delays on qubits that are never acted on change nothing
    qc = QuantumCircuit(133, 2)
    qc.x(t), qc.sx(ns[0])
    for q in range(133):
        qc.delay(2000, q, unit="dt")
    qc.sx(ns[0]), qc.measure(t, 0), qc.measure(ns[0], 1)
    out.append(qc)
    return out


def test_lam0_matches_from_backend_noise_model(stock, torino_noise):
    circuits = _torino_circuits(stock.public_calibration())
    refs = _reference(torino_noise, circuits)
    worst = 0.0
    for c, ref in zip(circuits, refs):
        mine = stock.exact(c, readout=False).qubit_marginal(_measured(c))
        assert ref.min() < 0.49  # the reference is a non-trivial distribution
        worst = max(worst, float(np.abs(mine - ref).max()))
    print(f"\nlam=0 vs NoiseModel.from_backend, max |dp| over {len(circuits)} circuits: {worst:.2e}")
    assert worst < TOL


def test_noise_is_not_trivially_absent(stock):
    """Guard for the test above: the public noise visibly changes these distributions."""
    ideal = HiddenTruthDevice("fake_torino", 0, ideal=True)
    circuits = _torino_circuits(stock.public_calibration())
    for c in (circuits[0], circuits[2], circuits[3]):  # repeated sx stays 50/50 under noise
        qs = _measured(c)
        assert tv(stock.exact(c, readout=False).qubit_marginal(qs), ideal.exact(c).qubit_marginal(qs)) > 1e-3


def test_gate_error_superoperators_equal_aer(torino_noise):
    snap = load_snapshot("fake_torino")
    noise = CompactNoise(snap, snap.t1, snap.t2)
    worst = 0.0
    checks = [("sx", (5,)), ("x", (23,)), ("id", (86,)), ("reset", (7,)), ("cz", (22, 23)), ("cz", (23, 22)), ("sx", (0,))]
    for name, qubits in checks:
        ref = SuperOp(torino_noise._local_quantum_errors[name][qubits]).data
        worst = max(worst, float(np.abs(noise.gate_superop(name, qubits) - ref).max()))
    print(f"\ngate error superoperators vs Aer, max |d|: {worst:.2e}")
    assert worst < 1e-12
    assert noise.gate_superop("rz", (5,)) is None and noise.gate_superop("h", (5,)) is None


def test_lam0_matches_on_an_ecr_device():
    from qiskit_ibm_runtime.fake_provider import FakeSherbrooke

    backend = FakeSherbrooke()
    a, b = next(iter(backend.target["ecr"]))
    qc = QuantumCircuit(backend.num_qubits, 2)
    qc.sx(a), qc.x(b), qc.ecr(a, b), qc.delay(900, a, unit="dt"), qc.delay(900, b, unit="dt")
    qc.rz(0.3, a), qc.sx(a), qc.sx(b), qc.measure(a, 0), qc.measure(b, 1)
    ref = _reference(NoiseModel.from_backend(backend, readout_error=False), [qc])[0]
    mine = HiddenTruthDevice("fake_sherbrooke", 0, lam=0.0).exact(qc, readout=False).qubit_marginal(sorted((a, b)))
    print(f"\nsherbrooke lam=0 max |dp|: {np.abs(mine - ref).max():.2e}")
    assert np.abs(mine - ref).max() < TOL


def test_lam0_readout_is_the_public_e0_e1(stock, torino_noise):
    cal = stock.public_calibration()
    (t, ns), _ = disjoint_patches(cal, 2)
    c = assemble([ramsey_program(t, ns, 300, 0.4, ns[0])], 133, cal.timing).circuit
    qs = _measured(c)
    pre = stock.exact(c, readout=False).qubit_marginal(qs)
    post = stock.exact(c).qubit_marginal(qs)
    full = np.ones((1, 1))
    for q in qs:  # ascending qubits = ascending bits; later bits are more significant
        e0, e1 = cal.values[f"e0:{q}"], cal.values[f"e1:{q}"]
        full = np.kron(np.array([[1 - e0, e1], [e0, 1 - e1]]), full)
    assert np.abs(post - full @ pre).max() < 1e-14
    assert np.abs(post - pre).max() > 1e-3

    # Same thing against Aer's own sampling with asymmetric ReadoutErrors from the public values.
    import copy

    nm = copy.deepcopy(torino_noise)
    for q in qs:
        e0, e1 = cal.values[f"e0:{q}"], cal.values[f"e1:{q}"]
        nm.add_readout_error(ReadoutError([[1 - e0, e0], [e1, 1 - e1]]), [q])
    shots = 200_000
    counts = AerSimulator(method="density_matrix", noise_model=nm).run(c, shots=shots, seed_simulator=11).result().get_counts()
    att = stock.exact(c).register("att")
    for i, p in enumerate(att):
        k = counts.get(format(i, f"0{len(qs)}b"), 0)
        assert abs(k - shots * p) < 5 * np.sqrt(shots * p * (1 - p)) + 5
