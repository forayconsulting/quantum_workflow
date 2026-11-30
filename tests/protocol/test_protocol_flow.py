"""End-to-end flow on the simulated device sim:fake_torino#3 (quick enrollment, 512 shots).

Reference numbers, measured once with 100 honest challenges of which 30 were also answered by
each spoof device (SimProvider(seed=7), default challenge: 4 circuits x up to 10 patches x 512
shots, enrollment age about one minute; min_db in decibans):

    honest        median  +151   5th percentile  +116   min  +74    100 / 100 ACCEPT
    stock         median -4446   weakest  -1164                      30 / 30 REJECT
    ideal         median -7002   weakest  -2452                      30 / 30 REJECT
    other seed    median -7573   weakest  -3494                      30 / 30 REJECT

Median per-family evidence of honest runs: ramsey 104, amplify 40, readout 8 dB. The tests below
repeat this on a smaller sample.
"""
from __future__ import annotations

import pytest
from protocol_helpers import HONEST, NOW, SPOOFS, answer, summary, with_claim

from qattest import binding, certificate
from qattest.protocol import (
    JobNotDone,
    ProtocolError,
    TranscriptError,
    Verifier,
    attestation_hypotheses,
)
from qattest.providers.base import ConfirmationRequired
from qattest.registry import (
    ChallengeError,
    ChallengeExpiredError,
    ChallengeReplayError,
    NotFoundError,
)
from qattest.types import BindingLevel, Certificate, CostEstimate, JobHandle, Verdict


def test_enrollment_is_signed_and_stored(world):
    v, fp = world.verifier, world.fp
    assert fp.provider == "simulated" and fp.backend == HONEST
    assert certificate.verify_fingerprint(fp, trusted_pubkey=v.public_key)
    assert v.enrollments() == [fp.enrollment_id]
    assert v.fingerprint(fp.enrollment_id) == fp
    assert v.registry.read_log()[0]["record"]["event"] == "enroll"


def test_honest_flow_accepts(honest_runs):
    """Honest answers are accepted (no false reject in 100 challenges, see the module docstring)."""
    db = [r.cert.body.evidence.min_db for r in honest_runs]
    verdicts = [r.cert.body.verdict for r in honest_runs]
    print("\nhonest min_db:", summary(db), {v.value: verdicts.count(v) for v in set(verdicts)})
    print("honest per-family dB of the first run:", honest_runs[0].cert.body.evidence.per_family_db)
    assert Verdict.REJECT not in verdicts
    assert verdicts.count(Verdict.ACCEPT) >= len(verdicts) - 1  # allow one unlucky draw
    assert verdicts[0] == Verdict.ACCEPT or verdicts[1] == Verdict.ACCEPT


def test_certificate_content(world, honest_runs):
    run = honest_runs[0]
    body = run.cert.body
    assert body.provider == "simulated"
    assert body.backend_claim == HONEST and body.enrollment_id == world.fp.enrollment_id
    assert body.binding_level == BindingLevel.NONE and body.evidence.binding_db is None
    assert body.circuit_hashes == [c.circuit_hash for c in run.challenge.circuits]
    assert body.transcript_sha256 == certificate.transcript_hash(run.transcript)
    assert set(body.evidence.identity_db) == {"ideal", "public", "population"}
    assert body.accept_db == 30.0 and body.reject_db == -20.0
    text = " ".join(body.limitations)
    assert "simulated" in text and "not evidence about any physical hardware" in text
    assert "No payload binding" in text
    assert "No other enrolled device" in text
    assert "supplied by the caller" not in text  # the verifier fetched the results itself


def test_certificate_verifies_with_recomputed_evidence(world, honest_runs):
    run = honest_runs[0]
    result = world.verifier.check_certificate(run.cert, run.transcript)
    assert result.fully_verified, result.to_dict()


def test_tampered_certificate_fails(world, honest_runs):
    v = world.verifier
    run = next(r for r in honest_runs if r.cert.body.verdict == Verdict.ACCEPT)
    cert = run.cert

    def changed(**body_fields) -> Certificate:
        return cert.model_copy(update={"body": cert.body.model_copy(update=body_fields)})

    ev = cert.body.evidence
    forged = [
        changed(backend_claim="sim:fake_torino#4"),
        changed(provider="ibm"),
        changed(job_id="other-job"),
        changed(limitations=[]),
        changed(evidence=ev.model_copy(update={"min_db": ev.min_db + 50.0})),
        changed(binding_level=BindingLevel.CORRELATED),
    ]
    for bad in forged:
        assert not v.check_certificate(bad, recompute=False).ok
        assert "signature" in v.check_certificate(bad, recompute=False).failed
    # a certificate re-signed by another key is internally valid but not trusted here
    other = Verifier(v.registry.home / "elsewhere", expected_db_sims=0)
    resigned = cert.model_copy(update={"signer_pubkey": other.public_key, "signature": other.keys.sign(certificate.canonical_bytes(cert.body))})
    assert certificate.verify_certificate(resigned).ok
    assert "trusted_key" in v.check_certificate(resigned, recompute=False).failed
    # a transcript that is not the certified one
    t2 = run.transcript.model_copy(update={"job_id": "x"})
    assert "transcript_hash" in v.check_certificate(cert, t2, recompute=False).failed
    # a verdict that contradicts the evidence in the body (here the ACCEPT relabelled REJECT)
    # fails the consistency check even before the signature matters
    flipped = changed(verdict=Verdict.REJECT)
    assert "verdict_consistency" in v.check_certificate(flipped, recompute=False).failed


