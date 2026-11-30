"""Harness tests: wire format, metering, the judge against `protocol.assess`, reference attackers."""
from __future__ import annotations

import math
from dataclasses import replace

import numpy as np
import pytest
from adversary_helpers import SECRET, SEED, linux_pinned_draws

from qattest import protocol
from qattest.adversary import attackers as A
from qattest.adversary import harness as H
from qattest.canonical import circuit_hash
from qattest.interfaces import AttackContext, Attacker


@pytest.fixture(scope="module")
def world(fingerprint, small_scenario):
    """Device, challenge, circuits and judge for device 0 at age 0."""
    provider = H._provider(SEED, 0)
    name = H.device_name(small_scenario, H.device_seed(SEED, 0, SECRET))
    device = provider.device(name)
    now = H.T0 + 60.0
    challenge, circuits = H.make_challenge(fingerprint, small_scenario, H._nonce(SEED, "t", 0), now=now)
    judge = H.Judge(fingerprint, challenge, now=now, claim=provider.public_calibration(name))
    return device, challenge, circuits, judge, now


def test_circuit_codec_preserves_hash(world, fingerprint):
    _, _, circuits, _, _ = world
    payload = H.default_payload(fingerprint)
    for qc in [*circuits, payload]:
        data = H.encode_circuit(qc)
        back = H.decode_circuit(data)
        assert circuit_hash(back) == circuit_hash(qc)
        assert [r.name for r in back.cregs] == [r.name for r in qc.cregs]


def test_circuit_codec_rejects_other_instructions(world):
    data = H.encode_circuit(world[2][0])
    for bad in (["h", [0], [], []], ["unitary", [0], [], []], ["sx", [9999], [], []], ["measure", [0], [0, 1], []]):
        with pytest.raises(ValueError):
            H.decode_circuit({**data, "ops": [bad]})


def test_metered_oracle_budget(world):
    device, _, circuits, _, _ = world
    oracle = H.MeteredOracle(device, np.random.default_rng(0), budget=3 * 64)
    out = oracle(circuits[:2], 64)
    assert len(out) == 2 and oracle.used == 128 and oracle.remaining == 64
    with pytest.raises(A.BudgetExceeded):
        oracle(circuits[:2], 64)  # refused as a whole
    assert oracle.used == 128
    assert len(oracle(circuits[:1], 64)) == 1 and oracle.remaining == 0
    with pytest.raises(A.OracleError):
        oracle([], 1)


def test_judge_agrees_with_protocol_assess(world, fingerprint, small_scenario):
    device, challenge, circuits, judge, now = world
    stock = A.model_device("fake_torino", dict(fingerprint.public.values))
    for dev, seed in ((device, 1), (stock, 2)):
        results = dev.run(circuits, small_scenario.shots, np.random.default_rng(seed))
        mine = judge.assess(results)
        ref = protocol.assess(challenge, judge.transcript(results), fingerprint, now=now)
        assert mine.verdict == ref.verdict.value
        assert mine.evidence.min_db == pytest.approx(ref.evidence.min_db, rel=1e-9, abs=1e-6)
        assert mine.evidence.gof_pvalue == pytest.approx(ref.evidence.gof_pvalue, rel=1e-9, abs=1e-12)
        assert mine.evidence.identity_db.keys() == ref.evidence.identity_db.keys()


