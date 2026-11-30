"""Helpers shared by hardware-facing providers. This module never imports `qattest.sim`.

Contents
--------
* exceptions: `ConfirmationRequired`, `NotReady`, `JobFailed`, `ResultUnavailable`, `IsaError`,
  `ReadoutError`
* `circuit_results_from_primitive`: SamplerV2 `PrimitiveResult` -> `list[CircuitResult]`
* `validate_isa`: check that circuits can be submitted without transpilation
* `validate_readout`, `register_names`: check that every circuit returns sampler data
* `public_calibration_from_backend`: `PublicCalibration` from a real or fake IBM backend
* `durations_from_target`: gate durations in dt by operation name (for cost estimates)

Conventions: qubit indices are physical; times are seconds; bitstrings are Qiskit order (bit 0 is
the rightmost character).
"""
from __future__ import annotations

import math
import statistics
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any

from qiskit.circuit import Barrier, Delay, Measure
from qiskit.circuit.library import CZGate, RZGate, SXGate, XGate

from ..timing import timing_from_target
from ..types import CircuitResult, CostEstimate, PublicCalibration, pname

# Operations a circuit may contain when only a PublicCalibration is available to check against.
CALIBRATION_OPS = ("sx", "x", "rz", "delay", "measure", "barrier")
# Classes of the operations above: a custom or opaque instruction that merely carries a native
# name is not native.
_CALIBRATION_CLASSES = {
    "sx": SXGate, "x": XGate, "rz": RZGate, "cz": CZGate, "delay": Delay, "measure": Measure, "barrier": Barrier,
}
# Target operations that are never accepted (dynamic circuits are out of scope for attestation).
CONTROL_FLOW_OPS = ("if_else", "for_loop", "while_loop", "switch_case", "box", "break_loop", "continue_loop")


class ConfirmationRequired(Exception):
    """Raised by `submit` when called without `confirm=True`. Carries the cost estimate."""

    def __init__(self, estimate: CostEstimate, backend: str = ""):
        self.estimate = estimate
        self.backend = backend
        super().__init__(
            f"submitting to {backend or 'the backend'} needs confirm=True: about "
            f"{estimate.qpu_seconds:.1f} QPU seconds ({estimate.note})"
        )


class NotReady(Exception):
    """The job has not finished; `result` never waits for it."""

    def __init__(self, job_id: str, status: str):
        self.job_id = job_id
        self.status = status
        super().__init__(f"job {job_id} is not done (status {status})")


class JobFailed(Exception):
    """The job ended in ERROR or CANCELLED."""

    def __init__(self, job_id: str, status: str, message: str = ""):
        self.job_id = job_id
        self.status = status
        self.message = message
        super().__init__(f"job {job_id} ended with status {status}" + (f": {message}" if message else ""))


class ResultUnavailable(Exception):
    """The job is DONE but its result could not be fetched or decoded. The cause is chained."""

    def __init__(self, job_id: str, reason: str):
        self.job_id = job_id
        self.reason = reason
        super().__init__(f"result of job {job_id} is unavailable: {reason}")


class IsaError(ValueError):
    """A circuit cannot run on the device as given (it would need transpilation)."""


class ReadoutError(IsaError):
    """A circuit would return no usable sampler data (see `validate_readout`)."""


# --- results --------------------------------------------------------------------------------------


def circuit_results_from_primitive(
    result,
    circuit_hashes: Sequence[str],
    register_names: Sequence[Sequence[str]] | None = None,
) -> list[CircuitResult]:
    """Convert a SamplerV2 `PrimitiveResult` into one `CircuitResult` per pub.

    `registers[name]` holds the counts of classical register `name`. `joint` holds the counts over
    all registers concatenated by `SamplerPubResult.join_data(names)`: the first register in the
    rightmost characters. For a circuit accepted by `validate_readout` (the registers, in the
    order they were added, cover the clbits in clbit order) with `names` in circuit order, this is
    the Qiskit bitstring over all clbits. For any other circuit it is not.

    Args:
        result: `PrimitiveResult` of a sampler job (classified measurements).
        circuit_hashes: `canonical.circuit_hash` of each submitted circuit, in pub order.
        register_names: per pub, the classical register names in the order they were added to the
            circuit (`register_names(circuit)`). If given, the result must hold exactly these
            registers and `joint` is built in this order. If omitted, the order of the keys of the
            result is used; for local jobs that is circuit order, for jobs decoded from a service
            payload it has not been verified, so pass the names whenever the circuits are known.

    Raises:
        ValueError: the number of pubs, or the registers of a pub, do not match what was given.
    """
    pubs = list(result)
    if len(pubs) != len(circuit_hashes):
        raise ValueError(f"result has {len(pubs)} pubs but {len(circuit_hashes)} circuit hashes were given")
    if register_names is not None and len(register_names) != len(pubs):
        raise ValueError(f"result has {len(pubs)} pubs but register names were given for {len(register_names)}")
    out = []
    for i, (chash, pub) in enumerate(zip(circuit_hashes, pubs)):
        data = pub.data
        names = None
        if register_names is not None:
            names = [str(n) for n in register_names[i]]
            if sorted(names) != sorted(data.keys()):
                raise ValueError(
                    f"pub {i}: result holds registers {sorted(data.keys())}, the circuit has {sorted(names)}"
                )
        registers: dict[str, dict[str, int]] = {}
        shots = 0
        for name in data:
            bits = data[name]
            if not hasattr(bits, "get_counts"):
                raise TypeError(f"register {name!r} holds {type(bits).__name__}, expected a BitArray")
            registers[name] = {str(k): int(v) for k, v in bits.get_counts().items()}
            shots = int(bits.num_shots)
        joint = None
        if registers:
            joint = {str(k): int(v) for k, v in pub.join_data(names).get_counts().items()}
        out.append(CircuitResult(circuit_hash=chash, shots=shots, registers=registers, joint=joint))
    return out


