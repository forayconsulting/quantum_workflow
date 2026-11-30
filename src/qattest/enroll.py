"""Enrollment: measure a device's hidden parameters and build an unsigned fingerprint
(docs/PROTOCOL.md section 5).

Pipeline
--------
`plan_enrollment`  builds the circuits: per patch the enrollment specs of every registered probe
                   family (ramsey: 8 delays x 2 phases x (no neighbour + each neighbour); amplify:
                   5 values of n; readout: 4 patterns), packed so that conflict-free patches share
                   circuits, followed by held-out circuits with settings drawn like a challenge.
`fit_enrollment`   fits every patch, combines estimates of parameters seen by several patches,
                   estimates the population, calibrates `discrepancy` on the held-out circuits and
                   computes `attestability_db`.
`enroll`           public calibration -> plan -> submit -> wait -> fit -> unsigned `Fingerprint`.

Units: zz and delta in rad/s, eps in rad, t1/t2 in seconds, e0/e1/roc probabilities, times in
seconds unless a name ends in `_dt`. Frequencies quoted in Hz are (rad/s) / 2 pi.

Fit of one patch
----------------
Free parameters: `delta:t`, `eps:t`, `zz:t-j` and `roc:t-j` for every neighbour j, `e0`/`e1` of
every patch qubit, and `t1:t`, `t2:t` of the target with a Gaussian prior centred on the public
value (relative sd `PUBLIC_PRIOR_REL_SD`). Everything else a prediction needs (neighbours' T1, T2
and sx error, the target's sx error) is fixed at the public value; hidden parameters that are not
fitted in this patch (the neighbours' eps) are fixed at 0.

1. Initialisation by least-squares periodogram: for eps, delta and each zz in turn the chi-square
   of the probes that have the parameter as a strong parameter is evaluated with the family's own
   `predict` on a grid over the whole prior range and the best local minima are kept. The grid
   covers |delta|, |zz| <= 2 pi * `FREQ_MAX_HZ` and |eps| <= `EPS_MAX`.
2. Refinement with `scipy.optimize.least_squares` (trust-region reflective, bounds = prior range)
   on Pearson residuals with weights re-evaluated at the solution a few times (iteratively
   reweighted least squares; its fixed point is the binomial maximum-likelihood estimate).
3. Covariance (J^T W J + prior precision)^-1 with J = d p / d theta at the solution and
   W = 1 / (p' (1 - p') / n), p' = (n p + 1) / (n + 2). The add-one smoothing only matters for
   rare events (double flips with a handful of counts), where the plain Wald variance evaluated
   at a low estimate is too small. Statistics of one probe that come from the same shots are
   treated as independent binomials. For readout the statistics are disjoint cells of one
   multinomial over flip patterns ("flip:q": q is the only flipped qubit of the patch,
   "dflip:t-j": exactly t and j flipped), so the neglected covariance -n p_i p_j is second
   order in the cell probabilities. Model error is not included: at shot
   counts where it exceeds the binomial error (measured: 5e4 shots) the variances are too small.
4. Goodness of fit: Pearson chi-square with a small model-error allowance. If it fails, the next
   periodogram candidates are tried. A patch is dropped and reported when its best fit still
   fails, its covariance is not positive, a frequency sits on the prior bound, delta / zz / eps
   is left unconstrained, or the measured readout error (e0 + e1) / 2 of one of its qubits exceeds
   `READOUT_ERROR_DROP` (twice the public exclusion threshold; a readout that is a coin flip
   "explains" any data).

Unambiguous frequency range
---------------------------
Ramsey delays are multiples of 16 dt, so a frequency f and f + 1 / (16 dt * g) give identical
data (g = gcd of the delays in units of 16 dt; 15.6 MHz for dt = 4 ns and the default grid).
Long before that, the 8-point non-uniform grid has near-aliases (sidelobes of its spectral
window). `spectral_window` reports the largest sidelobe for frequency differences up to
2 * FREQ_MAX_HZ, the largest difference between two candidates inside the prior range: 0.52 for
the default grid at dt = 4 ns. The prior range |f| <= FREQ_MAX_HZ = 500 kHz is enforced as hard
bounds; a device outside it is not enrolled correctly (its patches are dropped as "on the prior
bound" or fitted to an alias). `plan_enrollment` refuses a delay grid whose sidelobe exceeds
`SIDELOBE_MAX`.

What "measured t1/t2" means here
--------------------------------
The probes constrain T2 of a target through the Ramsey contrast (weakly: delays reach 20 us) and
hardly constrain T1. Both are reported as the posterior of the public value used as a prior; for
t1 this is essentially the prior. e0/e1 are measured directly by the readout probe.

This module must not import `qattest.sim` or `qattest.providers.sim`.
"""
from __future__ import annotations

import hashlib
import inspect
import math
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from scipy.optimize import brentq, least_squares
from scipy.stats import chi2 as _chi2

from . import challenge as _challenge
from . import cost as _cost
from . import evidence as _evidence
from . import probes, topology
from .canonical import circuit_hash, object_hash
from .drbg import Drbg
from .interfaces import DeviceProvider, ProbeFamily, Statistic
from .model.params import default_population, stability
from .program import assemble, split_counts
from .types import (
    HIDDEN_KINDS,
    CircuitPlan,
    CircuitResult,
    CostEstimate,
    Fingerprint,
    ParamEstimate,
    Patch,
    ProbeSpec,
    PublicCalibration,
    pkind,
    pname,
)

TWO_PI = 2.0 * math.pi

PROFILES = ("quick", "wide", "standard")
QUICK_PATCHES = 12
HOLDOUT_CIRCUITS = {"quick": 12, "wide": 6, "standard": 6}  # held-out circuits per group of patches
DEFAULT_SHOTS = 1024

FREQ_MAX_HZ = 500e3  # prior range of |delta| / 2 pi and |zz| / 2 pi
EPS_MAX = 0.2  # rad, prior range of |eps|
ROC_MAX = 0.25
READOUT_MAX = 0.5
SIDELOBE_MAX = 0.8  # largest tolerated spectral-window sidelobe inside the prior range
PUBLIC_PRIOR_REL_SD = 0.15 * math.sqrt(2.0)  # same as the stationary fluctuating-class drift

