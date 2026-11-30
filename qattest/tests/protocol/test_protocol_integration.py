"""Behaviour at the seams between protocol, evidence, registry, certificate and providers.

Each test is a regression test for one cross-package request of the integration pass:
quadrature issues reach the certificate, a Verifier with its own key can store
what it signs, job metadata is plain JSON, a submitted job is never lost, and provider errors
arrive as ProtocolError.
"""
from __future__ import annotations

import datetime as dt
import json

import numpy as np
import pytest
from protocol_helpers import HONEST

from qattest import evidence, protocol
from qattest.keys import KeyPair
from qattest.protocol import ProtocolError, SubmittedNotLogged, TranscriptError, Verifier
from qattest.providers.base import ResultUnavailable

SMALL = {"n_circuits": 2, "max_patches": 6}


class Wrapped:
    """A provider that forwards to the simulated one; tests override single methods."""

    provider_name = "simulated"

    def __init__(self, inner):
        self.inner = inner

    def list_devices(self):
        return self.inner.list_devices()

    def public_calibration(self, backend):
        return self.inner.public_calibration(backend)

    def submit(self, backend, circuits, shots, *, tags=()):
        return self.inner.submit(backend, circuits, shots, tags=tags)

    def status(self, job_id):
        return self.inner.status(job_id)

    def result(self, job_id):
        return self.inner.result(job_id)


def test_quadrature_issues_are_stated_in_the_certificate_and_coarse_grids_are_refused(world, monkeypatch):
    """Quadrature warnings were dropped by the Verifier. A coarse grid makes the transcript
    unusable (QuadratureError), which is logged as a refusal; the other issues are listed in the
    assessment and in the certificate's limitations and leave the verdict as it is."""
    v = world.verifier
    t = world.tick()
    challenge, circuits = v.create_challenge(world.fp.enrollment_id, now=t)
    job = v.submit(world.sim, challenge, circuits, now=t)
    transcript = v.fetch_transcript(world.sim, challenge, job.job_id, now=t)

    issue = "hypothesis 'enrolled': an integral over its joint weak parameters ['e0:9'] reached no proper mode"
    reported = lambda self, stats, identity=None: [issue]
    with monkeypatch.context() as m:
        m.setattr(evidence.EvidenceModel, "quadrature_issues", reported)
        flagged = v.assess(challenge, transcript, now=t)
    assert flagged.quadrature_issues == (issue,)
    clean = v.assess(challenge, transcript, now=t)
    if clean.quadrature_issues:  # this challenge has an issue of its own: it is reported as well
        assert all("hypothesis" in text for text in clean.quadrature_issues)
    assert flagged.verdict == clean.verdict and flagged.evidence == clean.evidence

    coarse = "hypothesis 'population': grid of 'delta:0' has a step of 9.0 Cramer-Rao sd (> 3.0)"
    with monkeypatch.context() as m:
        m.setattr(evidence.EvidenceModel, "coarse_grids", lambda self: [coarse])
        with pytest.raises(TranscriptError, match="QuadratureError.*Cramer-Rao"):
            v.assess(challenge, transcript, now=t)
    assert not v.registry.is_used(challenge.challenge_id)  # assess consumes nothing

    with monkeypatch.context() as m:
        m.setattr(evidence.EvidenceModel, "quadrature_issues", reported)
        cert = v.verify(challenge.challenge_id, transcript, now=t)
    assert cert.body.verdict == clean.verdict
    line = next(text for text in cert.body.limitations if "reliability issue" in text)
    assert "1 reliability issue(s)" in line and "no proper mode" in line and "did not change the verdict" in line
    assert v.check_certificate(cert, transcript).fully_verified


