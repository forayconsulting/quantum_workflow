"""IBM Quantum provider: real backends through qiskit-ibm-runtime SamplerV2.

Circuits must already be physical-qubit, native-basis circuits (what `program.assemble` builds).
They are submitted unchanged: no transpilation, no dynamical decoupling, no twirling. Any of those
would change the idle periods the probes measure.

Facts checked on ibm_fez, ibm_marrakesh and ibm_kingston on 2026-11-29:

* `properties().t1(q)` and `.t2(q)` raise `BackendPropertyError` for qubits with no published
  value. Such a qubit is left out of the calibration, and `topology.is_usable` then excludes it.
* Gate and measurement durations differ per backend (sx 6, 9, 8 dt and measure 415, 671, 545 dt).
* The calibration stamp (`properties().last_update_date`) changed every 1 to 3 hours.
* Billed QPU seconds were 1.18 to 1.28 times the shot-time estimate on 73-circuit jobs.
"""
from __future__ import annotations

import math
from typing import Any, Optional, Sequence

from qattest.canonical import circuit_hash
from qattest.timing import timing_from_target
from qattest.types import CircuitResult, CostEstimate, DeviceInfo, JobHandle, PublicCalibration, pname

BILLING_OVERHEAD = 1.2
_STATUS = {"INITIALIZING": "QUEUED", "QUEUED": "QUEUED", "VALIDATING": "QUEUED", "RUNNING": "RUNNING",
           "DONE": "DONE", "ERROR": "ERROR", "CANCELLED": "CANCELLED"}