# Step of the periodogram grids and unit of the internal (scaled) fit variables, per kind.
_SCALE = {"delta": 1e4, "zz": 1e4, "eps": 1e-2, "roc": 1e-3, "e0": 1e-2, "e1": 1e-2}
_GRID_STEP = {"delta": TWO_PI * 1e3, "zz": TWO_PI * 1e3, "eps": 5e-4}
_SCAN_ORDER = ("eps", "delta", "zz")
N_CANDIDATES = 3
IRLS_ROUNDS = 6
FIT_PVALUE_MIN = 1e-6  # a patch fit with a smaller chi-square p-value is rejected
FIT_MODEL_SD = 2e-3  # model-error allowance (probability) in the goodness-of-fit test only
BOUND_MARGIN = 0.01  # a frequency within this fraction of the prior bound counts as "on the bound"
UNCONSTRAINED_FRACTION = 0.1  # sd of delta / zz / eps above this fraction of the prior half-range: no information
READOUT_ERROR_DROP = 2.0 * topology.READOUT_ERROR_MAX  # measured (e0 + e1) / 2 above this drops the patch

DISCREPANCY_FLOOR = 1e-3  # held-out data at ~1e3 shots cannot resolve a smaller model error
DISCREPANCY_MIN_STATS = 10
DISCREPANCY_DEFAULT = 2e-3  # used for a family with fewer held-out statistics than that
ATTEST_SHOTS = 512  # the default attestation of PROTOCOL.md section 6
SELF_ATTESTATION_JUMP_RATIO = 25.0  # median squared residual over variance above which a target is left out
ATTEST_CIRCUITS = 4
ATTEST_PATCHES = 10


class EnrollmentError(RuntimeError):
    """Enrollment could not produce a fingerprint."""


# --- plan ----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class EnrollmentPlan:
    """Circuits of one enrollment, in submission order.

    `plans[i]` describes `circuits[i]` (specs, bit layout, hash); `roles[i]` is "fit" or
    "holdout". `cost` is the estimate for all circuits at `shots` shots as ONE job; `enroll`
    may split the circuits over several jobs, each of which adds its own fixed overhead.
    `notes` records the Ramsey delay grid, the prior frequency range and the spectral-window
    sidelobe (see the module docstring).
    """

    profile: str
    shots: int
    patches: list[Patch]
    circuits: list[Any]
    plans: list[CircuitPlan]
    roles: list[str]
    cost: CostEstimate
    notes: dict[str, Any] = field(default_factory=dict)

    @property
    def specs(self) -> list[ProbeSpec]:
        """Every probe spec of the plan (fit and held-out), in circuit order."""
        return [s for p in self.plans for s in p.specs]


def spectral_window(taus_s: Sequence[float], f_max_hz: float, n_grid: int = 20001) -> dict[str, float]:
    """Sidelobes of the sampling pattern `taus_s` (seconds) for frequency differences <= f_max_hz.

    W(f) = |mean_k exp(2 pi i f tau_k)| is 1 at f = 0 and at every exact alias. Returns the largest
    value of W beyond the main lobe (`sidelobe`), where it occurs (`sidelobe_hz`) and the main-lobe
    half width used (`mainlobe_hz` = 1 / (max tau - min tau)).
    """
    taus = np.asarray(sorted({float(t) for t in taus_s}))
    if taus.size < 2:
        return {"sidelobe": 1.0, "sidelobe_hz": 0.0, "mainlobe_hz": math.inf}
    main = 1.0 / (taus[-1] - taus[0])
    if f_max_hz <= main:
        return {"sidelobe": 0.0, "sidelobe_hz": 0.0, "mainlobe_hz": main}
    f = np.linspace(main, f_max_hz, n_grid)
    w = np.abs(np.exp(TWO_PI * 1j * f[:, None] * taus[None, :]).mean(axis=1))
    i = int(np.argmax(w))
    return {"sidelobe": float(w[i]), "sidelobe_hz": float(f[i]), "mainlobe_hz": float(main)}


def _families() -> dict[str, ProbeFamily]:
    return {f.name: f for f in probes.all()}


def _groups(public: PublicCalibration, profile: str) -> list[list[Patch]]:
    patches = topology.make_patches(public)
    if profile == "quick":
        chosen = topology.greedy_select(patches, public, QUICK_PATCHES)
        return [chosen] if chosen else []
    if profile == "wide":
        # One conflict-free set of as many patches as fit (about 36 on a 156-qubit Heron). It costs
        # the same number of circuits as "quick", and every patch fits in one 4-circuit paired
        # challenge. "standard" enrolls about 4 times as many patches for about 7 times the cost.
        chosen = topology.greedy_select(patches, public)
        return [chosen] if chosen else []
    if profile == "standard":
        return topology.colour_classes(patches, public)
    raise ValueError(f"unknown enrollment profile {profile!r}; expected one of {PROFILES}")


def _holdout_spec(patch: Patch, drbg: Drbg, public: PublicCalibration, weighted) -> ProbeSpec:
    total = sum(w for _, w in weighted)
    r = drbg.child("family").randbelow(total)
    for fam, w in weighted:
        if r < w:
            return fam.sample(patch, drbg.child(fam.name), public)
        r -= w
    raise AssertionError("unreachable")


def _plan_circuit(specs: list[ProbeSpec], public: PublicCalibration, fams: Mapping[str, ProbeFamily]):
    asm = assemble([fams[s.family].build(s, public.timing) for s in specs], public.num_qubits, public.timing)
    plan = CircuitPlan(
        circuit_hash=circuit_hash(asm.circuit),
        kind="probe",
        specs=specs,
        att_bits=list(asm.att_bits),
        spec_slices=[(int(a), int(b)) for a, b in asm.slices],
    )
    return plan, asm.circuit


