"""Enrollment (docs/PROTOCOL.md section 5): measure a device's hidden parameters and build a Fingerprint.

Per patch: Ramsey on 8 delays x 2 phases x (no neighbour + each neighbour), amplify at 5 values of
n, and 4 readout patterns. Circuit i carries enrollment spec i of every patch of one
conflict-free set, so the whole set costs as many circuits as its largest patch needs.

The fit frees the hidden parameters (delta, eps, zz) and the values that the public calibration
gets wrong on hardware: the target's T2 (public T2 is an echo time, Ramsey decay is faster) and
every patch qubit's e0 and e1 (published readout errors are hours old).

Enrollment runs the circuit set `repeats` times (default 2). The second run does three jobs:

* stability screen: a patch whose two fits disagree, or that does not fit, is dropped;
* `discrepancy[family]`: the extra standard deviation that makes the second run's residuals
  under the first run's fit have unit spread;
* honest error bars: the variance of each estimate includes the run-to-run difference.

Correlated readout (`roc`) is not enrolled. It was not measurable on any of 158 hardware pairs.
"""
from __future__ import annotations

import hashlib
import math
import time
from dataclasses import dataclass
from typing import Any, Optional, Sequence

import numpy as np
from scipy.optimize import least_squares

from qattest import probes
from .evidence import Group, evaluate_groups
from qattest.interfaces import DeviceProvider, Statistic
from qattest.model.params import TWO_PI, stability
from qattest.program import assemble, program_duration, split_counts
from qattest.topology import colour_classes, greedy_select, make_patches
from qattest.types import CircuitResult, CostEstimate, Fingerprint, ParamEstimate, Patch, ProbeSpec, PublicCalibration, pname

FAMILIES = ("ramsey", "amplify", "readout")
QUICK_PATCHES = 12
DEFAULT_SHOTS = 512
SKIP_LABEL_PREFIXES = ("dflip",)
# Stability screen
SCREEN_DELTA_HZ = 5e3  # two fits of delta may differ by this much (or 5 standard errors)
SCREEN_REDCHI = 5.0
# Fit window for the oscillating parameters
SEARCH_HZ = 150e3
BOUND_HZ = 300e3
DISCREPANCY_MAX = 0.2
BILLING_OVERHEAD = 1.2  # billed QPU seconds / shot-time estimate, measured on 8 Heron jobs


@dataclass(frozen=True)
class EnrollmentPlan:
    patches: list[Patch]
    layout: list[list[ProbeSpec]]  # specs carried by each circuit
    slices: list[list[tuple[int, int]]]  # bit range of each spec within register "att"
    circuits: list[Any]
    cost: CostEstimate


def select_patches(cal: PublicCalibration, profile: str = "standard") -> list[list[Patch]]:
    """Conflict-free patch sets for a profile.

    quick: 12 patches of the greedy set. standard: the greedy conflict-free set (one circuit set).
    full: every patch, split into colour classes (several circuit sets, several times the cost).
    """
    patches = make_patches(cal)
    if profile == "quick":
        return [greedy_select(patches, cal, QUICK_PATCHES)]
    if profile == "standard":
        return [greedy_select(patches, cal)]
    if profile == "full":
        return [c for c in colour_classes(patches, cal) if c]
    raise ValueError(f"unknown enrollment profile {profile!r}")


def plan_enrollment(cal: PublicCalibration, profile: str = "standard", shots: int = DEFAULT_SHOTS) -> EnrollmentPlan:
    layout: list[list[ProbeSpec]] = []
    slices: list[list[tuple[int, int]]] = []
    circuits: list[Any] = []
    all_patches: list[Patch] = []
    seconds = 0.0
    t = cal.timing
    for group in select_patches(cal, profile):
        per_patch = [[s for f in FAMILIES for s in probes.get(f).enrollment_specs(p, profile, cal)] for p in group]
        all_patches += group
        for i in range(max((len(s) for s in per_patch), default=0)):
            specs = [s[i] for s in per_patch if i < len(s)]
            progs = [probes.get(s.family).build(s, t) for s in specs]
            asm = assemble(progs, cal.num_qubits, t)
            layout.append(specs)
            slices.append([tuple(x) for x in asm.slices])
            circuits.append(asm.circuit)
            longest = max(program_duration(p, t) for p in progs)
            seconds += shots * (t.rep_delay + (longest + t.meas_dt) * t.dt)
    cost = CostEstimate(
        circuits=len(circuits), shots=shots, qpu_seconds=BILLING_OVERHEAD * seconds,
        note=f"one run of the circuit set; shot time {seconds:.1f} s times {BILLING_OVERHEAD} measured billing overhead",
    )
    return EnrollmentPlan(patches=all_patches, layout=layout, slices=slices, circuits=circuits, cost=cost)


