"""Bayes-factor evidence that a transcript came from the enrolled device (PROTOCOL.md section 7).

Units and conventions
---------------------
* Log marginal likelihoods are natural logs (nats). Evidence is reported in decibans:
  dB = 10 * log10(P(data | enrolled) / P(data | alternative)) = nats * 10 / ln(10).
* A hypothesis is an independent Gaussian prior (mean, var) for every parameter a probe prediction
  depends on. var = 0 means the parameter is known exactly. One parameter has one value for the
  whole transcript.
* The code is generic over `interfaces.ProbeFamily`; families are passed as a mapping
  name -> family. Nothing here imports `qattest.sim` (firewall) or hard-codes a family.

The likelihood that is actually used
------------------------------------
Parameters of a probe come in three roles under a given hypothesis:

* integrated: strong parameters (family.strong_params) with prior var > 0. They are integrated on
  a deterministic midpoint grid over mean -+ k_sigma sd (clipped to the parameter's bounds) with
  the exact prior mass of every cell as weight, normalised to 1. Parameters shared by several
  probes share one grid, and the sum over all grids is done by variable elimination with
  log-sum-exp (nested 1-D sums; a probe with two strong parameters gives a 2-D table).
* joint weak: weak-role parameters (family.weak_params, or strong for another probe only) with
  prior var > 0 that enter several statistics with enough weight (sharing measure above
  QuadConfig.joint_weak, see `PreparedHypothesis`). One standard-normal variable u_w per
  parameter is shared by ALL statistics that depend on it, so a common shift of such a parameter
  is paid for once, not once per statistic. Given u, every prediction is recomputed with the
  family's exact `predict` at mean + sd * u (no linearisation). The integral over u is done
  inside the sum over the integrated parameters' grid cells wherever that is affordable (see
  `PreparedHypothesis._evaluate_group`), by Newton's method and Laplace's formula
  (`_laplace_cells`): deterministic, exact for a Gaussian integrand, and compared with
  brute-force quadrature in the tests (differences below 0.01 nat there; up to 0.03 nat was
  measured for a T2 prior of 40 % relative sd whose posterior peak lies 2 sd from the mean).
* per-statistic weak: all other weak-role parameters with prior var > 0. Their effect is folded
  into the variance of each statistic separately (delta method). The cross-statistic terms this
  drops are bounded by the sharing measure, i.e. by QuadConfig.joint_weak (default 0.1 nat scale
  per parameter).

Given the integrated and joint parameters, each `Statistic` (k successes in n shots) is an
independent draw from

    k ~ Binomial(n, p)                       if the extra variance s^2 of p is zero (exact), else
    k ~ BetaBinomial(n, mean p, intra-class correlation rho = s^2 / (p (1 - p)))

with p = family.predict(...) and

    s^2 = discrepancy[family]^2
          + sum over per-statistic weak parameters w of (secant slope of p in w)^2 * var_w
          + sum over grid axes of (change of p between neighbouring grid points)^2 / 12.

The first term is the model error calibrated at enrollment, the second is the delta-method
marginalisation (slope taken over mean -+ 1 sd, clipped to the parameter's bounds), the third
treats the strong parameter as uniform inside its grid cell, so a grid that is too coarse for the
data widens the likelihood instead of missing a narrow peak.
The beta-binomial has mean n p and variance n p (1-p) (1 + (n-1) rho): the same first two moments
as a Gaussian with inflated variance, but it is an exactly normalised distribution on 0..n, it
tends continuously to the binomial as s -> 0, and it keeps the skew of small counts (p near 0 or
1), where a Gaussian is a poor description. p is clipped to [P_FLOOR, 1 - P_FLOOR] and rho to
RHO_MAX so that every term is finite.

There is no Monte Carlo anywhere in the marginal.

What is and is not guaranteed
-----------------------------
Markov's inequality gives P(BF >= c) <= 1/c for statistics that are really distributed as the
computed P(stats | alternative), provided the computed P(stats | enrolled) is normalised. Without
joint weak parameters every marginal is a mixture, with weights summing to 1, of products of
normalised distributions, so it is exactly normalised. With joint weak parameters the Laplace
step makes the normalisation approximate (measured: 0.9985 in the tests). The other
approximations, none of which is a strict bound:
  * statistics of one probe computed from the same shots are treated as independent binomials.
    Readout statistics are disjoint cells of one multinomial over flip patterns ("flip:q": q is
    the only flipped qubit, "dflip:t-j": exactly t and j flipped), so the neglected covariance
    is second order in the cell probabilities (no shot is counted in two statistics);
  * per-statistic weak parameters ignore cross-statistic correlation below the joint_weak
    threshold; a parameter that is strong for one probe and weak for another is integrated on
    the grid for the first and treated as a separate weak-role variable for the others (this
    discards information; it can inflate a Bayes factor by at most about sqrt(1 + I), I being
    the information of the weak-role probes about that parameter in prior-sd units);
  * the Laplace step assumes one Gaussian-like mode in u per grid cell (small groups) or per
    mode box of the grid (large groups, see `_evaluate_group`); a second mode in u inside one
    box is missed, which lowers that hypothesis' marginal. Parameter bounds (values are clipped
    to KIND_BOUNDS) are ignored in the integral over u. When no proper mode is found (for
    example the best value lies on a bound) the value is psi at the last point, without a
    volume factor above 1, and the evaluation is flagged (see "Reliability flags" below);
  * for groups with more than `prune_cells` grid cells the joint treatment first drops grid
    cells that cannot carry posterior mass (`_prune`); the bound used for that is checked
    against the result but is itself approximate for over-dispersed statistics;
  * the beta-binomial is a model of over-dispersion, not the true distribution of model error;
  * the grid is finite (resolution is chosen from the Fisher information of the probes, capped).
`tests/evidence` measures the false-accept rate under data generated from the modelled
alternatives, including many statistics sharing one weak parameter; it does not cover
alternatives outside the list.

Reliability flags
-----------------
`types.Evidence` has no field for the reliability of the quadrature, so it is reported next to
it. `EvidenceModel.quadrature_issues(stats)` lists what makes an evaluation unreliable:
  * a grid coarser than SAFE_STEP_SIGMAS (a property of the probes, shots and QuadConfig, not of
    the counts), for any hypothesis;
  * a joint integral without a proper mode, or strongly shared weak parameters that fell back to
    the per-statistic approximation, for the enrolled hypothesis or for an alternative whose
    identity_db is within ISSUE_MARGIN_DB of min_db. Alternatives further away are not
    reported; the margin is a chosen constant, not a bound on the error of such an integral.
`EvidenceModel.evaluate` raises one QuadratureWarning per reported issue. `compute_evidence` and
`evidence_for_transcript` take `issues=[]` and fill it; without that argument a grid coarser than
SAFE_STEP_SIGMAS raises QuadratureError instead of returning numbers that could pass as ACCEPT.
`decide(..., quadrature_ok=not issues)` turns ACCEPT into INCONCLUSIVE.

`protocol.assess` does not use that switch: it refuses a transcript whose grids are coarser than
SAFE_STEP_SIGMAS (QuadratureError) and reports the other issues in the certificate's limitations
without changing the verdict. Measured on honest default attestations of a quick fake_torino
enrollment: 1 of 8 (and 2 of 6 in another run) had the issue "an integral over the joint weak
parameters of 'enrolled' reached no proper mode", at min_db around 155 dB.
"""
from __future__ import annotations

import itertools
import json
import math
import warnings
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, NamedTuple

import numpy as np
from scipy.special import gammaln, logsumexp, ndtr
from scipy.stats import chi2
from scipy.stats import gamma as gamma_dist

from . import drift as _drift
from .interfaces import ProbeFamily, Statistic
from .types import (
    HIDDEN_KINDS,
    Challenge,
    DeviceTiming,
    Evidence,
    Fingerprint,
    ProbeSpec,
    PublicCalibration,
    Stability,
    Transcript,
    Verdict,
    pkind,
)

DB_PER_NAT = 10.0 / math.log(10.0)
ACCEPT_DB = 30.0
REJECT_DB = -20.0
GOF_MIN_PVALUE = 1e-4
GOF_THIRD_MOMENT = True

P_FLOOR = 1e-6  # predicted probabilities are clipped to [P_FLOOR, 1 - P_FLOOR]
RHO_MAX = 0.5  # cap of the beta-binomial intra-class correlation
RHO_MIN = 1e-7  # below this the exact binomial is used (the beta-binomial formula loses digits there)
IDEAL_T_S = 1.0e3  # "infinite" T1/T2 (seconds) of the ideal hypothesis; finite to keep formulas regular
MAX_JOINT_CELLS = 50_000_000  # largest table variable elimination may build
ENUMERATE_CELLS = 4_000_000  # largest product grid that pruning enumerates cell by cell
PRUNE_NATS = 40.0  # first-pass pruning threshold below the envelope's total (nats)
MAX_NEWTON_STEP = 2.0  # largest Newton step of a weak-parameter integral, in prior sd
CONDITION_ALL_CELLS = 500  # up to this many surviving joint cells, every cell gets its own weak-parameter integral
MAX_MODE_BOXES = 32  # largest number of mode boxes a pruned grid is split into
SHARED_CELLS = 50_000  # up to this many surviving joint cells are summed cell by cell inside a mode box
MODE_NATS = 15.0  # an axis is split where its envelope has separated runs of cells within this of the maximum
_CELL = "#cell"  # name of the cell index in variable elimination (not a valid parameter name)
SAFE_STEP_SIGMAS = 3.0  # coarsest grid step (in Cramer-Rao sd) measured to keep the bound, see tests
# An alternative whose identity_db exceeds min_db by more than this is not reported by
# `EvidenceModel.quadrature_issues` for an approximate joint integral (100 dB = 23 nats).
ISSUE_MARGIN_DB = 100.0


class QuadratureWarning(UserWarning):
    """The evidence involving one hypothesis is unreliable: a grid is coarser than SAFE_STEP_SIGMAS,
    a joint integral over weak parameters did not reach a proper mode, or too many weak parameters
    are strongly shared in one group."""


class QuadratureError(ValueError):
    """The evidence cannot be computed reliably with this grid (see "Reliability flags" in the
    module docstring). A ValueError, so callers that treat ValueError as "cannot be evaluated"
    fail closed."""

# Hard limits of parameter values by kind (same unit as the parameter). Grids, secant points and
# simulated draws are clipped to these.
KIND_BOUNDS: dict[str, tuple[float, float]] = {
    "roc": (0.0, 0.25),
    "e0": (0.0, 0.5),
    "e1": (0.0, 0.5),
    "sxerr": (0.0, 0.5),
    "t1": (1e-7, math.inf),
    "t2": (1e-7, math.inf),
}


def bounds_of(name: str) -> tuple[float, float]:
    return KIND_BOUNDS.get(pkind(name), (-math.inf, math.inf))


# --- hypotheses ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Hypothesis:
    """Independent Gaussian prior over parameters.

    Lookup order for a parameter name: `mean`/`var` by full name, then `by_kind[kind]`, then
    (0, 0) for hidden kinds (zz, delta, eps, roc); a public-kind parameter that is found nowhere
    raises KeyError. `ideal` marks the noiseless point hypothesis (informational).
    """

    name: str
    mean: Mapping[str, float] = field(default_factory=dict)
    var: Mapping[str, float] = field(default_factory=dict)
    by_kind: Mapping[str, tuple[float, float]] = field(default_factory=dict)
    ideal: bool = False

    def prior(self, pname_: str) -> tuple[float, float]:
        """(mean, var) of one parameter; var >= 0."""
        if pname_ in self.mean:
            m, v = float(self.mean[pname_]), float(self.var.get(pname_, 0.0))
        else:
            kind = pkind(pname_)
            if kind in self.by_kind:
                m, v = (float(x) for x in self.by_kind[kind])
            elif kind in HIDDEN_KINDS:
                m, v = 0.0, 0.0
            else:
                raise KeyError(f"hypothesis {self.name!r} has no prior for {pname_!r}")
        if not (math.isfinite(m) and math.isfinite(v)) or v < 0.0:
            raise ValueError(f"hypothesis {self.name!r}: invalid prior ({m}, {v}) for {pname_!r}")
        return m, v

    @property
    def is_point(self) -> bool:
        return all(v == 0.0 for v in self.var.values()) and all(v == 0.0 for _, v in self.by_kind.values())


def ideal_hypothesis() -> Hypothesis:
    """No noise at all: hidden parameters 0, no readout or gate error, T1 = T2 = IDEAL_T_S."""
    by_kind = {k: (0.0, 0.0) for k in HIDDEN_KINDS + ("e0", "e1", "sxerr")}
    by_kind["t1"] = by_kind["t2"] = (IDEAL_T_S, 0.0)
    return Hypothesis(name="ideal", by_kind=by_kind, ideal=True)


