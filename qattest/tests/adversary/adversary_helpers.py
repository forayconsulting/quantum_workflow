"""Constants shared by the adversary tests and their conftest.

Kept out of conftest.py: `from conftest import ...` resolves to whichever conftest module pytest
imported last when several test directories are collected in one run.
"""
from __future__ import annotations

import sys

import pytest

from qattest.adversary.harness import Scenario

SEED = 11
SECRET = b"adversary-test-secret"
# Reduced challenge (2 circuits x 6 patches, 128 shots) to keep the evidence evaluation fast.
SMALL = Scenario(shots=128, n_circuits=2, max_patches=6)

_LINUX = sys.platform.startswith("linux")
# The harness keeps an attacker module out of its memory with prctl(PR_SET_DUMPABLE) and checks it
# through /proc. Neither exists outside Linux, where the harness refuses to start a module attacker
# unless allow_weak_isolation=True. These tests check the isolation itself, so they do not run there.
needs_linux_isolation = pytest.mark.skipif(
    not _LINUX, reason="attacker process isolation (prctl, /proc, RLIMIT_AS) is Linux only"
)
# These tests assert scores measured once on Linux x86-64 at 128 shots. The seeded draws differ by
# platform (macOS arm64 gives other counts for the same seeds), and at this size an honest device
# clears the accept line in about half of the draws, so the pinned thresholds only hold there.
linux_pinned_draws = pytest.mark.skipif(
    not _LINUX, reason="thresholds are pinned to draws measured on Linux x86-64 at 128 shots"
)
