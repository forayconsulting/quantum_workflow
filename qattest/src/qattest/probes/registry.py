"""Registry of probe families. Built-in families are registered when `qattest.probes` is imported."""
from __future__ import annotations

from ..interfaces import ProbeFamily

_FAMILIES: dict[str, ProbeFamily] = {}


def register(family: ProbeFamily, *, replace: bool = False) -> ProbeFamily:
    """Add a family under `family.name`. Registering a different object under a used name raises
    unless `replace=True`."""
    if not isinstance(family, ProbeFamily):
        raise TypeError("family does not implement interfaces.ProbeFamily")
    old = _FAMILIES.get(family.name)
    if old is not None and old is not family and not replace:
        raise ValueError(f"probe family {family.name!r} is already registered")
    _FAMILIES[family.name] = family
    return family


def get(name: str) -> ProbeFamily:
    try:
        return _FAMILIES[name]
    except KeyError:
        raise KeyError(f"unknown probe family {name!r}; registered: {sorted(_FAMILIES)}") from None


def all() -> list[ProbeFamily]:
    """Registered families, sorted by name (a stable order for nonce-derived choices)."""
    return [_FAMILIES[k] for k in sorted(_FAMILIES)]


def unregister(name: str) -> None:
    """Remove a family (used by tests of third-party registration)."""
    _FAMILIES.pop(name, None)