def _public_priors(public: PublicCalibration, model: _drift.DriftModel | None) -> tuple[dict, dict]:
    """Claimed public values with staleness variance (stationary fluctuating-class drift, relative
    to the value itself because there is no population variance for public kinds)."""
    mean, var = {}, {}
    for name, value in public.values.items():
        mean[name] = float(value)
        var[name] = _drift.stationary_variance(Stability.FLUCTUATING, float(value) ** 2, model, pkind(name))
    return mean, var


def _fingerprint_priors(
    fp: Fingerprint, age_s: float, stamp_changed: bool, model: _drift.DriftModel | None
) -> tuple[dict, dict]:
    mean, var = {}, {}
    for est in fp.params:
        kind = pkind(est.name)
        scale = _drift.population_scale(fp.population, est.name, est.mean)
        pop = fp.population.get(kind)
        if stamp_changed and _drift.resets_on_stamp_change(est.stability):
            if pop is None:
                raise ValueError(
                    f"calibration stamp changed but the fingerprint has no population prior for kind {kind!r} "
                    f"to reset {est.name!r} to"
                )
            m, v = float(pop[0]), float(pop[1])
        else:
            m = float(est.mean)
            v = float(est.var) + _drift.drift_variance(est.stability, age_s, scale, model, kind)
        mean[est.name], var[est.name] = m, v
    return mean, var


def _hidden_population(fp: Fingerprint) -> dict[str, tuple[float, float]]:
    return {k: (float(m), float(v)) for k, (m, v) in fp.population.items() if k in HIDDEN_KINDS}


def build_hypotheses(
    fingerprint: Fingerprint,
    public: PublicCalibration | None,
    age_s: float,
    others: Sequence[Fingerprint] = (),
    stamp_changed: bool = False,
    *,
    now: float | None = None,
    drift_model: _drift.DriftModel | None = None,
) -> list[Hypothesis]:
    """Hypotheses of PROTOCOL.md section 7, "enrolled" first.

    `public` is the calibration currently claimed by the provider (None: the snapshot stored in
    the fingerprint). `age_s` is the enrollment age in seconds. `others` are other enrolled
    fingerprints of the same backend family; their age is `now - created_at` if `now` (unix
    seconds) is given, else `age_s`.

    `others` must not contain another enrollment of the SAME device (for example an older
    enrollment of this backend). Only an entry with the same enrollment_id is skipped here; an
    older enrollment of the same device would become an "other:<id>" alternative that is nearly
    identical to "enrolled" and pins min_db near 0 (never ACCEPT). The caller has to filter them.

    * enrolled: fingerprint estimates, var = estimate var + drift var; a changed stamp resets
      calibration-epoch parameters to the population prior. Hidden parameters that were not
      enrolled get the population prior; public parameters that were not measured at enrollment
      get the claimed public value with staleness variance.
    * public: hidden parameters exactly 0, public parameters at the claimed values with
      staleness variance.
    * ideal: point hypothesis without noise.
    * population: hidden parameters ~ fingerprint.population, public parameters as in "public".
    * other:<enrollment_id>: as "enrolled", built from the other fingerprint.

    Raises ValueError for a NaN or negative `age_s` (an age of 0 gives the tightest priors, so a
    bad age must not be mapped to it silently), and when `stamp_changed` asks for a reset of a
    calibration-epoch parameter whose kind has no population prior in the fingerprint.
    """
    if not age_s >= 0.0:
        raise ValueError(f"age_s must be a number >= 0, got {age_s!r}")
    if now is not None and not math.isfinite(now):
        raise ValueError(f"now must be finite, got {now!r}")
    public = public or fingerprint.public
    pub_mean, pub_var = _public_priors(public, drift_model)

    def from_fingerprint(name: str, fp: Fingerprint, age: float, changed: bool) -> Hypothesis:
        m, v = dict(pub_mean), dict(pub_var)
        fm, fv = _fingerprint_priors(fp, age, changed, drift_model)
        m.update(fm)
        v.update(fv)
        return Hypothesis(name=name, mean=m, var=v, by_kind=_hidden_population(fp))

    out = [from_fingerprint("enrolled", fingerprint, age_s, stamp_changed)]
    out.append(Hypothesis(name="public", mean=pub_mean, var=pub_var, by_kind={k: (0.0, 0.0) for k in HIDDEN_KINDS}))
    out.append(ideal_hypothesis())
    out.append(Hypothesis(name="population", mean=pub_mean, var=pub_var, by_kind=_hidden_population(fingerprint)))
    for other in others:
        if other.enrollment_id == fingerprint.enrollment_id:
            continue
        age = age_s if now is None else max(0.0, now - other.created_at)
        changed = public.stamp != other.calibration_stamp
        out.append(from_fingerprint(f"other:{other.enrollment_id}", other, age, changed))
    return out


# --- observations --------------------------------------------------------------------------------


class Observation(NamedTuple):
    spec: ProbeSpec
    stats: list[Statistic]


def _marginal_counts(counts: Mapping[str, int], start: int, stop: int, width: int) -> dict[str, int]:
    """Counts of bits [start, stop) of a register of `width` bits (bit 0 is the rightmost char)."""
    out: dict[str, int] = {}
    for bits, c in counts.items():
        b = bits.replace(" ", "")
        if len(b) != width:
            raise ValueError(f"bitstring {bits!r} does not have {width} bits")
        if b.strip("01"):
            raise ValueError(f"bitstring {bits!r} has characters other than 0 and 1")
        sub = b[width - stop : width - start]
        out[sub] = out.get(sub, 0) + int(c)
    return out


def observations(
    challenge: Challenge, transcript: Transcript, families: Mapping[str, ProbeFamily], *, register: str = "att"
) -> list[Observation]:
    """Reduce a transcript to (spec, statistics) pairs, in challenge order.

    Raises ValueError if the transcript does not match the challenge (id, number of circuits,
    circuit hashes, missing register, wrong bitstring width, a result whose shots differ from
    challenge.shots, negative counts, counts that do not add up to the result's shots).
    """
    if transcript.challenge_id != challenge.challenge_id:
        raise ValueError("transcript belongs to a different challenge")
    if len(transcript.results) != len(challenge.circuits):
        raise ValueError("transcript and challenge have different numbers of circuits")
    out: list[Observation] = []
    for plan, res in zip(challenge.circuits, transcript.results):
        if res.circuit_hash != plan.circuit_hash:
            raise ValueError("circuit hash mismatch between challenge and transcript")
        if not plan.specs:
            continue
        if register not in res.registers:
            raise ValueError(f"result of circuit {plan.circuit_hash[:12]} has no register {register!r}")
        counts = res.registers[register]
        if res.shots != challenge.shots:
            raise ValueError(
                f"circuit {plan.circuit_hash[:12]}: result has {res.shots} shots, the challenge asked for {challenge.shots}"
            )
        if any(int(c) < 0 for c in counts.values()):
            raise ValueError(f"circuit {plan.circuit_hash[:12]}: negative count in register {register!r}")
        if sum(int(c) for c in counts.values()) != res.shots:
            raise ValueError(f"circuit {plan.circuit_hash[:12]}: counts of register {register!r} do not add up to {res.shots} shots")
        width = len(plan.att_bits)
        for spec, (start, stop) in zip(plan.specs, plan.spec_slices):
            if stop - start != len(spec.qubits):
                raise ValueError("spec slice does not match the spec's qubits")
            fam = families[spec.family]
            out.append(Observation(spec, list(fam.reduce(spec, _marginal_counts(counts, start, stop, width)))))
    return out


# --- likelihood of one statistic -----------------------------------------------------------------


def _log_binom_coeff(k, n):
    return gammaln(n + 1.0) - gammaln(k + 1.0) - gammaln(n - k + 1.0)


def stat_logpmf(k, n, p, rho):
    """log P(k | n, p, rho): binomial where rho < RHO_MIN, beta-binomial elsewhere.

    `p` must lie in (0, 1) and `rho` in [0, 1). Broadcasts over numpy arrays.
    """
    k = np.asarray(k, dtype=float)
    p = np.asarray(p, dtype=float)
    rho = np.asarray(rho, dtype=float)
    binom = k * np.log(p) + (n - k) * np.log1p(-p)
    m = 1.0 / np.maximum(rho, RHO_MIN) - 1.0
    a, b = p * m, (1.0 - p) * m
    bb = gammaln(k + a) + gammaln(n - k + b) - gammaln(n + m) - gammaln(a) - gammaln(b) + gammaln(m)
    return _log_binom_coeff(k, n) + np.where(rho < RHO_MIN, binom, bb)


def _cells_loglik(k: int, n: int, p: np.ndarray, s2: np.ndarray | None) -> np.ndarray:
    """log pmf of one statistic on a grid: `p` raw predictions, `s2` extra variance of p (None: 0)."""
    pc = np.clip(p, P_FLOOR, 1.0 - P_FLOOR)
    if s2 is None:
        return _log_binom_coeff(k, n) + k * np.log(pc) + (n - k) * np.log1p(-pc)
    return stat_logpmf(k, n, pc, np.minimum(s2 / (pc * (1.0 - pc)), RHO_MAX))


def _check_stats(stats: Sequence[Statistic], n_expected: int, family: str) -> None:
    if len(stats) != n_expected:
        raise ValueError(f"family {family!r}: predict gives {n_expected} statistics, reduce gave {len(stats)}")
    for st in stats:
        if int(st.n) < 0 or not 0 <= int(st.k) <= int(st.n):
            raise ValueError(f"statistic {st.label!r}: k={st.k} outside 0..{st.n}")


class _Table:
    """Predictions of one probe on the grid of its integrated parameters, with every weak-role
    parameter at its prior mean.

    `p[i]`, `rho[i]`, `s2[i]` have the shape of the grid (one axis per name in `vars`, in that
    order). `s2` is the extra variance of p (discrepancy, per-statistic weak parameters, grid cell
    width); `rho = min(s2 / (p (1 - p)), RHO_MAX)`.
    """

    def __init__(
        self, family: str, vars_: tuple[str, ...], p: list[np.ndarray], rho: list[np.ndarray], s2: list[np.ndarray]
    ):
        self.family = family
        self.vars = vars_
        self.p = p
        self.rho = rho
        self.s2 = s2
        # Optional, per statistic: per-statistic weak parameter -> d p / d w * sd_w on the grid.
        self.sens: list[dict[str, np.ndarray]] | None = None
        self._use_bb = [r >= RHO_MIN for r in rho]
        self._ab: dict[int, tuple] = {}  # statistic -> beta parameters (a, b, a + b)
        self._const: dict[tuple[int, int], np.ndarray] = {}  # (statistic, n) -> k-independent part
        self._logs: dict[int, tuple] = {}  # statistic -> (log p, log(1 - p))

    def _bb_parts(self, i: int, n: int) -> tuple:
        if i not in self._ab:
            m = 1.0 / np.maximum(self.rho[i], RHO_MIN) - 1.0
            self._ab[i] = (self.p[i] * m, (1.0 - self.p[i]) * m, m)
        a, b, m = self._ab[i]
        if (i, n) not in self._const:
            self._const[(i, n)] = gammaln(m) - gammaln(a) - gammaln(b) - gammaln(n + m)
        return a, b, self._const[(i, n)]

    def _binom_parts(self, i: int) -> tuple:
        if i not in self._logs:
            self._logs[i] = (np.log(self.p[i]), np.log1p(-self.p[i]))
        return self._logs[i]

    def loglik(self, stats: Sequence[Statistic]) -> np.ndarray:
        """Sum of log pmfs of the probe's statistics on the grid (k-independent pieces cached)."""
        _check_stats(stats, len(self.p), self.family)
        total = np.zeros(self.p[0].shape if self.p else ())
        for i, st in enumerate(stats):
            k, n = int(st.k), int(st.n)
            if n == 0:
                continue
            use_bb = self._use_bb[i]
            all_bb = bool(use_bb.all())
            if all_bb or use_bb.any():
                a, b, const = self._bb_parts(i, n)
                ll = gammaln(k + a) + gammaln(n - k + b) + const
            if not all_bb:
                logp, log1mp = self._binom_parts(i)
                binom = k * logp + (n - k) * log1mp
                ll = np.where(use_bb, ll, binom) if use_bb.any() else binom
            total = total + ll + _log_binom_coeff(k, n)
        return total