class IBMProvider:
    """`DeviceProvider` for IBM Quantum Platform.

    `service` may be any object with the `QiskitRuntimeService` methods used here (`backends`,
    `backend`, `job`). When omitted, `QiskitRuntimeService(channel=...)` is created, which reads the
    saved account or `QISKIT_IBM_TOKEN` / `QISKIT_IBM_INSTANCE`.
    """

    provider_name = "ibm"

    def __init__(self, service: Any = None, *, channel: str = "ibm_quantum_platform", sampler_factory: Any = None):
        if service is None:
            from qiskit_ibm_runtime import QiskitRuntimeService

            service = QiskitRuntimeService(channel=channel)
        self._service = service
        self._sampler_factory = sampler_factory
        self._hashes: dict[str, list[str]] = {}
        self._backends: dict[str, Any] = {}

    # --- devices ---------------------------------------------------------------------------
    def _backend(self, name: str):
        if name not in self._backends:
            self._backends[name] = self._service.backend(name)
        return self._backends[name]

    def list_devices(self) -> list[DeviceInfo]:
        out = []
        for b in self._service.backends(simulator=False, operational=True):
            out.append(DeviceInfo(name=b.name, provider=self.provider_name, num_qubits=b.num_qubits, simulated=False,
                                  description=str(getattr(b, "processor_type", "") or "")))
        return out

    def public_calibration(self, backend: str) -> PublicCalibration:
        return self.public_calibration_with_notes(backend)[0]

    def public_calibration_with_notes(self, backend: str) -> tuple[PublicCalibration, dict[str, list[int]]]:
        """Calibration plus, per kind, the qubits whose value was missing or not finite."""
        b = self._backend(backend)
        try:
            props = b.properties(refresh=True)
        except TypeError:  # fake backends take no arguments
            props = b.properties()
        values: dict[str, float] = {}
        missing: dict[str, list[int]] = {}
        getters = {
            "t1": lambda q: props.t1(q),
            "t2": lambda q: props.t2(q),
            "e0": lambda q: props.qubit_property(q, "prob_meas1_prep0")[0],
            "e1": lambda q: props.qubit_property(q, "prob_meas0_prep1")[0],
            "sxerr": lambda q: props.gate_error("sx", q),
        }
        for q in range(b.num_qubits):
            for kind, get in getters.items():
                try:
                    v = get(q)
                    if v is None or not math.isfinite(v):
                        raise ValueError("not finite")
                    values[pname(kind, q)] = float(v)
                except Exception:  # noqa: BLE001  BackendPropertyError for unpublished values
                    missing.setdefault(kind, []).append(q)
        edges = sorted({(min(a, c), max(a, c)) for a, c in b.coupling_map.get_edges()})
        cal = PublicCalibration(
            backend=b.name, num_qubits=b.num_qubits, edges=edges, timing=timing_from_target(b.target),
            stamp=str(props.last_update_date), values=values,
        )
        return cal, missing

    # --- cost ------------------------------------------------------------------------------
    def estimate(self, backend: str, circuits: Sequence[Any], shots: int, *, rep_delay: Optional[float] = None) -> CostEstimate:
        """Billed QPU seconds to expect: shot time (rep delay + circuit + measurement) times 1.2."""
        b = self._backend(backend)
        timing = timing_from_target(b.target)
        rd = timing.rep_delay if rep_delay is None else rep_delay
        seconds = 0.0
        for c in circuits:
            dur = _duration_dt(c, timing)
            seconds += shots * (rd + dur * timing.dt)
        return CostEstimate(circuits=len(circuits), shots=shots, qpu_seconds=BILLING_OVERHEAD * seconds,
                            note=f"shot time {seconds:.2f} s times {BILLING_OVERHEAD} measured billing overhead")

    # --- jobs ------------------------------------------------------------------------------
    def submit(self, backend: str, circuits: Sequence[Any], shots: int, *, tags: Sequence[str] = ()) -> JobHandle:
        b = self._backend(backend)
        if self._sampler_factory is not None:
            sampler = self._sampler_factory(b)
        else:
            from qiskit_ibm_runtime import SamplerV2

            sampler = SamplerV2(mode=b)
        o = sampler.options
        o.default_shots = int(shots)
        o.dynamical_decoupling.enable = False
        o.twirling.enable_gates = False
        o.twirling.enable_measure = False
        o.execution.rep_delay = timing_from_target(b.target).rep_delay
        o.execution.init_qubits = True
        if tags:
            o.environment.job_tags = list(tags)
        circuits = list(circuits)
        est = self.estimate(backend, circuits, shots).qpu_seconds
        o.max_execution_time = max(60, int(4 * est))
        job = sampler.run(circuits)
        job_id = job.job_id()
        self._hashes[job_id] = [circuit_hash(c) for c in circuits]
        return JobHandle(job_id=job_id, backend=b.name, provider=self.provider_name, status="QUEUED")

    def _handle(self, job) -> JobHandle:
        raw = job.status()
        raw = raw if isinstance(raw, str) else getattr(raw, "name", str(raw))
        backend = job.backend()
        name = backend if isinstance(backend, str) else getattr(backend, "name", "")
        return JobHandle(job_id=job.job_id(), backend=name, provider=self.provider_name, status=_STATUS.get(raw, raw))

    def status(self, job_id: str) -> JobHandle:
        return self._handle(self._service.job(job_id))

    def result(self, job_id: str) -> list[CircuitResult]:
        """Counts per classical register. `circuit_hash` is filled for jobs submitted by this object."""
        job = self._service.job(job_id)
        res = job.result()
        hashes = self._hashes.get(job_id, [])
        out = []
        for i, pub in enumerate(res):
            registers = {name: getattr(pub.data, name).get_counts() for name in pub.data.keys()}
            shots = sum(next(iter(registers.values())).values()) if registers else 0
            joint = pub.join_data().get_counts() if len(registers) > 1 else None
            out.append(CircuitResult(circuit_hash=hashes[i] if i < len(hashes) else "", shots=int(shots), registers=registers, joint=joint))
        return out

    def job_metadata(self, job_id: str) -> dict[str, Any]:
        """Backend name, billed seconds, timestamps and the backend's calibration stamp right now."""
        job = self._service.job(job_id)
        meta: dict[str, Any] = {"job_id": job_id}
        h = self._handle(job)
        meta["backend"] = h.backend
        meta["status"] = h.status
        try:
            meta["billed_seconds"] = float(job.usage())
        except Exception as exc:  # noqa: BLE001
            meta["billed_seconds"] = None
            meta["usage_error"] = repr(exc)
        try:
            m = job.metrics()
            meta["timestamps"] = m.get("timestamps")
        except Exception:  # noqa: BLE001
            meta["timestamps"] = None
        try:
            meta["calibration_stamp"] = str(self._backend(h.backend).properties().last_update_date)
        except Exception:  # noqa: BLE001
            meta["calibration_stamp"] = None
        return meta


def _duration_dt(circuit, timing) -> int:
    """Longest per-qubit sum of gate, delay and measurement durations, in dt."""
    per: dict[int, int] = {}
    for inst in circuit.data:
        name = inst.operation.name
        if name == "delay":
            d = int(inst.operation.duration)
        elif name == "sx":
            d = timing.sx_dt
        elif name == "x":
            d = timing.x_dt
        elif name == "cz":
            d = timing.cz_dt
        elif name == "measure":
            d = timing.meas_dt
        else:
            d = 0
        for q in inst.qubits:
            i = circuit.find_bit(q).index
            per[i] = per.get(i, 0) + d
    return max(per.values(), default=0)
