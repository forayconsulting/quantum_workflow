"""Fixtures for the trust tests (builders live in trust_helpers.py)."""
from __future__ import annotations

import pytest
from trust_helpers import (
    SEED_A,
    SEED_B,
    T0,
    make_challenge,
    make_evidence,
    make_fingerprint,
    make_transcript,
)

from qattest.certificate import build_certificate, sign_fingerprint
from qattest.keys import KeyPair
from qattest.types import Challenge, Evidence, Fingerprint, Transcript, Verdict


@pytest.fixture
def keys() -> KeyPair:
    return KeyPair.from_seed(SEED_A)


@pytest.fixture
def other_keys() -> KeyPair:
    return KeyPair.from_seed(SEED_B)


@pytest.fixture
def fingerprint(keys) -> Fingerprint:
    return sign_fingerprint(make_fingerprint(), keys)


@pytest.fixture
def challenge() -> Challenge:
    return make_challenge()


@pytest.fixture
def transcript() -> Transcript:
    return make_transcript()


@pytest.fixture
def evidence() -> Evidence:
    return make_evidence()


@pytest.fixture
def cert(challenge, transcript, fingerprint, evidence, keys):
    return build_certificate(
        challenge, transcript, fingerprint, evidence, Verdict.ACCEPT, keys,
        provider="simulated", limitations=["simulated device; not hardware evidence"], now=T0,
    )
