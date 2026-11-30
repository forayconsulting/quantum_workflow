"""Deterministic tests of the marginal likelihood, quadrature and decision logic."""
from __future__ import annotations

import itertools
import math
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
    make_public,
    mixed_specs,
    prod_spec,
)
from scipy import integrate
from scipy import stats as sps
from scipy.special import logsumexp

from qattest import evidence as ev
from qattest.interfaces import Statistic
from qattest.types import Challenge, CircuitPlan, CircuitResult, Evidence, Transcript, Verdict

ENROLLED = ev.Hypothesis(
    "enrolled",
    mean={"delta:0": 3e4, "zz:0-1": 5e4, "t2:0": 50e-6, "roc:0-1": 0.006, "e0:0": 0.01},
    var={"delta:0": 400.0**2, "zz:0-1": 600.0**2, "t2:0": (5e-6) ** 2, "roc:0-1": 0.0005**2, "e0:0": 0.002**2},
)
POP = ev.Hypothesis(
    "population",
    mean={"t2:0": 50e-6, "e0:0": 0.01},
    var={"t2:0": (10e-6) ** 2, "e0:0": 0.002**2},
    by_kind={"delta": (0.0, 1e5**2), "zz": (5e4, 3e4**2), "roc": (0.004, 0.002**2)},
)
DISC = {"fringe2": 0.01}


def _data(specs, hyp, seed, shots=512, disc=None):
    return ev.simulate_statistics(specs, shots, hyp, FAMILIES, TIMING, disc, np.random.default_rng(seed))


# --- single-statistic likelihood -------------------------------------------------------------------


@pytest.mark.parametrize("p", [1e-6, 3e-3, 0.3, 0.5, 1 - 1e-6])
@pytest.mark.parametrize("rho", [0.0, 1e-9, 1e-7, 1e-4, 0.05, 0.5])
def test_stat_logpmf_is_normalised_with_right_moments(p, rho):
    n = 200
    k = np.arange(n + 1)
    pmf = np.exp(ev.stat_logpmf(k, n, p, rho))
    assert pmf.sum() == pytest.approx(1.0, abs=1e-7)
    mean = float((pmf * k).sum())
    var = float((pmf * (k - mean) ** 2).sum())
    eff = rho if rho >= ev.RHO_MIN else 0.0
    assert mean == pytest.approx(n * p, rel=1e-6, abs=1e-9)
    assert var == pytest.approx(n * p * (1 - p) * (1 + (n - 1) * eff), rel=1e-5, abs=1e-9)


def test_stat_logpmf_matches_scipy_and_is_continuous_at_the_switch():
    k = np.arange(65)
    assert np.allclose(ev.stat_logpmf(k, 64, 0.37, 0.0), sps.binom.logpmf(k, 64, 0.37), atol=1e-10)
    m = 1 / 0.02 - 1
    assert np.allclose(ev.stat_logpmf(k, 64, 0.37, 0.02), sps.betabinom.logpmf(k, 64, 0.37 * m, 0.63 * m), atol=1e-9)
    below = ev.stat_logpmf(k, 64, 0.37, ev.RHO_MIN * 0.99)
    above = ev.stat_logpmf(k, 64, 0.37, ev.RHO_MIN * 1.01)
    assert np.max(np.abs(below - above)) < 1e-3  # largest in the far tails (pmf < 1e-25)


# --- marginal likelihood ---------------------------------------------------------------------------


def test_zero_variance_prior_is_the_exact_binomial_product():
    specs = [fringe_spec(0, tau, phi) for tau, phi in TAUS[:4]]
    point = ev.Hypothesis("point", mean={"delta:0": 2.5e4}, var={"delta:0": 0.0})
    stats = _data(specs, point, 1)
    expect = 0.0
    for spec, st in zip(specs, stats):
        p = float(FAMILIES["fringe"].predict(spec, {"delta:0": 2.5e4}, TIMING)[0])
        expect += sps.binom.logpmf(st[0].k, st[0].n, p)
    got = ev.log_marginal(list(zip(specs, stats)), point, FAMILIES, TIMING)
    assert got == pytest.approx(expect, abs=1e-9)
    prep = ev.PreparedHypothesis(specs, 512, point, FAMILIES, TIMING)
    assert prep.axes == {}


@pytest.mark.parametrize("hyp", [ENROLLED, POP], ids=["narrow", "broad"])
def test_one_dimensional_marginal_matches_adaptive_quadrature(hyp):
    specs = [fringe_spec(0, tau, phi) for tau, phi in TAUS[:4]]
    stats = _data(specs, ENROLLED, 2)
    mean, var = hyp.prior("delta:0")
    sd = math.sqrt(var)

    def loglik(d):
        return sum(
            sps.binom.logpmf(st[0].k, st[0].n, float(FAMILIES["fringe"].predict(sp, {"delta:0": d}, TIMING)[0]))
            for sp, st in zip(specs, stats)
        )

    peak = max(loglik(d) for d in np.linspace(mean - 6 * sd, mean + 6 * sd, 4001))
    edges = np.linspace(mean - 6 * sd, mean + 6 * sd, 1201)  # piecewise: the integrand is sharply peaked
    total = sum(
        integrate.quad(lambda d: math.exp(loglik(d) - peak) * sps.norm.pdf(d, mean, sd), a, b, epsabs=1e-13, epsrel=1e-7, limit=200)[0]
        for a, b in itertools.pairwise(edges)
    )
    reference = peak + math.log(total)
    got = ev.log_marginal(list(zip(specs, stats)), hyp, FAMILIES, TIMING)
    assert got == pytest.approx(reference, abs=0.02)


def test_marginal_is_normalised_over_all_data():
    """Sum over every possible outcome of P(stats | hypothesis) is 1 for shared and weak parameters."""
    specs = [fringe_spec(0, 5e-6, 0.3), fringe2_spec(0, 1, 9e-6, 1.0), fringe2_spec(0, 1, 15e-6, 2.0)]
    n = 5
    for hyp in (ENROLLED, POP):
        prep = ev.PreparedHypothesis(specs, n, hyp, FAMILIES, TIMING, DISC)
        logs = [
            prep.log_marginal([[Statistic("s", k, n)] for k in ks]) for ks in itertools.product(range(n + 1), repeat=3)
        ]
        assert math.exp(logsumexp(logs)) == pytest.approx(1.0, abs=1e-9)


