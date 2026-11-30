"""Score a probe family written as a Python file: evidence per shot and false-reject calibration.

    python -m qattest.experiments.probe_score my_probe.py

The module at the path must define one of: `make_family()` returning a `ProbeFamily`, an object
`FAMILY`, or a class `Family` with a no-argument constructor. It is imported into this process
(a probe family is verifier-side code; it is not sandboxed).

What is measured, on simulated hidden-truth devices:

1. The family is registered next to the built-in ones and the device is enrolled with the
   standard "quick" enrollment, so the family's `enrollment_specs` take part in the fit and its
   `discrepancy` is calibrated on held-out circuits like any other family's.
2. `rounds` circuits are built, each carrying one nonce-sampled probe of this family on every
   enrolled patch whose strong parameters are enrolled.
3. The honest device and the stock public-noise simulator (attacker A1) answer `resamples`
   times at `shots` shots. Evidence is computed with the normal evidence model restricted to
   this family's probes.

Reported (see `score_probe_module`): evidence per probe-shot in dB against the "public" and
"population" alternatives (a probe-shot is one probe on one patch measured once; a circuit with
P probes gives P probe-shots per shot), the honest false-reject figures, the A1 false-accept
count, and the forward-model error of `predict` at the device's true parameters against the
simulator's exact probabilities (target in PROTOCOL.md: 2e-3).

Limits: one fake backend, a few devices, age 0 (no drift), `misspec` off unless asked. The dB
per shot is an average over the sampled settings at this shot count; evidence is not linear in
shots, so it is not a rate that holds at other shot counts.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
import sys
import warnings
from typing import Any

import numpy as np

from .. import enroll as _enroll
from .. import evidence as _evidence
from .. import probes
from ..adversary import metrics
from ..adversary.harness import (
    T0,
    Scenario,
    _clean,
    _nonce,
    _provider,
    _sub_seed,
    device_name,
    device_seed,
)
from ..drbg import Drbg
from ..interfaces import ProbeFamily
from ..model.params import is_hidden
from ..program import assemble, split_counts

BIG = 10**9  # pseudo shot count used to turn exact probabilities into statistics


def load_family(path: str) -> ProbeFamily:
    """Import the module at `path` and return its probe family (checked against `ProbeFamily`)."""
    spec = importlib.util.spec_from_file_location("qattest_probe_module", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    if hasattr(module, "make_family"):
        family = module.make_family()
    elif hasattr(module, "FAMILY"):
        family = module.FAMILY
    elif hasattr(module, "Family"):
        family = module.Family()
    else:
        raise ImportError("the module defines none of make_family(), FAMILY, Family")
    if not isinstance(family, ProbeFamily):
        raise TypeError("the object does not implement interfaces.ProbeFamily (name, sample, enrollment_specs, build, ...)")
    return family


def _exact_stats(family: ProbeFamily, spec, dist, start: int, stop: int, att: list[int]) -> list[float]:
    """Exact probability of each statistic of a probe, from the device's exact distribution."""
    probs = dist.marginal(dist.registers["att"][start:stop])
    width = stop - start
    counts = {format(i, f"0{width}b"): round(p * BIG) for i, p in enumerate(probs) if p > 0}
    return [s.k / s.n if s.n else math.nan for s in family.reduce(spec, counts)]


