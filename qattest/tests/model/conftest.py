"""Fixtures for the model/probe/challenge tests (builders live in model_helpers.py)."""
from __future__ import annotations

import pytest
from model_helpers import make_fingerprint, synthetic_public, torino_public


@pytest.fixture(scope="session")
def torino():
    return torino_public()


@pytest.fixture(scope="session")
def synth():
    return synthetic_public()


@pytest.fixture(scope="session")
def synth_fp(synth):
    return make_fingerprint(synth)


@pytest.fixture(scope="session")
def torino_fp(torino):
    return make_fingerprint(torino)