def test_spoofs_are_rejected_on_the_same_challenge(honest_runs):
    """The same challenges answered by the public-noise simulator, the ideal simulator and a
    device with other hidden parameters: every answer is a REJECT, thousands of dB below the
    threshold (module docstring)."""
    for kind in SPOOFS:
        results = [r.spoofs[kind] for r in honest_runs if kind in r.spoofs]
        assert results
        db = [a.evidence.min_db for a in results]
        print(f"\nspoof {kind}: min_db", summary(db), [a.verdict.value for a in results])
        for a in results:
            assert a.verdict == Verdict.REJECT
            assert a.evidence.min_db < -100.0
    # the honest answers to the very same challenges were not rejected
    assert all(r.cert.body.evidence.min_db > 0 for r in honest_runs if r.spoofs)


def test_spoof_through_the_full_flow_gets_a_reject_certificate(world):
    v, sim = world.verifier, world.sim
    t = world.tick()
    challenge, circuits = v.create_challenge(world.fp.enrollment_id, now=t)
    cert = v.verify(challenge.challenge_id, answer(sim, SPOOFS["stock"], challenge, circuits, t), now=t)
    assert cert.body.verdict == Verdict.REJECT
    assert v.check_certificate(cert, recompute=False).ok
    text = " ".join(cert.body.limitations)
    assert "supplied by the caller" in text
    assert v.registry.read_log()[-1]["record"]["verdict"] == "REJECT"


def test_transcript_reporting_another_backend_is_refused(world):
    """A job that is reported to have run somewhere else than the challenge's backend gets no
    certificate at all (before: a certificate with a limitation line)."""
    v, sim = world.verifier, world.sim
    t = world.tick()
    challenge, circuits = v.create_challenge(world.fp.enrollment_id, now=t, n_circuits=1, max_patches=3)
    transcript = answer(sim, HONEST, challenge, circuits, t).model_copy(update={"backend_reported": SPOOFS["stock"]})
    with pytest.raises(TranscriptError, match="reported to have run"):
        v.assess(challenge, transcript, now=t)
    with pytest.raises(TranscriptError, match="reported to have run"):
        v.verify(challenge.challenge_id, transcript, now=t)
    assert v.registry.read_log()[-1]["record"]["event"] == "refused"


def test_reused_challenge_is_refused(world, honest_runs):
    v = world.verifier
    run = honest_runs[0]
    before = len(v.registry.read_log())
    with pytest.raises(ChallengeReplayError):
        v.verify(run.challenge.challenge_id, run.transcript, now=world.tick())
    with pytest.raises(ChallengeReplayError):
        v.verify(run.challenge.challenge_id, provider=world.sim, job_id=run.transcript.job_id, now=world.tick())
    with pytest.raises(ChallengeError):
        v.submit(world.sim, run.challenge, run.circuits, now=world.tick())
    log = v.registry.read_log()
    assert len(log) == before + 2 and all(e["record"]["event"] == "refused" for e in log[before:])


def test_replayed_transcript_is_not_accepted(world, honest_runs):
    """An old honest transcript offered for a new challenge: as it is, and relabelled with the new
    challenge id and circuit hashes. Neither yields ACCEPT."""
    v = world.verifier
    old = honest_runs[0].transcript
    t = world.tick()
    new, _ = v.create_challenge(world.fp.enrollment_id, now=t)
    with pytest.raises(TranscriptError):
        v.verify(new.challenge_id, old, now=t)
    assert v.registry.is_used(new.challenge_id)  # a failed attempt consumes the challenge

    new2, _ = v.create_challenge(world.fp.enrollment_id, now=world.tick())
    results = [r.model_copy(update={"circuit_hash": p.circuit_hash}) for r, p in zip(old.results, new2.circuits)]
    relabelled = old.model_copy(update={"challenge_id": new2.challenge_id, "results": results})
    try:
        cert = v.verify(new2.challenge_id, relabelled, now=world.tick())
    except TranscriptError as exc:  # the old bitstrings do not even fit the new register widths
        print("\nrelabelled replay refused:", exc)
    else:
        print("\nrelabelled replay:", cert.body.verdict.value, round(cert.body.evidence.min_db, 1), "dB")
        assert cert.body.verdict != Verdict.ACCEPT
        assert cert.body.evidence.min_db < 0