def test_elimination_equals_brute_force_joint_sum():
    """Parameters shared between statistics and several strong parameters in one group. The
    joint treatment of weak parameters is switched off here: this checks the grid sum alone."""
    specs = mixed_specs()
    stats = _data(specs, ENROLLED, 3, disc=DISC)
    prep = ev.PreparedHypothesis(specs, 512, POP, FAMILIES, TIMING, DISC, ev.QuadConfig(n_max=60, joint_weak=math.inf))
    assert prep.joint == {}
    names = sorted(prep.axes)
    assert names == ["delta:0", "roc:0-1", "zz:0-1"]
    shape = [prep.sizes[v] for v in names]
    joint = np.zeros(shape)
    for i, v in enumerate(names):
        view = [1] * 3
        view[i] = shape[i]
        joint = joint + prep.axes[v].logw.reshape(view)
    for table, st in zip(prep.tables, stats):
        ll = table.loglik(st)
        order = sorted(range(len(table.vars)), key=lambda i: table.vars[i])
        ll = np.transpose(ll, order)
        view = [shape[names.index(v)] if v in table.vars else 1 for v in names]
        joint = joint + ll.reshape(view)
    assert prep.log_marginal(stats) == pytest.approx(float(logsumexp(joint)), abs=1e-8)
    # posterior marginals agree with the brute-force joint as well
    kept, w = prep.posterior(stats, ("delta:0",))
    assert kept == ("delta:0",)
    brute = np.exp(logsumexp(joint, axis=(1, 2)) - logsumexp(joint))
    assert np.allclose(w, brute, atol=1e-10)


def test_order_invariance():
    specs = mixed_specs()
    stats = _data(specs, ENROLLED, 4, disc=DISC)
    obs = list(zip(specs, stats))
    hyps = [ENROLLED, POP, ev.ideal_hypothesis()]
    base = ev.compute_evidence(obs, hyps, FAMILIES, TIMING, DISC)
    rng = np.random.default_rng(0)
    for _ in range(3):
        perm = [obs[i] for i in rng.permutation(len(obs))]
        for h in hyps[:2]:
            a = ev.log_marginal(obs, h, FAMILIES, TIMING, DISC)
            b = ev.log_marginal(perm, h, FAMILIES, TIMING, DISC)
            assert a == pytest.approx(b, abs=1e-8)
        again = ev.compute_evidence(perm, hyps[::-1], FAMILIES, TIMING, DISC)
        assert again.min_db == pytest.approx(base.min_db, abs=1e-7)
        assert again.gof_pvalue == pytest.approx(base.gof_pvalue, rel=1e-6)
        for k, v in base.identity_db.items():
            assert again.identity_db[k] == pytest.approx(v, abs=1e-7)
        for k, v in base.per_family_db.items():
            assert again.per_family_db[k] == pytest.approx(v, abs=1e-7)


def test_grid_doubling_converges():
    specs = mixed_specs()
    stats = _data(specs, ENROLLED, 5, disc=DISC)
    obs = list(zip(specs, stats))
    report = {}
    for hyp in (ENROLLED, POP):
        vals = [
            ev.log_marginal(obs, hyp, FAMILIES, TIMING, DISC, quad=ev.QuadConfig(scale=s)) for s in (0.5, 1.0, 2.0, 4.0)
        ]
        d = np.abs(np.diff(vals))
        report[hyp.name] = d
        assert d[1] < 0.02  # default grid vs doubled grid: below 0.1 dB
        assert d[2] < 0.01
        assert d[2] <= d[0] + 1e-6
    print("\n|log marginal change| (nats) for grid x0.5->x1, x1->x2, x2->x4:", {k: np.round(v, 5) for k, v in report.items()})


# --- weak parameters shared by several statistics (joint marginalisation) --------------------------


def _brute_force_joint(prep, stats, n_nodes, half_width=8.0):
    """Reference for the joint weak marginalisation: midpoint quadrature over the standardised
    joint parameters (exact Gaussian cell masses), with the unpruned grid sum at every node."""
    skey = ev._stats_key(stats)
    edges = np.linspace(-half_width, half_width, n_nodes + 1)
    mid = 0.5 * (edges[1:] + edges[:-1])
    logw = np.log(np.diff(sps.norm.cdf(edges)))
    total = 0.0
    for group in prep._groups(None):
        if not group.joint:
            total += prep._evaluate_group(group, stats, skey).log_z
            continue
        ctx = prep._cell_context(group, stats, skey, {}, {v: None for v in group.gvars})  # one cell: the whole grid
        nodes = itertools.product(range(n_nodes), repeat=len(group.joint))
        total += float(logsumexp([prep._log_cells(ctx, mid[list(ix)][None, :])[0] + logw[list(ix)].sum() for ix in nodes]))
    return total


def test_weak_parameter_classification():
    low60 = [low_spec(0, 1)] * 60
    prep = ev.PreparedHypothesis(low60, 512, ENROLLED, FAMILIES, TIMING)
    assert list(prep.joint) == ["e0:0"] and prep.weak_sharing["e0:0"] > 1.0
    # one probe: e0 enters two statistics but the second one hardly depends on it -> per statistic
    single = ev.PreparedHypothesis(low60[:1], 512, ENROLLED, FAMILIES, TIMING)
    assert single.joint == {} and single.weak_sharing["e0:0"] < 0.1
    # a parameter entering one statistic only has no cross terms at all
    one = ev.PreparedHypothesis([fringe2_spec(0, 1, 12e-6, 0.7)], 512, ENROLLED, FAMILIES, TIMING)
    assert one.weak_sharing["t2:0"] == 0.0 and one.joint == {}
    # exact prior (var 0) -> nothing to marginalise
    fixed = ev.Hypothesis("fixed", mean={"e0:0": 0.01, "roc:0-1": 0.004})
    assert ev.PreparedHypothesis(low60, 512, fixed, FAMILIES, TIMING).weak_sharing == {}
    # joint_weak = inf switches the joint treatment off; max_joint caps it with a warning
    off = ev.PreparedHypothesis(low60, 512, ENROLLED, FAMILIES, TIMING, None, ev.QuadConfig(joint_weak=math.inf))
    assert off.joint == {}
    capped = ev.PreparedHypothesis(low60, 512, ENROLLED, FAMILIES, TIMING, None, ev.QuadConfig(max_joint=0))
    assert capped.joint == {} and capped.dropped_joint == ["e0:0"]
    with pytest.warns(ev.QuadratureWarning):
        ev.EvidenceModel(low60, 512, [ENROLLED, POP], FAMILIES, TIMING, quad=ev.QuadConfig(max_joint=0))


