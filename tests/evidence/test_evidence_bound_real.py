"""False-accept bound against every built alternative, with the real probe families.

Data are drawn from each hypothesis that `protocol.attestation_hypotheses` builds (ideal, public,
population, other:<id>) with `evidence.simulate_statistics`, which draws model error from the same
beta-binomial the likelihood uses. Under that generator the Markov bound applies:
P(identity_db[alt] >= T) <= 10^(-T/10) and E[BF] <= 1, averaged over the alternative's prior.

Regression: the generator used to add Gaussian model error p + N(0, disc^2). For the 'ideal'
hypothesis, whose predicted p is often about 0, that gave k >= 1 about 6 % of the time where the
rho-capped beta-binomial allows about 5e-6, and identity_db['ideal'] exceeded 30 dB 30 times more
often than the bound (audit, fingerprint seed 23 / device 0, 64 shots, 2 patches).
"""
from __future__ import annotations

import warnings

import numpy as np
import pytest

from qattest import evidence as ev
from qattest import protocol as P
from qattest.adversary.harness import T0, Scenario, _nonce, enroll_device, make_challenge


@pytest.fixture(scope="module")
def fingerprints():
    return enroll_device(Scenario(), 0, 23), enroll_device(Scenario(), 0, 11)


def test_bound_holds_for_every_built_alternative_including_ideal(fingerprints):
    fp, other = fingerprints
    fams = P.default_families()
    sc = Scenario(shots=64, n_circuits=1, max_patches=2)
    rng = np.random.default_rng(202)
    n_chal, n_draw = 16, 25
    db: dict[str, list[float]] = {}
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        for c in range(n_chal):
            ch, _ = make_challenge(fp, sc, _nonce(202, "bound", c), now=T0)
            specs = [s for plan in ch.circuits for s in plan.specs]
            hyps, _ = P.attestation_hypotheses(fp, None, 0.0, [other], now=T0)
            model = ev.EvidenceModel(specs, ch.shots, hyps, fams, fp.public.timing, fp.discrepancy)
            assert not model.coarse_grids()
            for h in hyps:
                if h.name == "enrolled":
                    continue
                for _ in range(n_draw):
                    st = ev.simulate_statistics(specs, ch.shots, h, fams, fp.public.timing, fp.discrepancy, rng)
                    db.setdefault(h.name, []).append(model.identity_db(st)[h.name])
    assert {"ideal", "public", "population"} <= set(db) and any(k.startswith("other:") for k in db)
    for name, values in db.items():
        v = np.array(values)
        n = v.size
        capped = np.minimum(10 ** (v / 10), 1e3)
        mean, se = float(capped.mean()), float(capped.std(ddof=1) / np.sqrt(n))
        print(f"\n[{name}] n={n} max={v.max():.1f} E[min(BF,1e3)]={mean:.3f}+-{se:.3f} "
              + " ".join(f"T{t}:{int((v >= t).sum())}" for t in (10, 20, 30)))
        assert mean <= 1.0 + 3.0 * se + 0.1, name
        for t in (10, 20, 30):
            bound = n * 10 ** (-t / 10)
            # Poisson-style allowance on the expected count bound
            assert (v >= t).sum() <= bound + 3.0 * np.sqrt(bound) + 1, (name, t)