def test_expired_unknown_and_foreign_challenges(world):
    v, sim = world.verifier, world.sim
    t = world.tick()
    challenge, circuits = v.create_challenge(world.fp.enrollment_id, now=t, ttl=30.0)
    transcript = answer(sim, HONEST, challenge, circuits, t)
    with pytest.raises(ChallengeError):
        v.submit(sim, challenge, circuits, now=t + 31.0)
    with pytest.raises(ChallengeExpiredError):
        v.verify(challenge.challenge_id, transcript, now=t + 31.0)
    with pytest.raises(NotFoundError):
        v.verify("0" * 32, transcript, now=t)
    with pytest.raises(ProtocolError):  # circuits of another challenge
        _, other_circuits = v.create_challenge(world.fp.enrollment_id, now=t)
        v.submit(sim, challenge, other_circuits, now=t)
    with pytest.raises(ProtocolError):  # a challenge edited after it was issued
        v.submit(sim, challenge.model_copy(update={"shots": 1}), circuits, now=t)
    with pytest.raises(ValueError):
        v.verify(challenge.challenge_id, now=t)


def test_simulated_job_cannot_be_certified_as_hardware(world):
    """A transcript labelled as coming from an "ibm" provider does not fit a simulated enrollment,
    and the certificate builder refuses the reverse relabelling."""
    v, sim = world.verifier, world.sim
    t = world.tick()
    challenge, circuits = v.create_challenge(world.fp.enrollment_id, now=t)
    transcript = answer(sim, HONEST, challenge, circuits, t)
    forged = transcript.model_copy(update={"job_metadata": {"provider": "ibm"}})
    with pytest.raises(TranscriptError):
        v.verify(challenge.challenge_id, forged, now=t)


def test_exposure_counters_and_attempt_log(world, honest_runs):
    v = world.verifier
    assert v.registry.verify_log().ok
    exposure = v.registry.exposure(world.fp.enrollment_id)
    assert exposure and all(k.split(":")[0] in ("zz", "delta", "eps", "roc") for k in exposure)
    verified = [e["record"] for e in v.registry.read_log() if e["record"]["event"] == "verify"]
    assert len(verified) >= len(honest_runs)
    # every verified challenge of the honest set raised the counters by its strong parameters
    run = honest_runs[-1]
    strong = [n for plan in run.challenge.circuits for s in plan.specs for n in v.families[s.family].strong_params(s)]
    assert strong and all(exposure.get(n, 0) >= strong.count(n) for n in set(strong))
    later = honest_runs[-1].cert.body.limitations
    assert any("exposed" in line for line in later)


def test_other_enrolled_device_is_an_alternative(world, tmp_path):
    """With a second device of the same layout enrolled, its fingerprint becomes the alternative
    "other:<id>"; that device answering the first device's challenge is rejected."""
    v2 = Verifier(tmp_path / "home2", keys=world.verifier.keys, expected_db_sims=0)
    v2.registry.save_fingerprint(world.fp)
    other = v2.enroll(world.sim, SPOOFS["other_seed"], "quick", now=NOW, attestability_sims=0)
    key = f"other:{other.enrollment_id}"
    t = world.tick()
    challenge, circuits = v2.create_challenge(world.fp.enrollment_id, now=t)
    spoof = v2.assess(challenge, answer(world.sim, SPOOFS["other_seed"], challenge, circuits, t), now=t)
    job = v2.submit(world.sim, challenge, circuits, now=t)
    transcript = v2.fetch_transcript(world.sim, challenge, job.job_id, now=t)
    cert = v2.verify(challenge.challenge_id, provider=world.sim, job_id=job.job_id, now=t)
    print("\nhonest vs other:", round(cert.body.evidence.identity_db[key], 1), "spoof by the other device:", {k: round(x, 1) for k, x in spoof.evidence.identity_db.items()})
    assert key in cert.body.evidence.identity_db
    assert cert.body.verdict == Verdict.ACCEPT
    assert not any("No other enrolled device" in line for line in cert.body.limitations)
    assert v2.check_certificate(cert, transcript).fully_verified
    assert spoof.verdict == Verdict.REJECT
    assert spoof.evidence.identity_db[key] < -100.0


def test_expected_db_and_stale_flag(world):
    """`expected_db` is estimated at issue; a challenge that cannot reach the threshold is flagged
    stale and its honest answer is reported as STALE, not as a failure of the device."""
    v = Verifier(world.verifier.registry.home, expected_db_sims=2)
    assert v.public_key == world.verifier.public_key  # same home, same key
    t = world.tick()
    good, _ = v.create_challenge(world.fp.enrollment_id, now=t)
    print("\nexpected_db of a default challenge:", round(good.expected_db, 1))
    assert good.expected_db > 60.0 and not good.stale
    weak, circuits = v.create_challenge(world.fp.enrollment_id, now=t, shots=4, n_circuits=1, max_patches=1)
    assert weak.expected_db < 30.0 and weak.stale
    job = v.submit(world.sim, weak, circuits, now=t)
    cert = v.verify(weak.challenge_id, provider=world.sim, job_id=job.job_id, now=t)
    assert cert.body.verdict == Verdict.STALE
    assert any("flagged stale" in line for line in cert.body.limitations)
    assert v.check_certificate(cert, recompute=False).ok


