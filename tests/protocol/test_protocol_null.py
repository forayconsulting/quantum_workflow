"""Null control: a device with lam = 0 has no hidden physics. Its honest answers and the answers
of the public-noise simulator must then give the same evidence distribution, and neither may be
accepted: there is nothing that distinguishes the device from its public description.

Reference numbers (40 challenges, 512 shots, both answers to every challenge; min_db in dB):
    lam = 0 device   median -4.6   max +15.8   min -30.6   no ACCEPT, 10 % REJECT
    stock simulator  median -3.2   max +17.4   min -24.1   no ACCEPT, 2.5 % REJECT
    Mann-Whitney p = 0.58, Kolmogorov-Smirnov p = 0.77 between the two.
Single alternatives scatter more than the minimum (identity_db["public"] reached +39 dB in one
run of this test while "population" stayed below +13): the enrolled fingerprint knows e0 / e1 of
its qubits better than the stale public calibration does, which is evidence about public-kind
parameters, not about hidden ones. The quick version below uses 4 challenges."""
from __future__ import annotations

import numpy as np
import pytest
from protocol_helpers import NOW, answer, summary, with_claim
from scipy.stats import mannwhitneyu

from qattest.protocol import Verifier
from qattest.providers.sim import SimProvider
from qattest.types import Verdict

NULL_DEVICE = "sim:fake_torino#5?lam=0"
N_CHALLENGES = 4


@pytest.fixture(scope="module")
def null_runs(tmp_path_factory):
    sim = SimProvider(seed=33)
    v = Verifier(tmp_path_factory.mktemp("null_home"), expected_db_sims=0)
    fp = v.enroll(sim, NULL_DEVICE, "quick", now=NOW, attestability_sims=0)
    out = {"device": [], "stock": [], "stock_forged": []}
    for i in range(N_CHALLENGES):
        t = NOW + 60.0 + i
        challenge, circuits = v.create_challenge(fp.enrollment_id, now=t)
        out["device"].append(v.assess(challenge, answer(sim, NULL_DEVICE, challenge, circuits, t), now=t))
        stock = answer(sim, "stock:fake_torino", challenge, circuits, t)
        out["stock"].append(v.assess(challenge, stock, now=t))
        if i < 2:  # the same answers with a forged calibration claim (readout errors of 0.45)
            out["stock_forged"].append(v.assess(challenge, with_claim(stock, fp.public, e0=0.45, e1=0.45), now=t))
    return out


def test_lam0_device_and_stock_simulator_are_indistinguishable(null_runs):
    forged = null_runs.pop("stock_forged")
    db = {k: np.array([a.evidence.min_db for a in runs]) for k, runs in null_runs.items()}
    # Regression: with claimed readout errors of 0.45 these answers used to be ACCEPT at more than
    # +1000 dB (the claim replaced the public alternative). A claim can only lower the evidence.
    for plain, bad in zip(null_runs["stock"], forged):
        print(f"\nnull control, stock: plain {plain.evidence.min_db:.1f} dB, forged calibration claim {bad.evidence.min_db:.1f} dB {bad.verdict.value}")
        assert bad.claim_used and bad.verdict != Verdict.ACCEPT
        assert bad.evidence.min_db <= plain.evidence.min_db + 1e-6
    for k, runs in null_runs.items():
        print(f"\nnull control, answers by {k}: min_db", summary(db[k]), [a.verdict.value for a in runs])
        assert all(a.verdict != Verdict.ACCEPT for a in runs)
    pvalue = mannwhitneyu(db["device"], db["stock"]).pvalue
    spread = max(float(np.std(np.concatenate(list(db.values())))), 1.0)
    print("Mann-Whitney p-value, device vs stock:", round(float(pvalue), 3))
    assert pvalue > 0.01
    assert abs(np.median(db["device"]) - np.median(db["stock"])) < 4.0 * spread
    # nothing to attest: the evidence stays below the accept threshold in both cases
    for values in db.values():
        assert values.max() < 30.0