# --- grids ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class QuadConfig:
    """Quadrature settings.

    k_sigma:      half-width of the integration range in prior sd.
    step_sigmas:  target grid step in units of the smallest Cramer-Rao sd the probes of a
                  parameter can reach (largest Fisher information over the joint prior range of
                  the probe's integrated parameters).
    n_min/n_max:  limits of points per parameter (n_min = 25 gives a step of 0.5 prior sd).
    max_cells:    limit of cells of one probe's table; axes are shrunk proportionally above it.
    scale:        multiplies every point count and all three limits (2.0 doubles the grid).
    joint_weak:   a weak-role parameter whose sharing measure (see `PreparedHypothesis`) exceeds
                  this is marginalised jointly over all statistics it enters; below it the
                  parameter is folded into each statistic's variance. `math.inf` disables the
                  joint treatment (the per-statistic approximation of every weak parameter).
    max_joint:    largest number of jointly marginalised parameters per connected group of probes;
                  beyond it the least shared ones fall back to the per-statistic approximation
                  and a QuadratureWarning is raised.
    prune_cells:  a group with joint weak parameters whose product grid has more cells than
                  this is first reduced to the cells that can carry posterior mass (see
                  `PreparedHypothesis._prune`); smaller product grids are used whole.
    prune_sigmas: range (prior sd) of the jointly marginalised parameters covered by the pruning.
    """

    k_sigma: float = 6.0
    step_sigmas: float = 1.0
    n_min: int = 25
    n_max: int = 4096
    max_cells: int = 300_000
    scale: float = 1.0
    joint_weak: float = 0.1
    max_joint: int = 10
    prune_cells: int = 2000
    prune_sigmas: float = 5.0


DEFAULT_QUAD = QuadConfig()


@dataclass(frozen=True)
class _Axis:
    name: str
    values: np.ndarray  # cell midpoints
    logw: np.ndarray  # log prior mass per cell, normalised
    step: float


def _make_axis(name: str, mean: float, sd: float, lo: float, hi: float, n: int) -> _Axis:
    edges = np.linspace(lo, hi, n + 1)
    cdf = ndtr((edges - mean) / sd)
    sf = ndtr(-(edges - mean) / sd)
    # Use the tail that keeps precision on each side of the mean.
    mass = np.where(edges[1:] <= mean, np.diff(cdf), -np.diff(sf))
    mass = np.maximum(mass, 0.0)
    with np.errstate(divide="ignore"):
        logw = np.log(mass / mass.sum())
    return _Axis(name, 0.5 * (edges[:-1] + edges[1:]), logw, (hi - lo) / n)


def _range(mean: float, sd: float, name: str, k_sigma: float) -> tuple[float, float]:
    blo, bhi = bounds_of(name)
    return max(mean - k_sigma * sd, blo), min(mean + k_sigma * sd, bhi)


def _clip(name: str, value):
    lo, hi = bounds_of(name)
    return np.clip(value, lo, hi)


# --- variable elimination ------------------------------------------------------------------------

_Factor = tuple[tuple[str, ...], np.ndarray]


def _combine(factors: Sequence[_Factor], sizes: Mapping[str, int]) -> _Factor:
    names = tuple(sorted({v for vs, _ in factors for v in vs}))
    cells = math.prod(sizes[v] for v in names)
    if cells > MAX_JOINT_CELLS:
        raise ValueError(f"joint table over {names} needs {cells} cells (> {MAX_JOINT_CELLS})")
    total = np.zeros([sizes[v] for v in names])
    for vs, arr in factors:
        order = sorted(range(len(vs)), key=lambda i: vs[i])
        arr = np.transpose(arr, order) if vs else arr
        present = {vs[i] for i in order}
        shape = [sizes[v] if v in present else 1 for v in names]
        total = total + np.reshape(arr, shape)
    return names, total


def _eliminate(factors: Sequence[_Factor], sizes: Mapping[str, int], keep: Sequence[str] = ()) -> _Factor:
    """Sum (in log space) over every variable not in `keep`. Returns a factor over sorted(keep)."""
    factors = list(factors)
    keep_set = set(keep)
    while True:
        todo = {v for vs, _ in factors for v in vs} - keep_set
        if not todo:
            break

        def cost(v: str) -> tuple[int, str]:
            joint = {u for vs, _ in factors if v in vs for u in vs}
            return math.prod(sizes[u] for u in joint), v

        v = min(todo, key=cost)
        touching = [f for f in factors if v in f[0]]
        factors = [f for f in factors if v not in f[0]]
        names, arr = _combine(touching, sizes)
        ax = names.index(v)
        factors.append((names[:ax] + names[ax + 1 :], logsumexp(arr, axis=ax)))
    return _combine(factors, sizes)


# --- Laplace integral over jointly marginalised weak parameters ----------------------------------


class _CellsResult(NamedTuple):
    log_z: np.ndarray  # per cell: ln of the integral of N(u; 0, I) exp(log_l(u)) du
    u: np.ndarray  # per cell: mode, shape (cells, d)
    cov: np.ndarray  # per cell: posterior covariance of u, shape (cells, d, d)
    ok: np.ndarray  # per cell: a positive definite Hessian was reached


def _laplace_cells(
    log_l: Callable[[np.ndarray], np.ndarray], n_cells: int, h0: np.ndarray, *, tol: float = 2e-3, max_iter: int = 12, relevant_nats: float = 45.0
) -> _CellsResult:
    """Per cell c: ln of the integral of N(u; 0, I) exp(log_l(u)[c]) du, by Newton's method plus
    Laplace's formula. `log_l(U)[c]` is the log likelihood of cell c at U[c] (U has shape
    (cells, d)); every cell has its own iteration and all cells are evaluated together.

    psi(u) = log_l(u) - |u|^2 / 2 is maximised with gradients and Hessians from central
    differences (1 + 2 d + d (d - 1) evaluations each; `h0` are the first step sizes, later ones
    are half a posterior sd). When the Newton decrement g' A^-1 g / 2 is below `tol` nats the
    result is psi(u) + decrement - ln det(A) / 2 with A = -Hessian of psi; this is exact for a
    Gaussian integrand. Steps are limited to MAX_NEWTON_STEP prior sd and followed by a
    backtracking line search; directions of non-positive curvature use |curvature|.
    A cell that cannot come within `relevant_nats` of the best converged cell in one more step
    is not iterated further, and the iteration ends once all unfinished cells together cannot
    add 1e-5 to the sum over cells (their one-step gain is used as the estimate). Such cells,
    and cells that reach no proper mode in `max_iter` iterations, have `ok = False` and the
    value psi at their last point with curvatures below the prior's (1) replaced by 1.
    Everything is deterministic.
    """
    d = h0.size
    u = np.zeros((n_cells, d))
    h = np.tile(np.asarray(h0, dtype=float), (n_cells, 1))
    eye = np.eye(d)
    f0 = log_l(u)
    out_z = np.full(n_cells, -np.inf)
    out_u = u.copy()
    out_cov = np.tile(eye, (n_cells, 1, 1))
    ok = np.zeros(n_cells, dtype=bool)
    done = np.zeros(n_cells, dtype=bool)
    for it in range(max_iter):
        fp = np.stack([log_l(u + h * eye[i]) for i in range(d)], axis=1)
        fm = np.stack([log_l(u - h * eye[i]) for i in range(d)], axis=1)
        grad = (fp - fm) / (2.0 * h) - u
        a = np.zeros((n_cells, d, d))
        a[:, range(d), range(d)] = 1.0 - (fp - 2.0 * f0[:, None] + fm) / h**2
        for i in range(d):
            for j in range(i + 1, d):
                both = h * (eye[i] + eye[j])
                mixed = (log_l(u + both) + log_l(u - both) - fp[:, i] - fm[:, i] - fp[:, j] - fm[:, j] + 2.0 * f0) / (
                    2.0 * h[:, i] * h[:, j]
                )
                a[:, i, j] = a[:, j, i] = -mixed
        psi0 = f0 - 0.5 * np.sum(u * u, axis=1)
        w, v = np.linalg.eigh(a)
        w_safe = np.maximum(np.abs(w), 0.05)
        step = np.einsum("cab,cb->ca", v, np.einsum("cba,cb->ca", v, grad) / w_safe)
        norm = np.linalg.norm(step, axis=1)
        step = step * np.minimum(1.0, MAX_NEWTON_STEP / np.maximum(norm, 1e-300))[:, None]
        slope = np.sum(grad * step, axis=1)
        converged = (w[:, 0] > 1e-8) & (norm <= MAX_NEWTON_STEP) & (0.5 * slope < tol)
        # Not converged: psi at the current point, curvatures below the prior's (1) replaced by 1.
        w_floor = np.maximum(w, 1.0)
        value = np.where(
            converged, psi0 + 0.5 * slope - 0.5 * np.sum(np.log(np.where(converged[:, None], w, 1.0)), axis=1),
            psi0 - 0.5 * np.sum(np.log(w_floor), axis=1),
        )
        fresh = ~done
        out_z[fresh] = value[fresh]
        out_u[fresh] = (u + np.where(converged[:, None], step, 0.0))[fresh]
        out_cov[fresh] = np.einsum("cab,cb,cdb->cad", v, 1.0 / np.where(converged[:, None], w, w_floor), v)[fresh]
        ok |= fresh & converged
        done |= converged
        if ok.any():
            # Stop iterating cells that cannot come within `relevant_nats` of the best converged
            # cell, and stop altogether once all unfinished cells together cannot add 1e-5.
            reach = psi0 + slope
            done |= reach < np.max(out_z[ok]) - relevant_nats
            if not done.all() and logsumexp(reach[~done]) < logsumexp(out_z[ok]) - 11.5:
                break
        if done.all() or it == max_iter - 1:
            break
        t = np.where(done, 0.0, 1.0)
        for _ in range(8):  # backtracking line search on psi, per cell
            cand = u + t[:, None] * step
            f_cand = log_l(cand)
            bad = (t > 0.0) & (f_cand - 0.5 * np.sum(cand * cand, axis=1) < psi0 + 1e-4 * t * slope)
            if not bad.any():
                break
            t = np.where(bad, 0.5 * t, t)
        u, f0 = cand, f_cand
        h = 0.5 / np.sqrt(np.maximum(np.einsum("cab,cb,cab->ca", v, w_safe, v), 1e-12))
    return _CellsResult(out_z, out_u, out_cov, ok)


# --- a hypothesis prepared for a list of probes --------------------------------------------------


def _family(families: Mapping[str, ProbeFamily], spec: ProbeSpec) -> ProbeFamily:
    try:
        return families[spec.family]
    except KeyError:
        raise KeyError(f"no probe family {spec.family!r} in the families mapping") from None


def _predict(fam: ProbeFamily, spec: ProbeSpec, params: Mapping[str, Any], timing: DeviceTiming, shape=()) -> list:
    out = [np.asarray(p, dtype=float) for p in fam.predict(spec, params, timing)]
    out = [np.array(np.broadcast_to(p, shape)) if p.shape != tuple(shape) else p for p in out]
    for p in out:
        if not np.all(np.isfinite(p)):
            raise ValueError(f"family {fam.name!r} predicted a non-finite probability")
    return out


def _spec_key(spec: ProbeSpec) -> tuple:
    return (spec.family, spec.target, tuple(spec.qubits), tuple(spec.neighbours), json.dumps(spec.settings, sort_keys=True, default=str))


def _stats_key(stats: Sequence[Sequence[Statistic]]) -> tuple:
    return tuple(tuple((int(s.k), int(s.n)) for s in st) for st in stats)


@dataclass(frozen=True)
class _Group:
    """Probes connected through integrated parameters or jointly marginalised weak parameters."""

    probes: tuple[int, ...]  # indices into PreparedHypothesis.specs, canonical order
    gvars: tuple[str, ...]  # sorted
    joint: tuple[str, ...]  # sorted names of jointly marginalised weak parameters
    cells: int  # sum of table sizes


class _ProbePosterior(NamedTuple):
    """Posterior summary of one probe: predictions on the cells that carry posterior mass.

    All arrays share one shape (the probe's grid, or a flat list of joint cells). `sel` picks the
    same cells out of an array on the probe's full grid. `spread[j]` is the posterior variance of
    prediction j caused by the group's jointly marginalised parameters (None: there are none).
    """

    p: list[np.ndarray]
    rho: list[np.ndarray]
    w: np.ndarray  # posterior weights of the cells, sum 1
    sel: tuple
    spread: list[np.ndarray] | None


@dataclass
class _GroupDetail:
    probes: dict[int, _ProbePosterior]
    axes: dict[str, tuple[np.ndarray, np.ndarray]]  # parameter -> (values, posterior weights), weights sum to 1
    fitted_joint: float  # sum over joint parameters of 1 - posterior var / prior var, each clipped to [0, 1]
    marginal: Callable[[Sequence[str]], np.ndarray]  # normalised weights on the FULL grid of some of the group's axes


@dataclass
class _GroupView:
    """One group of probes evaluated for one data set."""

    group: _Group
    log_z: float
    detail: Callable[[], _GroupDetail]  # computed on demand (goodness of fit, posterior)
    ok: bool = True  # False: a joint integral carrying more than 1e-4 of the mass reached no proper mode