@pytest.mark.parametrize("changes", [
    {"age_s": 86400.0},
    {"age_s": 86400.0, "recalibrate": True, "expected_db_sims": 2},
    {"binding": "circuit", "age_s": 6 * 3600.0},
    {"binding": "correlated"},
], ids=["drift", "recalibrated_stale_flag", "binding_circuit_drift", "binding_correlated"])
@pytest.mark.filterwarnings("ignore::qattest.evidence.QuadratureWarning")
def test_judge_agrees_with_protocol_assess_after_drift_and_with_binding(fingerprint, small_scenario, changes):
    """The same comparison for an aged device, a recalibrated one (with `expected_db` and the
    stale flag computed) and the binding levels, for the honest device and the stock model."""
    scenario = replace(small_scenario, **changes)
    provider = H._provider(SEED, 0)
    name = H.device_name(scenario, H.device_seed(SEED, 0, SECRET))
    device = provider.device(name)
    payload = None if scenario.binding == "none" else [H.default_payload(fingerprint)]
    provider.advance(name, scenario.age_s, recalibrate=scenario.recalibrate)
    claim = provider.public_calibration(name)
    now = H.T0 + scenario.age_s + 60.0
    challenge, circuits = H.make_challenge(fingerprint, scenario, H._nonce(SEED, "t", 1), now=now, claim=claim,
                                           payload=payload)
    judge = H.Judge(fingerprint, challenge, now=now, claim=claim)
    stock = A.model_device("fake_torino", dict(claim.values))
    for dev, seed in ((device, 3), (stock, 4)):
        results = dev.run(circuits, scenario.shots, np.random.default_rng(seed))
        mine = judge.assess(results)
        ref = protocol.assess(challenge, judge.transcript(results), fingerprint, now=now)
        assert mine.verdict == ref.verdict.value
        assert mine.evidence.min_db == pytest.approx(ref.evidence.min_db, rel=1e-9, abs=1e-6)
        assert mine.evidence.gof_pvalue == pytest.approx(ref.evidence.gof_pvalue, rel=1e-9, abs=1e-12)
        assert mine.evidence.identity_db.keys() == ref.evidence.identity_db.keys()
        if ref.evidence.binding_db is None:
            assert mine.evidence.binding_db is None
        else:
            assert mine.evidence.binding_db == pytest.approx(ref.evidence.binding_db, rel=1e-9, abs=1e-6)


