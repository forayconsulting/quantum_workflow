"""The robust enrolled hypothesis (`protocol.reset_mixture_evidence`) and the self-attestation discrepancy.

Each case reproduces on the simulator something seen on IBM hardware on 2026-11-29: a
recalibration the calibration stamp does not show yet, and a group of probes that follows no model.
"""
from __future__ import annotations

import random

import pytest

from qattest import challenge as ch
from qattest import enroll, protocol
from qattest.providers.sim import SimProvider
from qattest.types import CircuitResult, Transcript, Verdict

A = "sim:fake_torino#5"
B = "sim:fake_torino#6"


@pytest.fixture(scope="module")
def world():
    sim = SimProvider(seed=31)
    fp, _, _ = enroll.run_enrollment(sim, A, profile="quick", attestability_sims=0)
    return sim, fp


def _run(sim, fp, backend, nonce: int):
    challenge, circuits = ch.derive_challenge(
        fp, nonce=bytes([nonce]) * 32, issued_at=fp.created_at + 60, ttl=3600.0, shots=512, profile="paired"
    )
    results = sim.result(sim.submit(backend, circuits, 512).job_id)
    return challenge, list(results)


def _transcript(challenge, results, fp):
    return Transcript(
        challenge_id=challenge.challenge_id, job_id="job", backend_reported=fp.backend,
        received_at=fp.created_at + 120, results=results, job_metadata={protocol.PROVIDER_KEY: "simulated"},
    )


def _assess(challenge, results, fp, robust):
    return protocol.assess(challenge, _transcript(challenge, results, fp), fp, now=fp.created_at + 120, robust=robust)


def test_simulated_fingerprints_keep_the_single_hypothesis_by_default(world):
    sim, fp = world
    challenge, results = _run(sim, fp, A, 1)
    default = protocol.assess(challenge, _transcript(challenge, results, fp), fp, now=fp.created_at + 120)
    assert default.verdict is Verdict.ACCEPT
    assert default.groups == 0  # the mixture did not run
    robust = _assess(challenge, results, fp, True)
    assert robust.verdict is Verdict.ACCEPT
    assert robust.groups > 0 and robust.groups_junk == 0 and not robust.recalibration_inferred
    # The mixture costs little when nothing went wrong.
    assert robust.evidence.min_db > default.evidence.min_db - 15.0


def test_one_garbage_group_does_not_sink_an_honest_answer(world):
    sim, fp = world
    challenge, results = _run(sim, fp, A, 2)
    target = challenge.circuits[0].specs[0].target
    rng = random.Random(7)
    garbled = []
    for plan, res in zip(challenge.circuits, results):
        span = next(((a, b) for s, (a, b) in zip(plan.specs, plan.spec_slices) if s.target == target), None)
        counts: dict[str, int] = {}
        for bits, n in res.registers["att"].items():
            for _ in range(n):
                b = list(bits)
                if span is not None:
                    for i in range(*span):
                        b[len(b) - 1 - i] = rng.choice("01")
                key = "".join(b)
                counts[key] = counts.get(key, 0) + 1
        garbled.append(CircuitResult(circuit_hash=res.circuit_hash, shots=res.shots, registers={"att": counts}))
    plain = _assess(challenge, garbled, fp, False)
    robust = _assess(challenge, garbled, fp, True)
    assert plain.verdict is not Verdict.ACCEPT
    assert robust.verdict is Verdict.ACCEPT
    assert robust.groups_junk + robust.groups_reset >= 1


def test_another_device_is_still_rejected(world):
    sim, fp = world
    challenge, results = _run(sim, fp, B, 3)
    robust = _assess(challenge, results, fp, True)
    assert robust.verdict is Verdict.REJECT
    assert robust.evidence.min_db < -50


def test_recalibration_the_stamp_does_not_show(world):
    """Last in the module: it recalibrates the simulated device."""
    sim, fp = world
    sim.advance(A, 600.0, recalibrate=True)
    challenge, results = _run(sim, fp, A, 4)
    # The transcript carries no claimed calibration, as when the provider's stamp lags.
    plain = _assess(challenge, results, fp, False)
    robust = _assess(challenge, results, fp, True)
    assert plain.verdict is Verdict.REJECT  # the enrolled detuning is trusted and is wrong
    assert robust.verdict is not Verdict.REJECT
    assert robust.recalibration_inferred
    assert robust.evidence.min_db > 0
    # Self-attestation discrepancy: recalibrated targets are left out, so the value stays small.
    obs = [(o.spec, o.stats) for o in protocol._evidence.observations(challenge, _transcript(challenge, results, fp), protocol.default_families())]
    disc = enroll.discrepancy_from_self_attestation(fp, obs)
    assert all(disc[k] >= fp.discrepancy[k] for k in fp.discrepancy)
    assert disc["ramsey"] < 0.05


