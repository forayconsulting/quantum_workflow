"""`IBMProvider`: the `DeviceProvider` for IBM Quantum hardware (qiskit-ibm-runtime SamplerV2).

In qiskit-ibm-runtime 0.52 `SamplerV2` is the client-side sampler built on the `executor`
program. With gate and measurement twirling off and dynamical decoupling off, its `prepare` step
wraps each circuit unchanged in a `CircuitItem`; it does no ISA check of its own.

Credentials
-----------
This module has no token or API-key parameter and never saves an account. Unless a service object
is passed in, the first call that needs one runs `QiskitRuntimeService()` with no arguments, which
reads the account saved on this machine or the `QISKIT_IBM_TOKEN` / `QISKIT_IBM_INSTANCE`
environment variables.

Submission
----------
`submit` sends the circuits exactly as given: no transpilation, no layout, no scheduling. They are
checked first: `providers.base.validate_isa` (native operations on physical qubits) and
`providers.base.validate_readout` (every circuit has classical registers that are measured into;
a circuit without one would make the result of the whole job undecodable). The sampler options set on every job are listed in
`SAMPLER_OPTIONS_SET`; error suppression that would rewrite the circuits is switched off.
`submit` spends QPU time, so it refuses to run without `confirm=True` and raises
`ConfirmationRequired` with a `CostEstimate` instead.

Nothing here waits for a queue: `status` reports the current state and `result` raises `NotReady`
unless the job is DONE.

Local mode
----------
`backend_factory` (a callable name -> backend) replaces the service, for tests with fake backends
(`SamplerV2(mode=FakeTorino())` simulates locally). A provider built this way reports
`provider_name = "simulated"`.

Hardware label
--------------
`JobHandle.provider` and `DeviceInfo.provider` are "ibm" only for a backend that `_is_hardware`
accepts: an `IBMBackend` whose `is_mock` is False and whose `configuration().simulator` is False.
Fake backends, the service's mock devices (`QiskitRuntimeService.backend(name)` resolves names
with `include_mocks=True`) and service simulators are labelled "simulated". The check fails
closed: a backend or job whose kind cannot be established is labelled "simulated". It relies on
what the service reports about the backend; it was read from the qiskit-ibm-runtime 0.52.1
source and has not been exercised against a live mock device.
"""
from __future__ import annotations

import operator
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ..canonical import circuit_hash
from ..cost import DEFAULT_OVERHEAD_S, estimate_cost, max_circuit_duration_s
from ..types import CircuitResult, CostEstimate, DeviceInfo, JobHandle, PublicCalibration
from .base import (
    ConfirmationRequired,
    JobFailed,
    NotReady,
    ReadoutError,
    ResultUnavailable,
    circuit_results_from_primitive,
    durations_from_target,
    public_calibration_from_backend,
    register_names,
    validate_isa,
    validate_readout,
)

# Option paths set on the SamplerV2 of every job (values: see `IBMProvider._make_sampler`).
SAMPLER_OPTIONS_SET = (
    "default_shots",
    "dynamical_decoupling.enable",
    "twirling.enable_gates",
    "twirling.enable_measure",
    "environment.job_tags",
)

# qiskit-ibm-runtime job status -> JobHandle.status
_STATUS_MAP = {
    "INITIALIZING": "QUEUED",
    "QUEUED": "QUEUED",
    "VALIDATING": "QUEUED",
    "RUNNING": "RUNNING",
    "DONE": "DONE",
    "ERROR": "ERROR",
    "CANCELLED": "CANCELLED",
}


class CostLimitExceeded(Exception):
    """The estimated QPU time of a submission is above the provider's `max_qpu_seconds`."""

    def __init__(self, estimate: CostEstimate, limit: float, *, total: float | None = None):
        self.estimate = estimate
        self.limit = limit
        self.total = estimate.qpu_seconds if total is None else float(total)
        what = "" if total is None else " for all jobs of the submission together"
        super().__init__(f"estimated {self.total:.1f} QPU seconds{what} exceeds the limit of {limit:.1f}")


@dataclass
class _JobRecord:
    job: Any
    backend: str = ""
    provider: str = ""
    circuit_hashes: list[str] | None = None
    register_names: list[list[str]] | None = None  # per circuit, creg names in circuit order
    info: dict[str, Any] = field(default_factory=dict)


