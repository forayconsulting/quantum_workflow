"""qattest.cost: the estimate formula and circuit durations from explicit delays."""
import pytest
from qiskit import QuantumCircuit

from qattest.cost import (
    DEFAULT_OVERHEAD_S,
    circuit_duration_dt,
    circuit_duration_s,
    estimate_cost,
    estimate_cost_for_circuits,
    max_circuit_duration_s,
)
from qattest.program import Op, PatchProgram, assemble, program_duration
from qattest.types import DeviceTiming

TIMING = DeviceTiming(dt=4e-9, sx_dt=8, x_dt=8, cz_dt=17, meas_dt=390, rep_delay=250e-6)


def test_estimate_formula():
    est = estimate_cost(4, 512, 10e-6, 250e-6, 2.0)
    assert est.circuits == 4 and est.shots == 512
    assert est.qpu_seconds == pytest.approx(4 * 512 * 260e-6 + 2.0)
    assert "estimate" in est.note


def test_estimate_default_overhead_and_validation():
    assert estimate_cost(0, 100, 1e-6, 1e-4).qpu_seconds == pytest.approx(DEFAULT_OVERHEAD_S)
    with pytest.raises(ValueError):
        estimate_cost(-1, 100, 1e-6, 1e-4)
    with pytest.raises(ValueError):
        estimate_cost(1, 100, -1e-6, 1e-4)


def test_duration_matches_assembled_program():
    ramsey = PatchProgram(
        qubits=(1, 0, 2),
        moments=(
            (Op("x", (0,)),),
            (Op("sx", (1,)),),
            (Op("delay", (1,), 500), Op("delay", (0,), 500), Op("delay", (2,), 500)),
            (Op("rz", (1,), 0.3),),
            (Op("sx", (1,)),),
        ),
    )
    short = PatchProgram(qubits=(10,), moments=((Op("sx", (10,)),),))
    cz = PatchProgram(qubits=(20, 21), moments=((Op("sx", (20,)),), (Op("cz", (20, 21)),)))
    asm = assemble([ramsey, short, cz], 133, TIMING)
    longest = max(program_duration(p, TIMING) for p in (ramsey, short, cz))
    assert longest == 8 + 8 + 500 + 0 + 8
    assert circuit_duration_dt(asm.circuit, TIMING) == longest + TIMING.meas_dt
    assert circuit_duration_s(asm.circuit, TIMING) == pytest.approx((longest + 390) * 4e-9)


def test_barrier_aligns_and_parallel_qubits_do_not_add():
    qc = QuantumCircuit(3, 1)
    qc.delay(100, 0, unit="dt")
    qc.sx(1)
    assert circuit_duration_dt(qc, TIMING) == 100
    qc.barrier([0, 1])
    qc.x(1)  # starts at 100 because of the barrier
    assert circuit_duration_dt(qc, TIMING) == 108
    qc.measure(2, 0)  # independent qubit
    assert circuit_duration_dt(qc, TIMING) == 390


def test_delay_units_and_unknown_ops():
    qc = QuantumCircuit(1)
    qc.delay(1.0, 0, unit="us")
    assert circuit_duration_dt(qc, TIMING) == 250
    bad = QuantumCircuit(2)
    bad.ecr(0, 1)
    with pytest.raises(ValueError, match="ecr"):
        circuit_duration_dt(bad, TIMING)
    assert circuit_duration_dt(bad, TIMING, {"ecr": 165}) == 165
    no_cz = TIMING.model_copy(update={"cz_dt": 0})
    czc = QuantumCircuit(2)
    czc.cz(0, 1)
    with pytest.raises(ValueError, match="cz"):
        circuit_duration_dt(czc, no_cz)


def test_estimate_for_circuits_uses_longest_and_rep_delay():
    a = QuantumCircuit(2, 1)
    a.sx(0)
    a.measure(0, 0)
    b = QuantumCircuit(2, 1)
    b.delay(1000, 0, unit="dt")
    b.measure(0, 0)
    assert max_circuit_duration_s([a, b], TIMING) == pytest.approx(1390 * 4e-9)
    assert max_circuit_duration_s([], TIMING) == 0.0
    est = estimate_cost_for_circuits([a, b], 100, TIMING, overhead_s=0.0)
    assert est.qpu_seconds == pytest.approx(2 * 100 * (1390 * 4e-9 + 250e-6))


@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
def test_estimate_rejects_non_finite_durations(bad):
    for args in ((1, 1, bad, 0.0, 0.0), (1, 1, 1e-6, bad, 0.0), (1, 1, 1e-6, 0.0, bad)):
        with pytest.raises(ValueError):
            estimate_cost(*args)


@pytest.mark.parametrize("n_circuits, shots", [(2, 2.5), (1.5, 10), (1, "10")])
def test_estimate_does_not_round_counts(n_circuits, shots):
    with pytest.raises(TypeError):
        estimate_cost(n_circuits, shots, 1e-6, 1e-4)
