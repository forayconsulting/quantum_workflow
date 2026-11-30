"""Statistical tests with fixed seeds: calibration of the Bayes factor, evidence growth, goodness of
fit. Measured numbers are printed (run with -s) and quoted in the work-package report."""
from __future__ import annotations

import warnings

import numpy as np
import pytest
from evidence_helpers import (
    FAMILIES,
    TAUS,
    TIMING,
    fringe2_spec,
    fringe_spec,
    low_spec,
    make_fingerprint,
    mixed_specs,
)
from scipy import stats as sps

from qattest import evidence as ev
from qattest.types import Verdict

BF_30DB = 1e3  # Bayes factor at the default accept threshold


def _bayes_factors(model, specs, shots, source, alt, disc, n_sets, seed):
    """Bayes factors enrolled/alt for `n_sets` data sets drawn from hypothesis `source`."""
    rng = np.random.default_rng(seed)
    out = np.empty(n_sets)
    for i in range(n_sets):
        stats = ev.simulate_statistics(specs, shots, source, FAMILIES, TIMING, disc, rng)
        lm = model.log_marginals(stats)
        out[i] = lm["enrolled"] - lm[alt.name]
    return np.exp(np.minimum(out, 700.0))


def _check_calibration(bf, label, threshold=BF_30DB):
    """Markov: P(BF >= c) <= 1/c and E[min(BF, c)] <= 1 under the alternative, within MC error."""
    n = bf.size
    frac = float(np.mean(bf >= threshold))
    capped = np.minimum(bf, threshold)
    mean, se = float(capped.mean()), float(capped.std(ddof=1) / np.sqrt(n))
    bound = 1.0 / threshold
    print(
        f"\n[{label}] n={n}: P(BF>={threshold:g}) = {frac:.2e} (bound {bound:.0e}); "
        f"E[min(BF,{threshold:g})] = {mean:.3f} +- {se:.3f}; max BF = {bf.max():.3g}"
    )
    assert frac <= bound + 3.0 * np.sqrt(bound / n)
    assert mean <= 1.0 + 3.0 * se
    return frac, mean, se


def _assert_reachable(honest_bf, threshold, fraction=0.2):
    """A calibration check at `threshold` says something only if honest data can exceed it."""
    assert np.mean(honest_bf >= threshold) > fraction, f"threshold {threshold:g} is not reachable in this configuration"


def test_calibration_broad_population_alternative_exact_binomial():
    """One strong parameter, broad population prior, no discrepancy: the likelihood is exact, so
    only the quadrature of the alternative can break the bound."""
    specs = [fringe_spec(0, tau, phi) for tau, phi in TAUS]
    enrolled = ev.Hypothesis("enrolled", mean={"delta:0": 3e4}, var={"delta:0": 100.0**2})
    pop = ev.Hypothesis("population", by_kind={"delta": (0.0, 3e5**2)})
    model = ev.EvidenceModel(specs, 2048, [enrolled, pop], FAMILIES, TIMING)
    assert model.coarsest_step()[2] <= ev.SAFE_STEP_SIGMAS
    honest = _bayes_factors(model, specs, 2048, enrolled, pop, None, 300, 100)
    print(f"\nhonest median evidence {10 * np.log10(np.median(honest)):.1f} dB, P(BF>=1e3) = {np.mean(honest >= 1e3):.2f}")
    _assert_reachable(honest, 100.0)
    bf = _bayes_factors(model, specs, 2048, pop, pop, None, 10000, 101)
    _check_calibration(bf, "population, 1 strong parameter, exact binomial, threshold 100", threshold=100.0)
    _check_calibration(bf, "same, threshold 10", threshold=10.0)