# ------------------------------------------------------------------------------------- fit
def reduce_results(plan: EnrollmentPlan, results: Sequence[CircuitResult], creg: str = "att") -> dict[int, Group]:
    if len(results) != len(plan.layout):
        raise ValueError("results and plan have different numbers of circuits")
    groups: dict[int, Group] = {}
    for specs, sl, res in zip(plan.layout, plan.slices, results):
        counts = res.registers[creg]
        for spec, (a, b) in zip(specs, sl):
            stats = probes.get(spec.family).reduce(spec, split_counts(counts, a, b))
            groups.setdefault(spec.target, []).append((spec, stats))
    return groups


def _flatten(group: Group):
    idx, k, n, fam = [], [], [], []
    for gi, (spec, stats) in enumerate(group):
        for si, s in enumerate(stats):
            if s.label.startswith(SKIP_LABEL_PREFIXES):
                continue
            idx.append((gi, si)); k.append(s.k); n.append(s.n); fam.append(spec.family)
    return idx, np.array(k, float), np.array(n, float), fam


def _predict(group: Group, idx, params, timing) -> np.ndarray:
    cache: dict[int, list] = {}
    out = []
    for gi, si in idx:
        if gi not in cache:
            spec = group[gi][0]
            cache[gi] = probes.get(spec.family).predict(spec, params, timing)
        out.append(float(np.asarray(cache[gi][si])))
    return np.array(out)


def _std_resid(k, n, p, extra_var=0.0):
    pc = np.clip(p, 0.5 / n, 1 - 0.5 / n)
    return (k / n - p) / np.sqrt(pc * (1 - pc) / n + extra_var)


@dataclass
class PatchFit:
    patch: Patch
    names: list[str]
    values: np.ndarray
    se: np.ndarray
    chi2: float
    dof: int

    @property
    def redchi(self) -> float:
        return self.chi2 / max(1, self.dof)

    def get(self, name: str) -> tuple[float, float]:
        i = self.names.index(name)
        return float(self.values[i]), float(self.se[i])

    def as_params(self, public: dict[str, float]) -> dict[str, float]:
        out = _public_params(self.patch, public)
        out.update({n: float(v) for n, v in zip(self.names, self.values)})
        return out


def _public_params(patch: Patch, public: dict[str, float]) -> dict[str, float]:
    return {pname(k, q): public[pname(k, q)] for q in (patch.target, *patch.neighbours) for k in ("t1", "t2", "e0", "e1", "sxerr")}


def fit_patch(patch: Patch, group: Group, cal: PublicCalibration) -> PatchFit:
    """Least-squares fit of one patch. Grid search initialises the oscillating parameters."""
    timing = cal.timing
    t, nbrs = patch.target, list(patch.neighbours)
    qs = [t, *nbrs]
    fixed = _public_params(patch, cal.values)
    idx, k, n, _ = _flatten(group)
    w = TWO_PI
    names = [pname("delta", t), pname("eps", t)] + [pname("zz", t, j) for j in nbrs]
    lo = [-w * BOUND_HZ, -0.3] + [-w * BOUND_HZ] * len(nbrs)
    hi = [w * BOUND_HZ, 0.3] + [w * BOUND_HZ] * len(nbrs)
    scale = [w * 1e3, 1e-3] + [w * 1e3] * len(nbrs)
    names += [pname("t2", t)] + [pname("e0", q) for q in qs] + [pname("e1", q) for q in qs]
    lo += [1e-6] + [0.0] * (2 * len(qs))
    hi += [2 * fixed[pname("t1", t)]] + [0.3] * (2 * len(qs))
    scale += [1e-5] + [1e-3] * (2 * len(qs))
    lo_a, hi_a, sc = np.array(lo), np.array(hi), np.array(scale)

    x0 = {nm: 0.0 for nm in names}
    x0[pname("t2", t)] = min(fixed[pname("t2", t)], 2 * fixed[pname("t1", t)])
    for q in qs:
        x0[pname("e0", q)] = fixed[pname("e0", q)]
        x0[pname("e1", q)] = fixed[pname("e1", q)]

    grid = w * np.linspace(-SEARCH_HZ, SEARCH_HZ, 1201)

    def grid_best(excite, name):
        sub = [(s, st) for s, st in group if s.family == "ramsey" and s.settings.get("excite") == excite]
        if not sub:
            return 0.0
        cost = np.zeros(len(grid))
        base = dict(fixed); base.update(x0); base[name] = grid
        for spec, stats in sub:
            p = np.asarray(probes.get("ramsey").predict(spec, base, timing)[0])
            cost += _std_resid(stats[0].k, stats[0].n, p) ** 2
        return float(grid[int(np.argmin(cost))])

    x0[pname("delta", t)] = grid_best(None, pname("delta", t))
    for j in nbrs:
        x0[pname("zz", t, j)] = grid_best(j, pname("zz", t, j))

    def to_params(x):
        p = dict(fixed); p.update({nm: float(v) for nm, v in zip(names, x * sc)})
        return p

    def resid(x):
        return _std_resid(k, n, _predict(group, idx, to_params(x), timing))

    start = np.clip(np.array([x0[nm] for nm in names]) / sc, lo_a / sc, hi_a / sc)
    sol = least_squares(resid, start, bounds=(lo_a / sc, hi_a / sc))
    cov = np.linalg.pinv(sol.jac.T @ sol.jac)
    se = np.sqrt(np.clip(np.diag(cov), 0, None)) * sc
    return PatchFit(patch=patch, names=names, values=sol.x * sc, se=se, chi2=float(np.sum(sol.fun**2)), dof=len(k) - len(names))