def plan_enrollment(
    public: PublicCalibration,
    profile: str = "standard",
    *,
    shots: int = DEFAULT_SHOTS,
    holdout_circuits: int | None = None,
) -> EnrollmentPlan:
    """Circuits, specs and cost of an enrollment.

    `quick`: about 12 mutually conflict-free patches (first fit by ascending target), one group.
    `wide`: every patch of one greedy conflict-free set, one group. Same circuit count as `quick`.
    `standard`: every patch, grouped into conflict-free colour classes.
    Circuit k of a group carries the k-th enrollment spec of each of its patches; after those come
    `holdout_circuits` circuits per group (default `HOLDOUT_CIRCUITS[profile]`) in which every
    patch gets a probe drawn like a challenge probe from a stream that depends only on the public
    calibration (enrollment is not a challenge; the settings need not be secret).
    """
    if shots <= 0:
        raise ValueError("shots must be positive")
    groups = _groups(public, profile)
    if not groups:
        raise EnrollmentError("the public calibration has no usable patch")
    n_hold = HOLDOUT_CIRCUITS[profile] if holdout_circuits is None else int(holdout_circuits)
    if n_hold < 0:
        raise ValueError("holdout_circuits must be >= 0")
    fams = _families()
    weighted = _challenge.family_weights("default")
    root = Drbg(hashlib.sha256(f"{public.backend}|{public.stamp}".encode()).digest(), "qattest-enroll-holdout/1")

    circuits, plans, roles = [], [], []
    taus_dt: set[int] = set()
    for g, group in enumerate(groups):
        per_patch = [[s for f in fams.values() for s in f.enrollment_specs(p, profile, public)] for p in group]
        for specs in per_patch:
            taus_dt.update(int(s.settings["tau_dt"]) for s in specs if "tau_dt" in s.settings)
        for k in range(max(len(s) for s in per_patch)):
            plan, qc = _plan_circuit([s[k] for s in per_patch if k < len(s)], public, fams)
            circuits.append(qc)
            plans.append(plan)
            roles.append("fit")
        for h in range(n_hold):
            specs = [_holdout_spec(p, root.child(f"{g}/{h}/{p.target}"), public, weighted) for p in group]
            plan, qc = _plan_circuit(specs, public, fams)
            circuits.append(qc)
            plans.append(plan)
            roles.append("holdout")

    taus_s = sorted(t * public.timing.dt for t in taus_dt)
    window = spectral_window(taus_s, 2.0 * FREQ_MAX_HZ)
    if taus_s and window["sidelobe"] > SIDELOBE_MAX:
        raise EnrollmentError(
            f"Ramsey delay grid is ambiguous inside the prior range: spectral-window sidelobe "
            f"{window['sidelobe']:.2f} at {window['sidelobe_hz'] / 1e3:.0f} kHz"
        )
    notes = {
        "groups": len(groups),
        "ramsey_taus_s": taus_s,
        "freq_max_hz": FREQ_MAX_HZ,
        "spectral_window": window,
        "fit_circuits": roles.count("fit"),
        "holdout_circuits": roles.count("holdout"),
    }
    return EnrollmentPlan(
        profile=profile,
        shots=int(shots),
        patches=sorted((p for g in groups for p in g), key=lambda p: p.target),
        circuits=circuits,
        plans=plans,
        roles=roles,
        cost=_cost.estimate_cost_for_circuits(circuits, int(shots), public.timing),
        notes=notes,
    )


# --- one patch -----------------------------------------------------------------------------------

Observation = tuple[ProbeSpec, list[Statistic]]


@dataclass
class PatchFit:
    """Result of fitting one patch. `mean`/`cov` are in parameter units, ordered like `names`.

    `chi2` is the Pearson chi-square of the data rows (with the `FIT_MODEL_SD` allowance) plus the
    prior rows, `dof` its degrees of freedom. `attempts` counts least-squares runs from different
    periodogram candidates. When `ok` is False, `reason` says why the patch was dropped.
    """

    target: int
    ok: bool
    reason: str = ""
    names: list[str] = field(default_factory=list)
    mean: np.ndarray = field(default_factory=lambda: np.zeros(0))
    cov: np.ndarray = field(default_factory=lambda: np.zeros((0, 0)))
    chi2: float = math.nan
    dof: int = 0
    pvalue: float = math.nan
    attempts: int = 0

    def sd(self, name: str) -> float:
        i = self.names.index(name)
        return float(math.sqrt(self.cov[i, i]))


def _bounds(name: str) -> tuple[float, float]:
    kind = pkind(name)
    if kind in ("delta", "zz"):
        return -TWO_PI * FREQ_MAX_HZ, TWO_PI * FREQ_MAX_HZ
    if kind == "eps":
        return -EPS_MAX, EPS_MAX
    if kind == "roc":
        return 0.0, ROC_MAX
    if kind in ("e0", "e1"):
        return 0.0, READOUT_MAX
    raise KeyError(name)