def _is_ibm_backend(backend) -> bool:
    """True for a service backend object (`IBMBackend`), including mock devices and simulators.

    This says which API the object has (`refresh()`), not whether it is hardware: see `_is_hardware`.
    """
    from qiskit_ibm_runtime import IBMBackend

    return isinstance(backend, IBMBackend)


def _is_hardware(backend) -> bool:
    """True only for an `IBMBackend` that reports itself as a real device.

    Requires `backend.is_mock is False` (mock devices of the service are `IBMBackend` objects too)
    and `backend.configuration().simulator is False`. Anything else, including a backend where
    either flag is missing or cannot be read, is not hardware.
    """
    if not _is_ibm_backend(backend):
        return False
    try:
        if getattr(backend, "is_mock", None) is not False:
            return False
        return getattr(backend.configuration(), "simulator", None) is False
    except Exception:  # noqa: BLE001
        return False


_MISSING = object()


def _job_backend(job):
    """Backend object of a job without waiting, or None if it is not known.

    `RuntimeJobV2.backend()` calls `wait_for_final_state(timeout=None)` when the job object holds
    no backend, which would block on the queue; so for objects that have a `_backend` attribute
    only that attribute is read. Other job objects are asked through `backend()`.
    """
    held = getattr(job, "_backend", _MISSING)
    if held is not _MISSING:
        return held
    try:
        return job.backend()
    except Exception:  # noqa: BLE001
        return None


def _shots(shots: Any) -> int:
    """`shots` as an int. Raises TypeError for anything that is not an integer (2.5, "100", True)."""
    if isinstance(shots, bool):
        raise TypeError("shots must be an integer, not a bool")
    try:
        return operator.index(shots)
    except TypeError:
        raise TypeError(f"shots must be an integer, not {type(shots).__name__}") from None


def _tags(tags: Any) -> list[str]:
    """`tags` as a list of strings; a single string is one tag, not a sequence of characters."""
    if isinstance(tags, str):
        return [tags]
    return [str(t) for t in tags]


def _jsonable(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, datetime):
        return obj.isoformat()
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    return str(obj)