def test_calibration_at_the_accept_threshold_with_strong_evidence():
    """Two detunings on two qubits, so that honest data clear BF = 1e3 (30 dB) with margin and the
    check at the default accept threshold is not vacuous. Exact binomial likelihood."""
    specs = [fringe_spec(q, tau, phi) for q in (0, 1) for tau, phi in TAUS[:6]]
    enrolled = ev.Hypothesis("enrolled", mean={"delta:0": 3e4, "delta:1": -2e4}, var={"delta:0": 100.0**2, "delta:1": 100.0**2})
    pop = ev.Hypothesis("population", by_kind={"delta": (0.0, 3e5**2)})
    model = ev.EvidenceModel(specs, 1024, [enrolled, pop], FAMILIES, TIMING)
    honest = _bayes_factors(model, specs, 1024, enrolled, pop, None, 200, 110)
    print(f"\nhonest median evidence {10 * np.log10(np.median(honest)):.1f} dB, P(BF>=1e3) = {np.mean(honest >= 1e3):.2f}")
    _assert_reachable(honest, BF_30DB)
    bf = _bayes_factors(model, specs, 1024, pop, pop, None, 6000, 111)
    _check_calibration(bf, "population, 2 qubits, threshold 1e3 reachable", threshold=BF_30DB)


def test_calibration_broad_alternative_with_weak_parameters_discrepancy_and_small_counts():
    """Two strong parameters shared between probes, a weak parameter, model discrepancy and
    small-count statistics. Data are generated with Gaussian model error and a common weak
    parameter, i.e. not from the beta-binomial the verifier assumes."""
    specs = mixed_specs()
    fp = make_fingerprint()
    disc = {"fringe2": 0.01, "low": 0.001}
    hyps = {h.name: h for h in ev.build_hypotheses(fp, None, 0.0)}
    enrolled, pop = hyps["enrolled"], hyps["population"]
    model = ev.EvidenceModel(specs, 512, [enrolled, pop], FAMILIES, TIMING, disc)
    honest = _bayes_factors(model, specs, 512, enrolled, pop, disc, 100, 112)
    print(f"\nhonest median evidence {10 * np.log10(np.median(honest)):.1f} dB, P(BF>=100) = {np.mean(honest >= 100):.2f}")
    _assert_reachable(honest, 100.0)
    bf = _bayes_factors(model, specs, 512, pop, pop, disc, 700, 102)
    _check_calibration(bf, "population, 2 strong + weak + discrepancy, threshold 100", threshold=100.0)
    _check_calibration(bf, "same, threshold 10", threshold=10.0)


def test_calibration_narrow_alternative_other_device():
    """Alternative = another enrolled device whose parameters are close to the enrolled ones."""
    specs = mixed_specs()
    fp = make_fingerprint()
    other = make_fingerprint("enr-B", delta=3e4 + 1500.0, zz=5e4 - 1500.0, roc=0.005)
    hyps = {h.name: h for h in ev.build_hypotheses(fp, None, 0.0, others=[other])}
    enrolled, alt = hyps["enrolled"], hyps["other:enr-B"]
    model = ev.EvidenceModel(specs, 512, [enrolled, alt], FAMILIES, TIMING, fp.discrepancy)
    honest = _bayes_factors(model, specs, 512, enrolled, alt, fp.discrepancy, 300, 103)
    print(f"\nhonest vs close other device: median {10 * np.log10(np.median(honest)):.1f} dB")
    assert np.median(honest) > 1.0
    # The two devices are nearly indistinguishable here (max BF about 6), so only low thresholds
    # carry information; the point of this case is E[BF] = 1 for two narrow hypotheses.
    _assert_reachable(honest, 2.0, fraction=0.1)
    bf = _bayes_factors(model, specs, 512, alt, alt, fp.discrepancy, 4000, 104)
    _check_calibration(bf, "other enrolled device (narrow prior), threshold 2", threshold=2.0)
    _check_calibration(bf, "same, threshold 5", threshold=5.0)


def test_calibration_point_alternative_public():
    """Alternative = public calibration only (hidden parameters exactly 0)."""
    specs = mixed_specs()
    fp = make_fingerprint(delta=600.0, zz=500.0, roc=0.0004)  # enrolled device close to "no hidden physics"
    hyps = {h.name: h for h in ev.build_hypotheses(fp, None, 0.0)}
    enrolled, public = hyps["enrolled"], hyps["public"]
    model = ev.EvidenceModel(specs, 512, [enrolled, public], FAMILIES, TIMING, fp.discrepancy)
    honest = _bayes_factors(model, specs, 512, enrolled, public, fp.discrepancy, 300, 113)
    print(f"\nhonest median evidence {10 * np.log10(np.median(honest)):.1f} dB, P(BF>=10) = {np.mean(honest >= 10):.2f}")
    # The enrolled device is close to the alternative by construction, so honest evidence is weak.
    _assert_reachable(honest, 5.0, fraction=0.1)
    bf = _bayes_factors(model, specs, 512, public, public, fp.discrepancy, 3000, 105)
    _check_calibration(bf, "public (hidden = 0), threshold 5", threshold=5.0)
    _check_calibration(bf, "same, threshold 30", threshold=30.0)


