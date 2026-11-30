"""Truth versus model: the verifier's forward model against the simulated device's exact
probabilities, over nonce-sampled probe settings (the same sampler a challenge uses)."""
from __future__ import annotations

import numpy as np
from protocol_helpers import HONEST

from qattest import probes, topology
from qattest.drbg import Drbg
from qattest.program import assemble

N_CIRCUITS = 5  # per family; each circuit carries up to 10 patches
TARGET = 2e-3  # PROTOCOL.md section 4: absolute probability error of the forward model


def exact_statistics(family, spec, probabilities: np.ndarray) -> list[float]:
    """Exact probability of each statistic of `family.reduce`, from a distribution over the
    probe's bits (reduce is linear in the counts, so it is fed the probabilities scaled up)."""
    scale = 10**12
    m = len(spec.qubits)
    counts = {format(i, f"0{m}b"): round(p * scale) for i, p in enumerate(probabilities)}
    return [s.k / s.n for s in family.reduce(spec, counts)]


def test_forward_model_matches_the_device(world):
    cal = world.fp.public
    device = world.sim.device(HONEST)
    truth = device.truth()
    patches = topology.make_patches(cal)
    report = {}
    for family in probes.all():
        errors = []
        for c in range(N_CIRCUITS):
            drbg = Drbg(b"truth-vs-model", f"{family.name}/{c}")
            chosen = topology.select_patches(patches, cal, drbg.child("patches"), 10)
            specs = [family.sample(p, drbg.child(f"spec/{p.target}"), cal) for p in chosen]
            asm = assemble([family.build(s, cal.timing) for s in specs], cal.num_qubits, cal.timing)
            exact = device.exact(asm.circuit)
            for spec, (a, b) in zip(specs, asm.slices):
                want = exact_statistics(family, spec, exact.marginal(list(range(a, b))))
                names = (*family.strong_params(spec), *family.weak_params(spec))
                got = family.predict(spec, {n: truth[n] for n in names if n in truth}, cal.timing)
                errors += [abs(float(g) - w) for g, w in zip(got, want)]
        report[family.name] = (len(errors), max(errors), float(np.mean(errors)))
    print("\ntruth vs model, per family (statistics, max |error|, mean |error|):")
    for name, (n, worst, mean) in report.items():
        print(f"  {name:8s} n={n:4d}  max={worst:.2e}  mean={mean:.2e}")
    for name, (n, worst, _) in report.items():
        assert n >= 40
        assert worst < TARGET, f"{name}: forward model off by {worst:.2e}"
