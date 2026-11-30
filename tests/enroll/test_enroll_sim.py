"""Enrollment of simulated hidden-truth devices, compared with `device.truth()`.

The numbers printed with -s are the ones quoted in the work-package report.
"""
from __future__ import annotations

import math
import warnings

import numpy as np
import pytest
from enroll_helpers import HIDDEN, scramble_patch, summary, zscores

from qattest import challenge, enroll, evidence, probes, topology
from qattest.providers.sim import SimProvider
from qattest.types import CircuitResult, Fingerprint, Stability, Transcript, pkind, pname

FAMILIES = {f.name: f for f in probes.all()}


def _report(tag, run):
    plan, fit = run["plan"], run["fit"]
    print(
        f"\n[{tag}] {len(plan.patches)} patches ({len(fit.dropped)} dropped), {len(plan.circuits)} circuits x {plan.shots} shots "
        f"= {fit.shots_total} shots, est. {plan.cost.qpu_seconds:.1f} QPU s; wall clock {run['seconds_total']:.1f} s "
        f"(simulated device {run['seconds_device']:.1f} s, planning + fit + attestability {run['seconds_total'] - run['seconds_device']:.1f} s)"
    )
    print(f"[{tag}] discrepancy {({k: round(v, 5) for k, v in fit.discrepancy.items()})}; attestability {fit.attestability_db:.1f} dB")
    for fam, d in fit.diagnostics["holdout"].items():
        print(f"[{tag}]   held-out {fam}: {d['holdout_statistics']} statistics, chi2/statistic {d['chi2_per_statistic']:.3f}, unfloored discrepancy {d['discrepancy_unfloored']:.5f}")


# --- calibration of the estimates -----------------------------------------------------------------


def test_standard_zscores_are_standard_normal(standard_run):
    fit, truth = standard_run["fit"], standard_run["truth"]
    _report("standard", standard_run)
    assert not fit.dropped
    z = zscores(fit.params, truth, HIDDEN + ("e0", "e1", "t1", "t2"))
    for kind in (*HIDDEN, "e0", "e1", "t2", "t1"):
        sd = np.median([math.sqrt(p.var) for p in fit.params if pkind(p.name) == kind])
        print(f"[standard] {kind:5s} {summary(z[kind])}  median sd {sd:.4g}")
    hidden = np.concatenate([z[k] for k in HIDDEN])
    print(f"[standard] hidden {summary(hidden)}")
    assert hidden.size == 2 * 109 + 2 * 92
    assert abs(hidden.mean()) < 0.2
    assert 0.9 < hidden.std(ddof=1) < 1.1
    assert 0.92 <= np.mean(np.abs(hidden) < 1.96) <= 0.975
    assert np.abs(hidden).max() < 4.5
    for kind in HIDDEN:
        assert abs(z[kind].mean()) < 0.35, kind
        assert 0.8 < z[kind].std(ddof=1) < 1.2, kind
    for kind in ("e0", "e1"):
        assert 0.8 < z[kind].std(ddof=1) < 1.2 and abs(z[kind].mean()) < 0.35, kind
    # t1 is the public prior (the device's T1 equals the public value before any drift).
    assert z["t1"].std(ddof=1) < 0.3


def test_standard_precision_and_population(standard_run):
    fit, truth = standard_run["fit"], standard_run["truth"]
    sd = {k: np.median([math.sqrt(p.var) for p in fit.params if pkind(p.name) == k]) for k in HIDDEN}
    assert sd["delta"] / (2 * math.pi) < 400.0  # Hz
    assert sd["zz"] / (2 * math.pi) < 400.0
    assert sd["eps"] < 2.5e-3
    assert sd["roc"] < 1.5e-3
    # Population against the empirical moments of the true values of the enrolled parameters.
    print()
    for kind in HIDDEN:
        vals = np.array([truth[p.name] for p in fit.params if pkind(p.name) == kind])
        mean, var = fit.population[kind]
        print(f"[standard] population {kind:5s}: estimated mean {mean:.4g} sd {math.sqrt(var):.4g}; true values mean {vals.mean():.4g} sd {vals.std(ddof=1):.4g}")
        assert math.sqrt(var) == pytest.approx(vals.std(ddof=1), rel=0.25)
        assert abs(mean - vals.mean()) < 0.25 * vals.std(ddof=1)
    assert fit.diagnostics["population_presets_used"] == []