def test_coarse_grid_in_verify_is_logged_as_a_refusal(world, monkeypatch):
    v = world.verifier
    t = world.tick()
    challenge, circuits = v.create_challenge(world.fp.enrollment_id, now=t, **SMALL)
    job = v.submit(world.sim, challenge, circuits, now=t)
    monkeypatch.setattr(evidence.EvidenceModel, "coarse_grids", lambda self: ["hypothesis 'x': grid too coarse"])
    with pytest.raises(TranscriptError, match="QuadratureError"):
        v.verify(challenge.challenge_id, provider=world.sim, job_id=job.job_id, now=t)
    assert v.registry.is_used(challenge.challenge_id)
    last = v.registry.read_log()[-1]
    record = last.get("record", last)
    assert record["event"] == "refused" and "QuadratureError" in record["reason"]


def test_verifier_with_its_own_key_stores_what_it_signs(world, monkeypatch):
    """Regression: `save_fingerprint` pins the signer to the key stored in the home, so a
    Verifier constructed with `keys=` other than that key failed with IntegrityError at the end
    of an enrollment. `load` already pinned to the Verifier's key."""
    home = world.verifier.registry.home
    other = Verifier(home, keys=KeyPair.generate(), expected_db_sims=0)
    assert other.public_key != world.verifier.public_key
    unsigned = world.fp.model_copy(
        update={"enrollment_id": "ownkey" + world.fp.enrollment_id[:20], "signature": None, "signer_pubkey": None}
    )
    monkeypatch.setattr(protocol._enroll, "enroll", lambda *args, **kwargs: unsigned)
    path = home / "fingerprints" / f"{unsigned.enrollment_id}.json"
    try:
        stored = other.enroll(world.sim, HONEST, "quick", now=world.tick())
        assert stored.signer_pubkey == other.public_key
        assert other.fingerprint(unsigned.enrollment_id) == stored
        # The home's own verifier does not accept a fingerprint signed by another key.
        with pytest.raises(Exception, match="not signed by the pinned key|signature"):
            world.verifier.fingerprint(unsigned.enrollment_id)
    finally:
        path.unlink(missing_ok=True)


def test_job_metadata_is_stored_as_plain_json(world):
    """Regression: a datetime in a provider's job metadata made `build_certificate` fail after
    the challenge was consumed, and a numpy scalar made `Transcript.model_dump_json` raise."""

    class WithMetadata(Wrapped):
        def job_metadata(self, job_id):
            return {
                "created": dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt.timezone.utc),
                "usage": np.float64(1.5),
                "shots": np.int64(128),
                "nested": {"when": [dt.date(2026, 1, 2)]},
            }

    class WithNaN(Wrapped):
        def job_metadata(self, job_id):
            return {"usage": float("nan")}

    v = world.verifier
    t = world.tick()
    challenge, circuits = v.create_challenge(world.fp.enrollment_id, now=t, **SMALL)
    provider = WithMetadata(world.sim)
    job = v.submit(provider, challenge, circuits, now=t)
    transcript = v.fetch_transcript(provider, challenge, job.job_id, now=t)
    meta = transcript.job_metadata["job"]
    assert meta["created"].startswith("2026-01-02 03:04:05") and meta["usage"] == 1.5
    assert meta["shots"] == 128 and meta["nested"] == {"when": ["2026-01-02"]}
    assert json.loads(transcript.model_dump_json())["job_metadata"]["job"] == meta
    assert "job" not in v.fetch_transcript(WithNaN(world.sim), challenge, job.job_id, now=t).job_metadata
    cert = v.verify(challenge.challenge_id, transcript, now=t)
    assert v.check_certificate(cert, transcript).fully_verified


def test_submitted_job_is_not_lost_when_the_attempt_log_fails(world, monkeypatch):
    """Regression: when the log append failed after `provider.submit` had succeeded, the job
    handle was lost and a retry submitted (and on hardware billed) a second job."""
    v = world.verifier
    t = world.tick()
    challenge, circuits = v.create_challenge(world.fp.enrollment_id, now=t, **SMALL)

    def broken(record, *, now=None):
        raise OSError("disk full")

    with monkeypatch.context() as m:
        m.setattr(v.registry, "append_attempt", broken)
        with pytest.raises(SubmittedNotLogged, match="disk full") as err:
            v.submit(world.sim, challenge, circuits, now=t)
    handle = err.value.handle
    assert isinstance(err.value, ProtocolError)
    assert world.sim.status(handle.job_id).status == "DONE" and handle.backend == challenge.backend
    cert = v.verify(challenge.challenge_id, provider=world.sim, job_id=handle.job_id, now=t)
    assert cert.body.job_id == handle.job_id


