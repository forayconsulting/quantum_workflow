"""Protocols implemented by providers, probe families and attackers."""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

import numpy as np

from .drbg import Drbg
from .program import PatchProgram
from .types import (
    CircuitResult,
    DeviceInfo,
    DeviceTiming,
    JobHandle,
    Patch,
    ProbeSpec,
    PublicCalibration,
)


@runtime_checkable
class DeviceProvider(Protocol):
    """Access to devices. Circuits are physical-qubit, native-basis circuits with explicit delays."""

    provider_name: str  # "simulated" | "ibm"

    def list_devices(self) -> list[DeviceInfo]: ...
    def public_calibration(self, backend: str) -> PublicCalibration: ...
    def submit(self, backend: str, circuits: Sequence[Any], shots: int, *, tags: Sequence[str] = ()) -> JobHandle: ...
    def status(self, job_id: str) -> JobHandle: ...
    def result(self, job_id: str) -> list[CircuitResult]: ...


@dataclass(frozen=True)
class Statistic:
    """One binomial statistic extracted from a probe: k successes in n shots."""

    label: str
    k: int
    n: int


@runtime_checkable
class ProbeFamily(Protocol):
    """A parameterised probe circuit with a closed-form prediction.

    `predict` must broadcast: every value in `params` is a float or a numpy array, and arrays of
    different parameters are mutually broadcastable. It returns one probability array per statistic,
    in the same order as `reduce`.
    """

    name: str

    def sample(self, patch: Patch, drbg: Drbg, cal: PublicCalibration) -> ProbeSpec: ...
    def enrollment_specs(self, patch: Patch, profile: str, cal: PublicCalibration) -> list[ProbeSpec]: ...
    def build(self, spec: ProbeSpec, timing: DeviceTiming) -> PatchProgram: ...
    def reduce(self, spec: ProbeSpec, counts: Mapping[str, int]) -> list[Statistic]: ...
    def predict(self, spec: ProbeSpec, params: Mapping[str, Any], timing: DeviceTiming) -> list[np.ndarray]: ...
    def strong_params(self, spec: ProbeSpec) -> tuple[str, ...]: ...  # hidden params; at most 2
    def weak_params(self, spec: ProbeSpec) -> tuple[str, ...]: ...  # public-kind params used


@dataclass
class AttackContext:
    """Everything a spoofer may know. It never contains hidden device parameters."""

    public: PublicCalibration
    oracle: Callable[[Sequence[Any], int], list[CircuitResult]] | None = None  # metered real-device access
    oracle_shot_budget: int = 0
    eavesdropped: list[tuple[list[Any], list[CircuitResult]]] = field(default_factory=list)
    seed: int = 0
    extra: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class Attacker(Protocol):
    name: str

    def prepare(self, ctx: AttackContext) -> None: ...
    def respond(self, circuits: Sequence[Any], shots: int) -> list[CircuitResult]: ...
