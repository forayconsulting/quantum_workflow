"""Session fixtures for the protocol tests: one enrolled simulated device and a set of attestations.

Everything is seeded: `SimProvider(seed=...)` fixes the shot noise and the clock is a counter.
Only the challenge nonces come from `os.urandom`, so the dB values printed by the tests vary a
little from run to run; the assertions leave room for that (see the measured distributions in
each test's docstring).

QATTEST_PROTOCOL_HONEST (default 6) sets the number of honest attestations.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

import pytest
from protocol_helpers import HONEST, NOW, SPOOFS, answer

from qattest.protocol import Assessment, Verifier
from qattest.providers.sim import SimProvider
from qattest.types import Certificate, Challenge, Fingerprint, Transcript

N_HONEST = int(os.environ.get("QATTEST_PROTOCOL_HONEST", "6"))
N_SPOOFED = {"stock": 2, "ideal": 1, "other_seed": 2}  # challenges also answered by each spoof


@dataclass
class World:
    sim: SimProvider
    verifier: Verifier
    fp: Fingerprint
    _t: float = NOW + 60.0

    def tick(self, seconds: float = 1.0) -> float:
        """A new, later time (unix seconds) for the next protocol step."""
        self._t += seconds
        return self._t


@dataclass
class Run:
    challenge: Challenge
    circuits: list
    transcript: Transcript
    cert: Certificate
    spoofs: dict[str, Assessment] = field(default_factory=dict)


@pytest.fixture(scope="session")
def world(tmp_path_factory) -> World:
    sim = SimProvider(seed=21)
    verifier = Verifier(tmp_path_factory.mktemp("qattest_home"), expected_db_sims=0)
    fp = verifier.enroll(sim, HONEST, "quick", now=NOW, attestability_sims=0)
    return World(sim, verifier, fp)


@pytest.fixture(scope="session")
def honest_runs(world) -> list[Run]:
    """Honest attestations through the full flow. The first few challenges are also answered,
    before they are consumed, by the spoof devices (evaluated with `Verifier.assess`)."""
    v, sim = world.verifier, world.sim
    runs = []
    for i in range(N_HONEST):
        t = world.tick()
        challenge, circuits = v.create_challenge(world.fp.enrollment_id, now=t)
        spoofs: dict[str, Any] = {}
        for kind, device in SPOOFS.items():
            if i < N_SPOOFED[kind]:
                spoofs[kind] = v.assess(challenge, answer(sim, device, challenge, circuits, t), now=t)
        job = v.submit(sim, challenge, circuits, now=t)
        transcript = v.fetch_transcript(sim, challenge, job.job_id, now=t)
        cert = v.verify(challenge.challenge_id, provider=sim, job_id=job.job_id, now=t)
        runs.append(Run(challenge, circuits, transcript, cert, spoofs))
    return runs
