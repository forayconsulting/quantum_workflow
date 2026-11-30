"""Optional patchwide family: forward model against the simulated device, and contract shape."""
from __future__ import annotations

import numpy as np

from qattest import topology
from qattest.drbg import Drbg
from qattest.interfaces import ProbeFamily
from qattest.probes.patchwide import PatchwideProbe
from qattest.program import assemble
from qattest.providers.sim import SimProvider


def test_patchwide_is_not_registered_by_default():
    from qattest import probes

    assert "patchwide" in probes.OPTIONAL_FAMILIES
    assert isinstance(PatchwideProbe(), ProbeFamily)


def test_patchwide_matches_simulated_device():
    fam = PatchwideProbe()
    name = "sim:fake_torino#211"
    sim = SimProvider(seed=7)
    dev = sim.device(name)
    cal = sim.public_calibration(name)
    truth = dev.truth()
    patches = topology.make_patches(cal)
    rng = np.random.default_rng(211)
    root = Drbg(b"test-patchwide", "test")
    errs: list[float] = []
    for n in range(4):
        order = [patches[i] for i in rng.permutation(len(patches))]
        sel = topology.greedy_select(order, cal, 6)
        specs = [fam.sample(p, root.child(f"{n}/{p.target}"), cal) for p in sel]
        asm = assemble([fam.build(s, cal.timing) for s in specs], cal.num_qubits, cal.timing)
        dist = dev.exact(asm.circuit)
        att = dist.registers["att"]
        for spec, (a, b) in zip(specs, asm.slices, strict=True):
            assert len(spec.qubits) <= 4
            w = b - a
            probs = np.asarray(dist.marginal(att[a:b]), float)
            counts = {format(i, f"0{w}b"): round(float(p) * 10**9) for i, p in enumerate(probs) if p > 0}
            stats = fam.reduce(spec, counts)
            names = tuple(fam.strong_params(spec)) + tuple(fam.weak_params(spec))
            assert len(fam.strong_params(spec)) <= 2
            pred = [float(np.asarray(x)) for x in fam.predict(spec, {k: truth[k] for k in names}, cal.timing)]
            assert len(pred) == len(stats)
            errs.extend(abs(s.k / s.n - p) for s, p in zip(stats, pred, strict=True))
    assert len(errs) > 30
    assert max(errs) < 2e-3