def test_laplace_integral_on_known_integrands():
    """Three cells at once: correlated Gaussian (exact), skewed Poisson-like, no likelihood."""
    a = np.array([[3.0, 1.2], [1.2, 2.0]])
    b = np.array([1.5, -4.0])
    k, rate0, rel = 400.0, 300.0, 0.2

    def poisson(u0):
        lam = rate0 * (1.0 + rel * u0)
        return k * np.log(lam) - lam

    def log_l(u):
        return np.array([b @ u[0] - 0.5 * u[0] @ a @ u[0], poisson(u[1, 0]), 0.0])

    res = ev._laplace_cells(log_l, 3, np.array([0.5, 0.5]))
    assert res.ok.all()
    prec = a + np.eye(2)
    assert res.log_z[0] == pytest.approx(0.5 * b @ np.linalg.solve(prec, b) - 0.5 * np.log(np.linalg.det(prec)), abs=1e-6)
    assert np.allclose(res.u[0], np.linalg.solve(prec, b), atol=1e-4) and np.allclose(res.cov[0], np.linalg.inv(prec), atol=1e-5)
    # skewed likelihood, 400 counts: Laplace's own error is about 2e-3 nats
    ref = np.log(integrate.quad(lambda x: np.exp(poisson(x) - poisson(1.5)) * sps.norm.pdf(x), -4.9, 12, epsabs=0, epsrel=1e-11)[0]) + poisson(1.5)
    assert res.log_z[1] == pytest.approx(ref, abs=5e-3)
    # no likelihood at all: the integral of the prior is 1
    assert res.log_z[2] == pytest.approx(0.0, abs=1e-9) and np.allclose(res.cov[2], np.eye(2), atol=1e-9)


def test_laplace_integral_without_a_proper_mode_is_flagged_and_stays_finite():
    """psi rises without bound: no mode. The value is psi at the last point, not an extrapolation."""
    res = ev._laplace_cells(lambda u: 3.0 * np.sum(u * u, axis=1), 1, np.array([0.5]))
    assert not res.ok[0] and np.isfinite(res.log_z[0])
    # a mode far from the start (9 prior sd) is reached with limited steps
    far = ev._laplace_cells(lambda u: -50.0 * np.sum((u - 9.0) ** 2, axis=1), 1, np.array([0.5]))
    assert far.ok[0] and far.u[0, 0] == pytest.approx(9.0 * 100.0 / 101.0, abs=1e-4)
    assert far.log_z[0] == pytest.approx(sps.norm.logpdf(9.0, 0.0, np.sqrt(1.01)) + 0.5 * np.log(2 * np.pi * 0.01), abs=1e-6)


@pytest.mark.parametrize("case", ["low60-point", "low60-narrow-grid", "low60-broad-grid", "t2-shared", "two-joint"])
def test_joint_weak_marginal_matches_brute_force_quadrature(case):
    """The Laplace integral over shared weak parameters against dense quadrature; the old
    per-statistic approximation is off by nats on the same data."""
    shots, disc, nodes = 512, None, 321
    public = ev.Hypothesis("public", mean={"e0:0": 0.01, "t2:0": 50e-6}, var={"e0:0": 0.0021**2, "t2:0": (10.6e-6) ** 2})
    if case.startswith("low60"):
        specs = [low_spec(0, 1)] * 60
        hyp = {"low60-point": public, "low60-narrow-grid": ENROLLED, "low60-broad-grid": POP}[case]
        source = public
    elif case == "t2-shared":
        specs = [fringe2_spec(0, 1, tau, phi) for tau in (20e-6, 30e-6, 40e-6) for phi in (0.0, 1.0, 2.0, 3.0, 4.0)]
        shots, disc, hyp, source = 2048, {"fringe2": 0.005}, ENROLLED, ENROLLED
    else:
        specs = mixed_specs()[:-1] + [low_spec(0, 1)] * 12
        disc, hyp, source, nodes = DISC, POP, ENROLLED, 41
    prep = ev.PreparedHypothesis(specs, shots, hyp, FAMILIES, TIMING, disc)
    unpruned = ev.PreparedHypothesis(specs, shots, hyp, FAMILIES, TIMING, disc, ev.QuadConfig(prune_cells=10**12))
    per_stat = ev.PreparedHypothesis(specs, shots, hyp, FAMILIES, TIMING, disc, ev.QuadConfig(joint_weak=math.inf))
    assert set(prep.joint) == ({"e0:0", "t2:0"} if case == "two-joint" else {"t2:0"} if case == "t2-shared" else {"e0:0"})
    worst, worst_old = 0.0, 0.0
    for seed in range(3):
        stats = _data(specs, source, 20 + seed, shots=shots, disc=disc)
        got = prep.log_marginal(stats)
        # Pruning must lose nothing visible. (Not 1e-5: a large pruned set gets one integral per mode
        # box, the full grid one integral per cell; the two Laplace variants differ by up to 6e-3 here.)
        assert got == pytest.approx(unpruned.log_marginal(stats), abs=0.02)
        ref = _brute_force_joint(prep, stats, nodes)
        worst = max(worst, abs(got - ref))
        worst_old = max(worst_old, abs(per_stat.log_marginal(stats) - ref))
    print(f"\n[{case}] max |Laplace - quadrature| = {worst:.4f} nats; per-statistic approximation off by up to {worst_old:.2f} nats")
    assert worst < (0.03 if case == "two-joint" else 0.01)  # the 2-D reference grid itself is coarse
    assert prep.laplace_failures == 0


