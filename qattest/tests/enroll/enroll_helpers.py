"""Helpers for the enrollment tests (plain module, imported explicitly)."""
from __future__ import annotations

import math
import time

import numpy as np

from qattest import probes
from qattest.interfaces import Statistic
from qattest.types import CircuitResult, DeviceTiming, Patch, PublicCalibration, pkind, pname

TWO_PI = 2.0 * math.pi
TIMING = DeviceTiming(dt=4e-9, sx_dt=8, x_dt=8, cz_dt=17, meas_dt=390)
HIDDEN = ("zz", "delta", "eps", "roc")


class TimedProvider:
    """Forwards to a provider and records the wall-clock seconds spent in `submit`."""

    def __init__(self, inner):
        self.inner = inner
        self.provider_name = inner.provider_name
        self.submit_seconds = 0.0

    def list_devices(self):
        return self.inner.list_devices()

    def public_calibration(self, backend):
        return self.inner.public_calibration(backend)

    def submit(self, backend, circuits, shots, *, tags=(), **kw):
        t0 = time.perf_counter()
        try:
            return self.inner.submit(backend, circuits, shots, tags=tags, **kw)
        finally:
            self.submit_seconds += time.perf_counter() - t0

    def status(self, job_id):
        return self.inner.status(job_id)

    def result(self, job_id):
        return self.inner.result(job_id)


def star_public(n_neighbours: int = 3, seed: int = 0) -> PublicCalibration:
    """A small device: qubit 0 coupled to qubits 1..n_neighbours, plausible public values."""
    rng = np.random.default_rng(seed)
    n = n_neighbours + 1
    values: dict[str, float] = {}
    for q in range(n):
        t1 = float(rng.uniform(100e-6, 250e-6))
        values[pname("t1", q)] = t1
        values[pname("t2", q)] = float(rng.uniform(60e-6, 1.2 * t1))
        values[pname("e0", q)] = float(rng.uniform(0.005, 0.03))
        values[pname("e1", q)] = float(rng.uniform(0.005, 0.04))
        values[pname("sxerr", q)] = float(rng.uniform(1e-4, 6e-4))
    return PublicCalibration(
        backend="star", num_qubits=n, edges=[(0, j) for j in range(1, n)], timing=TIMING, stamp="star@0", values=values
    )


def star_patch(cal: PublicCalibration) -> Patch:
    return Patch(target=0, neighbours=list(range(1, cal.num_qubits)))


def star_truth(cal: PublicCalibration, rng: np.random.Generator, **fixed: float) -> dict[str, float]:
    """Public values plus random hidden parameters for the star patch; `fixed` overrides by name."""
    truth = dict(cal.values)
    truth[pname("delta", 0)] = float(rng.normal(0.0, TWO_PI * 15e3))
    truth[pname("eps", 0)] = float(rng.normal(0.0, 0.01))
    for j in range(1, cal.num_qubits):
        truth[pname("zz", 0, j)] = float(TWO_PI * 8e3 * math.exp(0.6 * rng.normal()))
        truth[pname("roc", 0, j)] = float(0.003 * math.exp(0.5 * rng.normal()))
    truth.update(fixed)
    return truth


def synthetic_observations(patch: Patch, cal: PublicCalibration, truth, shots: int, rng: np.random.Generator):
    """Enrollment observations of one patch sampled from the forward model at `truth`.

    Readout statistics are exclusive flip patterns of the same shots (`ReadoutProbe.reduce`), so
    they are drawn as cells of one multinomial; the statistics of the other families are single
    binomials.
    """
    out = []
    for fam in probes.all():
        for spec in fam.enrollment_specs(patch, "standard", cal):
            names = (*fam.strong_params(spec), *fam.weak_params(spec))
            preds = [float(p) for p in fam.predict(spec, {n: truth.get(n, 0.0) for n in names}, cal.timing)]
            if fam.name == "readout":
                rest = 1.0 - sum(preds)
                assert rest > 0.0, "readout cells are disjoint: their probabilities must add up to less than 1"
                ks = [int(k) for k in rng.multinomial(shots, [*preds, rest])[: len(preds)]]
            else:
                ks = [int(rng.binomial(shots, p)) for p in preds]
            out.append((spec, [Statistic(f"s{i}", k, shots) for i, k in enumerate(ks)]))
    return out


def zscores(params, truth, kinds=HIDDEN) -> dict[str, np.ndarray]:
    """(estimate - truth) / sd per kind."""
    out: dict[str, list[float]] = {}
    for p in params:
        if pkind(p.name) in kinds:
            out.setdefault(pkind(p.name), []).append((p.mean - truth[p.name]) / math.sqrt(p.var))
    return {k: np.array(v) for k, v in out.items()}


def summary(z: np.ndarray) -> str:
    return f"n={z.size:4d} mean={z.mean():+.3f} sd={z.std(ddof=1):.3f} cover95={np.mean(np.abs(z) < 1.96):.3f} max|z|={np.abs(z).max():.2f}"


def scramble_patch(plan, results, target: int, rng: np.random.Generator) -> list[CircuitResult]:
    """Replace the bits of the patch with target `target` by coin flips in every fit circuit."""
    out = []
    for cp, role, res in zip(plan.plans, plan.roles, results):
        where = [sl for spec, sl in zip(cp.specs, cp.spec_slices) if spec.target == target]
        if role != "fit" or not where:
            out.append(res)
            continue
        start, stop = where[0]
        width = len(cp.att_bits)
        counts: dict[str, int] = {}
        for bits, c in res.registers["att"].items():
            for _ in range(c):
                rnd = "".join(rng.choice(["0", "1"], size=stop - start))
                new = bits[: width - stop] + rnd + bits[width - start :]
                counts[new] = counts.get(new, 0) + 1
        out.append(CircuitResult(circuit_hash=res.circuit_hash, shots=res.shots, registers={"att": counts}))
    return out