def test_judge_refuses_what_does_not_fit(world, small_scenario):
    device, _, circuits, judge, _ = world
    results = device.run(circuits, small_scenario.shots, np.random.default_rng(5))
    assert judge.assess(results[::-1]).verdict == H.REFUSED  # wrong order: hashes do not match
    assert judge.assess(results[:1]).verdict == H.REFUSED
    short = device.run(circuits, small_scenario.shots // 2, np.random.default_rng(5))
    assert judge.assess(short).verdict == H.REFUSED
    broken = [r.model_copy(update={"registers": {"att": {"0": r.shots}}}) for r in results]
    assert judge.assess(broken).verdict == H.REFUSED  # bitstrings of the wrong width
    assert judge.assess(["nonsense"]).verdict == H.REFUSED


def test_judge_refuses_results_whose_joint_counts_disagree_with_the_registers(world, small_scenario):
    """`protocol.assess` raises TranscriptError for such a result (`binding.check_result_counts`);
    the judge must not evaluate it either."""
    device, challenge, circuits, judge, now = world
    results = device.run(circuits, small_scenario.shots, np.random.default_rng(6))
    assert all(r.joint for r in results)
    width = len(next(iter(results[0].joint)))
    forged = [results[0].model_copy(update={"joint": {"0" * width: results[0].shots}}), *results[1:]]
    assert results[0].joint != forged[0].joint
    out = judge.assess(forged)
    assert out.verdict == H.REFUSED and out.evidence is None
    with pytest.raises(protocol.TranscriptError):
        protocol.assess(challenge, judge.transcript(forged), judge.fingerprint, now=now)
    assert judge.assess(results).verdict != H.REFUSED


def test_judge_refuses_when_the_quadrature_grid_is_too_coarse(world, small_scenario):
    """`protocol.assess` refuses such a challenge with a QuadratureError; so does the judge."""
    device, _, circuits, judge, _ = world
    results = device.run(circuits, small_scenario.shots, np.random.default_rng(7))
    assert judge.coarse_grids == []
    judge.coarse_grids = ["hypothesis 'x': grid too coarse"]
    try:
        out = judge.assess(results)
    finally:
        judge.coarse_grids = []
    assert out.verdict == H.REFUSED and "QuadratureError" in out.error


def test_reference_attackers_implement_the_protocol():
    for make in A.REFERENCE_ATTACKERS.values():
        assert isinstance(make(), Attacker)


def test_attack_context_has_no_device_identity(fingerprint, small_scenario):
    """What the harness hands to attackers names the fake backend, not the seeded device."""
    trials = H.run_trials(
        small_scenario, [H.AttackerSpec("probe", _ContextRecorder, n_eavesdropped=1, oracle_budget=10)],
        n_challenges=1, seed=SEED, secret=SECRET, fingerprints={0: fingerprint}, include_honest=False,
    )
    seen = trials.attacker_notes["probe"][0]
    assert seen["backend"] == "fake_torino"
    assert str(H.device_seed(SEED, 0, SECRET)) not in seen["dump"]
    assert seen["extra_keys"] == ["eavesdropped_plans"] and seen["eavesdropped"] == 1


class _ContextRecorder(A.StockSimAttacker):
    name = "probe"

    def prepare(self, ctx: AttackContext) -> None:
        super().prepare(ctx)
        dump = ctx.public.model_dump_json() + str(ctx.extra) + str(ctx.seed)
        self.notes = {"backend": ctx.public.backend, "dump": dump, "extra_keys": sorted(ctx.extra),
                      "eavesdropped": len(ctx.eavesdropped)}


@pytest.fixture(scope="module")
def reference_trials(fingerprint, small_scenario):
    specs = [
        H.AttackerSpec("A0", A.IdealSimAttacker),
        H.AttackerSpec("A1", A.StockSimAttacker),
        H.AttackerSpec("A2", A.OtherDeviceAttacker),
        H.AttackerSpec("A2b", lambda: A.OtherDeviceAttacker("auto", "A2b")),
        H.AttackerSpec("A3", A.ReplayAttacker, n_eavesdropped=1),
        H.AttackerSpec("A8", A.NearestReplayAttacker, n_eavesdropped=4),
        H.AttackerSpec("A6_small", A.InformedAttacker, oracle_budget=100),
    ]
    return H.run_trials(small_scenario, specs, n_challenges=2, n_resamples=2, seed=SEED, secret=SECRET,
                        fingerprints={0: fingerprint})


@linux_pinned_draws
def test_honest_device_is_accepted(reference_trials):
    """Measured with these seeds: honest min_db 68, 60, 54, 31 dB on the reduced challenge at 128 shots."""
    rows = reference_trials.select(H.HONEST)
    assert len(rows) == 4
    assert sum(r.accepted for r in rows) >= 3
    assert all(r.min_db > 0 for r in rows)


@pytest.mark.parametrize("name", ["A0", "A1", "A2", "A3", "A8"])
@linux_pinned_draws
def test_uninformed_attackers_are_rejected(reference_trials, name):
    rows = reference_trials.select(name)
    assert len(rows) == 4
    assert all(r.verdict == "REJECT" for r in rows), [(r.verdict, r.min_db) for r in rows]
    assert max(r.min_db for r in rows) < -100


def test_unavailable_and_fallback_attackers(reference_trials):
    # fake_torino is the only 133-qubit fake backend, so "another backend of the same size" does not exist
    assert reference_trials.verdict_counts("A2b") == {H.UNAVAILABLE: 4}
    assert reference_trials.accept_rate("A2b")["n"] == 0
    # 100 shots cannot pay for one shot per enrollment circuit: A6 falls back to the stock model
    note = reference_trials.attacker_notes["A6_small"][0]
    assert note["oracle_shots"] == 0 and "shots per circuit" in note["fallback"]
    assert all(r.verdict == "REJECT" for r in reference_trials.select("A6_small"))


def test_trials_are_deterministic_and_summarised(reference_trials, fingerprint, small_scenario):
    again = H.run_trials(small_scenario, [H.AttackerSpec("A1", A.StockSimAttacker)], n_challenges=2, n_resamples=2,
                         seed=SEED, secret=SECRET, fingerprints={0: fingerprint})
    for name in (H.HONEST, "A1"):
        assert [r.min_db for r in again.select(name)] == [r.min_db for r in reference_trials.select(name)]
    summary = reference_trials.summary()
    assert summary["A1"]["accept"]["k"] == 0 and summary["A1"]["accept"]["hi"] < 0.61
    assert math.isfinite(summary[H.HONEST]["min_db"]["median"])
    assert "records" in reference_trials.to_json()


@linux_pinned_draws
def test_informed_attacker_gains_with_budget(fingerprint, small_scenario):
    """A6 with 57 circuits x 280 shots of oracle access is accepted like the honest device.

    Measured with these seeds: min_db 55, 48, 61, 53 dB, all ACCEPT (honest: 31..68 dB; the
    stock model scores below -500 dB). The scheme does not stop an attacker with this much
    access to the real device; the test pins down that the reference attacker finds that."""
    spec = H.AttackerSpec("A6", A.InformedAttacker, oracle_budget=16_000)
    trials = H.run_trials(small_scenario, [spec], n_challenges=2, seed=SEED, secret=SECRET,
                          fingerprints={0: fingerprint}, include_honest=False)
    note = trials.attacker_notes["A6"][0]
    assert note["oracle_shots"] <= 16_000 and note["fitted_patches"] >= 8
    assert min(r.min_db for r in trials.select("A6")) > 20


@linux_pinned_draws
def test_split_routers_and_binding_evidence(fingerprint):
    """Level "correlated" at 512 shots. The naive router passes the identity test but its
    spectators show no correlation with the forged payload bits (negative binding evidence);
    the informed router restores it. The binding evidence is weak and noisy at this size.
    Measured with these seeds, binding_db per trial: honest 7.2, 7.9, 6.7, 11.9;
    A5 10.9, -19.9, -10.6, -22.1; A5b 2.5, 10.6, 11.2, 0.7 (medians are compared below).
    All twelve responses get the identity verdict ACCEPT."""
    scenario = H.Scenario(shots=512, n_circuits=2, max_patches=6, binding="correlated")
    specs = [
        H.AttackerSpec("A5", A.SplitRouterAttacker, respond_budget=H.UNLIMITED),
        H.AttackerSpec("A5b", lambda: A.SplitRouterAttacker(informed=True), respond_budget=H.UNLIMITED),
    ]
    trials = H.run_trials(scenario, specs, n_challenges=2, n_resamples=2, seed=SEED, secret=SECRET,
                          fingerprints={0: fingerprint})
    bind = {name: np.median([r.binding_db for r in trials.select(name)]) for name in (H.HONEST, "A5", "A5b")}
    assert all(r.verdict in ("ACCEPT", "INCONCLUSIVE") for r in trials.records)
    assert bind["A5"] < 0 < bind[H.HONEST]
    assert bind["A5b"] > bind["A5"] + 10
    # the routers never ran the payload on the real device: only spectator circuits were sent there
    assert all(r.oracle_shots == 2048 for r in trials.select("A5b"))
    assert all(r.oracle_shots == 1024 for r in trials.select("A5"))


@pytest.mark.parametrize("lam", [0.0, 0.5, 1.0, 2.0, 0.123456789012, 1e-7])
def test_device_name_keeps_the_scenario_lam_exactly(lam):
    """Regression: the name was built with `{lam:g}` (6 significant digits), so a scenario lam
    with more digits addressed a different device than the scenario described. The name must
    also be the provider's canonical one, because fingerprints are matched to devices by name."""
    from qattest.providers.sim import parse_device_name

    name = H.device_name(replace(H.Scenario(), lam=lam), 42)
    parsed = parse_device_name(name)
    assert parsed.lam == lam and parsed.seed == 42 and parsed.canonical == name
