"""`SimProvider`: a `DeviceProvider` backed by simulated devices.

Device names
------------
* ``sim:<fake_backend>#<seed>[?lam=<float>&misspec=1]`` - hidden-truth device. The seed defaults
  to 0, lam to 1, misspec to 0. Example: ``sim:fake_torino#3?lam=0.5``.
* ``stock:<fake_backend>`` - the public noise model only (no hidden physics); attacker A1.
* ``ideal:<fake_backend>`` - noiseless simulation with perfect readout; attacker A0.

`<fake_backend>` is a qiskit-ibm-runtime fake backend in lower case, with or without the
``fake_`` prefix (``fake_torino``, ``fake_fez``, ``fake_sherbrooke``, ...).

Devices live in a registry keyed by the canonical name, so repeated calls address the same
drifting device. The canonical name writes lam with full float precision, so two names share a
device only when their lam values are equal. Jobs run synchronously inside `submit`.

Job ids (``sim-000001``, ...) count per provider instance, so that a provider seed and call
sequence reproduce the same ids. They are unique within one provider only: two `SimProvider`
objects issue the same ids, and a job id identifies a job only together with its provider.
"""
from __future__ import annotations

import math
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl

from ..sim.compiler import DEFAULT_MAX_COMPONENT
from ..sim.device import HiddenTruthDevice
from ..sim.hidden import canonical_backend_name, format_float, load_snapshot, seeded_rng
from ..types import CircuitResult, DeviceInfo, JobHandle, PublicCalibration

DEFAULT_DEVICES = (
    "sim:fake_torino#0",
    "sim:fake_fez#0",
    "sim:fake_sherbrooke#0",
    "stock:fake_torino",
    "ideal:fake_torino",
)


@dataclass(frozen=True)
class DeviceName:
    kind: str  # "sim" | "stock" | "ideal"
    backend: str  # canonical fake backend name
    seed: int = 0
    lam: float = 1.0
    misspec: bool = False

    @property
    def canonical(self) -> str:
        if self.kind != "sim":
            return f"{self.kind}:{self.backend}"
        query = []
        if self.lam != 1.0:
            query.append(f"lam={format_float(self.lam)}")
        if self.misspec:
            query.append("misspec=1")
        return f"sim:{self.backend}#{self.seed}" + ("?" + "&".join(query) if query else "")


def parse_device_name(name: str) -> DeviceName:
    """Parse and validate a device name (see module docstring)."""
    kind, sep, rest = name.strip().partition(":")
    if not sep or kind not in ("sim", "stock", "ideal"):
        raise ValueError(
            f"bad device name {name!r}: expected 'sim:<fake_backend>#<seed>[?lam=..&misspec=1]', "
            "'stock:<fake_backend>' or 'ideal:<fake_backend>'"
        )
    rest, _, query = rest.partition("?")
    backend, _, seed_text = rest.partition("#")
    if kind != "sim":
        if seed_text or query:
            raise ValueError(f"bad device name {name!r}: {kind}: devices take no seed or options")
        return DeviceName(kind, canonical_backend_name(backend))
    try:
        seed = int(seed_text) if seed_text else 0
    except ValueError as exc:
        raise ValueError(f"bad device name {name!r}: seed must be an integer") from exc
    lam, misspec = 1.0, False
    for key, value in parse_qsl(query, keep_blank_values=True, strict_parsing=bool(query)):
        if key == "lam":
            try:
                lam = float(value)
            except ValueError:
                lam = math.nan
            if not (lam >= 0 and math.isfinite(lam)):
                raise ValueError(f"bad device name {name!r}: lam must be a finite number >= 0")
        elif key == "misspec":
            if value.lower() not in ("0", "1", "true", "false"):
                raise ValueError(f"bad device name {name!r}: misspec must be 0 or 1")
            misspec = value.lower() in ("1", "true")
        else:
            raise ValueError(f"bad device name {name!r}: unknown option {key!r}")
    return DeviceName("sim", canonical_backend_name(backend), seed, lam, misspec)