# ------------------------------------------------------------------------------------- fingerprint
def _discrepancy(z2_by_family: dict[str, list[tuple[float, float]]]) -> dict[str, float]:
    """Per family: the extra sd that brings the median squared residual to the chi-square(1) median.

    Each entry is (residual in probability units, binomial variance). The median makes the
    estimate insensitive to the few statistics from unstable qubits.
    """
    target = 0.4549  # median of chi-square with 1 degree of freedom
    out = {}
    for fam, rows in z2_by_family.items():
        r = np.array([a for a, _ in rows]); v = np.array([b for _, b in rows])
        if len(r) < 8 or np.median(r**2 / v) <= target:
            out[fam] = 0.0
            continue
        lo, hi = 0.0, DISCREPANCY_MAX
        for _ in range(40):
            mid = 0.5 * (lo + hi)
            if np.median(r**2 / (v + mid**2)) > target:
                lo = mid
            else:
                hi = mid
        out[fam] = float(hi)
    return out


def _unstable(a: PatchFit, b: PatchFit) -> Optional[str]:
    if max(a.redchi, b.redchi) > SCREEN_REDCHI:
        return f"reduced chi-square {max(a.redchi, b.redchi):.1f}"
    name = pname("delta", a.patch.target)
    (va, sa), (vb, sb) = a.get(name), b.get(name)
    if abs(va - vb) > max(TWO_PI * SCREEN_DELTA_HZ, 5 * math.hypot(sa, sb)):
        return f"detuning moved {abs(va - vb) / TWO_PI / 1e3:.1f} kHz between runs"
    return None