def test_lam0_estimates_are_consistent_with_zero(lam0_run):
    fit, truth = lam0_run["fit"], lam0_run["truth"]
    _report("lam=0 quick", lam0_run)
    assert all(truth[p.name] == 0.0 for p in fit.params if pkind(p.name) in HIDDEN)
    z = {k: np.array([p.mean / math.sqrt(p.var) for p in fit.params if pkind(p.name) == k]) for k in HIDDEN}
    for kind in HIDDEN:
        print(f"[lam=0 quick] {kind:5s} estimate/sd: {summary(z[kind])}")
    signed = np.concatenate([z[k] for k in ("delta", "eps", "zz")])
    assert np.abs(signed).max() < 3.5
    assert abs(signed.mean()) < 0.6 and signed.std(ddof=1) < 1.5
    assert (z["roc"] >= 0).all() and z["roc"].max() < 3.0  # bounded below by 0
    # The device then looks like the public model: no identity evidence to be had.
    assert fit.attestability_db < evidence.ACCEPT_DB
    for kind, preset in enroll.default_population(True).items():
        assert fit.population[kind][1] < 0.1 * preset[1], kind  # roc sits on the resolution floor


def test_discrepancy_and_attestability_are_sensible(quick_run, standard_run):
    _report("quick", quick_run)
    for run in (quick_run, standard_run):
        fit = run["fit"]
        assert set(fit.discrepancy) == set(FAMILIES)
        for fam, d in fit.diagnostics["holdout"].items():
            assert d["holdout_statistics"] >= enroll.DISCREPANCY_MIN_STATS and not d["used_default"]
            assert 0.6 < d["chi2_per_statistic"] < 1.6, fam
            # The forward model is exact to < 2e-3 here, so anything above the floor is noise of the
            # held-out estimate; it must stay below the binomial sd of a 512-shot statistic.
            assert enroll.DISCREPANCY_FLOOR <= fit.discrepancy[fam] < 0.5 / math.sqrt(512), fam
        assert fit.attestability_db > evidence.ACCEPT_DB
    # More held-out statistics: tighter chi-square in the standard profile.
    for d in standard_run["fit"].diagnostics["holdout"].values():
        assert 0.8 < d["chi2_per_statistic"] < 1.25


def test_forward_model_matches_truth_device_on_enrollment_circuits(quick_run):
    """Exact probabilities of the truth device against `predict` at the true parameters."""
    plan, truth = quick_run["plan"], quick_run["truth"]
    device = quick_run["provider"].device(quick_run["name"])
    timing = quick_run["fp"].public.timing
    errs: dict[str, list[float]] = {}
    for cp, dist in zip(plan.plans, device.exact_many(plan.circuits)):
        for spec in cp.specs:
            fam = FAMILIES[spec.family]
            pm = dist.qubit_marginal(spec.qubits)
            width = len(spec.qubits)
            ref = [s.k / s.n for s in fam.reduce(spec, {format(i, f"0{width}b"): pm[i] for i in range(pm.size)})]
            names = (*fam.strong_params(spec), *fam.weak_params(spec))
            pred = fam.predict(spec, {n: truth[n] for n in names}, timing)
            errs.setdefault(spec.family, []).append(max(abs(float(a) - b) for a, b in zip(pred, ref)))
    print()
    for fam, e in sorted(errs.items()):
        print(f"[model vs truth] {fam:8s} {len(e)} probes: max |dp| {max(e):.2e}, median {np.median(e):.2e}")
        assert max(e) < 2e-3


# --- the fingerprint ------------------------------------------------------------------------------


