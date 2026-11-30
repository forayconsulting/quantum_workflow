"""Drift model: variance growth, stamp changes, learning from successive enrollments, staleness."""
from __future__ import annotations

import math

import numpy as np
import pytest
from evidence_helpers import FAMILIES, TIMING, make_fingerprint, make_public, mixed_specs
from hypothesis import given, settings
from hypothesis import strategies as st

from qattest import drift
from qattest import evidence as ev
from qattest.types import Challenge, Evidence, ParamEstimate, Stability, Verdict

H = 3600.0


def test_defaults_match_protocol():
    c = drift.DEFAULT_CLASSES
    assert (c[Stability.INTRINSIC].sigma_rel, c[Stability.INTRINSIC].tau_s) == (0.02, 30 * 86400.0)
    assert (c[Stability.CALIBRATION].sigma_rel, c[Stability.CALIBRATION].tau_s) == (0.2, 12 * H)
    assert (c[Stability.FLUCTUATING].sigma_rel, c[Stability.FLUCTUATING].tau_s) == (0.15, 6 * H)


def test_drift_variance_formula_and_limits():
    pop = 4.0
    assert drift.drift_variance(Stability.CALIBRATION, 0.0, pop) == 0.0
    # regression: an integer age of 0 gave -0.0, which showed up in printed variances
    for stab in Stability:
        for zero in (0, 0.0):
            assert math.copysign(1.0, drift.drift_variance(stab, zero, pop)) == 1.0
    assert str(drift.drifted_prior(5.0, 0.0, Stability.INTRINSIC, 0, (1.0, 9.0))[1]) == "0.0"
    for bad_age in (-5.0, math.nan):  # a bad age must not silently give the smallest variance
        with pytest.raises(ValueError):
            drift.drift_variance(Stability.CALIBRATION, bad_age, pop)
    assert drift.drift_variance("calibration_epoch", 12 * H, pop) == pytest.approx(2 * 0.04 * pop * (1 - math.exp(-1)))
    assert drift.drift_variance(Stability.CALIBRATION, math.inf, pop) == pytest.approx(2 * 0.04 * pop)
    assert drift.stationary_variance(Stability.INTRINSIC, pop) == pytest.approx(2 * 0.02**2 * pop)
    assert drift.drift_variance(Stability.INTRINSIC, 1.0, 0.0) == 0.0
    # short ages: linear growth 2 sigma^2 pop age / tau
    assert drift.drift_variance(Stability.FLUCTUATING, 1.0, pop) == pytest.approx(2 * 0.15**2 * pop / (6 * H), rel=1e-4)
    with pytest.raises(ValueError):
        drift.drift_variance(Stability.INTRINSIC, 1.0, -1.0)
    with pytest.raises(ValueError):
        drift.DriftClass(0.1, 0.0)


@settings(max_examples=200, deadline=None)
@given(
    stab=st.sampled_from(list(Stability)),
    a=st.floats(min_value=0.0, max_value=1e8),
    b=st.floats(min_value=0.0, max_value=1e8),
    pop=st.floats(min_value=0.0, max_value=1e12),
)
def test_drift_variance_is_monotone_and_bounded(stab, a, b, pop):
    lo, hi = sorted((a, b))
    v_lo, v_hi = drift.drift_variance(stab, lo, pop), drift.drift_variance(stab, hi, pop)
    assert 0.0 <= v_lo <= v_hi <= drift.stationary_variance(stab, pop) * (1 + 1e-12)


def test_classes_order_at_one_day():
    """After a day calibration-epoch parameters have drifted most, intrinsic ones least."""
    v = {s: drift.drift_variance(s, 86400.0, 1.0) for s in Stability}
    assert v[Stability.INTRINSIC] < v[Stability.FLUCTUATING] < v[Stability.CALIBRATION]


def test_per_kind_override_and_serialisation():
    model = drift.DriftModel(by_kind={"zz": drift.DriftClass(0.5, 100.0)})
    assert drift.drift_variance(Stability.INTRINSIC, 1e9, 1.0, model, kind="zz") == pytest.approx(0.5)
    assert drift.drift_variance(Stability.INTRINSIC, 1e9, 1.0, model, kind="roc") == pytest.approx(2 * 0.02**2)
    again = drift.DriftModel.from_dict(model.to_dict())
    assert again.by_kind == model.by_kind and dict(again.classes) == dict(model.classes)


