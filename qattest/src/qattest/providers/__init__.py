"""Device providers. Nothing is imported eagerly, so importing `qattest.providers` (or a sibling
provider module) never pulls in the simulated truth device.

Use `get_provider("simulated")` or import `qattest.providers.sim.SimProvider` directly.
"""
from __future__ import annotations

from importlib import import_module
from typing import Any


def get_provider(kind: str = "simulated", **kwargs: Any):
    """Create a provider by kind: "simulated" (SimProvider) or "ibm" (if that module exists)."""
    if kind in ("simulated", "sim"):
        from .sim import SimProvider

        return SimProvider(**kwargs)
    if kind == "ibm":
        module = import_module(".ibm", __name__)
        for attr in ("IBMProvider", "IbmProvider"):
            if hasattr(module, attr):
                return getattr(module, attr)(**kwargs)
        raise ImportError("qattest.providers.ibm defines no IBMProvider class")
    raise ValueError(f"unknown provider kind {kind!r}; expected 'simulated' or 'ibm'")
