"""Probe families (docs/PROTOCOL.md section 4).

Registered by default: ramsey, amplify, readout.
Optional: patchwide. It is registered only when the environment variable QATTEST_EXTRA_FAMILIES
lists it (comma-separated names from OPTIONAL_FAMILIES). An enrollment made with an optional
family needs the same setting when its challenges are created and verified.
"""
import os

from ..interfaces import ProbeFamily
from . import registry
from .amplify import AmplifyProbe
from .patchwide import PatchwideProbe
from .ramsey import RamseyProbe
from .readout import ReadoutProbe
from .registry import all, get, register

OPTIONAL_FAMILIES = {"patchwide": PatchwideProbe}


def _extra_names() -> list[str]:
    names = [n.strip() for n in os.environ.get("QATTEST_EXTRA_FAMILIES", "").split(",") if n.strip()]
    unknown = [n for n in names if n not in OPTIONAL_FAMILIES]
    if unknown:
        raise ValueError(
            f"QATTEST_EXTRA_FAMILIES names unknown probe families {unknown}; known: {sorted(OPTIONAL_FAMILIES)}"
        )
    return names


_defaults: list[ProbeFamily] = [RamseyProbe(), AmplifyProbe(), ReadoutProbe()]
_defaults.extend(OPTIONAL_FAMILIES[n]() for n in _extra_names())
for _family in _defaults:
    if _family.name not in {f.name for f in registry.all()}:
        register(_family)

__all__ = [
    "OPTIONAL_FAMILIES",
    "AmplifyProbe",
    "PatchwideProbe",
    "RamseyProbe",
    "ReadoutProbe",
    "all",
    "get",
    "register",
    "registry",
]