def test_joint_weak_marginal_with_fringe_aliases_matches_brute_force(monkeypatch):
    """Two delays only: the grid posterior has separated alias modes (period 2 pi / 10 us in
    delta + zz), each preferring its own value of the shared weak parameter t2. The grid is cut
    into one box per mode with one integral over t2 each."""
    specs = [fringe2_spec(0, 1, tau, phi) for tau in (10e-6, 20e-6) for phi in (0.0, 1.5, 3.0, 4.5)]
    broad = ev.Hypothesis(
        "broad", mean={"delta:0": 0.0, "zz:0-1": 5e4, "t2:0": 30e-6}, var={"delta:0": 4e5**2, "zz:0-1": 2e4**2, "t2:0": (8e-6) ** 2}
    )
    truth = ev.Hypothesis("truth", mean={"delta:0": 2.5e5, "zz:0-1": 5e4, "t2:0": 24e-6})
    quad = ev.QuadConfig(max_cells=20_000)
    prep = ev.PreparedHypothesis(specs, 1024, broad, FAMILIES, TIMING, None, quad)
    assert list(prep.joint) == ["t2:0"]
    boxes = []
    original = ev.PreparedHypothesis._mode_boxes

    def spy(self, *args):
        out = original(self, *args)
        boxes.append(len(out))
        return out

    monkeypatch.setattr(ev.PreparedHypothesis, "_mode_boxes", spy)
    worst = 0.0
    for seed in (50, 51):
        stats = _data(specs, truth, seed, shots=1024)
        got = prep.log_marginal(stats)
        worst = max(worst, abs(got - _brute_force_joint(prep, stats, 161)))
    print(f"\n[aliases] mode boxes per evaluation {boxes}; max |Laplace - quadrature| = {worst:.4f} nats")
    assert boxes and min(boxes) >= 2
    assert worst < 0.02 and prep.laplace_failures == 0


def test_joint_weak_marginal_is_normalised_over_all_data():
    """Sum over all outcomes of two statistics sharing a jointly marginalised weak parameter.
    The Laplace step makes this approximate; the deviation from 1 is measured here."""
    n = 30
    specs = [fringe2_spec(0, 1, 35e-6, 0.4), fringe2_spec(0, 1, 40e-6, 2.9)]
    for hyp in (
        ev.Hypothesis("point", mean={"delta:0": 3e4, "zz:0-1": 5e4, "t2:0": 50e-6}, var={"t2:0": (15e-6) ** 2}),
        ev.Hypothesis("grid", mean={"delta:0": 3e4, "zz:0-1": 5e4, "t2:0": 50e-6}, var={"t2:0": (15e-6) ** 2, "delta:0": 3e3**2}),
    ):
        prep = ev.PreparedHypothesis(specs, n, hyp, FAMILIES, TIMING)
        assert list(prep.joint) == ["t2:0"]
        logs = [prep.log_marginal([[Statistic("s", a, n)], [Statistic("s", b, n)]]) for a in range(n + 1) for b in range(n + 1)]
        total = math.exp(logsumexp(logs))
        print(f"\n[{hyp.name}] sum over all outcomes of the joint-weak marginal = {total:.4f}")
        assert total == pytest.approx(1.0, abs=0.02)


def test_pruned_and_unpruned_joint_evaluations_agree_for_ridges_and_small_counts():
    """Probes that only determine delta + zz (a ridge on the grid), over-dispersed small counts."""
    specs = [fringe2_spec(0, 1, tau, phi) for tau in (20e-6, 30e-6, 25e-6) for phi in (0.0, 2.0, 4.0)] + [low_spec(0, 1)] * 8
    for shots, disc in ((16, {"fringe2": 0.05, "low": 0.02}), (1024, {"fringe2": 0.005})):
        for hyp in (ENROLLED, POP):
            quad = ev.QuadConfig(max_cells=20_000)
            prep = ev.PreparedHypothesis(specs, shots, hyp, FAMILIES, TIMING, disc, quad)
            full = ev.PreparedHypothesis(specs, shots, hyp, FAMILIES, TIMING, disc, ev.QuadConfig(max_cells=20_000, prune_cells=10**12))
            for seed in range(3):
                stats = _data(specs, POP if seed else ENROLLED, 40 + seed, shots=shots, disc=disc)
                # (large pruned sets use one integral per mode box, the full grid one per cell: 1e-3, not 1e-5)
                assert prep.log_marginal(stats) == pytest.approx(full.log_marginal(stats), abs=1e-3)
                if prep.joint and prep.axes:
                    _, w = prep.posterior(stats, ("delta:0",))
                    assert np.allclose(w, full.posterior(stats, ("delta:0",))[1], atol=2e-3) and w.sum() == pytest.approx(1.0)


# --- grid planning -----------------------------------------------------------------------------------