def test_claimed_calibration_in_the_transcript(world, honest_runs):
    """The provider's public calibration travels in the transcript. A changed stamp resets the
    calibration-epoch parameters (less evidence, and a limitation line); a calibration of another
    layout is refused."""
    v, sim = world.verifier, world.sim
    t = world.tick()
    challenge, circuits = v.create_challenge(world.fp.enrollment_id, now=t)
    job = v.submit(sim, challenge, circuits, now=t)
    transcript = v.fetch_transcript(sim, challenge, job.job_id, now=t)
    claimed = transcript.job_metadata["claimed_public"]
    assert claimed["stamp"] == world.fp.calibration_stamp
    same = v.assess(challenge, transcript, now=t)
    assert not same.stamp_changed

    broken = dict(claimed, edges=claimed["edges"][:-1])
    with pytest.raises(TranscriptError):
        v.assess(challenge, transcript.model_copy(update={"job_metadata": {**transcript.job_metadata, "claimed_public": broken}}), now=t)

    moved = dict(claimed, stamp=claimed["stamp"] + "+recalibrated")
    cert = v.verify(challenge.challenge_id, transcript.model_copy(update={"job_metadata": {**transcript.job_metadata, "claimed_public": moved}}), now=t)
    print("\nsame transcript, stamp unchanged:", round(same.evidence.min_db, 1), "dB; stamp changed:", round(cert.body.evidence.min_db, 1), "dB", cert.body.verdict.value)
    assert any("calibration stamp differs" in line for line in cert.body.limitations)
    assert any("evaluated twice" in line for line in cert.body.limitations)
    assert not same.claim_used  # the fetched calibration equals the snapshot: nothing to add
    assert cert.body.evidence.min_db < same.evidence.min_db
    assert set(cert.body.evidence.identity_db) == {"ideal", "public", "population"}


def test_claimed_calibration_cannot_raise_the_evidence(world):
    """Regression: the calibration in a transcript comes from the party under test. Forged values
    used to replace the "public" and "population" alternatives, so that readout errors claimed as
    0.45 turned the public-noise simulator's answers into ACCEPT at more than +1000 dB.

    Now a claim only adds alternatives: for every alternative the evidence with a claim is at
    most the evidence without one, and the enrolled hypothesis (hence the goodness of fit) does
    not depend on the claimed values."""
    v, sim, fp = world.verifier, world.sim, world.fp
    t = world.tick()
    # a small challenge keeps this quick: hypotheses with far-off claimed values are slow to integrate
    challenge, circuits = v.create_challenge(fp.enrollment_id, now=t, n_circuits=1, max_patches=5)
    forgeries = {"readout 0.45": {"e0": 0.45, "e1": 0.45}, "t1/t2 2 us": {"t1": 2e-6, "t2": 2e-6}}
    for device in (SPOOFS["stock"], HONEST):
        plain_tr = answer(sim, device, challenge, circuits, t)
        plain = v.assess(challenge, plain_tr, now=t)
        assert not plain.claim_used
        for label, kinds in forgeries.items():
            forged = v.assess(challenge, with_claim(plain_tr, fp.public, **kinds), now=t)
            print(f"\n{device}: plain {plain.verdict.value} {plain.evidence.min_db:.1f} dB, claim '{label}': {forged.verdict.value} {forged.evidence.min_db:.1f} dB")
            assert forged.claim_used
            assert set(forged.evidence.identity_db) == set(plain.evidence.identity_db)
            for alt, db in plain.evidence.identity_db.items():
                assert forged.evidence.identity_db[alt] <= db + 1e-6, (device, label, alt)
            assert forged.evidence.min_db <= plain.evidence.min_db + 1e-6
            assert forged.evidence.gof_pvalue == pytest.approx(plain.evidence.gof_pvalue, rel=1e-9)
            if device != HONEST:
                assert forged.verdict != Verdict.ACCEPT and forged.evidence.min_db < 0.0
    # through the full flow: the forged claim on the simulator's answer yields a REJECT certificate
    # that says where the second calibration came from, and that certificate re-verifies
    forged_tr = with_claim(answer(sim, SPOOFS["stock"], challenge, circuits, t), fp.public, e0=0.45, e1=0.45)
    cert = v.verify(challenge.challenge_id, forged_tr, now=t)
    assert cert.body.verdict != Verdict.ACCEPT
    assert any("comes from the party under test" in line for line in cert.body.limitations)
    assert v.check_certificate(cert, forged_tr).fully_verified