class _PatchModel:
    """Predictions of all probes of one patch as a function of the patch's free parameters."""

    def __init__(self, patch: Patch, obs: Sequence[Observation], public: PublicCalibration, fams: Mapping[str, ProbeFamily]):
        self.patch, self.public, self.fams = patch, public, fams
        self.obs = list(obs)
        self.timing = public.timing
        t = patch.target
        qubits = topology.patch_qubits(patch)
        strong = dict.fromkeys(n for spec, _ in self.obs for n in fams[spec.family].strong_params(spec))
        needed = dict.fromkeys(
            n for spec, _ in self.obs for n in (*fams[spec.family].strong_params(spec), *fams[spec.family].weak_params(spec))
        )
        self.hidden = [n for n in strong if pkind(n) in HIDDEN_KINDS]
        readout = [pname(k, q) for q in qubits for k in ("e0", "e1") if pname(k, q) in needed]
        self.prior_names = [n for n in (pname("t1", t), pname("t2", t)) if n in needed]
        self.names = [*self.hidden, *readout, *self.prior_names]
        # Everything else is fixed: public values, and 0 for hidden parameters not fitted here.
        self.fixed = {n: float(public.values[n]) for n in needed if n not in self.names and n in public.values}
        scales: list[float] = []
        los: list[float] = []
        his: list[float] = []
        self.start: list[float] = []
        for n in self.names:
            if n in self.prior_names:
                v = float(public.values[n])
                scales.append(v)
                los.append(0.2 * v)
                his.append(5.0 * v)
                self.start.append(v)
            else:
                lo, hi = _bounds(n)
                scales.append(_SCALE[pkind(n)])
                los.append(lo)
                his.append(hi)
                self.start.append(float(public.values[n]) if n in public.values else 0.0)
        self.scale, self.lo, self.hi = (np.asarray(v, dtype=float) for v in (scales, los, his))
        self.prior_idx = np.array([self.names.index(n) for n in self.prior_names], dtype=int)
        self.prior_mean = np.array([float(public.values[n]) for n in self.prior_names])
        self.prior_sd = PUBLIC_PRIOR_REL_SD * self.prior_mean
        self.k = np.array([s.k for _, stats in self.obs for s in stats], dtype=float)
        self.n = np.array([s.n for _, stats in self.obs for s in stats], dtype=float)
        self.row_spec = np.array([i for i, (_, stats) in enumerate(self.obs) for _ in stats], dtype=int)
        self._cache: tuple[bytes, np.ndarray, np.ndarray] | None = None

    def predict(self, values: Mapping[str, Any], subset: Sequence[int] | None = None) -> np.ndarray:
        """Probabilities, shape (statistics of the chosen probes, *broadcast shape of values)."""
        params = {**self.fixed, **values}
        rows = []
        for i in range(len(self.obs)) if subset is None else subset:
            spec = self.obs[i][0]
            rows.extend(self.fams[spec.family].predict(spec, params, self.timing))
        shape = np.broadcast_shapes(*(np.shape(r) for r in rows))
        return np.stack([np.broadcast_to(np.asarray(r, dtype=float), shape) for r in rows])

    def p_and_jac(self, theta: np.ndarray, rel_step: float = 1e-3) -> tuple[np.ndarray, np.ndarray]:
        """(p, dp/dtheta) at `theta` (parameter units) by central differences in one broadcast."""
        key = theta.tobytes()
        if self._cache is not None and self._cache[0] == key:
            return self._cache[1], self._cache[2]
        m = len(self.names)
        h = rel_step * self.scale
        pts = np.repeat(theta[None, :], 1 + 2 * m, axis=0)
        for i in range(m):
            pts[1 + 2 * i, i] += h[i]
            pts[2 + 2 * i, i] -= h[i]
        out = self.predict({n: pts[:, i] for i, n in enumerate(self.names)})
        p = out[:, 0]
        jac = (out[:, 1::2] - out[:, 2::2]) / (2.0 * h[None, :])
        self._cache = (key, p, jac)
        return p, jac

    def binomial_var(self, p: np.ndarray) -> np.ndarray:
        """p (1 - p) / n with p kept at least half a count away from 0 and 1."""
        half = 0.5 / self.n if p.ndim == 1 else (0.5 / self.n).reshape((-1,) + (1,) * (p.ndim - 1))
        n = self.n if p.ndim == 1 else self.n.reshape((-1,) + (1,) * (p.ndim - 1))
        q = np.clip(p, half, 1.0 - half)
        return q * (1.0 - q) / n

    # --- periodogram initialisation --------------------------------------------------------
    def scan(self, name: str, values: Mapping[str, float], known: Sequence[str] = ()) -> list[float]:
        """Best local minima (at most N_CANDIDATES, best first) of the chi-square over a grid
        covering the prior range of `name`. Only probes that have `name` as a strong parameter
        and no other strong parameter outside `known` are used (so the detuning comes from the
        Ramsey probes without an excited neighbour, and each ZZ from its own probes given it)."""
        ok = {name, *known}
        subset = [
            i
            for i, (spec, _) in enumerate(self.obs)
            if name in (strong := self.fams[spec.family].strong_params(spec)) and set(strong) <= ok
        ]
        if not subset:
            return [float(values.get(name, 0.0))]
        lo, hi = _bounds(name)
        grid = np.linspace(lo, hi, round((hi - lo) / _GRID_STEP[pkind(name)]) + 1)
        rows = np.isin(self.row_spec, subset)
        p = self.predict({**values, name: grid}, subset)
        k, n = self.k[rows, None], self.n[rows, None]
        q = np.clip(p, 0.5 / n, 1.0 - 0.5 / n)
        chi = (((k / n - p) ** 2) / (q * (1.0 - q) / n)).sum(axis=0)
        inner = np.flatnonzero((chi[1:-1] <= chi[:-2]) & (chi[1:-1] <= chi[2:])) + 1
        cand = sorted({0, len(grid) - 1, *inner.tolist()}, key=lambda i: chi[i])
        return [float(grid[i]) for i in cand[:N_CANDIDATES]]

    # --- refinement ------------------------------------------------------------------------
    def _rows(self, theta: np.ndarray, weights: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        p, jac = self.p_and_jac(theta)
        res = [(p - self.k / self.n) * weights]
        jrows = [jac * weights[:, None]]
        if self.prior_idx.size:
            res.append((theta[self.prior_idx] - self.prior_mean) / self.prior_sd)
            pj = np.zeros((self.prior_idx.size, len(self.names)))
            pj[np.arange(self.prior_idx.size), self.prior_idx] = 1.0 / self.prior_sd
            jrows.append(pj)
        return np.concatenate(res), np.vstack(jrows)

    def refine(self, start: Mapping[str, float]) -> PatchFit:
        """Iteratively reweighted least squares from `start`; never raises for a bad fit."""
        fit = PatchFit(target=self.patch.target, ok=False, names=list(self.names))
        theta = np.clip(np.array([float(start[n]) for n in self.names]), self.lo, self.hi)
        s = self.scale
        try:
            for _ in range(IRLS_ROUNDS):
                p, _ = self.p_and_jac(theta)
                w = 1.0 / np.sqrt(self.binomial_var(p))
                sol = least_squares(
                    lambda u: self._rows(u * s, w)[0],
                    theta / s,
                    jac=lambda u: self._rows(u * s, w)[1] * s[None, :],
                    bounds=(self.lo / s, self.hi / s),
                    method="trf",
                    x_scale=1.0,
                    max_nfev=60,
                )
                step = np.max(np.abs(sol.x - theta / s))
                theta = sol.x * s
                if step < 1e-4:
                    break
            p, jac = self.p_and_jac(theta)
            var = self.binomial_var(p)
            info = jac.T @ (jac / self.binomial_var((self.n * p + 1.0) / (self.n + 2.0))[:, None])
            if self.prior_idx.size:
                info[self.prior_idx, self.prior_idx] += 1.0 / self.prior_sd**2
            d = np.sqrt(np.diag(info))
            if not (np.all(np.isfinite(info)) and np.all(d > 0)):
                fit.reason = "a parameter is not constrained by the data"
                return fit
            corr = info / np.outer(d, d)
            if np.linalg.cond(corr) > 1e10:
                fit.reason = "information matrix is singular"
                return fit
            cov = np.linalg.inv(corr) / np.outer(d, d)
        except (ValueError, FloatingPointError, np.linalg.LinAlgError) as exc:
            fit.reason = f"least squares failed: {exc}"
            return fit
        fit.mean, fit.cov = theta, cov
        if not (np.all(np.isfinite(theta)) and np.all(np.isfinite(cov)) and np.all(np.diag(cov) > 0)):
            fit.reason = "non-finite or non-positive covariance"
            return fit
        gof = float(np.sum((p - self.k / self.n) ** 2 / (var + FIT_MODEL_SD**2)))
        if self.prior_idx.size:
            gof += float(np.sum(((theta[self.prior_idx] - self.prior_mean) / self.prior_sd) ** 2))
        at_bound = int(np.sum((theta <= self.lo) | (theta >= self.hi)))
        fit.chi2 = gof
        fit.dof = max(1, self.k.size + self.prior_idx.size - len(self.names) + at_bound)
        fit.pvalue = float(_chi2.sf(gof, fit.dof))
        sd = np.sqrt(np.diag(cov))
        for i, n in enumerate(self.names):
            kind = pkind(n)
            if kind in ("delta", "zz", "eps") and abs(theta[i]) >= (1.0 - BOUND_MARGIN) * self.hi[i]:
                fit.reason = f"{n} is on the prior bound"
                return fit
            if kind in ("delta", "zz", "eps") and sd[i] > UNCONSTRAINED_FRACTION * self.hi[i]:
                fit.reason = f"{n} is not constrained by the data (sd {sd[i]:.3g})"
                return fit
            if kind == "e0":
                q = int(n.split(":")[1])
                err = 0.5 * (theta[i] + theta[self.names.index(pname("e1", q))]) if pname("e1", q) in self.names else theta[i]
                if err > READOUT_ERROR_DROP:
                    fit.reason = f"measured readout error of qubit {q} is {err:.2f}"
                    return fit
        if fit.pvalue < FIT_PVALUE_MIN:
            fit.reason = f"bad residuals: chi2 = {gof:.1f} for {fit.dof} degrees of freedom"
            return fit
        fit.ok = True
        return fit

    def fit(self) -> PatchFit:
        """Periodogram initialisation, refinement, and retries from other candidates."""
        base = dict(zip(self.names, self.start))
        order = sorted((n for n in self.hidden if pkind(n) in _SCAN_ORDER), key=lambda n: _SCAN_ORDER.index(pkind(n)))
        first = [n for n in order if pkind(n) != "zz"]
        zz = [n for n in order if pkind(n) == "zz"]

        def initialise(overrides: Mapping[str, float]) -> tuple[dict[str, float], dict[str, list[float]]]:
            values: dict[str, float] = dict(base)
            cands: dict[str, list[float]] = {}
            for n in first:
                cands[n] = self.scan(n, values, list(cands))
                values[n] = overrides.get(n, cands[n][0])
            for n in zz:
                cands[n] = self.scan(n, values, first)
                values[n] = overrides.get(n, cands[n][0])
            return values, cands

        values, cands = initialise({})
        best = self.refine(values)
        attempts = 1
        if not best.ok:
            # Other candidates: one parameter at a time, later scans redone given the override.
            for n in [*first, *zz]:
                for alt in cands[n][1:]:
                    trial = self.refine(initialise({n: alt})[0])
                    attempts += 1
                    if (trial.ok, -trial.chi2 if math.isfinite(trial.chi2) else -math.inf) > (
                        best.ok,
                        -best.chi2 if math.isfinite(best.chi2) else -math.inf,
                    ):
                        best = trial
                if best.ok:
                    break
        best.attempts = attempts
        return best


def fit_patch(
    patch: Patch,
    observations: Sequence[Observation],
    public: PublicCalibration,
    families: Mapping[str, ProbeFamily] | None = None,
) -> PatchFit:
    """Fit one patch from its enrollment observations (spec, statistics). See the module docstring."""
    obs = [(spec, list(stats)) for spec, stats in observations if any(s.n > 0 for s in stats)]
    if not obs:
        return PatchFit(target=patch.target, ok=False, reason="no data")
    return _PatchModel(patch, obs, public, families or _families()).fit()


# --- whole enrollment ----------------------------------------------------------------------------


@dataclass
class EnrollmentFit:
    """Everything `fit_enrollment` derives; the first five fields go into the fingerprint.

    `dropped` maps the target of every dropped patch to the reason. `patch_fits` keeps every
    per-patch result (including covariances). `diagnostics` holds, per family, the held-out
    statistics count, chi-square per statistic at zero discrepancy and the unfloored discrepancy,
    plus the fallbacks that were used (population presets, default discrepancy).
    """

    patches: list[Patch]
    params: list[ParamEstimate]
    population: dict[str, tuple[float, float]]
    discrepancy: dict[str, float]
    attestability_db: float
    dropped: dict[int, str] = field(default_factory=dict)
    patch_fits: list[PatchFit] = field(default_factory=list)
    shots_total: int = 0
    diagnostics: dict[str, Any] = field(default_factory=dict)

    def param_map(self) -> dict[str, ParamEstimate]:
        return {p.name: p for p in self.params}


def _observations(plan: EnrollmentPlan, results: Sequence[CircuitResult], fams: Mapping[str, ProbeFamily]):
    """(role, spec, statistics) for every probe of the plan.

    Refuses (EnrollmentError) a result whose circuit hash differs from the plan's, that has no
    'att' register, whose shot count differs from `plan.shots`, whose count keys are not bit
    strings of the planned width, or whose counts are not non-negative integers adding up to the
    shot count.
    """
    if len(results) != len(plan.plans):
        raise EnrollmentError(f"expected {len(plan.plans)} circuit results, got {len(results)}")
    out = []
    for i, (cp, role, res) in enumerate(zip(plan.plans, plan.roles, results)):
        if res.circuit_hash != cp.circuit_hash:
            raise EnrollmentError(f"result {i} belongs to a different circuit (hash mismatch)")
        if "att" not in res.registers:
            raise EnrollmentError(f"result {i} has no register 'att'")
        if res.shots != plan.shots:
            raise EnrollmentError(f"result {i} has {res.shots} shots, the plan has {plan.shots}")
        counts = res.registers["att"]
        width = len(cp.att_bits)
        for b, c in counts.items():
            bits = b.replace(" ", "") if isinstance(b, str) else ""
            if len(bits) != width or bits.strip("01"):
                raise EnrollmentError(f"result {i}: count key {b!r} is not a string of {width} bits")
            if isinstance(c, bool) or not isinstance(c, (int, np.integer)) or c < 0:
                raise EnrollmentError(f"result {i}: count {c!r} of {b!r} is not a non-negative integer")
        if sum(int(c) for c in counts.values()) != res.shots:
            raise EnrollmentError(f"result {i}: counts do not add up to {res.shots} shots")
        for spec, (start, stop) in zip(cp.specs, cp.spec_slices):
            out.append((role, spec, list(fams[spec.family].reduce(spec, split_counts(counts, start, stop)))))
    return out


def _combine(estimates: Sequence[tuple[float, float]]) -> tuple[float, float]:
    """Inverse-variance weighted mean of independent estimates (mean, var)."""
    w = np.array([1.0 / v for _, v in estimates])
    m = np.array([m for m, _ in estimates])
    return float(np.sum(w * m) / np.sum(w)), float(1.0 / np.sum(w))


def estimate_population(means: Sequence[float], variances: Sequence[float]) -> tuple[float, float]:
    """Empirical-Bayes (method of moments) population (mean, var) from noisy estimates.

    mean = plain average; var = sample variance of the estimates minus their mean estimation
    variance, floored at mean estimation variance * sqrt(2 / N), which is about the resolution of
    that subtraction. Needs at least 2 estimates.
    """
    m = np.asarray(means, dtype=float)
    v = np.asarray(variances, dtype=float)
    if m.size < 2:
        raise ValueError("population needs at least 2 estimates")
    noise = float(np.mean(v))
    return float(np.mean(m)), float(max(np.var(m, ddof=1) - noise, noise * math.sqrt(2.0 / m.size)))


def _population(params: Sequence[ParamEstimate], has_cz: bool) -> tuple[dict[str, tuple[float, float]], list[str]]:
    preset = default_population(has_cz)
    out, fallback = {}, []
    for kind in HIDDEN_KINDS:
        sel = [p for p in params if pkind(p.name) == kind]
        if len(sel) >= 2:
            out[kind] = estimate_population([p.mean for p in sel], [p.var for p in sel])
        else:
            out[kind] = preset[kind]
            fallback.append(kind)
    return out, fallback


def _holdout_residuals(
    holdout: Sequence[Observation],
    est: Mapping[str, ParamEstimate],
    public: PublicCalibration,
    fams: Mapping[str, ProbeFamily],
) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    """Per family: (squared residual, variance without discrepancy) of every held-out statistic.

    The variance is binomial plus the delta-method variance from every estimated parameter
    (secant slope over mean +- 1 sd, parameters taken as independent, as the evidence does).
    Probes with a strong parameter that was not enrolled are skipped.
    """
    acc: dict[str, tuple[list[float], list[float]]] = {}
    for spec, stats in holdout:
        fam = fams[spec.family]
        strong = fam.strong_params(spec)
        if any(n not in est for n in strong):
            continue
        names = list(dict.fromkeys((*strong, *fam.weak_params(spec))))
        base = {n: (est[n].mean if n in est else float(public.values.get(n, 0.0))) for n in names}
        varying = [n for n in names if n in est and est[n].var > 0]
        params = {n: np.full(1 + 2 * len(varying), base[n]) for n in names}
        for i, n in enumerate(varying):
            sd = math.sqrt(est[n].var)
            params[n][1 + 2 * i] += sd
            params[n][2 + 2 * i] -= sd
        preds = fam.predict(spec, params, public.timing)
        r2, var = acc.setdefault(spec.family, ([], []))
        for s, pr in zip(stats, preds):
            if s.n <= 0:
                continue
            pr = np.broadcast_to(np.asarray(pr, dtype=float), (1 + 2 * len(varying),))
            p = float(pr[0])
            q = min(max(p, 0.5 / s.n), 1.0 - 0.5 / s.n)
            r2.append((s.k / s.n - p) ** 2)
            var.append(q * (1.0 - q) / s.n + float(np.sum(((pr[1::2] - pr[2::2]) / 2.0) ** 2)))
    return {f: (np.array(r2), np.array(var)) for f, (r2, var) in acc.items()}


def calibrate_discrepancy(r2: np.ndarray, var: np.ndarray) -> float:
    """Extra sd s of a probability such that mean(r2 / (var + s^2)) = 1; 0 if it is <= 1 already."""
    if r2.size == 0 or float(np.mean(r2 / var)) <= 1.0:
        return 0.0
    f = lambda s: float(np.mean(r2 / (var + s * s))) - 1.0
    hi = float(np.sqrt(np.max(r2))) + 1e-12
    return float(brentq(f, 0.0, hi)) if f(hi) < 0 else hi


def calibrate_discrepancy_robust(r2: np.ndarray, var: np.ndarray) -> float:
    """Extra sd s such that the median of r2 / (var + s^2) equals the chi-square(1) median, 0.4549.

    The median ignores the few statistics of a qubit that jumped in frequency, which would set the
    mean on their own.
    """
    target = 0.4549
    if r2.size == 0 or float(np.median(r2 / var)) <= target:
        return 0.0
    f = lambda s: float(np.median(r2 / (var + s * s))) - target
    hi = float(np.sqrt(np.max(r2) / target)) + 1e-12
    return float(brentq(f, 0.0, hi)) if f(hi) < 0 else hi


def discrepancy_from_self_attestation(
    fp: Fingerprint,
    observations: Sequence[Observation],
    families: Mapping[str, ProbeFamily] | None = None,
) -> dict[str, float]:
    """Discrepancy per family from one honest attestation job run right after enrollment.

    PROTOCOL.md section 5 asks for a held-out self-attestation. Held-out circuits inside the
    enrollment job underestimate the spread on hardware: on ibm_fez they gave 0.008 for Ramsey
    where a second job gave 0.041, and honest attestations then failed the goodness-of-fit test
    with plus 290 to plus 360 decibans of evidence. A separate 4-circuit job costs about 3 QPU
    seconds. The result is never smaller than the fingerprint's current value, and families with
    fewer than `DISCREPANCY_MIN_STATS` statistics keep it. Targets whose detuning has moved since
    enrollment are left out: on ibm_marrakesh a recalibration between the two jobs otherwise
    inflated the Ramsey value to 0.117.
    """
    fams = dict(families) if families is not None else _families()
    est = {p.name: p for p in fp.params}
    by_target: dict[int, list[Observation]] = {}
    for spec, stats in observations:
        by_target.setdefault(spec.target, []).append((spec, stats))
    pooled: dict[str, tuple[list[np.ndarray], list[np.ndarray]]] = {}
    for obs in by_target.values():
        res = _holdout_residuals(obs, est, fp.public, fams)
        ratios = np.concatenate([r2 / var for r2, var in res.values()]) if res else np.zeros(0)
        # A target whose typical residual is beyond 5 sigma has jumped in frequency or was
        # recalibrated. That is drift, which the evidence handles separately, not model error.
        if ratios.size == 0 or float(np.median(ratios)) > SELF_ATTESTATION_JUMP_RATIO:
            continue
        for name, (r2, var) in res.items():
            a, b = pooled.setdefault(name, ([], []))
            a.append(r2)
            b.append(var)
    out = dict(fp.discrepancy)
    for name, (a, b) in pooled.items():
        r2, var = np.concatenate(a), np.concatenate(b)
        if r2.size >= DISCREPANCY_MIN_STATS:
            out[name] = max(float(out.get(name, 0.0)), calibrate_discrepancy_robust(r2, var))
    return out


def _attestability(fp: Fingerprint, fams: Mapping[str, ProbeFamily], n_sim: int) -> float:
    """Expected identity evidence (dB) of a default attestation at enrollment age 0."""
    nonce = hashlib.sha256(b"qattest-attestability/1|" + fp.backend.encode()).digest()
    try:
        ch, _ = _challenge.derive_challenge(
            fp,
            nonce=nonce,
            issued_at=fp.created_at,
            ttl=1.0,
            shots=ATTEST_SHOTS,
            n_circuits=ATTEST_CIRCUITS,
            max_patches=ATTEST_PATCHES,
        )
    except ValueError as exc:
        raise EnrollmentError(f"no default attestation can be derived from the fitted parameters: {exc}") from exc
    return float(_evidence.expected_db_for_challenge(fp, ch, fams, age_s=0.0, n_sim=n_sim, seed=0))


def _fingerprint(public: PublicCalibration, fit: EnrollmentFit, **fields: Any) -> Fingerprint:
    base: dict[str, Any] = {
        "enrollment_id": "provisional",
        "backend": public.backend,
        "provider": "unknown",
        "created_at": 0.0,
        "calibration_stamp": public.stamp,
        "num_qubits": public.num_qubits,
        "patches": fit.patches,
        "params": fit.params,
        "population": fit.population,
        "discrepancy": fit.discrepancy,
        "attestability_db": fit.attestability_db,
        "public": public,
        "shots_total": fit.shots_total,
    }
    base.update(fields)
    return Fingerprint(**base)


def fit_enrollment(
    public: PublicCalibration,
    plan: EnrollmentPlan,
    results: Sequence[CircuitResult],
    *,
    attestability_sims: int = 8,
) -> EnrollmentFit:
    """Fit every patch of `plan` from `results` (same order as `plan.circuits`).

    * params: every hidden parameter of the kept patches, e0/e1 of every qubit of a kept patch,
      t1/t2 of every kept target. A parameter seen by several patches (zz and roc of a pair whose
      two qubits are both targets, e0/e1 of a qubit that is in several patches) is the
      inverse-variance weighted mean of the per-patch estimates, which come from different shots.
      roc, e0, e1 estimates are bounded below by 0.
    * population: `estimate_population` per hidden kind over the combined estimates; the
      PROTOCOL.md preset when a kind has fewer than 2 estimates.
    * discrepancy: `calibrate_discrepancy` on the held-out probes, floored at `DISCREPANCY_FLOOR`;
      `DISCREPANCY_DEFAULT` for a family with fewer than `DISCREPANCY_MIN_STATS` held-out
      statistics.
    * attestability_db: `evidence.expected_db_for_challenge` of a default attestation (4 circuits x up
      to 10 patches x 512 shots, fixed nonce) at age 0, mean over `attestability_sims` simulated
      honest attestations (0 disables it and stores 0.0).

    Raises EnrollmentError if the results do not match the plan (order, circuit hashes, register,
    shots per circuit equal to `plan.shots`, well-formed counts), no patch can be fitted, or no
    default attestation can be derived from the fitted parameters.
    """
    fams = _families()
    obs = _observations(plan, results, fams)
    by_target: dict[int, list[Observation]] = {}
    for role, spec, stats in obs:
        if role == "fit":
            by_target.setdefault(spec.target, []).append((spec, stats))

    fits, dropped, kept = [], {}, []
    pooled: dict[str, list[tuple[float, float]]] = {}
    for patch in plan.patches:
        pf = fit_patch(patch, by_target.get(patch.target, []), public, fams)
        fits.append(pf)
        if not pf.ok:
            dropped[patch.target] = pf.reason
            continue
        kept.append(patch)
        for i, name in enumerate(pf.names):
            pooled.setdefault(name, []).append((float(pf.mean[i]), float(pf.cov[i, i])))
    if not kept:
        raise EnrollmentError(f"no patch could be fitted: {dropped}")

    params = []
    for name in sorted(pooled):
        mean, var = _combine(pooled[name])
        params.append(ParamEstimate(name=name, mean=mean, var=var, stability=stability(name)))
    population, fallback = _population(params, public.timing.cz_dt > 0)

    est = {p.name: p for p in params}
    residuals = _holdout_residuals([(s, st) for role, s, st in obs if role == "holdout"], est, public, fams)
    discrepancy, diag = {}, {}
    for name in fams:
        r2, r_var = residuals.get(name, (np.zeros(0), np.zeros(0)))
        raw = calibrate_discrepancy(r2, r_var)
        enough = r2.size >= DISCREPANCY_MIN_STATS
        discrepancy[name] = max(raw, DISCREPANCY_FLOOR) if enough else DISCREPANCY_DEFAULT
        diag[name] = {
            "holdout_statistics": int(r2.size),
            "chi2_per_statistic": float(np.mean(r2 / r_var)) if r2.size else math.nan,
            "discrepancy_unfloored": raw,
            "used_default": not enough,
        }

    fit = EnrollmentFit(
        patches=kept,
        params=params,
        population=population,
        discrepancy=discrepancy,
        attestability_db=0.0,
        dropped=dropped,
        patch_fits=fits,
        shots_total=int(sum(r.shots for r in results)),
        diagnostics={"holdout": diag, "population_presets_used": fallback},
    )
    if attestability_sims > 0:
        fit.attestability_db = _attestability(_fingerprint(public, fit), fams, attestability_sims)
    return fit


# --- running it ----------------------------------------------------------------------------------


def _submit_keywords(provider: DeviceProvider, kwargs: Mapping[str, Any]) -> dict[str, Any]:
    """`kwargs` for `provider.submit`, without `confirm` when that submit does not take it.

    `DeviceProvider.submit` has no `confirm` keyword; providers that spend QPU time add one and
    refuse to submit without it, providers that do not (the simulator) have none. `confirm` is
    removed only when the signature can be inspected and has neither a `confirm` parameter nor
    `**kwargs`. Every other keyword is passed on unchanged.
    """
    out = dict(kwargs)
    if "confirm" in out:
        try:
            sig = inspect.signature(provider.submit).parameters
        except (TypeError, ValueError):
            return out
        if "confirm" not in sig and not any(p.kind is p.VAR_KEYWORD for p in sig.values()):
            del out["confirm"]
    return out


def _wait(provider: DeviceProvider, job_id: str, poll_s: float, timeout_s: float) -> list[CircuitResult]:
    deadline = time.monotonic() + timeout_s
    while True:
        status = provider.status(job_id).status
        if status == "DONE":
            try:
                return provider.result(job_id)
            except Exception as exc:
                raise EnrollmentError(
                    f"the result of job {job_id} could not be read: {type(exc).__name__}: {exc}"
                ) from exc
        if status in ("ERROR", "CANCELLED"):
            raise EnrollmentError(f"job {job_id} ended with status {status}")
        if time.monotonic() >= deadline:
            raise EnrollmentError(f"job {job_id} did not finish within {timeout_s:g} s (status {status})")
        time.sleep(poll_s)


def run_enrollment(
    provider: DeviceProvider,
    backend: str,
    *,
    profile: str = "standard",
    now: float | None = None,
    shots: int = DEFAULT_SHOTS,
    max_circuits_per_job: int = 300,
    poll_s: float = 5.0,
    timeout_s: float = 24 * 3600.0,
    attestability_sims: int = 8,
    **submit_kwargs: Any,
) -> tuple[Fingerprint, EnrollmentFit, EnrollmentPlan]:
    """`enroll` that also returns the fit report and the plan. See `enroll` for the arguments."""
    public = provider.public_calibration(backend)
    plan = plan_enrollment(public, profile, shots=shots)
    if max_circuits_per_job <= 0:
        raise ValueError("max_circuits_per_job must be positive")
    submit_kwargs = _submit_keywords(provider, submit_kwargs)
    job_ids = []
    for start in range(0, len(plan.circuits), max_circuits_per_job):
        chunk = plan.circuits[start : start + max_circuits_per_job]
        handle = provider.submit(backend, chunk, plan.shots, tags=("qattest", "enroll", profile), **submit_kwargs)
        job_ids.append(handle.job_id)
    results: list[CircuitResult] = []
    for job_id in job_ids:
        results.extend(_wait(provider, job_id, poll_s, timeout_s))
    after = provider.public_calibration(backend)
    if after.stamp != public.stamp:
        raise EnrollmentError(
            f"the calibration stamp changed during enrollment ({public.stamp!r} -> {after.stamp!r}); "
            "calibration-epoch parameters are not consistent, enroll again"
        )
    fit = fit_enrollment(public, plan, results, attestability_sims=attestability_sims)
    created_at = float(time.time() if now is None else now)
    enrollment_id = object_hash(
        ["qattest.enrollment_id/1", public.backend, public.stamp, created_at, job_ids, [[p.name, p.mean] for p in fit.params]]
    )[:32]
    fp = _fingerprint(
        public,
        fit,
        enrollment_id=enrollment_id,
        provider=provider.provider_name,
        created_at=created_at,
        job_ids=job_ids,
    )
    return fp, fit, plan


def enroll(
    provider: DeviceProvider,
    backend: str,
    *,
    profile: str = "standard",
    now: float | None = None,
    shots: int = DEFAULT_SHOTS,
    **kwargs: Any,
) -> Fingerprint:
    """Enroll `backend` and return an UNSIGNED fingerprint (the caller signs and stores it).

    Args:
        provider: any `DeviceProvider`.
        backend: device name understood by the provider.
        profile: "quick", "wide" or "standard" (see `plan_enrollment`).
        now: unix seconds stored as `created_at` (default: the clock when the fit is done).
        shots: shots per circuit.
        kwargs: `max_circuits_per_job` (default 300), `poll_s`, `timeout_s`, `attestability_sims`
            are consumed here; every other keyword (for example `confirm=True` for a provider
            that spends QPU time) is passed to `provider.submit` unchanged. `confirm` alone is
            left out when the provider's `submit` has no such parameter, so that a caller can
            pass it to every provider; a provider that requires it still receives it.

    The public calibration is read before and after the jobs; a changed stamp raises
    EnrollmentError. Patches whose fit failed are left out of `Fingerprint.patches`; use
    `run_enrollment` to get the reasons.
    """
    return run_enrollment(provider, backend, profile=profile, now=now, shots=shots, **kwargs)[0]


__all__ = [
    "EnrollmentError",
    "EnrollmentFit",
    "EnrollmentPlan",
    "PatchFit",
    "calibrate_discrepancy",
    "calibrate_discrepancy_robust",
    "discrepancy_from_self_attestation",
    "enroll",
    "estimate_population",
    "fit_enrollment",
    "fit_patch",
    "plan_enrollment",
    "run_enrollment",
    "spectral_window",
]