class SimProvider:
    """Simulated devices behind the `DeviceProvider` interface.

    Args:
        seed: seeds the shot-sampling stream of each device (results are reproducible for a
            given provider seed and call sequence).
        max_component: largest block of interacting qubits a device simulates exactly.
    """

    provider_name = "simulated"

    def __init__(self, seed: int = 0, max_component: int = DEFAULT_MAX_COMPONENT):
        self.seed = int(seed)
        self.max_component = int(max_component)
        self._devices: dict[str, HiddenTruthDevice] = {}
        self._rngs: dict[str, Any] = {}
        self._jobs: dict[str, tuple[JobHandle, list[CircuitResult]]] = {}
        self._job_meta: dict[str, dict[str, Any]] = {}
        self._lock = threading.RLock()

    # --- registry ------------------------------------------------------------------------------
    def canonical_name(self, backend: str) -> str:
        return parse_device_name(backend).canonical

    def device(self, backend: str) -> HiddenTruthDevice:
        """The device registered under `backend` (created on first use)."""
        spec = parse_device_name(backend)
        key = spec.canonical
        with self._lock:
            if key not in self._devices:
                if spec.kind == "sim":
                    dev = HiddenTruthDevice(
                        spec.backend, spec.seed, lam=spec.lam, misspec=spec.misspec, max_component=self.max_component
                    )
                elif spec.kind == "stock":
                    dev = HiddenTruthDevice(spec.backend, 0, lam=0.0, max_component=self.max_component)
                else:
                    dev = HiddenTruthDevice(spec.backend, 0, ideal=True, max_component=self.max_component)
                self._devices[key] = dev
                self._rngs[key] = seeded_rng("provider-shots", self.seed, key)
            return self._devices[key]

    def advance(self, backend: str, seconds: float, recalibrate: bool = False) -> None:
        """Advance the device time of one `sim:` device (evaluation harness only).

        `stock:` and `ideal:` devices are static references to the snapshot and cannot drift.
        """
        if parse_device_name(backend).kind != "sim":
            raise ValueError(f"{backend!r} is a static reference device and cannot be advanced")
        self.device(backend).advance(seconds, recalibrate=recalibrate)

    def advance_all(self, seconds: float, recalibrate: bool = False) -> None:
        """Advance every registered `sim:` device by the same amount of time."""
        with self._lock:
            devices = [d for k, d in self._devices.items() if k.startswith("sim:")]
        for dev in devices:
            dev.advance(seconds, recalibrate=recalibrate)

    # --- DeviceProvider ------------------------------------------------------------------------
    def list_devices(self) -> list[DeviceInfo]:
        with self._lock:
            names = list(dict.fromkeys([*DEFAULT_DEVICES, *self._devices]))
        out = []
        for name in names:
            spec = parse_device_name(name)
            text = {
                "sim": f"hidden-truth simulation of {spec.backend} (seed {spec.seed}, lam {format_float(spec.lam)}"
                + (", misspecified" if spec.misspec else "")
                + ")",
                "stock": f"public noise model of {spec.backend} only (no hidden physics)",
                "ideal": f"noiseless simulation with the layout of {spec.backend}",
            }[spec.kind]
            out.append(
                DeviceInfo(
                    name=name,
                    provider=self.provider_name,
                    num_qubits=load_snapshot(spec.backend).num_qubits,
                    simulated=True,
                    description=text,
                )
            )
        return out

    def public_calibration(self, backend: str) -> PublicCalibration:
        """Public calibration of the device; `.backend` is the canonical device name."""
        name = self.canonical_name(backend)
        return self.device(name).public_calibration().model_copy(update={"backend": name})

    def submit(
        self, backend: str, circuits: Sequence[Any], shots: int, *, tags: Sequence[str] = (), confirm: bool = False
    ) -> JobHandle:
        """Run the circuits now and store the results; the returned job is already DONE.

        `confirm` is accepted and ignored (nothing is billed), so callers can pass it to any
        provider. Job ids ("sim-000001", ...) are unique within this provider instance only.
        """
        name = self.canonical_name(backend)
        device = self.device(name)
        with self._lock:
            results = device.run(list(circuits), int(shots), self._rngs[name])
            job_id = f"sim-{len(self._jobs) + 1:06d}"
            handle = JobHandle(job_id=job_id, backend=name, provider=self.provider_name, status="DONE")
            self._jobs[job_id] = (handle, results)
            self._job_meta[job_id] = {
                "tags": list(tags),
                "state_id": device.state_id,
                "device_time_s": device.params.elapsed,
                "circuits": len(results),
                "shots": int(shots),
            }
            return handle

    def _job(self, job_id: str) -> tuple[JobHandle, list[CircuitResult]]:
        with self._lock:
            if job_id not in self._jobs:
                raise KeyError(f"unknown job id {job_id!r}")
            return self._jobs[job_id]

    def status(self, job_id: str) -> JobHandle:
        return self._job(job_id)[0]

    def result(self, job_id: str) -> list[CircuitResult]:
        return list(self._job(job_id)[1])

    def job_metadata(self, job_id: str) -> dict[str, Any]:
        """Tags and simulation bookkeeping of a job (not part of the DeviceProvider protocol)."""
        self._job(job_id)
        return dict(self._job_meta[job_id])