def test_enrolled_hypothesis_ignores_claimed_values(world):
    """The claim adds "@claimed" alternatives and leaves every snapshot-based hypothesis as it is."""
    fp = world.fp
    base, used = attestation_hypotheses(fp, None, 100.0)
    assert not used and [h.name for h in base] == ["enrolled", "public", "ideal", "population"]
    same, used = attestation_hypotheses(fp, fp.public, 100.0)
    assert not used and same == base
    values = {k: (0.45 if k.split(":")[0] in ("e0", "e1", "sxerr") else 2e-6) for k in fp.public.values}
    claim = fp.public.model_copy(update={"values": values})
    hyps, used = attestation_hypotheses(fp, claim, 100.0)
    assert used and hyps[:4] == base
    assert [h.name for h in hyps[4:]] == ["public@claimed", "population@claimed"]
    assert all(h.mean == values for h in hyps[4:])
    # a changed stamp is the one thing the claim decides for the enrolled hypothesis
    moved, used = attestation_hypotheses(fp, fp.public.model_copy(update={"stamp": "later"}), 100.0)
    assert used and moved[0] != base[0] and moved[1:4] == base[1:4]


class PaidProvider:
    """A provider that, like the hardware one, wants `confirm=True` and whose jobs take time."""

    provider_name = "simulated"

    def __init__(self, inner):
        self.inner = inner
        self.pending: set[str] = set()

    def list_devices(self):
        return self.inner.list_devices()

    def public_calibration(self, backend):
        return self.inner.public_calibration(backend)

    def submit(self, backend, circuits, shots, *, tags=(), confirm=False):
        if not confirm:
            raise ConfirmationRequired(CostEstimate(circuits=len(circuits), shots=shots, qpu_seconds=1.0), backend)
        handle = self.inner.submit(backend, circuits, shots, tags=tags)
        self.pending.add(handle.job_id)
        return handle.model_copy(update={"status": "QUEUED"})

    def status(self, job_id) -> JobHandle:
        handle = self.inner.status(job_id)
        return handle.model_copy(update={"status": "RUNNING"}) if job_id in self.pending else handle

    def result(self, job_id):
        return self.inner.result(job_id)


def test_confirmation_and_unfinished_jobs(world):
    """`confirm` reaches providers that ask for it, and an unfinished job does not consume the
    challenge."""
    v = world.verifier
    paid = PaidProvider(world.sim)
    t = world.tick()
    challenge, circuits = v.create_challenge(world.fp.enrollment_id, now=t, n_circuits=1, max_patches=3)
    with pytest.raises(ConfirmationRequired):
        v.submit(paid, challenge, circuits, now=t)
    job = v.submit(paid, challenge, circuits, confirm=True, now=t)
    with pytest.raises(JobNotDone):
        v.verify(challenge.challenge_id, provider=paid, job_id=job.job_id, now=t)
    assert not v.registry.is_used(challenge.challenge_id)
    paid.pending.clear()
    cert = v.verify(challenge.challenge_id, provider=paid, job_id=job.job_id, now=t)
    assert v.registry.is_used(challenge.challenge_id)
    assert cert.body.job_id == job.job_id and v.check_certificate(cert, recompute=False).ok
    tags = world.sim.job_metadata(job.job_id)["tags"]
    assert tags[:2] == ["qattest", "attest"] and challenge.challenge_id.startswith(tags[2])


def test_transcript_that_cannot_be_hashed_is_refused(world):
    """Non-finite numbers cannot be canonicalised, so such a transcript cannot be certified."""
    v, sim = world.verifier, world.sim
    t = world.tick()
    challenge, circuits = v.create_challenge(world.fp.enrollment_id, now=t, n_circuits=1, max_patches=3)
    transcript = answer(sim, HONEST, challenge, circuits, t)
    bad = transcript.model_copy(update={"job_metadata": {"provider": "simulated", "usage": float("nan")}})
    with pytest.raises(TranscriptError):
        v.verify(challenge.challenge_id, bad, now=t)
    assert v.registry.read_log()[-1]["record"]["event"] == "refused"
    assert v.registry.verify_log().ok


# --- regressions: claimed calibration that is incomplete or out of range ---------------------------


def _probed_qubits(challenge) -> list[int]:
    return sorted({q for plan in challenge.circuits for spec in plan.specs for q in spec.qubits})


def _claim_mutations():
    """(label, mutation of the claimed values dict given the probed qubits)."""
    kinds = ("t1", "t2", "e0", "e1", "sxerr")
    return [
        ("t1 of probed qubits missing", lambda vals, qs: [vals.pop(f"t1:{q}") for q in qs]),
        ("probed qubits missing entirely", lambda vals, qs: [vals.pop(f"{k}:{q}") for k in kinds for q in qs]),
        ("no values at all", lambda vals, qs: vals.clear()),
        ("every t2 = 1e300 s", lambda vals, qs: vals.update({k: 1e300 for k in vals if k.startswith("t2:")})),
        ("one t1 = 1e200 s", lambda vals, qs: vals.update({f"t1:{qs[0]}": 1e200})),
        ("negative and above-range values", lambda vals, qs: vals.update({f"t1:{qs[0]}": -1.0, f"e0:{qs[0]}": 7.0, f"sxerr:{qs[0]}": -0.1})),
    ]


