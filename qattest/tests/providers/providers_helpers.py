"""Shared objects for the provider tests (fake backends are slow to build; build each once)."""
from functools import cache


@cache
def fake_backend(name: str):
    from qiskit_ibm_runtime import fake_provider

    cls = {"fake_torino": "FakeTorino", "fake_sherbrooke": "FakeSherbrooke", "fake_manila": "FakeManilaV2"}[name]
    return getattr(fake_provider, cls)()