class IBMProvider:
    """IBM Quantum devices behind the `DeviceProvider` interface.

    Args:
        service: a ready `QiskitRuntimeService` (or compatible object with `backend(name)`,
            `backends()` and `job(job_id)`). If omitted and no `backend_factory` is given,
            `QiskitRuntimeService()` is created without arguments on first use.
        backend_factory: `name -> backend`, used instead of a service (local tests with fake
            backends). Jobs are then only known to this provider instance.
        device_names: names reported by `list_devices` when `backend_factory` is used.
        overhead_s: fixed per-job seconds added to cost estimates (see `qattest.cost`).
        max_qpu_seconds: if set, `submit` raises `CostLimitExceeded` for larger estimates.
        rep_delay: seconds; if set, sent as `execution.rep_delay` and used in cost estimates.
            By default the option is left unset and the backend's default applies.
        seed_simulator: seed set as `simulator.seed_simulator` for every backend that is not
            hardware (`_is_hardware`); never set on hardware. In qiskit-ibm-runtime 0.52 the
            option is only read by the local (fake backend) execution path.
    """

    def __init__(
        self,
        service: Any = None,
        backend_factory: Callable[[str], Any] | None = None,
        *,
        device_names: Sequence[str] = (),
        overhead_s: float = DEFAULT_OVERHEAD_S,
        max_qpu_seconds: float | None = None,
        rep_delay: float | None = None,
        seed_simulator: int | None = None,
    ):
        if service is not None and backend_factory is not None:
            raise ValueError("pass a service or a backend_factory, not both")
        self.provider_name = "ibm" if backend_factory is None else "simulated"
        self._service = service
        self._backend_factory = backend_factory
        self._device_names = list(device_names)
        self.overhead_s = float(overhead_s)
        self.max_qpu_seconds = None if max_qpu_seconds is None else float(max_qpu_seconds)
        self.rep_delay = None if rep_delay is None else float(rep_delay)
        self.seed_simulator = seed_simulator
        self._backends: dict[str, Any] = {}
        self._jobs: dict[str, _JobRecord] = {}
        self._lock = threading.RLock()

    # --- service and backends --------------------------------------------------------------------
    def _get_service(self):
        with self._lock:
            if self._service is None:
                from qiskit_ibm_runtime import QiskitRuntimeService

                # No arguments on purpose: saved account or QISKIT_IBM_TOKEN / QISKIT_IBM_INSTANCE.
                self._service = QiskitRuntimeService()
            return self._service

    def _backend(self, name: str):
        with self._lock:
            if name not in self._backends:
                if self._backend_factory is not None:
                    self._backends[name] = self._backend_factory(name)
                else:
                    self._backends[name] = self._get_service().backend(name)
            return self._backends[name]

    def _provider_label(self, backend) -> str:
        return "ibm" if _is_hardware(backend) else "simulated"

    # --- DeviceProvider: discovery -----------------------------------------------------------------
    def list_devices(self) -> list[DeviceInfo]:
        """Devices of the account, or `device_names` in local mode.

        On a real service this is one call for the backend list plus, per backend, whatever
        `backend.num_qubits` needs (in qiskit-ibm-runtime 0.52 it builds the target, which
        fetches that backend's properties), so it can be slow on accounts with many backends.
        """
        if self._backend_factory is not None:
            with self._lock:
                names = list(dict.fromkeys([*self._device_names, *self._backends]))
            backends = [(n, self._backend(n)) for n in names]
        else:
            backends = [(b.name, b) for b in self._get_service().backends()]
            with self._lock:
                for name, b in backends:
                    self._backends.setdefault(name, b)
        out = []
        for name, b in backends:
            real = _is_hardware(b)
            out.append(
                DeviceInfo(
                    name=name,
                    provider=self._provider_label(b),
                    num_qubits=int(b.num_qubits),
                    simulated=not real,
                    description=self._describe(b, real),
                )
            )
        return out

    @staticmethod
    def _describe(b, real: bool) -> str:
        if real:
            return "IBM Quantum backend"
        if _is_ibm_backend(b):
            return "IBM service backend that is a mock device or a simulator (not hardware)"
        return f"local simulation of {b.name} (fake backend)"

    def public_calibration(self, backend: str, *, refresh: bool = True) -> PublicCalibration:
        """Public calibration of `backend`; `.backend` is the name it was asked under.

        With `refresh=True` an `IBMBackend` (hardware or not) re-downloads its configuration and properties
        first (network calls). Fake backends are static snapshots and are never refreshed.
        """
        b = self._backend(backend)
        if refresh and _is_ibm_backend(b):
            b.refresh()
        cal = public_calibration_from_backend(b)
        if self.rep_delay is not None:
            cal = cal.model_copy(update={"timing": cal.timing.model_copy(update={"rep_delay": self.rep_delay})})
        return cal.model_copy(update={"backend": backend})

    # --- cost --------------------------------------------------------------------------------------
    def estimate(self, backend: str, circuits: Sequence[Any], shots: int) -> CostEstimate:
        """Estimated QPU seconds of running `circuits` with `shots` each.

        The circuits get the same checks as in `submit` (ISA and readout).
        """
        b = self._backend(backend)
        cal = self.public_calibration(backend, refresh=False)
        validate_isa(list(circuits), cal=cal, target=b.target)
        validate_readout(list(circuits))
        return self._estimate(b, cal, list(circuits), _shots(shots))

    def precheck_jobs(self, backend: str, jobs: Sequence[Sequence[Any]], shots: int) -> float:
        """Check every job of a multi-job submission before the first one is sent.

        Runs the checks `submit` runs per job (ISA, readout, backend limits, `max_qpu_seconds`) on
        all jobs, and compares the summed estimate with `max_qpu_seconds`, which is a limit on the
        whole submission, not only on each job. Returns the summed estimate in seconds. Raises what
        `submit` would raise; `CostLimitExceeded` carries the estimate of the first job and the
        message gives the sum.
        """
        shots = _shots(shots)
        b = self._backend(backend)
        cal = self.public_calibration(backend, refresh=False)
        total = 0.0
        first: CostEstimate | None = None
        for circuits in jobs:
            circuits = list(circuits)
            if not circuits:
                raise ValueError("no circuits to submit")
            validate_isa(circuits, cal=cal, target=b.target)
            validate_readout(circuits)
            self._check_limits(b, len(circuits), shots)
            estimate = self._estimate(b, cal, circuits, shots)
            first = first or estimate
            total += estimate.qpu_seconds
        if first is not None and self.max_qpu_seconds is not None and total > self.max_qpu_seconds:
            raise CostLimitExceeded(first, self.max_qpu_seconds, total=total)
        return total

    def _estimate(self, b, cal: PublicCalibration, circuits: list, shots: int) -> CostEstimate:
        longest = max_circuit_duration_s(circuits, cal.timing, durations_from_target(b.target))
        return estimate_cost(len(circuits), shots, longest, cal.timing.rep_delay, self.overhead_s)

    # --- DeviceProvider: jobs ----------------------------------------------------------------------
    def _make_sampler(self, b, shots: int, tags: Sequence[str]):
        """SamplerV2 in job mode on `b` with the options of `SAMPLER_OPTIONS_SET`."""
        from qiskit_ibm_runtime import SamplerV2

        sampler = SamplerV2(mode=b)
        sampler.options.default_shots = _shots(shots)
        sampler.options.dynamical_decoupling.enable = False
        sampler.options.twirling.enable_gates = False
        sampler.options.twirling.enable_measure = False
        sampler.options.environment.job_tags = _tags(tags)
        if self.rep_delay is not None:
            sampler.options.execution.rep_delay = self.rep_delay
        if self.seed_simulator is not None and not _is_hardware(b):
            sampler.options.simulator.seed_simulator = int(self.seed_simulator)
        return sampler

    def _check_limits(self, b, n_circuits: int, shots: int) -> None:
        """Compare the job with the limits the backend reports; limits it does not report are skipped."""
        try:
            config = b.configuration()
        except Exception:  # noqa: BLE001
            config = None
        max_shots = getattr(config, "max_shots", None)
        if isinstance(max_shots, int) and shots > max_shots:
            raise ValueError(f"shots={shots} exceeds the backend limit of {max_shots}")
        max_circuits = getattr(b, "max_circuits", None) or getattr(config, "max_experiments", None)
        if isinstance(max_circuits, int) and n_circuits > max_circuits:
            raise ValueError(f"{n_circuits} circuits exceed the backend limit of {max_circuits} per job")
        rng = getattr(config, "rep_delay_range", None)
        if (
            self.rep_delay is not None
            and rng is not None
            and len(rng) == 2
            and not float(rng[0]) <= self.rep_delay <= float(rng[1])
        ):
            raise ValueError(f"rep_delay={self.rep_delay} s is outside the backend range {list(rng)}")

    def submit(
        self,
        backend: str,
        circuits: Sequence[Any],
        shots: int,
        *,
        tags: Sequence[str] = (),
        confirm: bool = False,
    ) -> JobHandle:
        """Submit `circuits` unchanged as one sampler job. Returns without waiting.

        Raises:
            IsaError: a circuit is not native to the backend (checked before anything is sent).
            ReadoutError: (an `IsaError`) a circuit has no classical register, a clbit outside
                the registers, or a register no measurement writes into. Such a circuit is never
                sent, because it would make the result of the whole job undecodable.
            TypeError: `shots` is not an integer.
            ValueError: no circuits, non-positive shots, or more shots / circuits than the
                backend reports as its limit, or `rep_delay` outside its reported range.
            CostLimitExceeded: the estimate is above `max_qpu_seconds`.
            ConfirmationRequired: `confirm` is not True; carries the `CostEstimate`.
        """
        circuits = list(circuits)
        shots = _shots(shots)
        tags = _tags(tags)
        if not circuits:
            raise ValueError("no circuits to submit")
        if shots <= 0:
            raise ValueError("shots must be positive")
        b = self._backend(backend)
        cal = self.public_calibration(backend, refresh=False)
        validate_isa(circuits, cal=cal, target=b.target)
        validate_readout(circuits)
        self._check_limits(b, len(circuits), shots)
        estimate = self._estimate(b, cal, circuits, shots)
        if self.max_qpu_seconds is not None and estimate.qpu_seconds > self.max_qpu_seconds:
            raise CostLimitExceeded(estimate, self.max_qpu_seconds)
        if confirm is not True:
            raise ConfirmationRequired(estimate, backend)

        hashes = [circuit_hash(c) for c in circuits]
        sampler = self._make_sampler(b, shots, tags)
        job = sampler.run(circuits)
        job_id = str(job.job_id())
        record = _JobRecord(
            job=job,
            backend=backend,
            provider=self._provider_label(b),
            circuit_hashes=hashes,
            register_names=[register_names(c) for c in circuits],
            info={
                "tags": list(tags),
                "shots": shots,
                "circuits": len(circuits),
                "estimate_qpu_seconds": estimate.qpu_seconds,
                "sampler_options": {
                    "default_shots": shots,
                    "dynamical_decoupling.enable": False,
                    "twirling.enable_gates": False,
                    "twirling.enable_measure": False,
                    "environment.job_tags": list(tags),
                    **({"execution.rep_delay": self.rep_delay} if self.rep_delay is not None else {}),
                },
            },
        )
        with self._lock:
            self._jobs[job_id] = record
        return self._handle(job_id, record)

    def _record(self, job_id: str) -> _JobRecord:
        with self._lock:
            if job_id in self._jobs:
                return self._jobs[job_id]
        if self._backend_factory is not None:
            raise KeyError(f"unknown job id {job_id!r}")
        job = self._get_service().job(job_id)  # jobs from an earlier process
        b = _job_backend(job)
        if b is None:
            # Backend not known yet: label fails closed and the record is not cached, so a later
            # call can pick the backend up.
            return _JobRecord(job=job, backend="", provider="simulated")
        record = _JobRecord(job=job, backend=str(getattr(b, "name", "")), provider=self._provider_label(b))
        with self._lock:
            return self._jobs.setdefault(job_id, record)

    @staticmethod
    def _status_of(job) -> str:
        raw = job.status()
        raw = str(getattr(raw, "name", raw)).upper()
        return _STATUS_MAP.get(raw, raw)

    def _handle(self, job_id: str, record: _JobRecord) -> JobHandle:
        return JobHandle(
            job_id=job_id, backend=record.backend, provider=record.provider, status=self._status_of(record.job)
        )

    def status(self, job_id: str) -> JobHandle:
        """Current state of the job: QUEUED | RUNNING | DONE | ERROR | CANCELLED. Does not wait."""
        return self._handle(job_id, self._record(job_id))

    def result(self, job_id: str, *, circuit_hashes: Sequence[str] | None = None) -> list[CircuitResult]:
        """Results of a finished job, one `CircuitResult` per submitted circuit, in order.

        The circuit hashes and register names come from what `submit` recorded or, for a job this
        object did not submit, are recomputed from the circuits stored in the job's inputs (one
        download of the job parameters; the outcome is kept for later calls on this object).
        `circuit_hashes` is an expectation, not a source: if given, it is compared with those
        hashes and a mismatch raises `ValueError`. Only when the circuits cannot be recovered from
        the job inputs are the given hashes used as they are, for that call only (and `joint` then
        follows the register order of the result payload).

        Raises:
            NotReady: the job is queued or running (this method never waits).
            JobFailed: the job ended in ERROR or CANCELLED.
            ResultUnavailable: the job is DONE but its result could not be fetched or decoded;
                or the job was not submitted by this object and either its circuits could not be
                read from the job inputs while no `circuit_hashes` were given, or its circuits
                fail `validate_readout` (their `joint` could not be built correctly).
            ValueError: `circuit_hashes` differs from the hashes of the submitted circuits, or
                the result does not have the registers of the submitted circuits.
        """
        record = self._record(job_id)
        status = self._status_of(record.job)
        if status in ("ERROR", "CANCELLED"):
            message = ""
            try:
                message = str(record.job.error_message() or "")
            except Exception:  # noqa: BLE001, S110
                pass
            raise JobFailed(job_id, status, message)
        if status != "DONE":
            raise NotReady(job_id, status)
        try:
            primitive_result = record.job.result()
        except Exception as exc:  # includes the decoder's bare StopIteration for pubs without data
            raise ResultUnavailable(job_id, f"{type(exc).__name__}: {exc}") from exc
        hashes, names = record.circuit_hashes, record.register_names
        if hashes is None:
            try:
                submitted = self._circuits_from_inputs(record.job)
                hashes = [circuit_hash(c) for c in submitted]
                names = [register_names(c) for c in submitted]
            except Exception as exc:  # network errors and unexpected input shapes included
                if circuit_hashes is None:
                    raise ResultUnavailable(
                        job_id,
                        "the submitted circuits could not be read from the job inputs "
                        f"({type(exc).__name__}: {exc}); pass circuit_hashes to result()",
                    ) from exc
                hashes, names = [str(h) for h in circuit_hashes], None
            else:
                try:
                    validate_readout(submitted)
                except ReadoutError as exc:
                    raise ResultUnavailable(job_id, f"the job was not submitted through this provider: {exc}") from exc
                record.circuit_hashes, record.register_names = hashes, names
        if circuit_hashes is not None and [str(h) for h in circuit_hashes] != hashes:
            raise ValueError(f"job {job_id}: the given circuit_hashes differ from the submitted circuits")
        if primitive_result is None or not hasattr(primitive_result, "__iter__"):
            raise ResultUnavailable(job_id, f"the job returned no sampler result ({type(primitive_result).__name__})")
        try:
            return circuit_results_from_primitive(primitive_result, hashes, names)
        except (AttributeError, TypeError) as exc:  # decoded to something that is not a PrimitiveResult
            raise ResultUnavailable(job_id, f"the result is not a sampler result: {type(exc).__name__}: {exc}") from exc

    @staticmethod
    def _circuits_from_inputs(job) -> list[Any]:
        """Submitted circuits read from the job's stored inputs (job not submitted by this object).

        Shapes handled (qiskit-ibm-runtime 0.52):

        * a `QuantumProgram` (local executor jobs);
        * the executor params as sent to the service, `{"schema_version", "quantum_program":
          <dict>, "options"}`. This is what `RuntimeJobV2.inputs` returns for a service job: the
          response's "params", JSON-parsed but not decoded. It is decoded here with the runtime's
          converter for that schema version. Derived from the client source, not from a live
          server response;
        * a dict whose "quantum_program" is already a `QuantumProgram`;
        * a dict with "pubs" (server-side sampler jobs).

        Raises RuntimeError for any other shape or an unknown schema version; the runtime's
        decoder may raise other exceptions for a malformed payload.
        """
        inputs = job.inputs
        if isinstance(inputs, dict) and isinstance(inputs.get("quantum_program"), dict):
            from qiskit_ibm_runtime.quantum_program.params_converters import (
                QUANTUM_PROGRAM_PARAMS_CONVERTERS,
            )

            version = inputs.get("schema_version")
            converter = QUANTUM_PROGRAM_PARAMS_CONVERTERS.get(version) if isinstance(version, str) else None
            if converter is None:
                raise RuntimeError(f"job inputs have executor schema version {version!r}, which cannot be decoded")
            inputs, _ = converter.decoder(converter.model(**inputs))
        elif isinstance(inputs, dict) and "quantum_program" in inputs:
            inputs = inputs["quantum_program"]
        if hasattr(inputs, "items") and not isinstance(inputs, dict):
            return [item.circuit for item in inputs.items]
        if isinstance(inputs, dict) and "pubs" in inputs:
            circuits = []
            for pub in inputs["pubs"]:
                circuit = getattr(pub, "circuit", None)
                if circuit is None:
                    circuit = pub if hasattr(pub, "cregs") else pub[0]
                circuits.append(circuit)
            return circuits
        raise RuntimeError(
            "cannot recover the submitted circuits from the job inputs; pass circuit_hashes to result()"
        )

    @classmethod
    def _hashes_from_inputs(cls, job) -> list[str]:
        """Circuit hashes recomputed from the job's stored inputs (see `_circuits_from_inputs`)."""
        return [circuit_hash(c) for c in cls._circuits_from_inputs(job)]

    def job_metadata(self, job_id: str) -> dict[str, Any]:
        """What the provider reports about a job (not part of the DeviceProvider protocol).

        Keys, each present only if the installed runtime provides it for this job:
        `metrics` (`job.metrics()`: "timestamps" created/running/finished and "usage"),
        `usage_seconds` (`job.usage()`, billed QPU seconds; 0 until final and always 0 for local
        simulation), `usage_estimation` (`job.usage_estimation`, real jobs only),
        `creation_date`, `session_id`, plus what `submit` recorded (`tags`, `shots`, `circuits`,
        `estimate_qpu_seconds`, `sampler_options`). JSON-safe.

        `job.tags` is not read. (An earlier note said it returns the account's instance identifier
        in qiskit-ibm-runtime 0.52.1; the client source does not show that: service jobs return the
        tags sent or stored, local jobs have no `tags`. Not checked against the live service.)
        """
        record = self._record(job_id)
        job = record.job
        meta: dict[str, Any] = dict(record.info)
        meta["job_id"] = job_id
        meta["backend"] = record.backend
        meta["provider"] = record.provider
        meta["status"] = self._status_of(job)

        def grab(key: str, getter: Callable[[], Any]) -> None:
            try:
                value = getter()
            except Exception:  # noqa: BLE001
                return
            if value is not None:
                meta[key] = value

        grab("metrics", lambda: job.metrics())
        grab("usage_seconds", lambda: job.usage())
        grab("usage_estimation", lambda: job.usage_estimation)
        grab("creation_date", lambda: job.creation_date)
        grab("session_id", lambda: job.session_id)
        return _jsonable(meta)