def test_grid_resolves_a_parameter_whose_sensitivity_vanishes_at_the_mean_of_a_co_parameter():
    """Regression: Fisher information of delta was taken with eps at its prior mean (0), where the
    `prod` family does not depend on delta at all, so delta got the minimum grid without warning."""
    specs = [prod_spec(0, tau, phi) for tau, phi in TAUS]
    enrolled = ev.Hypothesis("enrolled", mean={"delta:0": 3e4, "eps:0": 0.05}, var={"delta:0": 300.0**2, "eps:0": 0.002**2})
    pop = ev.Hypothesis("population", by_kind={"delta": (0.0, 3e5**2), "eps": (0.0, 0.03**2)})
    prep = ev.PreparedHypothesis(specs, 512, pop, FAMILIES, TIMING)
    assert prep.sizes["delta:0"] > 500  # was 25 (= n_min)
    assert 0.5 < prep.step_in_sigmas["delta:0"] <= ev.SAFE_STEP_SIGMAS  # was reported as 0.0
    fine = ev.PreparedHypothesis(specs, 512, pop, FAMILIES, TIMING, None, ev.QuadConfig(scale=2.0))
    assert fine.sizes["delta:0"] > 1.3 * prep.sizes["delta:0"]  # both are limited by max_cells, which doubles too
    rng = np.random.default_rng(31)
    diffs = []
    for i in range(8):
        stats = ev.simulate_statistics(specs, 512, pop if i % 2 else enrolled, FAMILIES, TIMING, None, rng)
        diffs.append(prep.log_marginal(stats) - fine.log_marginal(stats))
    print(f"\nln Z(population), default grid minus doubled grid: mean {np.mean(diffs):+.4f}, worst {np.max(np.abs(diffs)):.4f} nats")
    assert np.max(np.abs(diffs)) < 0.1  # was 9.6 nats low on average, up to 72 nats
    # a cap that leaves the grid too coarse is reported
    with pytest.warns(ev.QuadratureWarning):
        ev.EvidenceModel(specs, 512, [enrolled, pop], FAMILIES, TIMING, quad=ev.QuadConfig(max_cells=20_000))


def test_probabilities_at_zero_and_one_stay_finite():
    specs = [low_spec(0, 1), fringe_spec(0, 0.0, 0.0)]  # second probe predicts p = 0.95 exactly
    ideal = ev.ideal_hypothesis()
    assert [float(x) for x in FAMILIES["low"].predict(specs[0], {"roc:0-1": 0.0, "e0:0": 0.0}, TIMING)] == [0.0, 0.0]
    stats = [[Statistic("flip", 9, 512), Statistic("dflip", 3, 512)], [Statistic("t1", 512, 512)]]
    lm = ev.log_marginal(list(zip(specs, stats)), ideal, FAMILIES, TIMING)
    assert math.isfinite(lm) and lm < -100
    e = ev.compute_evidence(list(zip(specs, stats)), [ENROLLED, ideal, POP], FAMILIES, TIMING, {"low": 0.002})
    assert all(math.isfinite(v) for v in e.identity_db.values())
    assert e.identity_db["ideal"] > 100
    zero = [[Statistic("flip", 0, 512), Statistic("dflip", 0, 512)], [Statistic("t1", 0, 0)]]
    assert math.isfinite(ev.log_marginal(list(zip(specs, zero)), ideal, FAMILIES, TIMING))
    assert ev.log_marginal(list(zip(specs, zero)), ideal, FAMILIES, TIMING) == pytest.approx(0.0, abs=2e-3)


def test_weak_and_discrepancy_variance_widen_the_likelihood():
    spec = fringe2_spec(0, 1, 12e-6, 0.7)
    fixed = {"delta:0": 3e4, "zz:0-1": 5e4, "t2:0": 50e-6}
    p = float(FAMILIES["fringe2"].predict(spec, fixed, TIMING)[0])
    n = 512
    sharp = ev.Hypothesis("sharp", mean=fixed, var={})
    weak = ev.Hypothesis("weak", mean=fixed, var={"t2:0": (10e-6) ** 2})
    prep_s = ev.PreparedHypothesis([spec], n, sharp, FAMILIES, TIMING)
    prep_w = ev.PreparedHypothesis([spec], n, weak, FAMILIES, TIMING)
    prep_d = ev.PreparedHypothesis([spec], n, sharp, FAMILIES, TIMING, {"fringe2": 0.02})
    assert float(prep_s.tables[0].rho[0]) == 0.0
    slope = (
        float(FAMILIES["fringe2"].predict(spec, {**fixed, "t2:0": 60e-6}, TIMING)[0])
        - float(FAMILIES["fringe2"].predict(spec, {**fixed, "t2:0": 40e-6}, TIMING)[0])
    ) / 20e-6
    assert float(prep_w.tables[0].rho[0]) == pytest.approx(slope**2 * (10e-6) ** 2 / (p * (1 - p)), rel=1e-9)
    assert float(prep_d.tables[0].rho[0]) == pytest.approx(0.02**2 / (p * (1 - p)), rel=1e-9)
    far = [[Statistic("t1", round(n * p) + 40, n)]]
    assert prep_w.log_marginal(far) > prep_s.log_marginal(far)
    assert prep_d.log_marginal(far) > prep_s.log_marginal(far)


def test_coarse_grid_raises_a_warning_and_default_does_not():
    specs = [fringe_spec(0, tau, phi) for tau, phi in TAUS]
    broad = ev.Hypothesis("population", by_kind={"delta": (0.0, 3e5**2)})
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        model = ev.EvidenceModel(specs, 512, [ENROLLED, broad], FAMILIES, TIMING)
    assert model.coarsest_step()[2] <= 1.0 + 1e-9
    with pytest.warns(ev.QuadratureWarning):
        coarse = ev.EvidenceModel(specs, 512, [ENROLLED, broad], FAMILIES, TIMING, quad=ev.QuadConfig(n_max=64))
    assert coarse.coarsest_step()[:2] == ("population", "delta:0")
    assert coarse.coarsest_step()[2] > ev.SAFE_STEP_SIGMAS


def test_cell_limit_shrinks_shared_axes_consistently():
    specs = mixed_specs()
    prep = ev.PreparedHypothesis(specs, 512, POP, FAMILIES, TIMING, None, ev.QuadConfig(max_cells=4000))
    for t in prep.tables:
        assert math.prod(prep.sizes[v] for v in t.vars) <= 4000
        assert all(arr.shape == tuple(prep.sizes[v] for v in t.vars) for arr in t.p)