class PreparedHypothesis:
    """Everything about (hypothesis, probes) that does not depend on the measured counts.

    Build once, then call `log_marginal` for any number of count sets (this is what makes
    `expected_evidence_db` affordable). `shots[i]` is the number of shots of probe i; it steers
    the grid resolution and the classification of weak parameters, not the likelihood.

    Attributes
    ----------
    axes, sizes:      grid of every integrated (strong, prior var > 0) parameter.
    tables:           per probe, predictions on its grid with weak-role parameters at their means.
    step_in_sigmas:   grid step of an integrated parameter in units of the smallest Cramer-Rao sd
                      its probes can reach. Values above SAFE_STEP_SIGMAS mean the caps of
                      QuadConfig left the grid too coarse; `tests/evidence` shows the false-accept
                      bound degrading from about 4 upwards, in the anti-conservative direction
                      when this is an alternative hypothesis.
    weak_sharing:     for every weak-role parameter with prior var > 0, the sharing measure
                      X = sqrt(I^2 - sum_s i_s^2), where i_s = n c_s^2 / Var(k_s / n) is the
                      Fisher information of statistic s about the parameter in units of its prior
                      sd (largest value over the grid) and I = sum_s i_s. X is the size (nats)
                      of the cross terms the per-statistic approximation drops; it is 0 for a
                      parameter that enters one statistic only.
    joint:            name -> (mean, sd) of the weak-role parameters that are marginalised jointly
                      (X > QuadConfig.joint_weak).
    laplace_failures: number of joint integrals whose Hessian never became positive definite.
    warn_laplace:     if True (default) the first such integral raises a QuadratureWarning.
                      `EvidenceModel` sets it to False and reports through `quadrature_issues`.
    """

    def __init__(
        self,
        specs: Sequence[ProbeSpec],
        shots: Sequence[int] | int,
        hypothesis: Hypothesis,
        families: Mapping[str, ProbeFamily],
        timing: DeviceTiming,
        discrepancy: Mapping[str, float] | None = None,
        quad: QuadConfig | None = None,
        *,
        keep_sensitivities: bool = False,
    ):
        self.hypothesis = hypothesis
        self._keep_sens = keep_sensitivities
        self.specs = list(specs)
        self.quad = quad or DEFAULT_QUAD
        self._families = families
        self._timing = timing
        self._disc = dict(discrepancy or {})
        shots_list = [int(shots)] * len(self.specs) if isinstance(shots, (int, np.integer)) else [int(s) for s in shots]
        if len(shots_list) != len(self.specs):
            raise ValueError("shots must be one number or one per spec")
        self._shots = shots_list
        # Probes are processed in an order that depends on their content only, so results do not
        # depend on the order in which the caller lists them (not even in the last bit).
        self._keys = [_spec_key(s) for s in self.specs]
        self._order = sorted(range(len(self.specs)), key=lambda i: self._keys[i])
        self.laplace_failures = 0
        self.warn_laplace = True
        self._memo: tuple[tuple, dict] = ((), {})
        self._groups_cache: dict[tuple | None, list[_Group]] = {}
        self._envelopes: dict[int, tuple[list[np.ndarray], list[np.ndarray]]] = {}

        # Split the parameters of every probe into integrated (grid), fixed and weak-role ones.
        self._means: list[dict[str, float]] = []
        self._grid_vars: list[tuple[str, ...]] = []
        self._weak: list[list[tuple[str, float, float]]] = []  # (name, mean, sd) with sd > 0
        ranges: dict[str, tuple[float, float, float, float]] = {}  # name -> (mean, sd, lo, hi)
        for spec in self.specs:
            fam = _family(families, spec)
            strong = tuple(dict.fromkeys(fam.strong_params(spec)))
            weak = [w for w in dict.fromkeys(fam.weak_params(spec)) if w not in strong]
            means: dict[str, float] = {}
            gvars: list[str] = []
            for name in strong:
                m, v = hypothesis.prior(name)
                means[name] = float(_clip(name, m))
                if v > 0.0:
                    sd = math.sqrt(v)
                    lo, hi = _range(m, sd, name, self.quad.k_sigma)
                    if hi > lo:
                        ranges[name] = (m, sd, lo, hi)
                        gvars.append(name)
            lin = []
            for name in weak:
                m, v = hypothesis.prior(name)
                means[name] = float(_clip(name, m))
                if v > 0.0:
                    lin.append((name, m, math.sqrt(v)))
            self._means.append(means)
            self._grid_vars.append(tuple(gvars))
            self._weak.append(lin)

        counts = self._plan(ranges, shots_list)
        self.axes: dict[str, _Axis] = {
            name: _make_axis(name, m, sd, lo, hi, counts[name]) for name, (m, sd, lo, hi) in ranges.items()
        }
        self.sizes = {name: ax.values.size for name, ax in self.axes.items()}
        self._classify_weak()
        self.tables = [self._build_table(i) for i in range(len(self.specs))]
        self._has_s2 = [[bool(np.any(x > 0.0)) for x in t.s2] for t in self.tables]

    # -- grid resolution -------------------------------------------------------------------------

    def _plan(self, ranges: Mapping[str, tuple[float, float, float, float]], shots: Sequence[int]) -> dict[str, int]:
        """Points per integrated parameter: step <= step_sigmas / sqrt(max Fisher information).

        The Fisher information of a probe about one parameter is maximised over that parameter's
        range (48 midpoints) AND over the joint range of the probe's other integrated parameters
        (their prior mean plus 24 midpoints each for one other parameter, 8 each for more), so a
        sensitivity that vanishes at the prior mean of a co-parameter is still seen.
        """
        q = self.quad
        n_min = max(2, round(q.n_min * q.scale))
        n_max = max(n_min, round(q.n_max * q.scale))
        max_cells = max(n_min, round(q.max_cells * q.scale))
        info = {name: 0.0 for name in ranges}
        probe_pts = 48
        for i in self._order:
            spec = self.specs[i]
            fam = _family(self._families, spec)
            disc2 = float(self._disc.get(spec.family, 0.0)) ** 2
            n = max(1, shots[i])
            gvars = self._grid_vars[i]
            for name in gvars:
                others = [v for v in gvars if v != name]
                co_pts = 24 if len(others) == 1 else 8
                shape = (probe_pts,) + tuple(co_pts + 1 for _ in others)
                params: dict[str, Any] = dict(self._means[i])
                for ax, other in enumerate(others, start=1):
                    m_o, _, lo_o, hi_o = ranges[other]
                    edges = np.linspace(lo_o, hi_o, co_pts + 1)
                    pts = np.concatenate([0.5 * (edges[:-1] + edges[1:]), [min(max(m_o, lo_o), hi_o)]])
                    view = [1] * len(shape)
                    view[ax] = co_pts + 1
                    params[other] = pts.reshape(view)
                _, _, lo, hi = ranges[name]
                edges = np.linspace(lo, hi, probe_pts + 1)
                mid = (0.5 * (edges[:-1] + edges[1:])).reshape((probe_pts,) + (1,) * len(others))
                h = (hi - lo) * 1e-4
                params[name] = mid + 0.5 * h
                up = _predict(fam, spec, params, self._timing, shape)
                params[name] = mid - 0.5 * h
                dn = _predict(fam, spec, params, self._timing, shape)
                fisher = np.zeros(shape)
                for pu, pd in zip(up, dn):
                    pm = np.clip(0.5 * (pu + pd), P_FLOOR, 1 - P_FLOOR)
                    fisher += n * ((pu - pd) / h) ** 2 / (pm * (1 - pm) + (n - 1) * disc2)
                info[name] += float(fisher.max())
        counts = {}
        wanted = {}
        for name, (_, _, lo, hi) in ranges.items():
            wanted[name] = (hi - lo) * math.sqrt(info[name]) * q.scale
            counts[name] = int(min(n_max, max(n_min, math.ceil(wanted[name] / q.step_sigmas))))
        # Respect the per-table cell limit; parameters shared between probes shrink for all of them.
        for _ in range(64):
            changed = False
            for i in self._order:
                gvars = self._grid_vars[i]
                cells = math.prod(counts[v] for v in gvars)
                if gvars and cells > max_cells:
                    f = (max_cells / cells) ** (1.0 / len(gvars))
                    for v in gvars:
                        new = max(n_min, math.floor(counts[v] * f))
                        changed |= new != counts[v]
                        counts[v] = new
            if not changed:
                break
        # Grid step in units of the smallest Cramer-Rao sd (independent of `scale`).
        self.step_in_sigmas = {name: wanted[name] / q.scale / counts[name] for name in counts}
        return counts

    # -- tables ----------------------------------------------------------------------------------

    def _grid_params(self, i: int, idx: Mapping[str, np.ndarray | None] | None = None) -> tuple[dict[str, Any], tuple[int, ...]]:
        """Parameter dict of probe i with its integrated parameters as broadcastable grid arrays
        (restricted to the cells `idx[v]` if given) and everything else at the prior mean."""
        gvars = self._grid_vars[i]
        params: dict[str, Any] = dict(self._means[i])
        shape = []
        for ax, v in enumerate(gvars):
            values = self.axes[v].values
            if idx is not None and idx.get(v) is not None:
                values = values[idx[v]]
            view = [1] * len(gvars)
            view[ax] = values.size
            params[v] = values.reshape(view)
            shape.append(values.size)
        return params, tuple(shape)

    def _slopes(self, i: int, params: Mapping[str, Any], shape: tuple[int, ...], names: Sequence[tuple[str, float, float]]):
        """Per weak-role parameter: list (per statistic) of secant slope of p times the prior sd,
        taken over mean -+ 1 sd clipped to the parameter's bounds."""
        spec = self.specs[i]
        fam = _family(self._families, spec)
        out: dict[str, list[np.ndarray]] = {}
        for name, m, sd in names:
            lo, hi = float(_clip(name, m - sd)), float(_clip(name, m + sd))
            if not hi > lo:
                continue
            p_hi = _predict(fam, spec, {**params, name: hi}, self._timing, shape)
            p_lo = _predict(fam, spec, {**params, name: lo}, self._timing, shape)
            out[name] = [(a - b) / (hi - lo) * sd for a, b in zip(p_hi, p_lo)]
        return out

    def _classify_weak(self) -> None:
        """Decide which weak-role parameters are marginalised jointly (see class docstring)."""
        q = self.quad
        per_stat: dict[str, list[float]] = {}
        sds: dict[str, tuple[float, float]] = {}
        for i in self._order:
            if not self._weak[i]:
                continue
            spec = self.specs[i]
            fam = _family(self._families, spec)
            # A thinned grid is enough to find the largest information.
            gvars = self._grid_vars[i]
            per_axis = max(2, int(4096 ** (1.0 / max(1, len(gvars)))))
            idx = {
                v: np.unique(np.round(np.linspace(0, self.sizes[v] - 1, min(self.sizes[v], per_axis))).astype(int))
                for v in gvars
            }
            params, shape = self._grid_params(i, idx)
            p0 = [np.clip(p, P_FLOOR, 1.0 - P_FLOOR) for p in _predict(fam, spec, params, self._timing, shape)]
            n = max(1, self._shots[i])
            disc2 = float(self._disc.get(spec.family, 0.0)) ** 2
            slopes = self._slopes(i, params, shape, self._weak[i])
            for name, m, sd in self._weak[i]:
                sds[name] = (m, sd)
                for c, p in zip(slopes.get(name, []), p0):
                    per_stat.setdefault(name, []).append(float(np.max(n * c**2 / (p * (1.0 - p) + (n - 1) * disc2))))
        self.weak_sharing: dict[str, float] = {}
        self._weak_info: dict[str, float] = {}
        for name in sorted(sds):
            vals = np.array(per_stat.get(name, [0.0]))
            total = float(vals.sum())
            self._weak_info[name] = total
            self.weak_sharing[name] = math.sqrt(max(total**2 - float(np.sum(vals**2)), 0.0))
        self.joint: dict[str, tuple[float, float]] = {
            name: sds[name] for name in sorted(sds) if self.weak_sharing[name] > q.joint_weak
        }
        # Cap the number of joint parameters per connected group of probes.
        self.dropped_joint: list[str] = []
        while True:
            over = [g for g in self._make_groups(self._order) if len(g.joint) > q.max_joint]
            if not over:
                break
            for g in over:
                for name in sorted(g.joint, key=lambda w: (self.weak_sharing[w], w))[: len(g.joint) - q.max_joint]:
                    del self.joint[name]
                    self.dropped_joint.append(name)
        self._joint_of = [tuple(name for name, _, _ in self._weak[i] if name in self.joint) for i in range(len(self.specs))]

    def _build_table(self, i: int) -> _Table:
        spec = self.specs[i]
        fam = _family(self._families, spec)
        gvars = self._grid_vars[i]
        params, shape = self._grid_params(i)
        p = _predict(fam, spec, params, self._timing, shape)
        s2 = [np.full(shape, float(self._disc.get(spec.family, 0.0)) ** 2) for _ in p]
        sens: list[dict[str, np.ndarray]] = [{} for _ in p]
        light = [w for w in self._weak[i] if w[0] not in self.joint]
        for name, slopes in self._slopes(i, params, shape, light).items():
            for j, slope_sd in enumerate(slopes):
                s2[j] += slope_sd**2
                if self._keep_sens:
                    sens[j][name] = slope_sd
        for j in range(len(p)):
            for ax in range(len(gvars)):
                if shape[ax] > 1:
                    s2[j] += np.gradient(p[j], axis=ax) ** 2 / 12.0
        pc = [np.clip(x, P_FLOOR, 1.0 - P_FLOOR) for x in p]
        rho = [np.minimum(s / (x * (1.0 - x)), RHO_MAX) for s, x in zip(s2, pc)]
        table = _Table(spec.family, gvars, pc, rho, s2)
        if self._keep_sens:
            table.sens = sens
        return table

    # -- groups ----------------------------------------------------------------------------------

    def _make_groups(self, probes: Sequence[int]) -> list[_Group]:
        joint_of = [tuple(n for n, _, _ in self._weak[i] if n in self.joint) for i in range(len(self.specs))]
        parent: dict[Any, Any] = {}

        def find(x):
            while parent.setdefault(x, x) != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for i in probes:
            for v in self._grid_vars[i] + joint_of[i]:
                parent[find(("p", i))] = find(("v", v))
            find(("p", i))
        members: dict[Any, list[int]] = {}
        for i in probes:  # `probes` is in canonical order, so the groups are as well
            members.setdefault(find(("p", i)), []).append(i)
        out = []
        for group in members.values():
            gvars = tuple(sorted({v for i in group for v in self._grid_vars[i]}))
            joint = tuple(sorted({v for i in group for v in joint_of[i]}))
            cells = sum(math.prod(self.sizes[v] for v in self._grid_vars[i]) for i in group)
            out.append(_Group(tuple(group), gvars, joint, cells))
        return out

    def _groups(self, subset: Sequence[int] | None) -> list[_Group]:
        key = None if subset is None else tuple(sorted(set(subset)))
        if key not in self._groups_cache:
            chosen = set(range(len(self.specs))) if key is None else set(key)
            self._groups_cache[key] = self._make_groups([i for i in self._order if i in chosen])
        return self._groups_cache[key]

    # -- evaluation ------------------------------------------------------------------------------

    def _sorted_probes(self, group: _Group, skey: tuple) -> list[int]:
        return sorted(group.probes, key=lambda i: (self._keys[i], skey[i]))

    def _plain_factors(self, group: _Group, stats, skey) -> list[_Factor]:
        factors: list[_Factor] = [(self.tables[i].vars, self.tables[i].loglik(stats[i])) for i in self._sorted_probes(group, skey)]
        factors.extend(((v,), self.axes[v].logw) for v in group.gvars)
        return factors

    def _envelope(self, i: int) -> tuple[list[np.ndarray], list[np.ndarray]]:
        """Range [lo, hi] of every predicted probability of probe i on its full grid while each
        jointly marginalised parameter moves within +-prune_sigmas prior sd (single-parameter
        excursions added up, with a 25 % margin for cross terms)."""
        if i not in self._envelopes:
            spec = self.specs[i]
            fam = _family(self._families, spec)
            params, shape = self._grid_params(i)
            p0 = self.tables[i].p
            up = [np.zeros(shape) for _ in p0]
            dn = [np.zeros(shape) for _ in p0]
            for name in self._joint_of[i]:
                m, sd = self.joint[name]
                moved = [
                    _predict(fam, spec, {**params, name: float(_clip(name, m + s * self.quad.prune_sigmas * sd))}, self._timing, shape)
                    for s in (-1.0, 1.0)
                ]
                for j in range(len(p0)):
                    d_lo, d_hi = moved[0][j] - p0[j], moved[1][j] - p0[j]
                    up[j] += np.maximum(np.maximum(d_lo, d_hi), 0.0)
                    dn[j] += np.maximum(np.maximum(-d_lo, -d_hi), 0.0)
            self._envelopes[i] = ([p - 1.25 * x for p, x in zip(p0, dn)], [p + 1.25 * x for p, x in zip(p0, up)])
        return self._envelopes[i]

    def _envelope_tables(self, group: _Group, stats, skey):
        """Upper envelope of the group's likelihood over the joint parameters, for pruning.

        Every statistic's likelihood is replaced by its value at p*, the point nearest to k/n
        inside the range of p that the joint parameters can produce in that cell (`_envelope`),
        with the cell's extra variance s^2 unchanged. For a binomial cell this is the exact
        maximum over the range; for a beta-binomial cell it is the maximum up to the dependence
        of rho on p, which the pruning thresholds cover with a wide margin. The tests compare
        pruned and unpruned results.

        Returns (factors, joint, ln total): the envelope tables plus axis priors, the envelope on
        the product grid of the group's axes as (names, array) if that grid has at most
        ENUMERATE_CELLS cells (else None), and ln of the envelope's total mass.
        """
        factors: list[_Factor] = []
        for i in self._sorted_probes(group, skey):
            table = self.tables[i]
            lo, hi = self._envelope(i)
            _check_stats(stats[i], len(table.p), table.family)
            total = np.zeros(table.p[0].shape if table.p else ())
            for j, st in enumerate(stats[i]):
                k, n = int(st.k), int(st.n)
                if n == 0:
                    continue
                s2 = table.s2[j] if self._has_s2[i][j] else None
                total = total + _cells_loglik(k, n, np.clip(k / n, lo[j], hi[j]), s2)
            factors.append((table.vars, total))
        factors.extend(((v,), self.axes[v].logw) for v in group.gvars)
        sizes = {v: self.sizes[v] for v in group.gvars}
        if math.prod(sizes.values()) <= ENUMERATE_CELLS:
            joint = _combine(factors, sizes)
            return factors, joint, float(logsumexp(joint[1]))
        return factors, None, float(_eliminate(factors, sizes)[1])

    def _prune(self, group: _Group, envelope, threshold: float):
        """Cells whose envelope (see `_envelope_tables`) is at least exp(threshold).

        Returns (idx, cells, ln dropped, marginals): `idx[v]` are the surviving cells of axis v
        (by the axis marginal of the envelope, then by the joint cells if the product grid can
        be enumerated); `cells` is None or, per axis, the index into the full axis of every
        surviving joint cell; `dropped` is the envelope mass of everything that was dropped, an
        upper bound (as far as the envelope is one) of the posterior mass lost for joint
        parameters within +-prune_sigmas; `marginals[v]` is the ln axis marginal of the envelope.
        """
        factors, joint, _ = envelope
        dropped = [-math.inf]
        idx, marginals = {}, {}
        for v in group.gvars:
            if joint is not None:
                marg = logsumexp(joint[1], axis=tuple(a for a, name in enumerate(joint[0]) if name != v))
            else:
                marg = _eliminate(factors, self.sizes, (v,))[1]
            marginals[v] = marg
            keep = marg >= min(threshold, float(marg.max()))
            idx[v] = np.flatnonzero(keep)
            if joint is None and not keep.all():
                dropped.append(float(logsumexp(marg[~keep])))
        cells = None
        if joint is not None:
            names, arr = joint
            keep = arr >= min(threshold, float(arr.max()))
            if not keep.all():
                dropped.append(float(logsumexp(arr[~keep])))
            where = np.nonzero(keep)
            cells = {v: where[ax] for ax, v in enumerate(names)}
            idx = {v: np.unique(c) for v, c in cells.items()}
        return idx, cells, float(logsumexp(dropped)), marginals

    def _mode_boxes(self, group: _Group, envelope, threshold: float, idx, marginals) -> list[dict[str, np.ndarray]]:
        """Split the pruned grid `idx` into boxes that hold one mode each.

        An axis is split where its envelope marginal has two or more separated runs of cells
        within MODE_NATS of its maximum (at the lowest point between consecutive runs). Only
        axes whose resolution was set by the data are considered (more than n_min points; on an
        n_min axis the prior is too narrow to hold several likelihood modes). Boxes are the
        products of the segments; boxes without any cell above `threshold` in the envelope's
        marginal over the split axes are left out. Returns [idx] if nothing is split or more
        than MAX_MODE_BOXES boxes would result.
        """
        n_min = max(2, round(self.quad.n_min * self.quad.scale))
        segments: dict[str, list[np.ndarray]] = {}
        for v in group.gvars:
            marg = marginals[v]
            if self.sizes[v] <= n_min:
                continue
            high = np.concatenate([[False], marg >= marg.max() - MODE_NATS, [False]]).astype(int)
            starts, ends = np.flatnonzero(np.diff(high) == 1), np.flatnonzero(np.diff(high) == -1)  # runs [start, end)
            if starts.size < 2:
                continue
            cuts = [int(e + np.argmin(marg[e:s_next])) for e, s_next in zip(ends[:-1], starts[1:])]
            parts = [seg for seg in np.split(idx[v], np.searchsorted(idx[v], cuts)) if seg.size]
            if len(parts) > 1:
                segments[v] = parts
        if not segments or math.prod(len(x) for x in segments.values()) > MAX_MODE_BOXES:
            return [dict(idx)]
        names = tuple(sorted(segments))
        factors, _, _ = envelope
        sub = [(vs, arr[np.ix_(*[idx[v] for v in vs])] if vs else arr) for vs, arr in factors]
        _, marg = _eliminate(sub, {v: idx[v].size for v in group.gvars}, names)  # axes in sorted order = names
        occupied = marg >= min(threshold, float(marg.max()))
        boxes = []
        for combo in itertools.product(*[range(len(segments[v])) for v in names]):
            box = dict(idx)
            where = []
            for v, at in zip(names, combo):
                box[v] = segments[v][at]
                where.append(np.searchsorted(idx[v], box[v]))
            if occupied[np.ix_(*where)].any():
                boxes.append(box)
        return boxes or [dict(idx)]

    def _cell_context(self, group: _Group, stats, skey, cells: Mapping[str, np.ndarray], idx: Mapping[str, np.ndarray | None]):
        """Data for evaluating a group cell by cell.

        The axes in `cells` (the conditioning axes) are enumerated: `cells[v][c]` is the index
        into axis v of cell c. The group's other axes stay grids, restricted to `idx[v]` (None:
        whole axis), and are summed by variable elimination inside every cell. Every probe gets
        a table of shape (cells, *its other axes), evaluated at each cell's own value of the
        joint parameters. With no conditioning axes there is one cell (the whole grid).
        """
        n_cells = next(iter(cells.values())).size if cells else 1
        probes = []
        for i in self._sorted_probes(group, skey):
            table = self.tables[i]
            _check_stats(stats[i], len(table.p), table.family)
            rest = tuple(v for v in table.vars if v not in cells)
            shape = (n_cells,) + tuple(self.sizes[v] if (iv := idx.get(v)) is None else iv.size for v in rest)
            params: dict[str, Any] = dict(self._means[i])
            sel = []
            for v in table.vars:
                view = [1] * len(shape)
                if v in cells:
                    at = cells[v]
                    view[0] = n_cells
                else:
                    picked = idx.get(v)
                    at = np.arange(self.sizes[v]) if picked is None else picked
                    view[1 + rest.index(v)] = at.size
                sel.append(at.reshape(view))
                params[v] = self.axes[v].values[at].reshape(view)
            sel_t = tuple(sel)
            s2 = [(s[sel_t] if table.vars else s) if has else None for s, has in zip(table.s2, self._has_s2[i])]
            pos = [(name, group.joint.index(name), *self.joint[name]) for name in self._joint_of[i]]
            probes.append((i, params, shape, s2, pos, [(int(st.k), int(st.n)) for st in stats[i]], sel_t, rest))
        logw = np.zeros(n_cells)
        for v in cells:
            logw = logw + self.axes[v].logw[cells[v]]
        priors: list[_Factor] = [((_CELL,), logw)]
        sizes: dict[str, int] = {_CELL: n_cells}
        for v in group.gvars:
            if v not in cells:
                w = self.axes[v].logw if idx.get(v) is None else self.axes[v].logw[idx[v]]
                priors.append(((v,), w))
                sizes[v] = w.size
        return probes, priors, sizes, dict(cells), dict(idx)

    def _joint_tables(self, ctx, u: np.ndarray):
        """Per probe: predictions and log likelihood table with the joint parameters of cell c at
        mean + sd * u[c] (clipped to the parameters' bounds); exact `predict`, no linearisation."""
        out = []
        last_key, p = None, []
        for i, params, shape, s2, pos, kn, _, _ in ctx[0]:
            spec = self.specs[i]
            if self._keys[i] != last_key:  # probes are sorted by content: equal specs are adjacent and share cells
                values = dict(params)
                for name, at, m, sd in pos:
                    values[name] = _clip(name, m + sd * u[:, at]).reshape((shape[0],) + (1,) * (len(shape) - 1))
                p = _predict(_family(self._families, spec), spec, values, self._timing, shape)
                last_key = self._keys[i]
            total = np.zeros(shape)
            for j, (k, n) in enumerate(kn):
                if n > 0:
                    total = total + _cells_loglik(k, n, p[j], s2[j])
            out.append((i, p, total))
        return out

    def _cell_factors(self, ctx, tables) -> list[_Factor]:
        return [((_CELL, *probe[7]), ll) for (_, _, ll), probe in zip(tables, ctx[0])] + ctx[1]

    def _log_cells(self, ctx, u: np.ndarray) -> np.ndarray:
        """Per cell c: ln of (prior weight of the cell * likelihood summed over the group's other
        axes) with the joint parameters at u[c]."""
        return _eliminate(self._cell_factors(ctx, self._joint_tables(ctx, u)), ctx[2], (_CELL,))[1]

    def _evaluate_group(self, group: _Group, stats, skey) -> _GroupView:
        """ln P(statistics of the group | hypothesis).

        Without joint weak parameters: variable elimination over the grid. With them the grid is
        cut into parts, and the result is

            ln sum over parts and their cells c of integral of N(u; 0, I) F_c(u) du,

        where F_c(u) is prior * likelihood at joint parameters u, summed over whatever grid
        axes are not enumerated in the part, and the integral is done by `_laplace_cells`.
        The cut matters when the posterior over the grid has several modes (fringe aliases)
        that prefer different u: given the integrated parameters the likelihood is close to
        log-concave in u, whereas a grid sum over several modes is a mixture that one Laplace
        integral would misjudge. The parts are:
          * a product grid of at most `prune_cells` cells: one part, every grid cell is a cell;
          * else, after `_prune`: one part with every surviving joint cell as a cell, if there
            are at most CONDITION_ALL_CELLS of them;
          * else one part per mode box (`_mode_boxes`; a box is the whole pruned grid if no
            axis shows separated modes), with ONE integral over u per box around the sum over
            the box (this assumes one mode in u per box). The sum runs over the surviving joint
            cells inside the box if there are at most SHARED_CELLS of them in total, else over
            the box as a grid by variable elimination.
        """
        full: dict[str, np.ndarray | None] = {v: None for v in group.gvars}
        if not group.joint:
            factors = self._plain_factors(group, stats, skey)
            sizes = {v: self.sizes[v] for v in group.gvars}
            log_z = float(_eliminate(factors, sizes)[1])
            tables = {i: (self.tables[i].p, self.tables[i].rho, None) for i in group.probes}
            return _GroupView(group, log_z, lambda: self._grid_detail(group, full, sizes, factors, tables, 0.0))

        failed = False
        h0 = np.array([0.5 / math.sqrt(1.0 + self._weak_info[name]) for name in group.joint])

        def integrate(parts):
            nonlocal failed
            done = []
            for cells, idx, shared in parts:
                ctx = self._cell_context(group, stats, skey, cells, idx)
                n = ctx[2][_CELL]
                if not shared:
                    done.append((ctx, _laplace_cells(lambda u, ctx=ctx: self._log_cells(ctx, u), n, h0)))
                    continue
                # One integral for all cells of the part: the same u in every cell.
                one = _laplace_cells(
                    lambda u, ctx=ctx, n=n: logsumexp(self._log_cells(ctx, np.broadcast_to(u, (n, h0.size))), keepdims=True), 1, h0
                )
                u_all = np.tile(one.u, (n, 1))
                at_mode = self._log_cells(ctx, u_all)
                done.append(
                    (ctx, _CellsResult(at_mode - logsumexp(at_mode) + one.log_z[0], u_all, np.tile(one.cov, (n, 1, 1)), np.tile(one.ok, n)))
                )
            values = np.concatenate([res.log_z for _, res in done])
            log_z = float(logsumexp(values))
            if not np.concatenate([res.ok for _, res in done])[values > log_z - 9.2].all():
                # a cell carrying more than 1e-4 of the mass reached no proper mode
                failed = True
                self.laplace_failures += 1
                if self.laplace_failures == 1 and self.warn_laplace:
                    warnings.warn(
                        f"hypothesis {self.hypothesis.name!r}: the integral over the joint weak parameters {group.joint} "
                        "reached no proper mode; its value is approximate",
                        QuadratureWarning,
                        stacklevel=5,
                    )
            else:
                failed = False  # the second pass replaces the first
            return log_z, lambda: self._cell_detail(group, done)

        def choose(threshold):
            idx, cells, dropped, marginals = self._prune(group, envelope, threshold)
            n = next(iter(cells.values())).size if cells is not None else math.inf
            if n <= CONDITION_ALL_CELLS:
                return [(cells, idx, False)], dropped
            boxes = self._mode_boxes(group, envelope, threshold, idx, marginals)
            if n > SHARED_CELLS:
                return [({}, box, False) for box in boxes], dropped
            parts = []
            for box in boxes:
                inside = np.ones(n, dtype=bool)
                for v in group.gvars:
                    inside &= np.isin(cells[v], box[v])
                if inside.any():
                    parts.append(({v: c[inside] for v, c in cells.items()}, idx, True))
            return parts, dropped

        n_product = math.prod(self.sizes[v] for v in group.gvars)
        if n_product <= self.quad.prune_cells:
            grids = np.indices([self.sizes[v] for v in group.gvars]).reshape(len(group.gvars), n_product)
            log_z, detail = integrate([({v: grids[ax] for ax, v in enumerate(group.gvars)}, full, False)])
        else:
            # Pass 1: keep cells within PRUNE_NATS of the envelope's total. Pass 2, only if the
            # mass dropped in pass 1 is not shown to be below 1e-6 of the result: keep every cell
            # whose envelope could contribute 1e-7 of the pass-1 result divided by the number of
            # cells, which makes the dropped mass negligible whatever the first pass missed.
            envelope = self._envelope_tables(group, stats, skey)
            parts, dropped = choose(envelope[2] - PRUNE_NATS)
            log_z, detail = integrate(parts)
            if dropped > log_z - 13.8:
                parts, dropped = choose(log_z - 16.1 - math.log(n_product * (2 + len(group.gvars))))
                log_z, detail = integrate(parts)
        return _GroupView(group, log_z, detail, not failed)

    def _grid_detail(self, group, idx, sizes, factors, tables, fitted_joint) -> _GroupDetail:
        def weights(keep):
            names, arr = _eliminate(factors, sizes, keep)
            return names, np.exp(arr - logsumexp(arr))

        def marginal(keep):
            names, w = weights(keep)
            out = np.zeros([self.sizes[v] for v in names])
            out[np.ix_(*[np.arange(self.sizes[v]) if idx[v] is None else idx[v] for v in names])] = w
            return out

        probes = {}
        for i in group.probes:
            vars_ = self._grid_vars[i]
            p, rho, spread = tables[i]
            if vars_:
                names, w = weights(vars_)
                w = np.transpose(w, [names.index(v) for v in vars_])
                sel = np.ix_(*[np.arange(self.sizes[v]) if idx[v] is None else idx[v] for v in vars_])
            else:
                w, sel = np.ones(()), ()
            probes[i] = _ProbePosterior(p, rho, w, sel, spread)
        axes = {}
        for v in group.gvars:
            values = self.axes[v].values
            axes[v] = (values if idx[v] is None else values[idx[v]], weights((v,))[1])
        return _GroupDetail(probes, axes, fitted_joint, marginal)

    def _cell_detail(self, group: _Group, parts) -> _GroupDetail:
        """Posterior summaries of a group with joint parameters: every cell of every part at the
        mode of its joint parameters, weighted by its share of the marginal; sensitivities of the
        predictions to the joint parameters from central differences of +-0.25 prior sd. Arrays
        are flattened and concatenated over the parts."""
        d = len(group.joint)
        step = 0.25
        total = logsumexp(np.concatenate([res.log_z for _, res in parts]))
        acc: dict[int, dict[str, list]] = {i: {"p": [], "rho": [], "w": [], "sel": [], "spread": []} for i in group.probes}
        acc_axes: dict[str, tuple[list, list]] = {v: ([], []) for v in group.gvars}
        moments: list[tuple[np.ndarray, np.ndarray, np.ndarray]] = []
        marginals = []
        for ctx, res in parts:
            probes_ctx, _, sizes, cells, idx = ctx
            at_mode = self._joint_tables(ctx, res.u)
            shifted = [
                (self._joint_tables(ctx, res.u + step * np.eye(d)[a]), self._joint_tables(ctx, res.u - step * np.eye(d)[a]))
                for a in range(d)
            ]
            factors = self._cell_factors(ctx, at_mode)
            w_cell = np.exp(res.log_z - total)
            moments.append((w_cell, res.u, np.einsum("caa->ca", res.cov)))

            def weights(keep, factors=factors, sizes=sizes, w_cell=w_cell):
                """Posterior over (cell, *keep): the cell's weight times the conditional given the cell."""
                names, arr = _eliminate(factors, sizes, (_CELL, *keep))
                arr = np.moveaxis(arr, names.index(_CELL), 0)
                rest = tuple(n for n in names if n != _CELL)
                arr = arr - logsumexp(arr.reshape(arr.shape[0], -1), axis=1).reshape((-1,) + (1,) * (arr.ndim - 1))
                return rest, np.exp(arr) * w_cell.reshape((-1,) + (1,) * (arr.ndim - 1))

            def marginal(keep, weights=weights, cells=cells, idx=idx):
                names = tuple(sorted(keep))
                rest, w = weights(tuple(v for v in names if v not in cells))
                index = []
                for v in names:
                    view = [1] * w.ndim
                    if v in cells:
                        at = cells[v]
                        view[0] = at.size
                    else:
                        at = np.arange(self.sizes[v]) if idx.get(v) is None else idx[v]
                        view[1 + rest.index(v)] = at.size
                    index.append(np.broadcast_to(at.reshape(view), w.shape))
                out = np.zeros([self.sizes[v] for v in names])
                np.add.at(out, tuple(index), w)
                return out

            marginals.append(marginal)
            for at, ((i, p, _), probe) in enumerate(zip(at_mode, probes_ctx)):
                shape = probe[2]
                pc = [np.clip(x, P_FLOOR, 1.0 - P_FLOOR) for x in p]
                rho = [np.zeros(shape) if s is None else np.minimum(s / (x * (1.0 - x)), RHO_MAX) for s, x in zip(probe[3], pc)]
                spread = []
                for j in range(len(p)):
                    load = np.stack([(shifted[a][0][at][1][j] - shifted[a][1][at][1][j]) / (2.0 * step) for a in range(d)], axis=-1)
                    spread.append(np.sum(np.einsum("c...a,cab->c...b", load, res.cov) * load, axis=-1))
                rest, w = weights(probe[7])
                w = np.transpose(w, [0] + [1 + rest.index(v) for v in probe[7]])
                a_i = acc[i]
                a_i["p"].append([x.ravel() for x in pc])
                a_i["rho"].append([x.ravel() for x in rho])
                a_i["spread"].append([x.ravel() for x in spread])
                a_i["w"].append(w.ravel())
                a_i["sel"].append([np.broadcast_to(x, shape).ravel() for x in probe[6]])
            for v in group.gvars:
                if v in cells:
                    values, w = self.axes[v].values[cells[v]], w_cell
                else:
                    values = self.axes[v].values if idx.get(v) is None else self.axes[v].values[idx[v]]
                    w = weights((v,))[1].sum(axis=0)
                acc_axes[v][0].append(values)
                acc_axes[v][1].append(w)

        def join(rows):  # list over parts of list over statistics -> list over statistics
            return [np.concatenate(col) for col in zip(*rows)]

        probes = {
            i: _ProbePosterior(join(a["p"]), join(a["rho"]), np.concatenate(a["w"]), tuple(join(a["sel"])), join(a["spread"]))
            for i, a in acc.items()
        }
        axes = {v: (np.concatenate(vals), np.concatenate(ws)) for v, (vals, ws) in acc_axes.items()}
        # Posterior of every joint parameter: mixture over cells of N(u_c, cov_c).
        w_all = np.concatenate([m[0] for m in moments])
        u_all = np.concatenate([m[1] for m in moments])
        mean = w_all @ u_all
        var = w_all @ (np.concatenate([m[2] for m in moments]) + u_all**2) - mean**2
        return _GroupDetail(
            probes, axes, float(np.sum(np.clip(1.0 - var, 0.0, 1.0))), lambda keep: sum(m(keep) for m in marginals)
        )

    def _views(self, stats: Sequence[Sequence[Statistic]], subset: Sequence[int] | None = None) -> list[_GroupView]:
        if len(stats) != len(self.specs):
            raise ValueError("need one list of statistics per spec")
        skey = _stats_key(stats)
        if self._memo[0] != skey:
            self._memo = (skey, {})
        cache = self._memo[1]
        out = []
        for group in self._groups(subset):
            if group not in cache:
                cache[group] = self._evaluate_group(group, stats, skey)
            out.append(cache[group])
        return out

    def log_marginal(self, stats: Sequence[Sequence[Statistic]], subset: Sequence[int] | None = None) -> float:
        """ln P(statistics | hypothesis) in nats; `subset` restricts to some probes (by index)."""
        return float(sum(view.log_z for view in self._views(stats, subset)))

    def joint_ok(self, stats: Sequence[Sequence[Statistic]], subset: Sequence[int] | None = None) -> bool:
        """False if a joint integral over weak parameters of this evaluation reached no proper mode
        (its value is then approximate). The evaluation is shared with `log_marginal` (cached)."""
        return all(view.ok for view in self._views(stats, subset))

    def posterior(self, stats: Sequence[Sequence[Statistic]], keep: Sequence[str]) -> tuple[tuple[str, ...], np.ndarray]:
        """Normalised posterior weights over the grid of `keep` (axes in sorted name order), with
        jointly marginalised weak parameters at their posterior mode."""
        names = tuple(sorted(set(keep)))
        out = np.ones([self.sizes[v] for v in names])
        for view in self._views(stats):
            mine = tuple(v for v in names if v in view.group.gvars)
            if mine:
                out = out * view.detail().marginal(mine).reshape([self.sizes[v] if v in mine else 1 for v in names])
        return names, out