def _shared_weak_case(case):
    """Reviewer's set-ups: many statistics on one qubit share a weak parameter (e0 or t2)."""
    if case == "e0-60x512":
        return mixed_specs()[:-1] + [low_spec(0, 1)] * 60, 512
    if case == "e0-20x4096":
        return mixed_specs()[:-1] + [low_spec(0, 1)] * 20, 4096
    return [fringe2_spec(0, 1, tau, phi) for tau in (20e-6, 30e-6, 40e-6, 25e-6, 35e-6) for phi in (0.0, 1.0, 2.0, 3.0, 4.0, 5.0)], 2048


@pytest.mark.parametrize("case", ["e0-60x512", "e0-20x4096", "t2-30x2048"])
def test_false_accept_bound_when_many_statistics_share_a_weak_parameter(case):
    """Regression: a common shift of one weak parameter was scored as N independent agreements,
    so data from the modelled 'public' alternative were accepted in 6 to 23 % of the cases.
    The same data sets go through the old per-statistic approximation as a control."""
    specs, shots = _shared_weak_case(case)
    fp = make_fingerprint(delta=600.0, zz=500.0, roc=0.0004)  # enrolled device close to "no hidden physics"
    hyps = {h.name: h for h in ev.build_hypotheses(fp, None, 0.0)}
    pair = [hyps["enrolled"], hyps["public"]]
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        model = ev.EvidenceModel(specs, shots, pair, FAMILIES, TIMING, fp.discrepancy)
    old = ev.EvidenceModel(specs, shots, pair, FAMILIES, TIMING, fp.discrepancy, quad=ev.QuadConfig(joint_weak=np.inf))
    assert model.prepared["public"].joint and not old.prepared["public"].joint
    n_sets = 200 if case == "e0-60x512" else 300
    rng = np.random.default_rng(120)
    bf, bf_old, accepted = np.empty(n_sets), np.empty(n_sets), 0
    for i in range(n_sets):
        stats = ev.simulate_statistics(specs, shots, hyps["public"], FAMILIES, TIMING, fp.discrepancy, rng)
        lm, lm_old = model.log_marginals(stats), old.log_marginals(stats)
        bf[i] = np.exp(min(lm["enrolled"] - lm["public"], 700.0))
        bf_old[i] = np.exp(min(lm_old["enrolled"] - lm_old["public"], 700.0))
        if bf[i] >= BF_30DB:
            accepted += ev.decide(model.evaluate(stats)) == Verdict.ACCEPT
    print(f"\n[{case}] per-statistic approximation: P(BF>=1e3) = {np.mean(bf_old >= BF_30DB):.3f}, max {10 * np.log10(bf_old.max()):.1f} dB")
    assert np.mean(bf_old >= BF_30DB) > 0.02  # the defect is present in these data without the joint treatment
    _check_calibration(bf, f"{case}: public alternative, joint weak marginalisation", threshold=BF_30DB)
    _check_calibration(bf, "same, threshold 10", threshold=10.0)
    assert accepted == 0