# --- ISA validation -------------------------------------------------------------------------------


def _base_class(op) -> type:
    """Class of an operation, looking through qiskit's singleton subclasses."""
    return getattr(op, "base_class", type(op))


def _check_operation_class(op, expected: type, where: str) -> None:
    if _base_class(op) is not expected:
        raise IsaError(
            f"{where}: is a {_base_class(op).__name__}, not the native {expected.__name__}; "
            "custom or opaque instructions with a native name are not accepted"
        )


def _check_circuit(circuit, cal: PublicCalibration | None, target, label: str) -> None:
    n = cal.num_qubits if cal is not None else target.num_qubits
    if target is not None and cal is not None and target.num_qubits != cal.num_qubits:
        raise IsaError(f"calibration has {cal.num_qubits} qubits but the target has {target.num_qubits}")
    if circuit.num_qubits != n:
        raise IsaError(
            f"{label}: has {circuit.num_qubits} qubits, the device has {n}; "
            "circuits must be laid out on physical qubits"
        )
    if circuit.parameters:
        raise IsaError(f"{label}: has unbound parameters")
    edges = {tuple(e) for e in cal.edges} if cal is not None else None
    target_ops = set(target.operation_names) - set(CONTROL_FLOW_OPS) if target is not None else None
    index = {q: i for i, q in enumerate(circuit.qubits)}
    for pos, inst in enumerate(circuit.data):
        op = inst.operation
        name = op.name
        qargs = tuple(index[q] for q in inst.qubits)
        where = f"{label}: instruction {pos} ({name} on {list(qargs)})"
        if name == "barrier":
            # Only qiskit's own Barrier directive is skipped. An instruction that merely carries
            # the name (a custom gate with a definition, say) must not bypass the checks below.
            _check_operation_class(op, Barrier, where)
            continue
        if name in CONTROL_FLOW_OPS:
            raise IsaError(f"{where}: control flow is not supported")
        if name == "delay":
            if getattr(op, "unit", "dt") != "dt":
                raise IsaError(f"{where}: delay must be given in dt, not {op.unit!r}")
            dur = op.params[0]
            if not isinstance(dur, (int, float)) or dur < 0 or float(dur) != int(dur):
                raise IsaError(f"{where}: delay must be a non-negative integer number of dt")
        if target_ops is not None:
            if name not in target_ops:
                raise IsaError(f"{where}: not a native operation of the target")
            if not target.instruction_supported(name, qargs):
                raise IsaError(f"{where}: the target does not support this operation on these qubits")
            native = target.operation_from_name(name)
            _check_operation_class(op, native if isinstance(native, type) else _base_class(native), where)
        else:
            assert cal is not None  # validate_isa requires a calibration or a target
            allowed = CALIBRATION_OPS + (("cz",) if cal.timing.cz_dt > 0 else ())
            if name not in allowed:
                raise IsaError(f"{where}: not one of the native operations {list(allowed)}")
            _check_operation_class(op, _CALIBRATION_CLASSES[name], where)
        if edges is not None and len(qargs) == 2:
            a, b = sorted(qargs)
            if (a, b) not in edges:
                raise IsaError(f"{where}: qubits {a} and {b} are not coupled")
        if len(qargs) > 2:
            raise IsaError(f"{where}: operations on more than two qubits are not native")