def test_drifted_prior_and_stamp_change():
    pop = (1.0, 9.0)
    assert drift.drifted_prior(5.0, 0.1, Stability.CALIBRATION, 0.0, pop) == (5.0, 0.1)
    m, v = drift.drifted_prior(5.0, 0.1, Stability.CALIBRATION, 12 * H, pop)
    assert m == 5.0 and v == pytest.approx(0.1 + 2 * 0.04 * 9.0 * (1 - math.exp(-1)))
    assert drift.drifted_prior(5.0, 0.1, Stability.CALIBRATION, 60.0, pop, stamp_changed=True) == pop
    # other classes ignore the stamp
    for stab in (Stability.INTRINSIC, Stability.FLUCTUATING):
        assert drift.drifted_prior(5.0, 0.1, stab, 60.0, pop, stamp_changed=True) == drift.drifted_prior(5.0, 0.1, stab, 60.0, pop)
    assert drift.resets_on_stamp_change("calibration_epoch") and not drift.resets_on_stamp_change("intrinsic")


# --- learning from successive enrollments ----------------------------------------------------------


def _ou_enrollments(sigma_rel, tau_s, lags_s, n_params, seed, stamps=None, est_sd=0.05):
    """Fingerprints of one device whose `delta:q` follow an OU process (population sd 1)."""
    rng = np.random.default_rng(seed)
    truth = sigma_rel * rng.standard_normal(n_params)
    times = np.concatenate([[0.0], np.cumsum(lags_s)])
    fps = []
    for i, t in enumerate(times):
        if i > 0:
            rho = math.exp(-lags_s[i - 1] / tau_s)
            truth = rho * truth + sigma_rel * math.sqrt(1 - rho * rho) * rng.standard_normal(n_params)
        est = truth + est_sd * rng.standard_normal(n_params)
        fp = make_fingerprint(f"enr-{i}", created_at=1e6 + t, stamp=(stamps[i] if stamps else "cal-1"))
        params = [ParamEstimate(name=f"delta:{q}", mean=float(est[q]), var=est_sd**2, stability=Stability.CALIBRATION) for q in range(n_params)]
        fps.append(fp.model_copy(update={"params": params, "population": {"delta": (0.0, 1.0)}}))
    return fps


def test_variogram_points_are_unbiased_for_the_drift_curve():
    sigma, tau = 0.3, 12 * H
    fps = _ou_enrollments(sigma, tau, [6 * H] * 6, 400, seed=1)
    pts = drift.variogram_points(fps)
    assert len(pts) == 6 * 400 and all(p.stability == Stability.CALIBRATION and p.lag_s == 6 * H for p in pts)
    expect = 2 * sigma**2 * (1 - math.exp(-0.5))
    mean = np.mean([p.value for p in pts])
    se = np.std([p.value for p in pts]) / math.sqrt(len(pts))
    assert abs(mean - expect) < 4 * se
    # all_pairs adds longer lags
    lags = {p.lag_s for p in drift.variogram_points(fps[:3], all_pairs=True)}
    assert lags == {6 * H, 12 * H}


def test_update_recovers_sigma_and_tau():
    sigma, tau = 0.35, 5 * H
    lags = [1 * H, 2 * H, 4 * H, 8 * H, 16 * H, 3 * H, 6 * H, 24 * H]
    fps = _ou_enrollments(sigma, tau, lags, 300, seed=2)
    model = drift.update_drift_model(None, fps, prior_weight=5.0)
    got = model.classes[Stability.CALIBRATION]
    print(f"\nvariogram fit: sigma_rel {got.sigma_rel:.3f} (true {sigma}), tau {got.tau_s / H:.2f} h (true {tau / H})")
    assert got.sigma_rel == pytest.approx(sigma, rel=0.15)
    assert got.tau_s == pytest.approx(tau, rel=0.4)
    # classes without data keep their defaults
    assert model.classes[Stability.INTRINSIC] == drift.DEFAULT_CLASSES[Stability.INTRINSIC]
    # the learned model predicts the observed mean-square change at a lag it has seen
    pred = drift.drift_variance(Stability.CALIBRATION, 8 * H, 1.0, model)
    assert pred == pytest.approx(2 * sigma**2 * (1 - math.exp(-8 / 5)), rel=0.2)


def test_update_with_one_lag_fits_sigma_only_and_shrinks_to_prior():
    sigma = 0.4
    fps = _ou_enrollments(sigma, 12 * H, [12 * H] * 3, 300, seed=3)
    free = drift.update_drift_model(None, fps, prior_weight=0.0).classes[Stability.CALIBRATION]
    assert free.tau_s == 12 * H and free.sigma_rel == pytest.approx(sigma, rel=0.1)
    heavy = drift.update_drift_model(None, fps, prior_weight=1e9).classes[Stability.CALIBRATION]
    assert heavy.sigma_rel == pytest.approx(0.2, rel=1e-3)
    mid = drift.update_drift_model(None, fps, prior_weight=900.0).classes[Stability.CALIBRATION]
    assert 0.2 < mid.sigma_rel < free.sigma_rel
    # too few points: unchanged
    few = _ou_enrollments(sigma, 12 * H, [12 * H], 4, seed=4)
    assert drift.update_drift_model(None, few).classes == drift.DEFAULT_MODEL.classes
    assert drift.update_drift_model(None, []).classes == drift.DEFAULT_MODEL.classes