def test_honest_aged_data_are_not_rejected_when_many_statistics_share_a_weak_parameter():
    """Regression: 60 small-count probes sharing e0 at an enrollment age of 12 h gave REJECT
    (min_db <= -20) for 3.3 % of honest data sets."""
    specs = mixed_specs()[:-1] + [low_spec(0, 1)] * 60
    fp = make_fingerprint()
    hyps = ev.build_hypotheses(fp, None, 12 * 3600.0)
    model = ev.EvidenceModel(specs, 512, hyps, FAMILIES, TIMING, fp.discrepancy)
    old = ev.EvidenceModel(specs, 512, hyps, FAMILIES, TIMING, fp.discrepancy, quad=ev.QuadConfig(joint_weak=np.inf))
    rng = np.random.default_rng(3)
    n_sets = 100
    db, db_old = np.empty(n_sets), np.empty(n_sets)
    for i in range(n_sets):
        stats = ev.simulate_statistics(specs, 512, hyps[0], FAMILIES, TIMING, fp.discrepancy, rng)
        db[i] = min(model.identity_db(stats).values())
        db_old[i] = min(old.identity_db(stats).values())
    print(
        f"\nhonest, age 12 h: min_db median {np.median(db):.1f}, lowest {db.min():.1f}, P(<= -20) = {np.mean(db <= -20):.3f}; "
        f"per-statistic approximation: lowest {db_old.min():.1f}, P(<= -20) = {np.mean(db_old <= -20):.3f}"
    )
    assert np.mean(db_old <= ev.REJECT_DB) > 0.0  # the defect is present in these data without the joint treatment
    assert np.mean(db <= ev.REJECT_DB) == 0.0
    assert db.min() > -10.0


def test_undersampled_grid_breaks_the_bound():
    """Negative control: with the resolution cap far too low the Bayes factor is inflated, which is
    why EvidenceModel warns above SAFE_STEP_SIGMAS."""
    specs = [fringe_spec(0, tau, phi) for tau, phi in TAUS]
    enrolled = ev.Hypothesis("enrolled", mean={"delta:0": 3e4}, var={"delta:0": 300.0**2})
    pop = ev.Hypothesis("population", by_kind={"delta": (0.0, 3e5**2)})
    with pytest.warns(ev.QuadratureWarning):
        model = ev.EvidenceModel(specs, 512, [enrolled, pop], FAMILIES, TIMING, quad=ev.QuadConfig(n_max=64))
    bf = _bayes_factors(model, specs, 512, pop, pop, None, 4000, 106)
    capped = np.minimum(bf, BF_30DB)
    print(f"\n[undersampled x{model.coarsest_step()[2]:.0f}] P(BF>=1e3) = {np.mean(bf >= 1e3):.2e}, E[min(BF,1e3)] = {capped.mean():.2f}")
    assert capped.mean() > 2.0


def test_honest_evidence_grows_with_statistics_and_shots():
    """Data from the enrolled hypothesis: evidence is positive and grows with the number of
    statistics; nats per statistic grow with shots."""
    n_qubits = 4
    specs = [fringe_spec(q, tau, phi) for q in range(n_qubits) for tau, phi in TAUS[:4]]
    enrolled = ev.Hypothesis(
        "enrolled",
        mean={f"delta:{q}": 3e4 * (q - 1.5) for q in range(n_qubits)},
        var={f"delta:{q}": 400.0**2 for q in range(n_qubits)},
    )
    pop = ev.Hypothesis("population", by_kind={"delta": (0.0, 1e5**2)})
    public = ev.Hypothesis("public", by_kind={"delta": (0.0, 0.0)})
    rng = np.random.default_rng(107)
    table = {}
    print("\nshots  n_stat  nats/stat vs population  nats/stat vs public  mean min_db")
    for shots in (128, 512, 2048):
        for m in (4, 8, 16):
            sp = specs[:m]
            model = ev.EvidenceModel(sp, shots, [enrolled, pop, public], FAMILIES, TIMING)
            lm = np.array(
                [
                    list(model.log_marginals(ev.simulate_statistics(sp, shots, enrolled, FAMILIES, TIMING, None, rng)).values())
                    for _ in range(150)
                ]
            )
            vs_pop = float((lm[:, 0] - lm[:, 1]).mean())
            vs_pub = float((lm[:, 0] - lm[:, 2]).mean())
            min_db = float(ev.DB_PER_NAT * np.minimum(lm[:, 0] - lm[:, 1], lm[:, 0] - lm[:, 2]).mean())
            table[(shots, m)] = (vs_pop / m, vs_pub / m, min_db)
            print(f"{shots:5d}  {m:6d}  {vs_pop / m:23.3f}  {vs_pub / m:19.2f}  {min_db:11.1f}")
    for shots in (128, 512, 2048):
        dbs = [table[(shots, m)][2] for m in (4, 8, 16)]
        assert dbs[0] > 0 and dbs[0] < dbs[1] < dbs[2]
    for m in (4, 8, 16):
        per_stat = [table[(shots, m)][0] for shots in (128, 512, 2048)]
        assert per_stat[0] < per_stat[1] < per_stat[2]