def validate_isa(circuits, cal: PublicCalibration | None = None, target=None) -> None:
    """Raise `IsaError` unless every circuit can run on the device exactly as given.

    Pass a `PublicCalibration`, a qiskit `Target`, or both.

    * Always: the circuit has as many qubits as the device (physical indices), no unbound
      parameters, no control flow, delays in integer dt, no operation on more than two qubits.
    * `barrier` is accepted on any qubits, but only as qiskit's own `Barrier` directive; any
      other instruction named "barrier" is rejected.
    * With `target`: every operation except `barrier` is in the target, supported on its
      qubits (this checks the direction of directed gates such as `ecr`), and an instance of the
      target's own operation class (a custom gate named "sx" is rejected).
    * With `cal`: two-qubit operations act on a coupled pair. With `cal` only, the allowed
      operations are sx, x, rz, delay, measure, barrier and (if `cal.timing.cz_dt > 0`) cz, each
      of the standard qiskit class. `id` and `reset` are accepted only through a `target` that
      lists them, so the two modes differ for those two names.

    Not checked: faulty qubits of a live backend, the delay granularity (`pulse_alignment`) of
    backends where it is not 1, and whether the circuit returns data (`validate_readout`).
    """
    if cal is None and target is None:
        raise ValueError("validate_isa needs a PublicCalibration or a Target")
    if hasattr(circuits, "data") and hasattr(circuits, "num_qubits"):
        circuits = [circuits]
    for i, circuit in enumerate(circuits):
        _check_circuit(circuit, cal, target, f"circuit {i}")


# --- readout validation ---------------------------------------------------------------------------


def register_names(circuit) -> list[str]:
    """Names of the classical registers of `circuit`, in the order they were added."""
    return [str(reg.name) for reg in circuit.cregs]


def _check_readout(circuit, label: str) -> None:
    if not circuit.cregs:
        raise ReadoutError(
            f"{label}: has no classical register, so the sampler returns no data for it and the "
            "result of the whole job cannot be decoded"
        )
    owners: dict[Any, list[str]] = {bit: [] for bit in circuit.clbits}
    for reg in circuit.cregs:
        for bit in reg:
            owners[bit].append(reg.name)
    for i, bit in enumerate(circuit.clbits):
        if not owners[bit]:
            raise ReadoutError(f"{label}: clbit {i} belongs to no classical register; its data would be dropped")
        if len(owners[bit]) > 1:
            raise ReadoutError(f"{label}: clbit {i} belongs to several registers {owners[bit]}")
    # The joint bitstring is the registers concatenated in circuit order; it equals the bitstring
    # over all clbits only if that concatenation is circuit.clbits in order. Registers that
    # permute their clbits also come back with wrong data from the local runtime (0.52).
    if [bit for reg in circuit.cregs for bit in reg] != list(circuit.clbits):
        raise ReadoutError(
            f"{label}: the classical registers {[reg.name for reg in circuit.cregs]}, taken in the order "
            "they were added, do not list the clbits in clbit order; the joint bitstring would not "
            "be the bitstring over all clbits"
        )
    measured: set[str] = set()
    for inst in circuit.data:
        if inst.operation.name == "measure":
            for bit in inst.clbits:
                measured.update(owners[bit])
    missing = [reg.name for reg in circuit.cregs if reg.name not in measured]
    if missing:
        raise ReadoutError(f"{label}: no measurement writes into classical register(s) {missing}")


def validate_readout(circuits) -> None:
    """Raise `ReadoutError` unless every circuit returns sampler data that can be decoded.

    Each circuit must have at least one classical register, every clbit must belong to exactly
    one register, the registers concatenated in the order they were added must be the circuit's
    clbits in clbit order, and every register must be the target of at least one `measure`.
    Circuits built with `QuantumCircuit(n, m)` or `add_register(ClassicalRegister(size, name))`
    meet the layout conditions.

    Why this is checked before submission: in qiskit-ibm-runtime 0.52 a pub without register data
    makes the SamplerV2 result decoder fail for the whole job (bare `StopIteration` in
    `decoders/executor_sampler/post_processor_v0_1.py`), so one such circuit would lose the
    results of every other circuit submitted with it. Clbits outside registers are not returned
    at all, and an unmeasured register comes back as all zeros. With registers that are not laid
    out in clbit order, `CircuitResult.joint` would not be the bitstring over all clbits, and a
    register that permutes its clbits was seen to lose measured values in local execution.

    Not checked: that every clbit of a register is measured (unmeasured clbits read 0), or that a
    clbit is measured only once.
    """
    if hasattr(circuits, "data") and hasattr(circuits, "num_qubits"):
        circuits = [circuits]
    for i, circuit in enumerate(circuits):
        _check_readout(circuit, f"circuit {i}")


# --- public calibration ---------------------------------------------------------------------------


def _finite(x: Any) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _stamp(value: Any) -> str | None:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if value:
        return str(value)
    return None


def _backend_name(backend) -> str:
    name = getattr(backend, "name", None)
    return str(name() if callable(name) else name)


