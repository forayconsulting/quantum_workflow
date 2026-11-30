"""Device timing helpers."""
from __future__ import annotations

from .types import DeviceTiming


def timing_from_target(target, ref_qubit: int | None = None) -> DeviceTiming:
    """Read gate durations (in dt) from a qiskit Target. Uses the median over qubits."""
    import statistics

    dt = target.dt

    def med(name: str) -> int:
        if name not in target.operation_names:
            return 0
        durs = [p.duration for p in target[name].values() if p is not None and p.duration]
        return round(statistics.median(durs) / dt) if durs else 0

    return DeviceTiming(dt=dt, sx_dt=med("sx"), x_dt=med("x"), cz_dt=med("cz"), meas_dt=med("measure"))


def seconds_to_dt(seconds: float, timing: DeviceTiming) -> int:
    return max(0, round(seconds / timing.dt))


def dt_to_seconds(n_dt: int, timing: DeviceTiming) -> float:
    return n_dt * timing.dt