def test_input_validation():
    spec = fringe_spec(0, 5e-6, 0.0)
    with pytest.raises(KeyError):
        ev.log_marginal([(spec.model_copy(update={"family": "nope"}), [Statistic("a", 1, 2)])], ENROLLED, FAMILIES, TIMING)
    with pytest.raises(ValueError):
        ev.log_marginal([(spec, [Statistic("a", 3, 2)])], ENROLLED, FAMILIES, TIMING)
    with pytest.raises(ValueError):
        ev.log_marginal([(spec, [Statistic("a", 1, 2), Statistic("b", 1, 2)])], ENROLLED, FAMILIES, TIMING)
    with pytest.raises(KeyError):  # public-kind parameter without a prior
        ev.log_marginal([(fringe2_spec(0, 1, 5e-6, 0.0), [Statistic("a", 1, 2)])], ev.Hypothesis("h"), FAMILIES, TIMING)
    with pytest.raises(ValueError):
        ev.EvidenceModel([spec], 8, [ENROLLED], FAMILIES, TIMING)
    with pytest.raises(ValueError):
        ev.EvidenceModel([spec], 8, [POP, ev.ideal_hypothesis()], FAMILIES, TIMING)


# --- hypotheses ------------------------------------------------------------------------------------


def test_build_hypotheses_contents():
    fp = make_fingerprint()
    other = make_fingerprint("enr-B", delta=-6e4, zz=2e4, created_at=fp.created_at - 3600.0)
    hyps = ev.build_hypotheses(fp, None, 0.0, others=[other, fp])
    assert [h.name for h in hyps] == ["enrolled", "public", "ideal", "population", "other:enr-B"]
    enrolled, public, ideal, population, oth = hyps
    assert enrolled.prior("delta:0") == (3e4, 400.0**2)
    assert enrolled.prior("t2:0") == (48e-6, (2e-6) ** 2)  # measured at enrollment, not the public value
    assert enrolled.prior("zz:0-7") == (5e4, 3e4**2)  # not enrolled: population prior
    assert public.prior("delta:0") == (0.0, 0.0) and public.prior("zz:0-1") == (0.0, 0.0)
    m, v = public.prior("t2:0")
    assert m == 50e-6 and v == pytest.approx(2 * 0.15**2 * (50e-6) ** 2)
    assert ideal.ideal and ideal.is_point and ideal.prior("e0:0") == (0.0, 0.0) and ideal.prior("t2:5")[1] == 0.0
    assert population.prior("delta:0") == (0.0, 1e5**2) and population.prior("roc:0-1") == (0.004, 0.002**2)
    assert oth.prior("delta:0")[0] == -6e4

    aged = ev.build_hypotheses(fp, None, 6 * 3600.0)[0]
    older = ev.build_hypotheses(fp, None, 48 * 3600.0)[0]
    for name in ("delta:0", "zz:0-1", "roc:0-1", "t2:0", "e0:0"):
        assert enrolled.prior(name)[1] < aged.prior(name)[1] < older.prior(name)[1]
        assert enrolled.prior(name)[0] == older.prior(name)[0]
    # calibration-epoch parameters drift fastest relative to the population
    assert older.prior("delta:0")[1] - 400.0**2 == pytest.approx(2 * 0.2**2 * 1e10 * (1 - math.exp(-4)))

    recal = ev.build_hypotheses(fp, make_public("cal-2"), 3600.0, stamp_changed=True)[0]
    assert recal.prior("delta:0") == (0.0, 1e5**2)  # reset to the population prior
    assert recal.prior("zz:0-1")[0] == 5e4 and recal.prior("zz:0-1")[1] < 700.0**2  # intrinsic: kept

    # a bad age must not silently give the tightest priors
    for bad_age in (-1.0, math.nan):
        with pytest.raises(ValueError):
            ev.build_hypotheses(fp, None, bad_age)
    # a reset that cannot be done (no population prior for a calibration-epoch kind) is an error
    no_pop = fp.model_copy(update={"population": {k: v for k, v in fp.population.items() if k != "delta"}})
    with pytest.raises(ValueError):
        ev.build_hypotheses(no_pop, make_public("cal-2"), 3600.0, stamp_changed=True)
    assert ev.build_hypotheses(no_pop, None, 3600.0)[0].prior("delta:0")[0] == 3e4  # no reset needed: fine

    # ages of other fingerprints follow `now` when given
    a = ev.build_hypotheses(fp, None, 0.0, others=[other], now=other.created_at)[-1]
    b = ev.build_hypotheses(fp, None, 0.0, others=[other], now=other.created_at + 86400.0)[-1]
    assert a.prior("delta:0")[1] < b.prior("delta:0")[1]


# --- observations ----------------------------------------------------------------------------------


def _challenge(specs_per_circuit, stale=False, shots=10):
    plans = []
    for i, specs in enumerate(specs_per_circuit):
        bits, slices = [], []
        for s in specs:
            slices.append((len(bits), len(bits) + len(s.qubits)))
            bits.extend(s.qubits)
        plans.append(CircuitPlan(circuit_hash=f"h{i}", kind="probe", specs=specs, att_bits=bits, spec_slices=slices))
    return Challenge(
        challenge_id="c1", nonce="00", enrollment_id="enr-A", backend="fake_synth", issued_at=0.0, expires_at=1.0,
        binding="none", profile="default", shots=shots, circuits=plans, est_qpu_seconds=0.0, expected_db=0.0, stale=stale,
    )


