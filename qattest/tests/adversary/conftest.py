"""Fixtures for the adversary tests: one small scenario and one enrolled simulated device.

Everything is seeded (master seed `SEED`, device secret `SECRET`), so verdicts and dB values are
the same on every run.
"""
from __future__ import annotations

import pytest
from adversary_helpers import SECRET, SEED, SMALL

from qattest.adversary.harness import Scenario, enroll_device


@pytest.fixture(scope="session")
def small_scenario() -> Scenario:
    return SMALL


@pytest.fixture(scope="session")
def fingerprint():
    return enroll_device(SMALL, 0, SEED, SECRET)