def build_fingerprint(
    cal: PublicCalibration,
    plan: EnrollmentPlan,
    runs: Sequence[Sequence[CircuitResult]],
    *,
    provider: str,
    job_ids: Sequence[str] = (),
    created_at: Optional[float] = None,
    shots: int = DEFAULT_SHOTS,
) -> tuple[Fingerprint, dict[str, Any]]:
    """Fit every run and build an unsigned Fingerprint. Returns it with a report of dropped patches.

    With one run there is no stability screen and `discrepancy` is 0, which is only safe on a
    simulator. Real devices need two runs.
    """
    if not runs:
        raise ValueError("enrollment needs at least one run")
    created = time.time() if created_at is None else float(created_at)
    groups = [reduce_results(plan, r) for r in runs]
    fits = [{p.target: fit_patch(p, g[p.target], cal) for p in plan.patches} for g in groups]
    dropped: dict[int, str] = {}
    if len(runs) >= 2:
        for p in plan.patches:
            why = _unstable(fits[0][p.target], fits[1][p.target])
            if why:
                dropped[p.target] = why
    elif fits:
        for p in plan.patches:
            if fits[0][p.target].redchi > SCREEN_REDCHI:
                dropped[p.target] = f"reduced chi-square {fits[0][p.target].redchi:.1f}"
    kept = [p for p in plan.patches if p.target not in dropped]
    if not kept:
        raise ValueError("every patch failed the stability screen")

    params: list[ParamEstimate] = []
    by_kind: dict[str, list[float]] = {}
    for p in kept:
        fs = [f[p.target] for f in fits]
        for i, name in enumerate(fs[0].names):
            vals = np.array([f.values[i] for f in fs]); ses = np.array([f.se[i] for f in fs])
            mean = float(vals.mean())
            var = float(np.mean(ses**2) / len(fs))
            if len(fs) >= 2:
                var += float(np.var(vals, ddof=1) / len(fs))
            params.append(ParamEstimate(name=name, mean=mean, var=max(var, 1e-30), stability=stability(name)))
            by_kind.setdefault(name.split(":")[0], []).append(mean)
    population = {
        k: (float(np.mean(by_kind[k])), float(np.var(by_kind[k], ddof=1)) if len(by_kind[k]) > 1 else 0.0)
        for k in ("zz", "delta", "eps") if k in by_kind
    }

    discrepancy = {f: 0.0 for f in FAMILIES}
    if len(runs) >= 2:
        rows: dict[str, list[tuple[float, float]]] = {}
        for p in kept:
            g = groups[1][p.target]
            idx, k, n, fam = _flatten(g)
            pr = _predict(g, idx, fits[0][p.target].as_params(cal.values), cal.timing)
            pc = np.clip(pr, 0.5 / n, 1 - 0.5 / n)
            for r, v, f in zip(k / n - pr, pc * (1 - pc) / n, fam):
                rows.setdefault(f, []).append((float(r), float(v)))
        discrepancy.update(_discrepancy(rows))

    body = f"{cal.backend}|{cal.stamp}|{created:.3f}|{','.join(job_ids)}"
    fp = Fingerprint(
        enrollment_id=hashlib.sha256(body.encode()).hexdigest()[:24],
        backend=cal.backend,
        provider=provider,
        created_at=created,
        calibration_stamp=cal.stamp,
        num_qubits=cal.num_qubits,
        patches=kept,
        params=params,
        population=population,
        discrepancy=discrepancy,
        attestability_db=0.0,
        public=cal,
        job_ids=list(job_ids),
        shots_total=int(shots * len(plan.circuits) * len(runs)),
    )
    report = {
        "patches_measured": len(plan.patches),
        "patches_kept": len(kept),
        "dropped": {str(t): why for t, why in dropped.items()},
        "median_redchi": float(np.median([f.redchi for f in fits[0].values()])),
        "discrepancy": discrepancy,
    }
    if len(runs) >= 2:
        # Held-out self-attestation: the last run scored under the fingerprint.
        held = {t: g for t, g in groups[-1].items() if t not in dropped}
        ev, det = evaluate_groups(fp, held)
        report["self_check"] = {"min_db": ev.min_db, "gof_pvalue": ev.gof_pvalue, "junk_groups": det["junk_groups"]}
    return fp, report


def with_attestability(fp: Fingerprint, *, shots: int = DEFAULT_SHOTS, seed: bytes = b"attestability") -> Fingerprint:
    """Fill `attestability_db`: expected identity evidence of a default attestation right now."""
    from qattest.challenge import derive_challenge
    from .evidence import expected_db

    nonce = hashlib.sha256(seed + fp.enrollment_id.encode()).digest()
    ch, _ = derive_challenge(fp, nonce=nonce, issued_at=fp.created_at, ttl=1.0, shots=shots)
    return fp.model_copy(update={"attestability_db": expected_db(fp, ch, age_s=0.0)})


def enroll(
    provider: DeviceProvider,
    backend: str,
    *,
    profile: str = "standard",
    shots: int = DEFAULT_SHOTS,
    repeats: int = 2,
    poll_s: float = 10.0,
    timeout_s: float = 3600.0,
) -> tuple[Fingerprint, dict[str, Any]]:
    """Run an enrollment end to end. Costs `repeats` times `plan_enrollment(...).cost.qpu_seconds`."""
    cal = provider.public_calibration(backend)
    plan = plan_enrollment(cal, profile, shots)
    handles = [provider.submit(backend, plan.circuits, shots, tags=("qattest", "enroll")) for _ in range(repeats)]
    runs = []
    for h in handles:
        deadline = time.time() + timeout_s
        st = provider.status(h.job_id)
        while st.status not in ("DONE", "ERROR", "CANCELLED") and time.time() < deadline:
            time.sleep(poll_s)
            st = provider.status(h.job_id)
        if st.status != "DONE":
            raise RuntimeError(f"enrollment job {h.job_id} ended with status {st.status}")
        runs.append(provider.result(h.job_id))
    fp, report = build_fingerprint(cal, plan, runs, provider=provider.provider_name, job_ids=[h.job_id for h in handles], shots=shots)
    return with_attestability(fp, shots=shots), report