def test_observations_slices_registers_per_spec():
    s_a = fringe_spec(0, 5e-6, 0.0)  # att bit 0
    s_b = low_spec(4, 5)  # att bits 1 (target 4) and 2 (neighbour 5)
    ch = _challenge([[s_a, s_b], [fringe_spec(2, 1e-6, 0.0)]])
    # strings are "b2 b1 b0"
    counts0 = {"000": 3, "001": 2, "010": 1, "110": 3, "1 11": 1}
    tr = Transcript(
        challenge_id="c1", job_id="j", backend_reported="fake_synth", received_at=5.0,
        results=[
            CircuitResult(circuit_hash="h0", shots=10, registers={"att": counts0}),
            CircuitResult(circuit_hash="h1", shots=10, registers={"att": {"1": 4, "0": 6}}),
        ],
    )
    obs = ev.observations(ch, tr, FAMILIES)
    assert [o.spec for o in obs] == [s_a, s_b, ch.circuits[1].specs[0]]
    assert obs[0].stats == [Statistic("t1", 3, 10)]
    assert obs[1].stats == [Statistic("flip", 5, 10), Statistic("dflip", 4, 10)]
    assert obs[2].stats == [Statistic("t1", 4, 10)]
    spec, stats = obs[0]  # plain tuple unpacking works
    assert spec is s_a and stats[0].n == 10

    bad_hash = tr.model_copy(update={"results": [tr.results[1], tr.results[0]]})
    with pytest.raises(ValueError):
        ev.observations(ch, bad_hash, FAMILIES)
    with pytest.raises(ValueError):
        ev.observations(ch, tr.model_copy(update={"challenge_id": "x"}), FAMILIES)
    with pytest.raises(ValueError):
        ev.observations(ch, tr.model_copy(update={"results": tr.results[:1]}), FAMILIES)
    no_reg = tr.model_copy(update={"results": [CircuitResult(circuit_hash="h0", shots=10, registers={"c": counts0}), tr.results[1]]})
    with pytest.raises(ValueError):
        ev.observations(ch, no_reg, FAMILIES)
    # shots and counts must be consistent with the challenge
    def with_first(result):
        return tr.model_copy(update={"results": [result, tr.results[1]]})

    more_shots = {**counts0, "000": 5}
    for bad in (
        CircuitResult(circuit_hash="h0", shots=12, registers={"att": more_shots}),  # not the requested number of shots
        CircuitResult(circuit_hash="h0", shots=10, registers={"att": more_shots}),  # counts do not add up to shots
        CircuitResult(circuit_hash="h0", shots=10, registers={"att": {**counts0, "000": 5, "001": -2, "010": 3}}),  # negative
    ):
        with pytest.raises(ValueError):
            ev.observations(ch, with_first(bad), FAMILIES)
    short = tr.model_copy(update={"results": [CircuitResult(circuit_hash="h0", shots=10, registers={"att": {"01": 10}}), tr.results[1]]})
    with pytest.raises(ValueError):
        ev.observations(ch, short, FAMILIES)


# --- decision --------------------------------------------------------------------------------------


def _evidence(min_db, gof=0.5):
    return Evidence(identity_db={"public": min_db}, min_db=min_db, gof_pvalue=gof, n_statistics=3)


def test_decide_thresholds():
    assert ev.decide(_evidence(30.0)) == Verdict.ACCEPT
    assert ev.decide(_evidence(29.999)) == Verdict.INCONCLUSIVE
    assert ev.decide(_evidence(45.0, gof=9e-5)) == Verdict.INCONCLUSIVE
    assert ev.decide(_evidence(45.0, gof=1e-4)) == Verdict.ACCEPT
    assert ev.decide(_evidence(-20.0)) == Verdict.REJECT
    assert ev.decide(_evidence(-19.9)) == Verdict.INCONCLUSIVE
    assert ev.decide(_evidence(12.0), accept_db=10.0) == Verdict.ACCEPT
    assert ev.decide(_evidence(-5.0), reject_db=-3.0) == Verdict.REJECT
    assert ev.decide(_evidence(float("nan"))) == Verdict.INCONCLUSIVE
    stale = _challenge([[fringe_spec(0, 1e-6, 0.0)]], stale=True)
    fresh = _challenge([[fringe_spec(0, 1e-6, 0.0)]])
    assert ev.decide(_evidence(31.0), stale) == Verdict.ACCEPT
    assert ev.decide(_evidence(10.0), stale) == Verdict.STALE
    assert ev.decide(_evidence(-50.0), stale) == Verdict.STALE
    assert ev.decide(_evidence(10.0), fresh) == Verdict.INCONCLUSIVE


def test_decisions_agree_with_certificate_rules():
    from qattest.certificate import _verdict_problem

    for min_db in (-40.0, -20.0, 0.0, 29.0, 30.0, 80.0):
        for gof in (1e-6, 1e-4, 0.3):
            e = _evidence(min_db, gof)
            assert _verdict_problem(e, ev.decide(e), ev.ACCEPT_DB, ev.REJECT_DB) == ""


def test_decide_with_non_finite_values_and_quadrature_flag():
    """Regression: a NaN gof_pvalue turned REJECT into INCONCLUSIVE although REJECT does not depend
    on gof, min_db = +inf was ACCEPT, and a quadrature issue could not affect the verdict."""
    nan, inf = float("nan"), float("inf")
    assert ev.decide(_evidence(-50.0, gof=nan)) == Verdict.REJECT  # was INCONCLUSIVE
    assert ev.decide(_evidence(-20.0, gof=nan)) == Verdict.REJECT
    assert ev.decide(_evidence(80.0, gof=nan)) == Verdict.INCONCLUSIVE
    assert ev.decide(_evidence(0.0, gof=nan)) == Verdict.INCONCLUSIVE
    assert ev.decide(_evidence(inf)) == Verdict.INCONCLUSIVE  # was ACCEPT
    assert ev.decide(_evidence(-inf)) == Verdict.REJECT
    assert ev.decide(_evidence(nan, gof=nan)) == Verdict.INCONCLUSIVE
    # an evaluation with quadrature issues cannot be accepted; it can still be rejected
    assert ev.decide(_evidence(80.0), quadrature_ok=False) == Verdict.INCONCLUSIVE
    assert ev.decide(_evidence(-50.0), quadrature_ok=False) == Verdict.REJECT
    stale = _challenge([[fringe_spec(0, 1e-6, 0.0)]], stale=True)
    assert ev.decide(_evidence(80.0), stale, quadrature_ok=False) == Verdict.STALE
    assert ev.decide(_evidence(-50.0, gof=nan), stale) == Verdict.STALE