def test_incomplete_or_out_of_range_claimed_calibration_is_judged_not_crashed(world):
    """Regression: a claimed calibration that lacks a probed qubit's value (the provider reader
    drops a qubit when one property is missing) or holds a huge finite value used to raise
    KeyError / OverflowError out of `verify` after the challenge was consumed, with no log entry.
    Such values are now replaced by the enrollment snapshot's, so the evidence is exactly that of
    the same results with the snapshot calibration, and the certificate says so."""
    v, sim = world.verifier, world.sim
    for label, mutate in _claim_mutations():
        t = world.tick()
        challenge, circuits = v.create_challenge(world.fp.enrollment_id, now=t, n_circuits=1, max_patches=2, shots=128)
        job = v.submit(sim, challenge, circuits, now=t)
        transcript = v.fetch_transcript(sim, challenge, job.job_id, now=t)
        reference = v.assess(challenge, transcript, now=t)
        claim = dict(transcript.job_metadata["claimed_public"])
        claim["values"] = dict(claim["values"])
        mutate(claim["values"], _probed_qubits(challenge))
        bad = transcript.model_copy(update={"job_metadata": {**transcript.job_metadata, "claimed_public": claim}})

        result = v.assess(challenge, bad, now=t)  # Verifier.assess had the same uncaught exceptions
        assert result.claim_replaced > 0 and not result.claim_used, label
        assert result.evidence.identity_db == reference.evidence.identity_db, label

        n_log = len(v.registry.read_log())
        cert = v.verify(challenge.challenge_id, bad, now=t)
        assert cert.body.evidence.identity_db == reference.evidence.identity_db, label
        assert cert.body.verdict == reference.verdict, label
        assert any("lacked a usable value" in line for line in cert.body.limitations), label
        assert [e["record"]["event"] for e in v.registry.read_log()[n_log:]] == ["verify"], label
        assert v.check_certificate(cert, bad).fully_verified, label


def test_claim_with_usable_and_unusable_values_keeps_the_usable_ones(world):
    """Only the unusable entries fall back; a usable changed value still adds the claimed
    alternatives (and so can only lower the evidence)."""
    v, sim = world.verifier, world.sim
    t = world.tick()
    challenge, circuits = v.create_challenge(world.fp.enrollment_id, now=t, n_circuits=1, max_patches=2, shots=128)
    transcript = answer(sim, HONEST, challenge, circuits, t)
    reference = v.assess(challenge, transcript, now=t)
    qs = _probed_qubits(challenge)
    claim = world.fp.public.model_dump(mode="json")
    claim["values"] = {k: (0.2 if k.split(":")[0] in ("e0", "e1") else val) for k, val in claim["values"].items()}
    del claim["values"][f"t1:{qs[0]}"]
    claim["values"][f"t2:{qs[0]}"] = float("inf")
    mixed = v.assess(challenge, transcript.model_copy(update={"job_metadata": {**transcript.job_metadata, "claimed_public": claim}}), now=t)
    assert mixed.claim_replaced == 2 and mixed.claim_used
    assert all(mixed.evidence.identity_db[k] <= reference.evidence.identity_db[k] + 1e-9 for k in reference.evidence.identity_db)


class _LossyCalibration:
    """A provider whose current public calibration has lost some qubits (as
    `providers.base.public_calibration_from_backend` does when a property is missing)."""

    def __init__(self, inner, lost):
        self._inner, self._lost = inner, set(lost)

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def public_calibration(self, backend):
        cal = self._inner.public_calibration(backend)
        values = {k: val for k, val in cal.values.items() if int(k.split(":")[1]) not in self._lost}
        return cal.model_copy(update={"values": values})


def test_provider_that_lost_a_probed_qubit_from_its_calibration(world):
    """The verifier-fetched path: the job ran, then the provider's calibration no longer lists
    the probed qubits. The attestation is still judged (honest device: ACCEPT)."""
    v, sim = world.verifier, world.sim
    t = world.tick()
    challenge, circuits = v.create_challenge(world.fp.enrollment_id, now=t)
    job = v.submit(sim, challenge, circuits, now=t)
    lossy = _LossyCalibration(sim, _probed_qubits(challenge))
    cert = v.verify(challenge.challenge_id, provider=lossy, job_id=job.job_id, now=t)
    assert cert.body.verdict == Verdict.ACCEPT
    assert any("lacked a usable value" in line for line in cert.body.limitations)
    assert not any("supplied by the caller" in line for line in cert.body.limitations)