def test_unavailable_result_is_a_protocol_error_and_consumes_nothing(world):
    """`IBMProvider.result` raises `ResultUnavailable` for a DONE job whose result cannot be
    read; the protocol reports it as its own error type and the challenge stays usable."""

    class NoResult(Wrapped):
        broken = True

        def result(self, job_id):
            if self.broken:
                raise ResultUnavailable(job_id, "the job inputs could not be decoded")
            return super().result(job_id)

    v = world.verifier
    t = world.tick()
    challenge, circuits = v.create_challenge(world.fp.enrollment_id, now=t, **SMALL)
    provider = NoResult(world.sim)
    job = v.submit(provider, challenge, circuits, now=t)
    with pytest.raises(ProtocolError, match="ResultUnavailable.*job inputs") as err:
        v.verify(challenge.challenge_id, provider=provider, job_id=job.job_id, now=t)
    assert isinstance(err.value.__cause__, ResultUnavailable)
    assert not v.registry.is_used(challenge.challenge_id)
    provider.broken = False
    assert v.verify(challenge.challenge_id, provider=provider, job_id=job.job_id, now=t).body.job_id == job.job_id


def test_observations_refuse_keys_that_are_not_bitstrings(world):
    """`evidence.observations` called directly sliced keys such as "x1" without a check."""
    v = world.verifier
    t = world.tick()
    challenge, circuits = v.create_challenge(world.fp.enrollment_id, now=t, **SMALL)
    job = world.sim.submit(HONEST, circuits, challenge.shots)
    transcript = protocol.Transcript(
        challenge_id=challenge.challenge_id, job_id=job.job_id, backend_reported=challenge.backend,
        received_at=t, results=world.sim.result(job.job_id), job_metadata={"provider": "simulated"},
    )
    assert evidence.observations(challenge, transcript, v.families)
    first = transcript.results[0]
    counts = dict(first.registers["att"])
    key = next(iter(counts))
    counts["x" + key[1:]] = counts.pop(key)
    bad = transcript.model_copy(
        update={"results": [first.model_copy(update={"registers": {"att": counts}}), *transcript.results[1:]]}
    )
    with pytest.raises(ValueError, match="characters other than 0 and 1"):
        evidence.observations(challenge, bad, v.families)


def test_probed_parameter_names_are_accepted_by_the_exposure_counters(world):
    """`Registry.add_exposure` raises ValueError for a hidden parameter name that is not written
    as `types.pname` writes it. `Verifier.verify` calls it after the challenge is consumed, so
    every name the families and the L2 binding report must be in that form."""
    from protocol_helpers import ghz_payload, l2_site

    from qattest import binding
    from qattest.registry import _hidden_name_ok
    from qattest.types import pkind

    v = world.verifier
    _, qubits = l2_site(world.fp, 3)
    payload = [ghz_payload(world.fp.public, qubits)]
    t = world.tick()
    names: list[str] = []
    for kwargs in ({}, {"binding": "correlated", "payload": payload}):
        challenge, _ = v.create_challenge(world.fp.enrollment_id, now=t, **kwargs)
        names += [n for plan in challenge.circuits for s in plan.specs for n in v.families[s.family].strong_params(s)]
        names += binding.binding_parameters(challenge)
    assert {pkind(n) for n in names} == {"delta", "zz", "eps", "roc"}
    assert all(_hidden_name_ok(n) for n in names)
    before = v.registry.exposure(world.fp.enrollment_id)
    after = v.registry.add_exposure(world.fp.enrollment_id, dict.fromkeys(names, 0))  # validates, adds nothing
    assert after == before