@pytest.mark.parametrize("case", ["tight", "drifted"])
def test_gof_pvalues_roughly_uniform_under_enrolled(case):
    specs = mixed_specs()
    fp = make_fingerprint()
    age = 0.0 if case == "tight" else 12 * 3600.0  # after drift the priors are broad and parameters are refitted
    hyps = ev.build_hypotheses(fp, None, age)
    enrolled = hyps[0]
    model = ev.EvidenceModel(specs, 512, hyps, FAMILIES, TIMING, fp.discrepancy)
    rng = np.random.default_rng(108)
    pv = np.array(
        [
            model.gof_pvalue(ev.simulate_statistics(specs, 512, enrolled, FAMILIES, TIMING, fp.discrepancy, rng))
            for _ in range(500)
        ]
    )
    ks = sps.kstest(pv, "uniform")
    print(
        f"\n[gof {case}] KS D = {ks.statistic:.3f} (p = {ks.pvalue:.2f}); P(p<0.05) = {np.mean(pv < 0.05):.3f}; "
        f"P(p<0.01) = {np.mean(pv < 0.01):.3f}; min = {pv.min():.1e}"
    )
    assert ks.statistic < 0.08
    assert 0.02 <= np.mean(pv < 0.05) <= 0.09
    refused = float(np.mean(pv < ev.GOF_MIN_PVALUE))
    print(f"   fraction of honest data sets below the gof limit {ev.GOF_MIN_PVALUE:g}: {refused:.3f}")
    # Rare failures come from > 3 sd draws of the weak parameter t2 (20 % relative sd after drift),
    # where exp(-tau/t2) is far from linear.
    assert refused <= 0.01


def test_gof_rejects_data_from_another_device():
    specs = mixed_specs()
    fp = make_fingerprint()
    hyps = ev.build_hypotheses(fp, None, 0.0)
    pop = next(h for h in hyps if h.name == "population")
    model = ev.EvidenceModel(specs, 512, hyps, FAMILIES, TIMING, fp.discrepancy)
    rng = np.random.default_rng(109)
    pv = np.array(
        [
            model.gof_pvalue(ev.simulate_statistics(specs, 512, pop, FAMILIES, TIMING, fp.discrepancy, rng))
            for _ in range(100)
        ]
    )
    assert np.mean(pv < ev.GOF_MIN_PVALUE) > 0.8


def test_expected_evidence_is_deterministic_and_seeded():
    specs = mixed_specs()
    fp = make_fingerprint()
    hyps = ev.build_hypotheses(fp, None, 0.0)
    a = ev.expected_evidence_db(specs, 512, hyps, FAMILIES, TIMING, fp.discrepancy, n_sim=6, seed=5)
    b = ev.expected_evidence_db(specs, 512, hyps, FAMILIES, TIMING, fp.discrepancy, n_sim=6, seed=5)
    c = ev.expected_evidence_db(specs, 512, hyps, FAMILIES, TIMING, fp.discrepancy, n_sim=6, seed=6)
    assert a == b and a != c
    assert a > 0
    med = ev.expected_evidence_db(specs, 512, hyps, FAMILIES, TIMING, fp.discrepancy, n_sim=6, seed=5, statistic="median")
    draws = ev.simulated_evidence_db(specs, 512, hyps, FAMILIES, TIMING, fp.discrepancy, n_sim=6, seed=5)
    assert a == pytest.approx(draws.mean()) and med == pytest.approx(np.median(draws))
    assert ev.expected_evidence_db([], 512, hyps, FAMILIES, TIMING) == 0.0
    with pytest.raises(ValueError):
        ev.expected_evidence_db(specs, 512, hyps, FAMILIES, TIMING, n_sim=2, statistic="max")
    with warnings.catch_warnings():
        warnings.simplefilter("error")  # default grids are fine for this problem
        ev.EvidenceModel(specs, 512, hyps, FAMILIES, TIMING, fp.discrepancy)