def test_coarse_grid_cannot_end_in_accept():
    """Regression: a grid coarser than SAFE_STEP_SIGMAS only raised a warning, and the evidence
    computed on it could still be ACCEPT (here 36 dB on the coarse grid, 21 dB on the default one)."""
    specs = [fringe_spec(0, tau, phi) for tau, phi in TAUS]
    broad = ev.Hypothesis("population", by_kind={"delta": (0.0, 3e5**2)})
    obs = list(zip(specs, _data(specs, ENROLLED, 7)))
    coarse = ev.QuadConfig(n_max=64)
    with pytest.raises(ev.QuadratureError, match="population.*delta:0"):
        ev.compute_evidence(obs, [ENROLLED, broad], FAMILIES, TIMING, quad=coarse)
    assert issubclass(ev.QuadratureError, ValueError)  # callers that catch ValueError fail closed
    issues: list[str] = []
    with pytest.warns(ev.QuadratureWarning, match="Cramer-Rao"):
        e = ev.compute_evidence(obs, [ENROLLED, broad], FAMILIES, TIMING, quad=coarse, issues=issues)
    assert len(issues) == 1 and "'population'" in issues[0] and "delta:0" in issues[0]
    assert ev.decide(e) == Verdict.ACCEPT  # the numbers alone would be accepted
    assert ev.decide(e, quadrature_ok=not issues) == Verdict.INCONCLUSIVE
    # the default grid has no issue, raises nothing and warns about nothing
    fine: list[str] = []
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        e2 = ev.compute_evidence(obs, [ENROLLED, broad], FAMILIES, TIMING, issues=fine)
        assert ev.compute_evidence(obs, [ENROLLED, broad], FAMILIES, TIMING) == e2
    assert fine == [] and e2.min_db < ev.ACCEPT_DB < e.min_db
    assert ev.decide(e2, quadrature_ok=not fine) == Verdict.INCONCLUSIVE


def test_joint_integral_failures_are_reported_only_where_they_can_matter(monkeypatch):
    """Regression: 'no proper mode' was warned once per prepared hypothesis, also for alternatives
    thousands of dB away and for the per-family subset marginals, where it cannot change a
    verdict. It is now reported per evaluation, for the enrolled hypothesis and for alternatives
    within ISSUE_MARGIN_DB of min_db."""
    low60 = [low_spec(0, 1)] * 60
    stats = _data(low60, ENROLLED, 9)
    real = ev._laplace_cells

    def never_ok(*args, **kwargs):
        res = real(*args, **kwargs)
        return res._replace(ok=np.zeros_like(res.ok))

    def model():
        return ev.EvidenceModel(low60, 512, [ENROLLED, POP], FAMILIES, TIMING)

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        good = model()
        assert good.quadrature_issues(stats) == [] and good.prepared["population"].joint_ok(stats)
        expected = good.evaluate(stats)
    # a prepared hypothesis used on its own still warns
    monkeypatch.setattr(ev, "_laplace_cells", never_ok)
    alone = ev.PreparedHypothesis(low60, 512, POP, FAMILIES, TIMING)
    with pytest.warns(ev.QuadratureWarning, match="no proper mode"):
        alone.log_marginal(stats)
    assert not alone.joint_ok(stats) and alone.laplace_failures == 1
    # inside a model: silent while marginals are computed, reported by evaluate()
    bad = model()
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        identity = bad.identity_db(stats)
    assert identity == pytest.approx(expected.identity_db)
    both = bad.quadrature_issues(stats)
    assert len(both) == 2 and "'enrolled'" in both[0] and "'population'" in both[1]
    issues: list[str] = []
    with pytest.warns(ev.QuadratureWarning) as caught:
        got = bad.evaluate(stats, issues=issues)
    assert issues == both and [str(w.message) for w in caught] == both
    assert got.min_db == pytest.approx(expected.min_db)
    # an alternative further than the margin above min_db is not reported, the enrolled one always is
    monkeypatch.setattr(bad.prepared["enrolled"], "joint_ok", lambda stats, subset=None: True)
    far = {"population": 5000.0, "public": 40.0}
    assert bad.quadrature_issues(stats, far) == []
    near = {"population": 40.0 + ev.ISSUE_MARGIN_DB, "public": 40.0}
    assert len(bad.quadrature_issues(stats, near)) == 1
    assert len(bad.quadrature_issues(stats, {"population": float("nan"), "public": 40.0})) == 1
    # failures of subset marginals (per_family_db) alone are not reported
    monkeypatch.setattr(bad.prepared["population"], "joint_ok", lambda stats, subset=None: subset is None)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        bad.evaluate(stats)


def test_evidence_end_to_end_from_transcript():
    fp = make_fingerprint()
    specs = mixed_specs()
    hyps = ev.build_hypotheses(fp, None, 600.0)
    stats = ev.simulate_statistics(specs, 512, hyps[0], FAMILIES, TIMING, fp.discrepancy, np.random.default_rng(11))
    # encode the statistics back into counts: one circuit per spec
    results, plans = [], []
    for i, (spec, st) in enumerate(zip(specs, stats)):
        n = st[0].n
        if spec.family == "low":
            flip, dflip = st[0].k, min(st[1].k, st[0].k)
            counts = {"11": dflip, "01": flip - dflip, "00": n - flip}
            stats[i] = [Statistic("flip", flip, n), Statistic("dflip", dflip, n)]
        else:
            width = len(spec.qubits)
            counts = {"0" * (width - 1) + "1": st[0].k, "0" * width: n - st[0].k}
        results.append(CircuitResult(circuit_hash=f"h{i}", shots=n, registers={"att": counts}))
        plans.append([spec])
    ch = _challenge(plans, shots=512)
    tr = Transcript(challenge_id="c1", job_id="j", backend_reported="fake_synth", received_at=fp.created_at + 600.0, results=results)
    e = ev.evidence_for_transcript(ch, tr, fp, FAMILIES)
    assert set(e.identity_db) == {"public", "ideal", "population"}
    assert e.min_db == min(e.identity_db.values())
    assert e.n_statistics == 9
    assert set(e.per_family_db) == {"fringe", "fringe2", "low"}
    assert 0.0 <= e.gof_pvalue <= 1.0
    direct = ev.compute_evidence(list(zip(specs, stats)), hyps, FAMILIES, TIMING, fp.discrepancy)
    assert direct.min_db == pytest.approx(e.min_db, abs=1e-9)
    assert e.identity_db["public"] > 100 and e.identity_db["ideal"] > 100 and e.min_db > 0