def _split(observations_: Sequence[tuple[ProbeSpec, Sequence[Statistic]]]) -> tuple[list[ProbeSpec], list[list[Statistic]], list[int]]:
    specs = [o[0] for o in observations_]
    stats = [list(o[1]) for o in observations_]
    shots = [max((s.n for s in st), default=1) for st in stats]
    return specs, stats, shots


def log_marginal(
    observations: Sequence[tuple[ProbeSpec, Sequence[Statistic]]],
    hypothesis: Hypothesis,
    families: Mapping[str, ProbeFamily],
    timing: DeviceTiming,
    discrepancy: Mapping[str, float] | None = None,
    *,
    quad: QuadConfig | None = None,
) -> float:
    """ln P(statistics | hypothesis) in nats. See the module docstring for the exact likelihood.

    `discrepancy` maps family name -> extra sd of a probability (missing family: 0).
    The result does not depend on the order of `observations`.
    """
    specs, stats, shots = _split(observations)
    return PreparedHypothesis(specs, shots, hypothesis, families, timing, discrepancy, quad).log_marginal(stats)


# --- goodness of fit -----------------------------------------------------------------------------


def _gof_pvalue(prep: PreparedHypothesis, stats: Sequence[Sequence[Statistic]]) -> float:
    """Chi-square-type p-value of the statistics under one (the enrolled) hypothesis.

    T = posterior mean of sum_i (k_i - n_i p_i(theta, u))^2 / Var_i(theta), with the posterior over
    the integrated parameters theta taken on the grid and the posterior of the jointly
    marginalised weak parameters u taken as the Gaussian of the Laplace integral (prediction
    linearised in u around the mode). For a linear-Gaussian model T has mean equal to the number
    of statistics under the prior predictive, whatever the prior width, and it stays meaningful
    when the posterior has several modes (a plug-in of the posterior-mean prediction does not).
    The null distribution is approximated by a Pearson type III (shifted gamma) with
      mean = number of statistics,
      variance = (1 - fitted / number of statistics) * sum of the exact variances of the squared
                 residuals under each statistic's predictive pmf,
      third cumulant = the same factor * sum of their exact third central moments,
    where every integrated or jointly marginalised parameter counts as
    1 - (posterior var / prior var) fitted parameters. The exact moments matter for small
    counts, whose squared residuals are heavier-tailed than chi-square. (With
    GOF_THIRD_MOMENT = False, or a non-positive third cumulant, a scaled chi-square matching the
    first two moments is used, as before the audit.) The p-value is approximate: roughly uniform
    for honest data (see tests), slightly conservative (large) when parameters are effectively
    refitted. Its lower tail is still heavier than nominal: measured at model level, 6 of 13,200
    honest draws (16 to 128 shots) fell below 1e-4, against 1.3 expected (13 with the two-moment
    approximation). It is one-sided: answers that fit too well (no shot noise) are not flagged. Correlations between statistics caused by a common
    per-statistic weak parameter are added to the variance (needs tables built with
    `keep_sensitivities=True`).
    """
    t_stat, mean_t, var_t, k3_t, fitted = 0.0, 0.0, 0.0, 0.0, 0.0
    shared: list[dict[str, float]] = []  # per statistic: weak parameter -> correlation loading
    for view in prep._views(stats):
        detail = view.detail()
        for i in view.group.probes:
            post = detail.probes[i]
            w = post.w
            sens = prep.tables[i].sens
            for j, st in enumerate(stats[i]):
                n, k = int(st.n), int(st.k)
                if n == 0:
                    continue
                p, rho = post.p[j], post.rho[j]
                cell_var = n * p * (1 - p) * (1 + (n - 1) * rho)
                t_stat += float(np.sum(w * (k - n * p) ** 2 / cell_var))
                if post.spread is not None:
                    t_stat += float(np.sum(w * n * n * post.spread[j] / cell_var))
                mean_t += 1.0
                # Variance of the squared residual under a beta-binomial with posterior-mean moments.
                pbar = float(np.sum(w * p))
                base = n * pbar * (1 - pbar)
                var = float(np.sum(w * cell_var))
                rbar = 0.0 if n == 1 else min(max((var / base - 1.0) / (n - 1), 0.0), RHO_MAX)
                var = base * (1 + (n - 1) * rbar)
                if sens is not None:
                    shared.append({w_: float(np.sum(w * c[post.sel])) * n / math.sqrt(var) for w_, c in sens[j].items()})
                if n <= 100_000:
                    ks = np.arange(n + 1)
                    pmf = np.exp(stat_logpmf(ks, n, pbar, rbar))
                    z2 = (ks - n * pbar) ** 2 / var
                    m1 = float(np.sum(pmf * z2))
                    dz = z2 - m1
                    var_t += max(float(np.sum(pmf * dz * dz)), 0.0)
                    k3_t += float(np.sum(pmf * dz * dz * dz))
                else:
                    var_t += 2.0
                    k3_t += 8.0
        for name, (values, w) in detail.axes.items():
            ax = prep.axes[name]
            prior_w = np.exp(ax.logw)
            prior_var = float(np.sum(prior_w * ax.values**2) - np.sum(prior_w * ax.values) ** 2)
            post_var = float(np.sum(w * values**2) - np.sum(w * values) ** 2)
            if prior_var > 0.0:
                fitted += min(max(1.0 - post_var / prior_var, 0.0), 1.0)
        fitted += detail.fitted_joint
    if mean_t == 0.0:
        return 1.0
    shrink = max(mean_t - fitted, 0.5) / mean_t
    var_t = max(var_t * shrink, 1e-12)
    k3_t *= shrink
    # A per-statistic weak parameter moves all statistics that depend on it together. With
    # correlation r_ij of two residuals, Cov(z_i^2, z_j^2) = 2 r_ij^2 (Gaussian), which widens the
    # null distribution. (Small by construction: strongly shared parameters are marginalised jointly.)
    names = sorted({w_ for d in shared for w_ in d})
    if names:
        load = np.array([[d.get(w_, 0.0) for w_ in names] for d in shared])
        corr = np.clip(load @ load.T, -1.0, 1.0)
        np.fill_diagonal(corr, 0.0)
        var_t += 2.0 * float(np.sum(corr**2))
    if GOF_THIRD_MOMENT and k3_t > 0.0:
        # Pearson type III (shifted gamma) matching mean, variance and third cumulant.
        skew = k3_t / var_t**1.5
        shape = 4.0 / skew**2
        beta = math.sqrt(var_t / shape)
        shift = mean_t - shape * beta
        return float(gamma_dist.sf(max(t_stat - shift, 0.0) / beta, shape))
    scale = var_t / (2.0 * mean_t)
    dof = 2.0 * mean_t**2 / var_t
    return float(chi2.sf(t_stat / scale, dof))