def test_verifier_applies_a_self_attestation(tmp_path):
    sim = SimProvider(seed=32)
    v = protocol.Verifier(tmp_path / "home")
    fp = v.enroll(sim, A, "quick", attestability_sims=0)
    challenge, circuits = v.create_challenge(fp.enrollment_id, profile="paired")
    job = v.submit(sim, challenge, circuits)
    transcript = v.fetch_transcript(sim, challenge, job.job_id)
    new = v.apply_self_attestation(challenge, transcript)
    assert new.enrollment_id == fp.enrollment_id
    assert all(new.discrepancy[k] >= fp.discrepancy[k] for k in fp.discrepancy)
    assert v.fingerprint(fp.enrollment_id).discrepancy == new.discrepancy  # stored and signed
    assert v.assess(challenge, transcript).verdict is Verdict.ACCEPT  # the challenge was not consumed


def test_mcp_verify_result_can_calibrate(tmp_path, monkeypatch):
    from qattest import mcp_server as tools

    monkeypatch.setenv("QATTEST_HOME", str(tmp_path / "home"))
    tools.reset_service() if hasattr(tools, "reset_service") else None
    eid = tools.enroll_device(A, profile="quick").enrollment_id
    before = dict(tools.service().verifier.fingerprint(eid).discrepancy)
    cid = tools.create_challenge(eid).challenge_id
    tools.submit_challenge(cid)
    out = tools.verify_result(cid, calibrate=True)
    assert out.status == "verified" and out.verdict == "ACCEPT"
    after = tools.service().verifier.fingerprint(eid).discrepancy
    assert all(after[k] >= before[k] for k in before)
    with pytest.raises(Exception, match="calibrate"):
        tools.verify_result(tools.create_challenge(eid).challenge_id, counts_path=str(tmp_path / "x.json"), calibrate=True)


def test_an_answer_that_follows_no_model_is_rejected(world):
    """All-zero counts used to end INCONCLUSIVE at 0 decibans in robust mode."""
    sim, fp = world
    challenge, results = _run(sim, fp, A, 9)
    zeros = [
        CircuitResult(circuit_hash=r.circuit_hash, shots=r.shots, registers={"att": {"0" * len(next(iter(r.registers["att"]))): r.shots}})
        for r in results
    ]
    robust = _assess(challenge, zeros, fp, True)
    assert robust.verdict is Verdict.REJECT
    assert robust.evidence.identity_db[protocol.UNMODELLED] == robust.evidence.min_db
    honest = _assess(challenge, results, fp, True)
    # An earlier test may have recalibrated the shared device, which leaves ZZ evidence only, so the
    # verdict is not asserted here. The honest answer still beats a flat distribution by a wide margin.
    assert honest.verdict is not Verdict.REJECT and honest.evidence.identity_db[protocol.UNMODELLED] > 100.0


def test_the_calibrating_run_is_guarded(tmp_path):
    sim = SimProvider(seed=33)
    v = protocol.Verifier(tmp_path / "home")
    fp = v.enroll(sim, A, "quick", attestability_sims=0)

    def answer():
        challenge, circuits = v.create_challenge(fp.enrollment_id, profile="paired")
        return challenge, v.fetch_transcript(sim, challenge, v.submit(sim, challenge, circuits).job_id)

    challenge, transcript = answer()
    with pytest.raises(protocol.ProtocolError, match="older than"):
        v.apply_self_attestation(challenge, transcript, now=fp.created_at + 3600)
    v.apply_self_attestation(challenge, transcript)
    with pytest.raises(protocol.ProtocolError, match="already had"):
        v.apply_self_attestation(*answer())

    w = protocol.Verifier(tmp_path / "home2")
    fp2 = w.enroll(sim, B, "quick", attestability_sims=0)
    challenge, circuits = w.create_challenge(fp2.enrollment_id, profile="paired")
    job = w.submit(sim, challenge, circuits)
    w.verify(challenge.challenge_id, provider=sim, job_id=job.job_id)
    challenge2, circuits2 = w.create_challenge(fp2.enrollment_id, profile="paired")
    transcript2 = w.fetch_transcript(sim, challenge2, w.submit(sim, challenge2, circuits2).job_id)
    with pytest.raises(protocol.ProtocolError, match="certificate was already issued"):
        w.apply_self_attestation(challenge2, transcript2)