def _score_device(family: ProbeFamily, scenario: Scenario, index: int, seed: int, shots: int, rounds: int, resamples: int):
    provider = _provider(seed, index)
    name = device_name(scenario, device_seed(seed, index))
    device = provider.device(name)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        fp = _enroll.enroll(provider, name, profile=scenario.enroll_profile, now=T0, shots=scenario.enroll_shots,
                            attestability_sims=0)
    cal = fp.public
    enrolled = {p.name for p in fp.params}
    root = Drbg(_nonce(seed, "probe-score", index), "probe-score")
    circuits, plans = [], []
    for r in range(rounds):
        specs = []
        for patch in sorted(fp.patches, key=lambda p: p.target):
            for attempt in range(8):
                spec = family.sample(patch, root.child(f"{r}/{patch.target}/{attempt}"), cal)
                if set(family.strong_params(spec)) <= enrolled:
                    specs.append(spec)
                    break
        if not specs:
            continue
        asm = assemble([family.build(s, cal.timing) for s in specs], cal.num_qubits, cal.timing)
        circuits.append(asm.circuit)
        plans.append((specs, asm.slices, asm.att_bits))
    if not circuits:
        raise ValueError("no probe of this family could be sampled on an enrolled patch (strong parameters not enrolled)")
    all_specs = [s for specs, _, _ in plans for s in specs]

    def stats_of(results) -> list[list]:
        out = []
        for (specs, slices, _), res in zip(plans, results):
            for spec, (a, b) in zip(specs, slices):
                out.append(list(family.reduce(spec, split_counts(res.registers["att"], a, b))))
        return out

    families = {family.name: family}
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", _evidence.QuadratureWarning)
        hyps = _evidence.build_hypotheses(fp, None, 60.0, now=T0 + 60.0)
        model = _evidence.EvidenceModel(all_specs, shots, hyps, families, cal.timing, fp.discrepancy)

    # Forward model at the true parameters against exact probabilities.
    truth = device.truth()
    dists = device.exact_many(circuits)
    errors, z2 = [], []
    means = {p.name: p.mean for p in fp.params}
    disc = float(fp.discrepancy.get(family.name, 0.0))
    for (specs, slices, att), dist in zip(plans, dists):
        for spec, (a, b) in zip(specs, slices):
            exact = _exact_stats(family, spec, dist, a, b, att)
            names = tuple(family.strong_params(spec)) + tuple(family.weak_params(spec))
            at_truth = family.predict(spec, {n: truth[n] for n in names}, cal.timing)
            at_enrolled = family.predict(spec, {n: means.get(n, cal.values.get(n, 0.0)) for n in names}, cal.timing)
            for q, pt, pe in zip(exact, at_truth, at_enrolled):
                errors.append(abs(float(pt) - q))
                var = max(float(pe) * (1 - float(pe)), 1e-12) / shots + disc**2
                z2.append((q - float(pe)) ** 2 / var)

    stock = provider.device(f"stock:{scenario.backend}")
    rng = np.random.default_rng([_sub_seed(seed, "probe-score", index)])
    rows: dict[str, list[dict[str, Any]]] = {"honest": [], "stock": []}
    # `protocol.assess` refuses a challenge whose grids are coarser than SAFE_STEP_SIGMAS; a
    # response evaluated on such a grid is never counted as accepted here.
    grids_ok = not model.coarse_grids()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", _evidence.QuadratureWarning)
        for who, dev in (("honest", device), ("stock", stock)):
            for _ in range(resamples):
                stats = stats_of(dev.run(circuits, shots, rng))
                identity = model.identity_db(stats)
                rows[who].append(
                    {**identity, "min": min(identity.values()), "gof": model.gof_pvalue(stats), "quadrature_ok": grids_ok}
                )
    strong = sorted({n for s in all_specs for n in family.strong_params(s)})
    return {
        "rows": rows,
        "n_probes": len(all_specs),
        "n_statistics": len(errors),
        "model_error": errors,
        "z2_exact": z2,
        "discrepancy": disc,
        "strong_kinds": sorted({n.split(":")[0] for n in strong}),
        "hidden_strong": all(is_hidden(n) for n in strong),
        "patches": len(fp.patches),
    }