def test_evaluation_failures_are_refused_and_logged(world, monkeypatch):
    """Whatever fails while a transcript is evaluated, after the challenge is consumed, ends as a
    logged refusal: a missing prior or a numeric failure in the evidence as TranscriptError, any
    other exception as ProtocolError ("internal error"). The first case switches the claim
    completion off, which shows the original failure (KeyError in `compute_evidence`, outside the
    old try block) and that the widened handler catches it on its own."""
    from qattest import protocol

    v, sim = world.verifier, world.sim

    def consumed_and_refused(challenge, n_log):
        events = [e["record"] for e in v.registry.read_log()[n_log:]]
        return v.registry.is_used(challenge.challenge_id) and [r["event"] for r in events] == ["refused"]

    def fresh():
        t = world.tick()
        challenge, circuits = v.create_challenge(world.fp.enrollment_id, now=t, n_circuits=1, max_patches=2, shots=128)
        job = v.submit(sim, challenge, circuits, now=t)
        return t, challenge, v.fetch_transcript(sim, challenge, job.job_id, now=t)

    # 1. incomplete claim reaching the evidence computation (completion disabled)
    t, challenge, transcript = fresh()
    claim = dict(transcript.job_metadata["claimed_public"])
    claim["values"] = {k: val for k, val in claim["values"].items() if not k.startswith("t1:")}
    claim["stamp"] += "+new"
    bad = transcript.model_copy(update={"job_metadata": {**transcript.job_metadata, "claimed_public": claim}})
    with monkeypatch.context() as m:
        m.setattr(protocol, "complete_claim", lambda c, snapshot: (c, []))
        with pytest.raises(TranscriptError, match="KeyError.*no prior"):
            v.assess(challenge, bad, now=t)
        assert not v.registry.is_used(challenge.challenge_id)
        n_log = len(v.registry.read_log())
        with pytest.raises(TranscriptError, match="KeyError.*no prior"):
            v.verify(challenge.challenge_id, bad, now=t)
        assert consumed_and_refused(challenge, n_log)

    # 2. numeric failure inside the evidence computation
    def overflow(*args, **kwargs):
        raise OverflowError("(34, 'Numerical result out of range')")

    t, challenge, transcript = fresh()
    with monkeypatch.context() as m:
        m.setattr(protocol._evidence, "compute_evidence", overflow)
        n_log = len(v.registry.read_log())
        with pytest.raises(TranscriptError, match="OverflowError"):
            v.verify(challenge.challenge_id, transcript, now=t)
        assert consumed_and_refused(challenge, n_log)

    # 3. an exception nobody planned for
    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    t, challenge, transcript = fresh()
    with monkeypatch.context() as m:
        m.setattr(protocol._evidence, "compute_evidence", broken)
        n_log = len(v.registry.read_log())
        with pytest.raises(ProtocolError, match="internal error: RuntimeError: boom") as info:
            v.verify(challenge.challenge_id, transcript, now=t)
        assert isinstance(info.value.__cause__, RuntimeError) and not isinstance(info.value, TranscriptError)
        assert consumed_and_refused(challenge, n_log)
    assert v.registry.verify_log().ok


def test_create_challenge_validates_ttl_and_profile(world):
    v = world.verifier
    n = len(v.registry.read_log())
    for kwargs in ({"ttl": -5.0}, {"ttl": 0.0}, {"ttl": float("nan")}, {"ttl": float("inf")}, {"profile": "nope"}):
        with pytest.raises(ValueError):
            v.create_challenge(world.fp.enrollment_id, now=world.tick(), **kwargs)
    assert len(v.registry.read_log()) == n  # nothing was issued or stored


# --- regressions: review round 4 -------------------------------------------------------------------


def _small(world, **kwargs):
    v, sim = world.verifier, world.sim
    t = world.tick()
    challenge, circuits = v.create_challenge(world.fp.enrollment_id, now=t, n_circuits=1, max_patches=2, shots=128, **kwargs)
    return t, challenge, circuits, answer(sim, HONEST, challenge, circuits, t)


def _replace_result(transcript, index, **update):
    results = list(transcript.results)
    results[index] = results[index].model_copy(update=update)
    return transcript.model_copy(update={"results": results})


