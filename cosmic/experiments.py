"""Circuits for the exploration. Each function returns (circuits, circuit_seconds)."""

from qiskit import ClassicalRegister, QuantumCircuit

N = 156
MEAS_S = 1.66e-6


def stare(prep_x=range(N)):
    """X on the chosen qubits, then measure all qubits once."""
    qc = QuantumCircuit(N)
    cr = ClassicalRegister(N, "c")
    qc.add_register(cr)
    for q in prep_x:
        qc.x(q)
    qc.measure(range(N), cr)
    return [qc], MEAS_S + 0.1e-6


def inshot(rounds=50):
    """Measure all qubits, flip all qubits, repeated. Bit index is round * N + qubit."""
    qc = QuantumCircuit(N)
    cr = ClassicalRegister(N * rounds, "c")
    qc.add_register(cr)
    for r in range(rounds):
        qc.measure(range(N), cr[r * N : (r + 1) * N])
        if r < rounds - 1:
            for q in range(N):
                qc.x(q)
    return [qc], rounds * (MEAS_S + 0.05e-6)