# --- evidence ------------------------------------------------------------------------------------


class EvidenceModel:
    """Hypotheses prepared for a fixed list of probes; evaluates any number of count sets."""

    def __init__(
        self,
        specs: Sequence[ProbeSpec],
        shots: Sequence[int] | int,
        hypotheses: Sequence[Hypothesis],
        families: Mapping[str, ProbeFamily],
        timing: DeviceTiming,
        discrepancy: Mapping[str, float] | None = None,
        *,
        quad: QuadConfig | None = None,
        enrolled: str = "enrolled",
    ):
        names = [h.name for h in hypotheses]
        if len(set(names)) != len(names):
            raise ValueError("hypothesis names must be unique")
        if enrolled not in names:
            raise ValueError(f"no hypothesis named {enrolled!r}")
        if len(names) < 2:
            raise ValueError("need at least one alternative hypothesis")
        self.specs = list(specs)
        self.enrolled = enrolled
        self.prepared = {
            h.name: PreparedHypothesis(
                self.specs, shots, h, families, timing, discrepancy, quad, keep_sensitivities=h.name == enrolled
            )
            for h in hypotheses
        }
        for hname, prep in self.prepared.items():
            prep.warn_laplace = False  # reported by `quadrature_issues`, only where it matters
            if prep.dropped_joint:
                warnings.warn(
                    f"hypothesis {hname!r}: more than {prep.quad.max_joint} strongly shared weak parameters in one "
                    f"group; {prep.dropped_joint} fall back to the per-statistic approximation",
                    QuadratureWarning,
                    stacklevel=2,
                )
        coarse = self.coarsest_step()
        if coarse[2] > SAFE_STEP_SIGMAS:
            warnings.warn(
                f"hypothesis {coarse[0]!r}: grid of {coarse[1]!r} has a step of {coarse[2]:.1f} Cramer-Rao sd "
                f"(> {SAFE_STEP_SIGMAS}); raise QuadConfig.max_cells / n_max or use fewer shots per probe",
                QuadratureWarning,
                stacklevel=2,
            )

    def coarsest_step(self) -> tuple[str, str, float]:
        """(hypothesis, parameter, grid step in Cramer-Rao sd) of the coarsest grid; ("", "", 0) if
        nothing is integrated."""
        worst = ("", "", 0.0)
        for hname, prep in self.prepared.items():
            for pname_, step in prep.step_in_sigmas.items():
                if step > worst[2]:
                    worst = (hname, pname_, step)
        return worst

    def coarse_grids(self) -> list[str]:
        """One message per hypothesis whose coarsest grid step exceeds SAFE_STEP_SIGMAS."""
        out = []
        for hname, prep in self.prepared.items():
            worst = max(prep.step_in_sigmas.items(), key=lambda kv: (kv[1], kv[0]), default=("", 0.0))
            if worst[1] > SAFE_STEP_SIGMAS:
                out.append(
                    f"hypothesis {hname!r}: grid of {worst[0]!r} has a step of {worst[1]:.1f} Cramer-Rao sd "
                    f"(> {SAFE_STEP_SIGMAS})"
                )
        return out

    def quadrature_issues(
        self, stats: Sequence[Sequence[Statistic]], identity: Mapping[str, float] | None = None
    ) -> list[str]:
        """Reasons why the evidence of `stats` is unreliable; empty if there are none.

        See "Reliability flags" in the module docstring for what is listed. Marginals restricted
        to a subset of the probes (per_family_db) are not looked at. `identity` is the result of
        `identity_db(stats)` if the caller has it already.
        """
        identity = self.identity_db(stats) if identity is None else identity
        finite = [v for v in identity.values() if not math.isnan(v)]
        limit = (min(finite) if finite else -math.inf) + ISSUE_MARGIN_DB
        out = self.coarse_grids()
        for hname, prep in self.prepared.items():
            # NaN compares False, so a hypothesis without a usable value counts as relevant.
            if hname != self.enrolled and identity[hname] > limit:
                continue
            if prep.dropped_joint:
                out.append(
                    f"hypothesis {hname!r}: weak parameters {sorted(prep.dropped_joint)} are strongly shared but "
                    "treated per statistic"
                )
            if not prep.joint_ok(stats):
                out.append(
                    f"hypothesis {hname!r}: an integral over its joint weak parameters {sorted(prep.joint)} "
                    "reached no proper mode; its value is approximate"
                )
        return out

    def log_marginals(self, stats: Sequence[Sequence[Statistic]]) -> dict[str, float]:
        """ln P(statistics | hypothesis) in nats for every hypothesis."""
        return {name: prep.log_marginal(stats) for name, prep in self.prepared.items()}

    def identity_db(self, stats: Sequence[Sequence[Statistic]]) -> dict[str, float]:
        lm = self.log_marginals(stats)
        return {name: DB_PER_NAT * (lm[self.enrolled] - v) for name, v in lm.items() if name != self.enrolled}

    def gof_pvalue(self, stats: Sequence[Sequence[Statistic]]) -> float:
        """Goodness-of-fit p-value of the statistics under the enrolled hypothesis (see `_gof_pvalue`)."""
        return _gof_pvalue(self.prepared[self.enrolled], stats)

    def evaluate(
        self,
        stats: Sequence[Sequence[Statistic]],
        *,
        binding_db: float | None = None,
        issues: list[str] | None = None,
    ) -> Evidence:
        """Evidence of one count set. Every entry of `quadrature_issues(stats)` is raised as a
        QuadratureWarning and appended to `issues` if a list is given."""
        identity = self.identity_db(stats)
        found = self.quadrature_issues(stats, identity)
        for msg in found:
            warnings.warn(msg, QuadratureWarning, stacklevel=2)
        if issues is not None:
            issues.extend(found)
        strongest = min(identity, key=lambda a: (identity[a], a))
        per_family: dict[str, float] = {}
        for fam in sorted({s.family for s in self.specs}):
            subset = [i for i, s in enumerate(self.specs) if s.family == fam]
            num = self.prepared[self.enrolled].log_marginal(stats, subset)
            den = self.prepared[strongest].log_marginal(stats, subset)
            per_family[fam] = DB_PER_NAT * (num - den)
        return Evidence(
            identity_db=identity,
            min_db=identity[strongest],
            binding_db=binding_db,
            gof_pvalue=self.gof_pvalue(stats),
            n_statistics=sum(1 for st in stats for s in st if s.n > 0),
            per_family_db=per_family,
        )