def test_count_keys_must_be_bitstrings_and_joint_must_match_registers(world):
    """Regression: an "att" key with a character other than 0 / 1 was read as 0 and judged, and a
    result whose joint counts contradict its register counts was accepted as it was."""
    v = world.verifier
    t, challenge, _, transcript = _small(world)
    v.assess(challenge, transcript, now=t)  # the honest transcript passes the checks
    att = dict(transcript.results[0].registers["att"])
    key, count = max(att.items(), key=lambda kv: kv[1])

    for bad_char in ("2", "x"):
        bad = dict(att)
        del bad[key]
        bad[bad_char + key[1:]] = count
        with pytest.raises(TranscriptError, match="bitstring"):  # by a probe family or by check_result_counts
            v.assess(challenge, _replace_result(transcript, 0, registers={"att": bad}, joint=None), now=t)
        with pytest.raises(ValueError, match="not a bitstring"):
            binding.check_result_counts(challenge.circuits[0], transcript.results[0].model_copy(update={"registers": {"att": bad}}), challenge.shots)

    joint = dict(transcript.results[0].joint)
    bad_joint = dict(joint)
    del bad_joint[key]
    bad_joint["x" + key[1:]] = count
    with pytest.raises(TranscriptError, match="not a bitstring"):
        v.assess(challenge, _replace_result(transcript, 0, joint=bad_joint), now=t)

    # joint counts that add up but describe other bits than register "att"
    other = "".join("1" if ch == "0" else "0" for ch in key)
    moved = dict(joint)
    moved[other] = moved.get(other, 0) + moved.pop(key)
    mismatch = _replace_result(transcript, 0, joint=moved)
    with pytest.raises(TranscriptError, match="joint counts do not agree"):
        v.assess(challenge, mismatch, now=t)
    n_log = len(v.registry.read_log())
    with pytest.raises(TranscriptError, match="joint counts do not agree"):
        v.verify(challenge.challenge_id, mismatch, now=t)
    assert [e["record"]["event"] for e in v.registry.read_log()[n_log:]] == ["refused"]


def test_out_of_range_snapshot_value_is_not_reported_as_replaced(world):
    """Regression: a snapshot value outside CLAIM_BOUNDS (fake_torino has e1:86 = 0.916) that the
    claim repeats unchanged was counted as "lacked a usable value" in every certificate."""
    from qattest.protocol import CLAIM_BOUNDS, complete_claim

    snapshot = world.fp.public
    name = next(n for n in snapshot.values if n.startswith("e1:"))
    _lo, hi = CLAIM_BOUNDS["e1"]
    odd = snapshot.model_copy(update={"values": {**snapshot.values, name: 0.916}})
    assert 0.916 > hi
    completed, replaced = complete_claim(odd, odd)
    assert replaced == [] and dict(completed.values) == dict(odd.values)
    # a claim that changes the out-of-range value to another unusable one is still counted
    worse = odd.model_copy(update={"values": {**odd.values, name: 0.95}})
    completed, replaced = complete_claim(worse, odd)
    assert replaced == [name] and completed.values[name] == 0.916
    # missing in the claim: counted
    less = odd.model_copy(update={"values": {k: x for k, x in odd.values.items() if k != name}})
    assert complete_claim(less, odd)[1] == [name]


def test_honest_certificates_do_not_report_replaced_calibration_values(honest_runs):
    for run in honest_runs:
        assert not any("lacked a usable value" in line for line in run.cert.body.limitations)


def test_failure_after_evaluation_is_logged(world, monkeypatch):
    """Regression: an exception after the evidence was computed (exposure update, certificate)
    left a consumed challenge without a log entry."""
    v = world.verifier

    def broken(*args, **kwargs):
        raise OSError("disk full")

    t, challenge, _, transcript = _small(world)
    n_log = len(v.registry.read_log())
    with monkeypatch.context() as m:
        m.setattr(v.registry, "add_exposure", broken)
        with pytest.raises(ProtocolError, match="internal error: OSError: disk full"):
            v.verify(challenge.challenge_id, transcript, now=t)
    assert v.registry.is_used(challenge.challenge_id)
    assert [e["record"]["event"] for e in v.registry.read_log()[n_log:]] == ["refused"]

    from qattest import protocol

    t, challenge, _, transcript = _small(world)
    n_log = len(v.registry.read_log())
    with monkeypatch.context() as m:
        m.setattr(protocol, "build_certificate", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
        with pytest.raises(ProtocolError, match="internal error: RuntimeError: boom"):
            v.verify(challenge.challenge_id, transcript, now=t)
    assert [e["record"]["event"] for e in v.registry.read_log()[n_log:]] == ["refused"]
    assert v.registry.verify_log().ok


def test_replay_fitted_to_the_new_register_widths_is_judged_and_not_accepted(world, honest_runs):
    """A replay that gets past the format checks: the old "att" bitstrings cut or zero-padded to
    the widths of the new circuits. It is evaluated as evidence and must not be accepted."""
    v = world.verifier
    old = honest_runs[0].transcript
    t = world.tick()
    new, _ = v.create_challenge(world.fp.enrollment_id, now=t)
    results = []
    for res, plan in zip(old.results, new.circuits):
        width = len(plan.att_bits)
        att: dict[str, int] = {}
        for bits, c in res.registers["att"].items():
            fitted = bits.replace(" ", "").zfill(width)[-width:]
            att[fitted] = att.get(fitted, 0) + c
        results.append(res.model_copy(update={"circuit_hash": plan.circuit_hash, "registers": {"att": att}, "joint": dict(att)}))
    fitted_replay = old.model_copy(update={"challenge_id": new.challenge_id, "results": results})
    cert = v.verify(new.challenge_id, fitted_replay, now=t)
    print("\nfitted replay:", cert.body.verdict.value, round(cert.body.evidence.min_db, 1), "dB")
    assert cert.body.verdict != Verdict.ACCEPT and cert.body.evidence.min_db < 0