def test_variogram_skips_calibration_parameters_across_a_stamp_change():
    fps = _ou_enrollments(0.3, 12 * H, [6 * H, 6 * H], 50, seed=5, stamps=["cal-1", "cal-1", "cal-2"])
    pts = drift.variogram_points(fps)
    assert len(pts) == 50  # only the first pair
    intrinsic = [
        fp.model_copy(update={"params": [p.model_copy(update={"stability": Stability.INTRINSIC}) for p in fp.params]}) for fp in fps
    ]
    assert len(drift.variogram_points(intrinsic)) == 100
    with pytest.raises(ValueError):
        drift.variogram_points([fps[0], fps[1].model_copy(update={"backend": "another"})])


def test_noise_only_enrollments_do_not_invent_drift():
    fps = _ou_enrollments(0.0, 12 * H, [6 * H] * 4, 300, seed=6)
    got = drift.update_drift_model(None, fps, prior_weight=0.0).classes[Stability.CALIBRATION]
    assert got.sigma_rel < 0.02


# --- staleness ---------------------------------------------------------------------------------------


def test_expected_evidence_decays_with_age_and_stale_verdict():
    specs = mixed_specs()
    fp = make_fingerprint()
    ages_h = [0.0, 1.0, 6.0, 24.0, 24.0 * 30]
    out = []
    for age in ages_h:
        hyps = ev.build_hypotheses(fp, None, age * H)
        out.append(ev.expected_evidence_db(specs, 512, hyps, FAMILIES, TIMING, fp.discrepancy, n_sim=40, seed=9))
    recal = ev.build_hypotheses(fp, make_public("cal-2"), 1.0 * H, stamp_changed=True)
    after_recal = ev.expected_evidence_db(specs, 512, recal, FAMILIES, TIMING, fp.discrepancy, n_sim=40, seed=9)
    print("\nexpected identity evidence (dB) at ages (h)", dict(zip(ages_h, np.round(out, 1))), "after recalibration:", round(after_recal, 1))
    assert out[0] > out[2] > out[3] and out[0] > out[1] - 1.0
    assert out[0] - out[4] > 5.0
    assert after_recal < out[1]
    # A challenge whose expected evidence cannot reach the threshold is flagged stale by the
    # challenge module; a non-ACCEPT result is then STALE.
    threshold = 0.5 * (out[0] + out[4])
    stale_flags = [db < threshold for db in out]
    assert stale_flags[0] is False and stale_flags[-1] is True
    ch = Challenge(
        challenge_id="c", nonce="00", enrollment_id=fp.enrollment_id, backend=fp.backend, issued_at=0.0, expires_at=1.0,
        binding="none", profile="default", shots=512, circuits=[], est_qpu_seconds=0.0, expected_db=out[-1], stale=True,
    )
    weak = Evidence(identity_db={"population": out[-1]}, min_db=out[-1], gof_pvalue=0.4, n_statistics=9)
    assert ev.decide(weak, ch, accept_db=threshold) == Verdict.STALE
    assert ev.decide(weak, ch.model_copy(update={"stale": False}), accept_db=threshold) == Verdict.INCONCLUSIVE


def test_expected_db_for_challenge_uses_issue_time_age():
    from functools import partial

    from qattest.types import CircuitPlan

    fp = make_fingerprint()
    specs = mixed_specs()
    plans = [CircuitPlan(circuit_hash=f"h{i}", kind="probe", specs=[s], att_bits=list(s.qubits), spec_slices=[(0, len(s.qubits))]) for i, s in enumerate(specs)]

    def challenge(age_s):
        return Challenge(
            challenge_id="c", nonce="00", enrollment_id=fp.enrollment_id, backend=fp.backend, issued_at=fp.created_at + age_s,
            expires_at=fp.created_at + age_s + 60, binding="none", profile="default", shots=512, circuits=plans,
            est_qpu_seconds=0.0, expected_db=0.0,
        )

    fn = partial(ev.expected_db_for_challenge, families=FAMILIES, n_sim=30, seed=3)
    fresh, old = fn(fp, challenge(0.0)), fn(fp, challenge(30 * 86400.0))
    assert fresh > old
    hyps = ev.build_hypotheses(fp, None, 0.0, now=fp.created_at)
    assert fresh == pytest.approx(ev.expected_evidence_db(specs, 512, hyps, FAMILIES, TIMING, fp.discrepancy, n_sim=30, seed=3))