def compute_evidence(
    observations: Sequence[tuple[ProbeSpec, Sequence[Statistic]]],
    hypotheses: Sequence[Hypothesis],
    families: Mapping[str, ProbeFamily],
    timing: DeviceTiming,
    discrepancy: Mapping[str, float] | None = None,
    *,
    binding_db: float | None = None,
    quad: QuadConfig | None = None,
    issues: list[str] | None = None,
) -> Evidence:
    """Evidence of the hypothesis named "enrolled" against every other hypothesis.

    identity_db[alt] = 10 log10 P(data | enrolled) / P(data | alt); min_db is the minimum.
    gof_pvalue is computed under the enrolled hypothesis.

    per_family_db[f] is the same ratio against the strongest alternative (the one attaining
    min_db) using only the probes of family f. It is informational only and no verdict uses it:
    families that share parameters are marginalised separately there, so the values need not add
    up to min_db, and a single family can be clearly negative for honest data (measured: readout
    at -7 to -11 dB after 24 h of drift while min_db was 87 dB or more).

    `issues`: a list that receives `EvidenceModel.quadrature_issues` (pass the result to
    `decide(..., quadrature_ok=not issues)`). Without it, a grid coarser than SAFE_STEP_SIGMAS
    raises QuadratureError (a ValueError); the other issues are QuadratureWarnings only.
    """
    specs, stats, shots = _split(observations)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", QuadratureWarning)  # the same findings are reported below
        model = EvidenceModel(specs, shots, hypotheses, families, timing, discrepancy, quad=quad)
    if issues is None:
        coarse = model.coarse_grids()
        if coarse:
            raise QuadratureError(
                "; ".join(coarse) + "; raise QuadConfig.max_cells / n_max, use fewer shots per probe, "
                "or pass issues=[] and treat the result as not acceptable"
            )
    return model.evaluate(stats, binding_db=binding_db, issues=issues)


