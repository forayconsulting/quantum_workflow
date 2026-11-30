"""Truth side: a simulated device with hidden parameters (docs/PROTOCOL.md section 3).

Verifier-side modules (model, probes, evidence, enroll, challenge, protocol, binding, drift) must
never import this package; they only see a `DeviceProvider`.
"""
from .compiler import ComponentTooLargeError, UnsupportedCircuitError
from .device import ExactDistribution, HiddenTruthDevice, Part
from .hidden import HiddenParameters, Snapshot, available_fake_backends, load_snapshot

__all__ = [
    "ComponentTooLargeError",
    "ExactDistribution",
    "HiddenParameters",
    "HiddenTruthDevice",
    "Part",
    "Snapshot",
    "UnsupportedCircuitError",
    "available_fake_backends",
    "load_snapshot",
]