def _properties(backend):
    getter = getattr(backend, "properties", None)
    if getter is None:
        return None
    try:
        return getter()
    except Exception:  # some backends have no properties payload  # noqa: BLE001
        return None


def _qubit_values(q: int, props, target) -> dict[str, float] | None:
    """t1, t2 (s), e0, e1, sxerr of one qubit, or None if any of them is missing or not finite."""
    qp: dict[str, Any] = {}
    if props is not None:
        try:
            qp = {k: v[0] for k, v in props.qubit_property(q).items()}
        except Exception:  # noqa: BLE001
            qp = {}
    tq = None
    if target.qubit_properties is not None and q < len(target.qubit_properties):
        tq = target.qubit_properties[q]
    t1 = _finite(qp.get("T1", getattr(tq, "t1", None)))
    t2 = _finite(qp.get("T2", getattr(tq, "t2", None)))
    # e0 = P(read 1 | prepared 0), e1 = P(read 0 | prepared 1). Fall back to the symmetric
    # readout_error, then to the target's measure error, when the asymmetric values are absent.
    ro = _finite(qp.get("readout_error"))
    if ro is None and "measure" in target.operation_names:
        ip = target["measure"].get((q,))
        ro = _finite(getattr(ip, "error", None))
    e0 = _finite(qp.get("prob_meas1_prep0"))
    e1 = _finite(qp.get("prob_meas0_prep1"))
    e0 = ro if e0 is None else e0
    e1 = ro if e1 is None else e1
    sxerr = None
    if "sx" in target.operation_names:
        sxerr = _finite(getattr(target["sx"].get((q,)), "error", None))
    if sxerr is None and props is not None:
        try:
            sxerr = _finite(props.gate_error("sx", q))
        except Exception:  # noqa: BLE001
            sxerr = None
    vals = {"t1": t1, "t2": t2, "e0": e0, "e1": e1, "sxerr": sxerr}
    if t1 is None or t2 is None or any(v is None for v in vals.values()):
        return None
    if t1 <= 0 or t2 <= 0:
        return None
    return vals  # type: ignore[return-value]


def public_calibration_from_backend(backend) -> PublicCalibration:
    """Read the public calibration of a qiskit `BackendV2` (real `IBMBackend` or fake backend).

    * `edges`: undirected coupled pairs (a < b), sorted, deduplicated, from the coupling map.
    * `values`: "t1:q", "t2:q" (seconds), "e0:q" = P(read 1 | prep 0), "e1:q" = P(read 0 | prep 1),
      "sxerr:q". A qubit is listed with all five values or not at all: qubits with a missing or
      non-finite value are skipped. If the asymmetric readout probabilities are absent, e0 and e1
      both take the symmetric `readout_error`.
    * `stamp`: `properties().last_update_date` as UTC "YYYY-MM-DDTHH:MM:SSZ"; if there is none, the
      backend's `calibration_id`, else "unknown".
    * `timing`: `qattest.timing.timing_from_target` (median durations), with `rep_delay` taken from
      `configuration().default_rep_delay` when the backend reports one.

    The values are whatever the backend object currently holds; this function does not refresh it.
    """
    target = backend.target
    props = _properties(backend)
    cmap = backend.coupling_map
    edges = sorted({(min(a, b), max(a, b)) for a, b in (cmap.get_edges() if cmap is not None else []) if a != b})
    values: dict[str, float] = {}
    for q in range(target.num_qubits):
        vals = _qubit_values(q, props, target)
        if vals is None:
            continue
        for kind, v in vals.items():
            values[pname(kind, q)] = v
    stamp = _stamp(getattr(props, "last_update_date", None)) or _stamp(getattr(backend, "calibration_id", None))
    timing = timing_from_target(target)
    rep_delay = None
    try:
        rep_delay = _finite(getattr(backend.configuration(), "default_rep_delay", None))
    except Exception:  # noqa: BLE001
        rep_delay = None
    if rep_delay is not None and rep_delay >= 0:
        timing = timing.model_copy(update={"rep_delay": rep_delay})
    return PublicCalibration(
        backend=_backend_name(backend),
        num_qubits=target.num_qubits,
        edges=edges,
        timing=timing,
        stamp=stamp or "unknown",
        values=values,
    )


def durations_from_target(target) -> dict[str, int]:
    """Median duration in dt of every fixed-duration target operation, by name.

    Operations without a reported duration and control-flow operations are left out; `delay` is
    left out because its duration is its parameter.
    """
    dt = target.dt
    out: dict[str, int] = {}
    for name in target.operation_names:
        if name in CONTROL_FLOW_OPS or name == "delay":
            continue
        try:
            props = target[name]
        except KeyError:
            continue
        durs = [p.duration for p in props.values() if p is not None and p.duration is not None]
        if durs:
            out[name] = round(statistics.median(durs) / dt)
    return out
