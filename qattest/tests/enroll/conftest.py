"""Session fixtures: enrollments of simulated devices, run once and shared by the tests.

Each fixture returns a dict with the provider, device name, fingerprint, fit report, plan and
wall-clock timings (seconds).
"""
from __future__ import annotations

import time
import warnings

import pytest
from enroll_helpers import TimedProvider

from qattest import enroll
from qattest.providers.sim import SimProvider

NOW = 1_800_000_000.0


def _run(name: str, profile: str, provider_seed: int, sims: int) -> dict:
    sim = SimProvider(seed=provider_seed)
    timed = TimedProvider(sim)
    t0 = time.perf_counter()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # QuadratureWarning from the attestability estimate
        fp, fit, plan = enroll.run_enrollment(timed, name, profile=profile, now=NOW, attestability_sims=sims)
    total = time.perf_counter() - t0
    return {
        "provider": sim,
        "name": name,
        "fp": fp,
        "fit": fit,
        "plan": plan,
        "seconds_total": total,
        "seconds_device": timed.submit_seconds,
        "truth": sim.device(name).truth(),
    }


@pytest.fixture(scope="session")
def quick_run():
    return _run("sim:fake_torino#3", "quick", 11, 4)


@pytest.fixture(scope="session")
def standard_run():
    return _run("sim:fake_torino#3", "standard", 12, 8)


@pytest.fixture(scope="session")
def lam0_run():
    return _run("sim:fake_torino#5?lam=0", "quick", 13, 2)