def test_fingerprint_fields(quick_run):
    fp, fit, plan = quick_run["fp"], quick_run["fit"], quick_run["plan"]
    assert isinstance(fp, Fingerprint)
    assert fp.signature is None and fp.signer_pubkey is None
    assert fp.provider == "simulated" and fp.backend == "sim:fake_torino#3"
    assert fp.created_at == 1_800_000_000.0
    assert fp.calibration_stamp == fp.public.stamp
    assert len(fp.enrollment_id) == 32
    assert fp.shots_total == len(plan.circuits) * plan.shots
    assert len(fp.job_ids) == 1
    assert [p.target for p in fp.patches] == [p.target for p in plan.patches]
    assert set(fp.population) == set(HIDDEN)
    assert fp.attestability_db == fit.attestability_db
    est = fp.param_map()
    for patch in fp.patches:
        t = patch.target
        for name in (pname("delta", t), pname("eps", t), pname("t1", t), pname("t2", t)):
            assert name in est
        for j in patch.neighbours:
            assert pname("zz", t, j) in est and pname("roc", t, j) in est
        for q in topology.patch_qubits(patch):
            assert pname("e0", q) in est and pname("e1", q) in est
    for p in fp.params:
        assert p.var > 0 and math.isfinite(p.mean)
        want = {"zz": Stability.INTRINSIC, "roc": Stability.INTRINSIC, "delta": Stability.CALIBRATION, "eps": Stability.CALIBRATION}
        assert p.stability == want.get(pkind(p.name), Stability.FLUCTUATING)
    assert Fingerprint.model_validate_json(fp.model_dump_json()) == fp


def _attest(fp, provider, backend, nonce: bytes):
    ch, circuits = challenge.derive_challenge(fp, nonce=nonce, issued_at=fp.created_at + 60.0, ttl=600.0, shots=512)
    job = provider.submit(backend, circuits, ch.shots)
    tr = Transcript(challenge_id=ch.challenge_id, job_id=job.job_id, backend_reported=backend, received_at=fp.created_at + 120.0, results=provider.result(job.job_id))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return evidence.evidence_for_transcript(ch, tr, fp, FAMILIES)


def test_fingerprint_separates_the_device_from_impostors(quick_run):
    """End to end: a default attestation on the enrolled device accepts; the public-noise
    simulator and a device with other hidden parameters are rejected."""
    fp, provider = quick_run["fp"], quick_run["provider"]
    honest = _attest(fp, provider, quick_run["name"], b"enroll-test-nonce-honest")
    stock = _attest(fp, provider, "stock:fake_torino", b"enroll-test-nonce-stock!")
    other = _attest(fp, provider, "sim:fake_torino#4", b"enroll-test-nonce-other!")
    print(f"\n[attest] honest min_db {honest.min_db:.1f} (gof p {honest.gof_pvalue:.3f}); predicted attestability {fp.attestability_db:.1f}; "
          f"stock simulator {stock.min_db:.1f}; other device {other.min_db:.1f}")
    assert evidence.decide(honest).value == "ACCEPT"
    assert evidence.decide(stock).value == "REJECT"
    assert evidence.decide(other).value == "REJECT"
    assert 0.3 * fp.attestability_db < honest.min_db < 3.0 * fp.attestability_db


# --- failure handling -----------------------------------------------------------------------------


def test_patch_with_scrambled_data_is_dropped_and_reported(quick_run):
    plan, fp = quick_run["plan"], quick_run["fp"]
    provider = quick_run["provider"]
    results = provider.result(fp.job_ids[0])
    victim = plan.patches[3]
    bad = scramble_patch(plan, results, victim.target, np.random.default_rng(0))
    fit = enroll.fit_enrollment(fp.public, plan, bad, attestability_sims=0)
    assert list(fit.dropped) == [victim.target]
    assert fit.dropped[victim.target]
    assert victim.target not in [p.target for p in fit.patches]
    assert len(fit.patches) == len(plan.patches) - 1
    names = {p.name for p in fit.params}
    assert pname("delta", victim.target) not in names and pname("eps", victim.target) not in names
    # The other patches are fitted from untouched data and give the same estimates as before.
    ref = quick_run["fit"].param_map()
    for p in fit.params:
        if victim.target not in (int(q) for q in p.name.split(":")[1].split("-")):
            assert p.mean == pytest.approx(ref[p.name].mean, rel=1e-9, abs=1e-12)
    print(f"\n[failure] scrambled patch {victim.target}: dropped, reason: {fit.dropped[victim.target]}")


