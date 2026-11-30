"""QPU time estimates for a sampler job.

Model (an estimate, not IBM's billing formula):

    qpu_seconds = n_circuits * shots * (max_circuit_duration_s + rep_delay) + overhead_s

Every shot of every circuit is charged the duration of the longest circuit plus the repetition
delay. `overhead_s` stands for per-job fixed time (loading, calibration of the control system);
its default is a placeholder that has not been checked against billed usage. Compare with the
`usage` recorded in the job metadata after a real run.

All durations are seconds unless the name ends in `_dt` (multiples of the backend sample time).
"""
from __future__ import annotations

import math
import operator
from collections.abc import Mapping, Sequence
from typing import Any

from .types import CostEstimate, DeviceTiming

DEFAULT_OVERHEAD_S = 2.0  # placeholder for fixed per-job time; not measured on hardware

_DELAY_UNIT_S = {"s": 1.0, "ms": 1e-3, "us": 1e-6, "ns": 1e-9, "ps": 1e-12}
_ZERO_DURATION = ("rz", "barrier")


def estimate_cost(
    n_circuits: int,
    shots: int,
    max_circuit_duration_s: float,
    rep_delay: float,
    overhead_s: float = DEFAULT_OVERHEAD_S,
) -> CostEstimate:
    """Estimated QPU seconds of one job (see the module docstring for the formula).

    Args:
        n_circuits: number of circuits (pubs) in the job.
        shots: shots per circuit.
        max_circuit_duration_s: duration of the longest circuit including measurement, seconds.
        rep_delay: idle time between shots, seconds.
        overhead_s: fixed per-job time, seconds.

    Raises TypeError if `n_circuits` or `shots` is not an integer (they are not rounded).
    """
    n_circuits, shots = operator.index(n_circuits), operator.index(shots)
    if n_circuits < 0 or shots < 0:
        raise ValueError("n_circuits and shots must be non-negative")
    if not all(math.isfinite(float(v)) for v in (max_circuit_duration_s, rep_delay, overhead_s)):
        raise ValueError("durations must be finite")
    if max_circuit_duration_s < 0 or rep_delay < 0 or overhead_s < 0:
        raise ValueError("durations must be non-negative")
    per_shot = float(max_circuit_duration_s) + float(rep_delay)
    qpu = int(n_circuits) * int(shots) * per_shot + float(overhead_s)
    note = (
        f"{int(n_circuits)} circuits x {int(shots)} shots x "
        f"({max_circuit_duration_s * 1e6:.2f} us circuit + {rep_delay * 1e6:.1f} us rep_delay) "
        f"+ {overhead_s:g} s overhead; estimate only, not a billing figure"
    )
    return CostEstimate(circuits=int(n_circuits), shots=int(shots), qpu_seconds=qpu, note=note)


def instruction_duration_dt(
    name: str,
    params: Sequence[Any],
    unit: str | None,
    timing: DeviceTiming,
    durations_dt: Mapping[str, int] | None = None,
) -> int:
    """Duration in dt of one instruction.

    sx / x / cz / measure come from `timing`; rz and barrier take no time; a delay takes its own
    duration (unit "dt", or an SI unit rounded to the nearest dt). `durations_dt` adds or
    overrides gate durations by name (for example {"ecr": 165}). Unknown names raise ValueError.
    """
    if durations_dt and name in durations_dt:
        return int(durations_dt[name])
    if name in _ZERO_DURATION:
        return 0
    if name == "delay":
        value = float(params[0])
        if unit in (None, "dt"):
            return round(value)
        if unit in _DELAY_UNIT_S:
            return max(0, round(value * _DELAY_UNIT_S[unit] / timing.dt))
        raise ValueError(f"unsupported delay unit {unit!r}")
    if name == "sx":
        return timing.sx_dt
    if name == "x":
        return timing.x_dt
    if name == "measure":
        return timing.meas_dt
    if name == "cz":
        if timing.cz_dt <= 0:
            raise ValueError("timing has no cz duration (cz_dt == 0)")
        return timing.cz_dt
    raise ValueError(f"no duration known for instruction {name!r}")


def circuit_duration_dt(
    circuit, timing: DeviceTiming, durations_dt: Mapping[str, int] | None = None
) -> int:
    """Length in dt of a circuit with explicit delays, scheduled as-soon-as-possible.

    Every instruction starts when all of its qubits are free. A barrier aligns its qubits to the
    latest of them. The result is the time at which the last qubit becomes free, so it includes
    measurement. This is the timeline `program.assemble` produces; it is not read back from the
    backend's scheduler.
    """
    index = {q: i for i, q in enumerate(circuit.qubits)}
    free = [0] * circuit.num_qubits
    for inst in circuit.data:
        op = inst.operation
        qubits = [index[q] for q in inst.qubits]
        if not qubits:
            continue
        unit = getattr(op, "unit", None) if op.name == "delay" else None
        dur = instruction_duration_dt(op.name, op.params, unit, timing, durations_dt)
        start = max(free[q] for q in qubits)
        for q in qubits:
            free[q] = start + dur
    return max(free, default=0)


def circuit_duration_s(
    circuit, timing: DeviceTiming, durations_dt: Mapping[str, int] | None = None
) -> float:
    """`circuit_duration_dt` converted to seconds."""
    return circuit_duration_dt(circuit, timing, durations_dt) * timing.dt


def max_circuit_duration_s(
    circuits: Sequence[Any], timing: DeviceTiming, durations_dt: Mapping[str, int] | None = None
) -> float:
    """Duration in seconds of the longest circuit (0.0 for an empty list)."""
    return max((circuit_duration_s(c, timing, durations_dt) for c in circuits), default=0.0)


def estimate_cost_for_circuits(
    circuits: Sequence[Any],
    shots: int,
    timing: DeviceTiming,
    overhead_s: float = DEFAULT_OVERHEAD_S,
    durations_dt: Mapping[str, int] | None = None,
) -> CostEstimate:
    """`estimate_cost` with the circuit duration computed from the circuits and `timing.rep_delay`."""
    longest = max_circuit_duration_s(circuits, timing, durations_dt)
    return estimate_cost(len(circuits), shots, longest, timing.rep_delay, overhead_s)