def evidence_for_transcript(
    challenge: Challenge,
    transcript: Transcript,
    fingerprint: Fingerprint,
    families: Mapping[str, ProbeFamily],
    *,
    public: PublicCalibration | None = None,
    others: Sequence[Fingerprint] = (),
    age_s: float | None = None,
    stamp_changed: bool | None = None,
    drift_model: _drift.DriftModel | None = None,
    binding_db: float | None = None,
    quad: QuadConfig | None = None,
    issues: list[str] | None = None,
) -> Evidence:
    """observations -> build_hypotheses -> compute_evidence for one attestation.

    Defaults: age = transcript.received_at - fingerprint.created_at; `stamp_changed` is true when
    `public` is given and its stamp differs from the fingerprint's. Timing and discrepancy come
    from the fingerprint. `issues` as in `compute_evidence`; `others` as in `build_hypotheses`.
    """
    if age_s is None:
        age_s = max(0.0, transcript.received_at - fingerprint.created_at)
    if stamp_changed is None:
        stamp_changed = public is not None and public.stamp != fingerprint.calibration_stamp
    hyps = build_hypotheses(
        fingerprint, public, age_s, others, stamp_changed, now=transcript.received_at, drift_model=drift_model
    )
    obs = observations(challenge, transcript, families)
    return compute_evidence(
        obs,
        hyps,
        families,
        fingerprint.public.timing,
        fingerprint.discrepancy,
        binding_db=binding_db,
        quad=quad,
        issues=issues,
    )


# --- decision ------------------------------------------------------------------------------------


def decide(
    evidence: Evidence,
    challenge: Challenge | None = None,
    accept_db: float = ACCEPT_DB,
    reject_db: float = REJECT_DB,
    *,
    quadrature_ok: bool = True,
) -> Verdict:
    """ACCEPT if min_db >= accept_db and gof_pvalue >= 1e-4; REJECT if min_db <= reject_db; else
    INCONCLUSIVE. Any non-ACCEPT result of a challenge flagged stale is reported as STALE.

    REJECT does not depend on gof_pvalue. ACCEPT needs a finite min_db and a gof_pvalue that is
    a number: NaN in either, or min_db = +inf, gives INCONCLUSIVE. `quadrature_ok=False` (the
    evaluation reported quadrature issues, see `compute_evidence`) also turns ACCEPT into
    INCONCLUSIVE; REJECT is kept.
    """
    min_db, gof = evidence.min_db, evidence.gof_pvalue
    if quadrature_ok and math.isfinite(min_db) and min_db >= accept_db and gof >= GOF_MIN_PVALUE:
        return Verdict.ACCEPT
    if min_db <= reject_db:  # False for NaN
        verdict = Verdict.REJECT
    else:
        verdict = Verdict.INCONCLUSIVE
    if challenge is not None and challenge.stale:
        return Verdict.STALE
    return verdict


# --- expected evidence by simulation from a hypothesis -------------------------------------------


def simulate_statistics(
    specs: Sequence[ProbeSpec],
    shots: Sequence[int] | int,
    hypothesis: Hypothesis,
    families: Mapping[str, ProbeFamily],
    timing: DeviceTiming,
    discrepancy: Mapping[str, float] | None,
    rng: np.random.Generator,
) -> list[list[Statistic]]:
    """One synthetic data set drawn from a hypothesis.

    Every parameter is drawn once from its Gaussian prior (clipped to its bounds) and shared by
    all probes. Without discrepancy every statistic is an independent binomial draw at the
    predicted probability. With discrepancy sd s = `discrepancy[family]` > 0 every statistic is
    drawn from the beta-binomial that the likelihood uses for model error: p is clipped to
    [P_FLOOR, 1 - P_FLOOR], rho = min(s^2 / (p (1 - p)), RHO_MAX), q ~ Beta(p m, (1 - p) m) with
    m = 1 / rho - 1, k ~ Binomial(n, q). The generator and the likelihood are then the same
    distribution, which the Markov bound on the Bayes factor requires. (An additive Gaussian
    error p + N(0, s^2) is not that distribution: near p = 0 or 1 it gives k >= 1 far more often
    than the rho-capped beta-binomial allows, and the bound then fails; see KNOWN_LIMITS.md.)
    Correlations between statistics of one probe are not simulated.
    """
    shots_list = [int(shots)] * len(specs) if isinstance(shots, (int, np.integer)) else [int(s) for s in shots]
    drawn: dict[str, float] = {}
    out: list[list[Statistic]] = []
    for spec, n in zip(specs, shots_list):
        fam = _family(families, spec)
        names = dict.fromkeys(tuple(fam.strong_params(spec)) + tuple(fam.weak_params(spec)))
        for name in names:
            if name not in drawn:
                m, v = hypothesis.prior(name)
                drawn[name] = float(_clip(name, m + math.sqrt(v) * rng.standard_normal() if v > 0 else m))
        probs = _predict(fam, spec, {name: drawn[name] for name in names}, timing)
        disc = float((discrepancy or {}).get(spec.family, 0.0))
        stats = []
        for j, p in enumerate(probs):
            pj = min(max(float(p), 0.0), 1.0)
            if disc > 0:
                pj = min(max(pj, P_FLOOR), 1.0 - P_FLOOR)
                rho = min(disc * disc / (pj * (1.0 - pj)), RHO_MAX)
                if rho >= RHO_MIN:
                    m = 1.0 / rho - 1.0
                    pj = float(rng.beta(pj * m, (1.0 - pj) * m))
            stats.append(Statistic(f"sim{j}", int(rng.binomial(n, pj)), n))
        out.append(stats)
    return out


def simulated_evidence_db(
    specs: Sequence[ProbeSpec],
    shots: Sequence[int] | int,
    hypotheses: Sequence[Hypothesis],
    families: Mapping[str, ProbeFamily],
    timing: DeviceTiming,
    discrepancy: Mapping[str, float] | None = None,
    *,
    n_sim: int = 8,
    seed: int = 0,
    source: str = "enrolled",
    quad: QuadConfig | None = None,
) -> np.ndarray:
    """min_db of `n_sim` data sets simulated from the hypothesis named `source` (decibans)."""
    model = EvidenceModel(specs, shots, hypotheses, families, timing, discrepancy, quad=quad)
    src = next(h for h in hypotheses if h.name == source)
    rng = np.random.default_rng(seed)
    out = np.empty(n_sim)
    for r in range(n_sim):
        stats = simulate_statistics(specs, shots, src, families, timing, discrepancy, rng)
        out[r] = min(model.identity_db(stats).values())
    return out


def expected_evidence_db(
    specs: Sequence[ProbeSpec],
    shots: Sequence[int] | int,
    hypotheses: Sequence[Hypothesis],
    families: Mapping[str, ProbeFamily],
    timing: DeviceTiming,
    discrepancy: Mapping[str, float] | None = None,
    *,
    n_sim: int = 8,
    seed: int = 0,
    statistic: str = "mean",
    quad: QuadConfig | None = None,
) -> float:
    """Expected identity evidence (min over alternatives, decibans) of an honest attestation.

    Data are simulated from the "enrolled" hypothesis, i.e. from the fingerprint with its
    estimation and drift uncertainty, with `numpy.random.default_rng(seed)`. `statistic` is
    "mean" or "median" over the `n_sim` simulated attestations. The Monte Carlo error of the
    result is roughly (spread of min_db) / sqrt(n_sim); the marginal likelihoods themselves are
    deterministic.
    """
    if not specs:
        return 0.0
    db = simulated_evidence_db(
        specs, shots, hypotheses, families, timing, discrepancy, n_sim=n_sim, seed=seed, quad=quad
    )
    if statistic == "mean":
        return float(np.mean(db))
    if statistic == "median":
        return float(np.median(db))
    raise ValueError("statistic must be 'mean' or 'median'")


def expected_db_for_challenge(
    fingerprint: Fingerprint,
    challenge: Challenge,
    families: Mapping[str, ProbeFamily] | None = None,
    *,
    public: PublicCalibration | None = None,
    others: Sequence[Fingerprint] = (),
    age_s: float | None = None,
    stamp_changed: bool | None = None,
    drift_model: _drift.DriftModel | None = None,
    n_sim: int = 8,
    seed: int = 0,
    statistic: str = "mean",
    quad: QuadConfig | None = None,
) -> float:
    """Expected identity evidence of `challenge` at its enrollment age (decibans).

    Usable as `challenge.derive_challenge(expected_db_fn=...)` (bind extra arguments with
    functools.partial). Age defaults to challenge.issued_at - fingerprint.created_at. With
    `families=None` the registered families of `qattest.probes` are used (imported lazily).
    """
    if families is None:
        from . import probes  # lazy: this module stays generic over families

        families = {f.name: f for f in probes.registry.all()}
    if age_s is None:
        age_s = max(0.0, challenge.issued_at - fingerprint.created_at)
    if stamp_changed is None:
        stamp_changed = public is not None and public.stamp != fingerprint.calibration_stamp
    hyps = build_hypotheses(
        fingerprint, public, age_s, others, stamp_changed, now=challenge.issued_at, drift_model=drift_model
    )
    specs = [s for plan in challenge.circuits for s in plan.specs]
    return expected_evidence_db(
        specs,
        challenge.shots,
        hyps,
        families,
        fingerprint.public.timing,
        fingerprint.discrepancy,
        n_sim=n_sim,
        seed=seed,
        statistic=statistic,
        quad=quad,
    )


__all__ = [
    "ACCEPT_DB",
    "DB_PER_NAT",
    "ISSUE_MARGIN_DB",
    "REJECT_DB",
    "SAFE_STEP_SIGMAS",
    "EvidenceModel",
    "Hypothesis",
    "Observation",
    "PreparedHypothesis",
    "QuadConfig",
    "QuadratureError",
    "QuadratureWarning",
    "build_hypotheses",
    "compute_evidence",
    "decide",
    "evidence_for_transcript",
    "expected_db_for_challenge",
    "expected_evidence_db",
    "ideal_hypothesis",
    "log_marginal",
    "observations",
    "simulate_statistics",
    "simulated_evidence_db",
    "stat_logpmf",
]