def test_results_that_do_not_match_the_plan_are_refused(quick_run):
    plan, fp = quick_run["plan"], quick_run["fp"]
    results = quick_run["provider"].result(fp.job_ids[0])
    with pytest.raises(enroll.EnrollmentError, match="expected"):
        enroll.fit_enrollment(fp.public, plan, results[:-1], attestability_sims=0)
    with pytest.raises(enroll.EnrollmentError, match="hash"):
        enroll.fit_enrollment(fp.public, plan, [results[1], results[0], *results[2:]], attestability_sims=0)
    r0 = results[0]
    k0 = next(iter(r0.registers["att"]))
    less = {**r0.registers["att"], k0: r0.registers["att"][k0] - 1}
    short = CircuitResult(circuit_hash=r0.circuit_hash, shots=r0.shots, registers={"att": less})
    with pytest.raises(enroll.EnrollmentError, match="add up"):
        enroll.fit_enrollment(fp.public, plan, [short, *results[1:]], attestability_sims=0)
    noreg = CircuitResult(circuit_hash=r0.circuit_hash, shots=r0.shots, registers={"c": r0.registers["att"]})
    with pytest.raises(enroll.EnrollmentError, match="register"):
        enroll.fit_enrollment(fp.public, plan, [noreg, *results[1:]], attestability_sims=0)


def test_results_with_other_shots_or_malformed_counts_are_refused(quick_run):
    plan, fp = quick_run["plan"], quick_run["fp"]
    results = quick_run["provider"].result(fp.job_ids[0])
    r0 = results[0]
    att = dict(r0.registers["att"])
    key = next(iter(att))

    def refit(counts, shots=r0.shots):
        bad = CircuitResult.model_construct(circuit_hash=r0.circuit_hash, shots=shots, registers={"att": counts})
        return enroll.fit_enrollment(fp.public, plan, [bad, *results[1:]], attestability_sims=0)

    # Internally consistent result with a shot count other than the plan's.
    with pytest.raises(enroll.EnrollmentError, match="the plan has"):
        refit({key: 100}, shots=100)
    for extra in ("x" * len(key), "2" * len(key), key + "0", 7):
        with pytest.raises(enroll.EnrollmentError, match="count key"):
            refit({**att, extra: 0})
    for value in (-1, 1.5, "3", None, True):
        with pytest.raises(enroll.EnrollmentError, match="non-negative integer"):
            refit({**att, key: value})


def test_attestability_failure_is_an_enrollment_error(quick_run, monkeypatch):
    def fail(*args, **kwargs):
        raise ValueError("no probe circuit could be derived")

    monkeypatch.setattr(enroll._challenge, "derive_challenge", fail)
    plan, fp = quick_run["plan"], quick_run["fp"]
    results = quick_run["provider"].result(fp.job_ids[0])
    with pytest.raises(enroll.EnrollmentError, match="no default attestation"):
        enroll.fit_enrollment(fp.public, plan, results, attestability_sims=1)


def test_confirm_is_accepted_for_a_provider_without_that_keyword():
    """SimProvider.submit has no `confirm`; other unknown keywords still fail."""
    a = enroll.enroll(SimProvider(seed=21), "sim:fake_torino#3", profile="quick", now=1.0, attestability_sims=0, confirm=True)
    b = enroll.enroll(SimProvider(seed=21), "sim:fake_torino#3", profile="quick", now=1.0, attestability_sims=0)
    assert a == b
    with pytest.raises(TypeError):
        enroll.enroll(SimProvider(seed=21), "sim:fake_torino#3", profile="quick", attestability_sims=0, note="x")


def test_enrollment_is_reproducible():
    """Same provider seed, same device: identical fingerprint parameters."""
    a = enroll.enroll(SimProvider(seed=21), "sim:fake_torino#3", profile="quick", now=1.0, attestability_sims=0)
    b = enroll.enroll(SimProvider(seed=21), "sim:fake_torino#3", profile="quick", now=1.0, attestability_sims=0)
    assert a == b
    assert a.attestability_db == 0.0


def test_runtime_report(quick_run, standard_run):
    for tag, run in (("quick", quick_run), ("standard", standard_run)):
        plan = run["plan"]
        print(f"\n[runtime] {tag}: {run['seconds_total']:.1f} s wall clock ({run['seconds_device']:.1f} s in the simulated device), "
              f"{len(plan.circuits)} circuits, {run['fit'].shots_total} shots, est. {plan.cost.qpu_seconds:.1f} QPU s")
    assert quick_run["seconds_total"] < 60.0
    assert standard_run["seconds_total"] < 150.0