def score_probe_module(
    path: str,
    *,
    backend: str = "fake_torino",
    n_devices: int = 1,
    shots: int = 512,
    rounds: int = 4,
    resamples: int = 8,
    seed: int = 0,
    misspec: bool = False,
    accept_db: float = 30.0,
) -> dict[str, Any]:
    """Score the probe family defined in the file `path`.

    Returns a dict with:
      db_per_shot: {"public", "population"}: median honest identity evidence against that
          alternative divided by (number of probes x shots), in dB per probe-shot;
          "min" is the same for the minimum over alternatives (ideal included).
      honest: accepted fraction of honest responses (min_db >= accept_db and gof >= 1e-4) with a
          Clopper-Pearson interval, FRR = 1 - that, the fraction failing the goodness-of-fit
          test alone, and a summary of min_db.
      stock: the same for the A1 stock simulator (its accepted fraction is a false-accept rate).
      calibration: forward-model error |predict(truth) - exact| (max and median over
          statistics), the calibrated discrepancy, and "z2_exact": mean squared standardised
          distance between the exact probabilities and the prediction at the enrolled estimates
          (binomial variance at `shots` plus discrepancy^2); values far above 1 mean honest
          data will fail the goodness-of-fit test at this shot count.
      design, n_probes, strong_kinds.
    The family stays registered only for the duration of the call.
    """
    family = load_family(str(path))
    scenario = Scenario(backend=backend, misspec=misspec, shots=shots)
    try:
        previous = probes.get(family.name)
    except KeyError:
        previous = None
    probes.register(family, replace=True)
    try:
        parts = [_score_device(family, scenario, i, seed, shots, rounds, resamples) for i in range(n_devices)]
    finally:
        if previous is not None:
            probes.register(previous, replace=True)
        else:
            probes.registry.unregister(family.name)

    def collect(who: str, key: str) -> list[float]:
        return [row[key] for p in parts for row in p["rows"][who]]

    def per_shot(key: str) -> float:
        vals = [row[key] / (p["n_probes"] * shots) for p in parts for row in p["rows"]["honest"]]
        return float(np.median(vals))

    def verdicts(who: str) -> dict[str, Any]:
        mins, gofs = collect(who, "min"), collect(who, "gof")
        fine = collect(who, "quadrature_ok")
        ok = sum(1 for m, g, q in zip(mins, gofs, fine) if q and m >= accept_db and g >= _evidence.GOF_MIN_PVALUE)
        acc = metrics.rate(ok, len(mins))
        return {
            "accept": acc,
            "gof_fail": metrics.rate(sum(g < _evidence.GOF_MIN_PVALUE for g in gofs), len(gofs)),
            "min_db": metrics.summary(mins),
        }

    errors = [e for p in parts for e in p["model_error"]]
    honest = verdicts("honest")
    honest["frr"] = metrics.rate(honest["accept"]["n"] - honest["accept"]["k"], honest["accept"]["n"])
    return _clean(
        {
            "family": family.name,
            "path": str(path),
            "db_per_shot": {"public": per_shot("public"), "population": per_shot("population"), "min": per_shot("min")},
            "honest": honest,
            "stock": verdicts("stock"),
            "calibration": {
                "model_error_max": float(np.max(errors)),
                "model_error_median": float(np.median(errors)),
                "model_error_target": 2e-3,
                "discrepancy": [p["discrepancy"] for p in parts],
                "z2_exact": float(np.mean([z for p in parts for z in p["z2_exact"]])),
            },
            "n_probes": [p["n_probes"] for p in parts],
            "strong_kinds": sorted({k for p in parts for k in p["strong_kinds"]}),
            "design": {"backend": backend, "devices": n_devices, "shots": shots, "rounds": rounds,
                       "resamples": resamples, "seed": seed, "misspec": misspec, "accept_db": accept_db},
        }
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Score a qattest probe family module")
    parser.add_argument("path")
    parser.add_argument("--backend", default="fake_torino")
    parser.add_argument("--devices", type=int, default=1)
    parser.add_argument("--shots", type=int, default=512)
    parser.add_argument("--rounds", type=int, default=4)
    parser.add_argument("--resamples", type=int, default=8)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--misspec", action="store_true")
    args = parser.parse_args(argv)
    out = score_probe_module(args.path, backend=args.backend, n_devices=args.devices, shots=args.shots,
                             rounds=args.rounds, resamples=args.resamples, seed=args.seed, misspec=args.misspec)
    print(json.dumps(out, indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
