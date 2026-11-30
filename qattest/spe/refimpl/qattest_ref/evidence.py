"""Evidence and decision (docs/PROTOCOL.md section 7).

A hypothesis gives every parameter a prior (mean, variance). The marginal likelihood of one target
group (all probes that share a target qubit) is computed by deterministic nested 1-D grid
quadrature over the oscillating parameters:

    delta:t          outer grid, shared by every Ramsey probe of the group
    zz:t-j           one inner grid per excited neighbour j, conditional on delta
    eps:t            its own grid over the amplify probes

Every other parameter is weak: it sits at its prior mean and its prior variance is linearised
into the variance of each statistic, together with the family `discrepancy` and binomial variance.
There is no Monte Carlo anywhere.

Changes made after the first real-hardware runs (see "Contract changes" in PROTOCOL.md):

* Junk mixture. A share of qubits change frequency within minutes or do not follow the model at
  all (4 of 36 on ibm_fez). Each group's likelihood is (1 - JUNK_PRIOR) * model + JUNK_PRIOR * flat,
  under every hypothesis, so one bad qubit cannot push an honest device to REJECT.
* Correlated readout (`roc`) is not evidence. The double-flip statistics are skipped.
* The `public` hypothesis gets a wide readout-error prior. Published readout errors are stale, and
  without this every device beats its own public calibration for that reason alone.
* The identity claim is the margin over `population` and `other:<id>`. The margins over `public`
  and `ideal` say only that the device is not a simulator of the published numbers.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Sequence

import numpy as np
from scipy.special import logsumexp
from scipy.stats import chi2 as _chi2

from qattest import probes
from .drift import drift_var, resets_on_recalibration
from qattest.interfaces import Statistic
from qattest.model.params import IDEAL_VALUE, is_hidden
from qattest.program import split_counts
from qattest.types import (
    Challenge,
    Evidence,
    Fingerprint,
    ProbeSpec,
    PublicCalibration,
    Transcript,
    Verdict,
    pkind,
    pname,
)

ACCEPT_DB = 30.0
REJECT_DB = -20.0
GOF_MIN_PVALUE = 1e-4
JUNK_PRIOR = 0.1  # prior probability that a target group does not follow the model at all
PUBLIC_READOUT_SIGMA = 0.03  # absolute sd of e0/e1 under the `public` hypothesis
PUBLIC_REL_SIGMA = 0.15  # relative sd of other public values under any hypothesis that uses them
PHASE_STEP = 0.15  # rad: largest phase change between neighbouring grid points
GRID_SIGMAS = 6.0
GRID_MAX = 4001
SKIP_LABEL_PREFIXES = ("dflip",)
DB = 10.0 / math.log(10.0)

Prior = Mapping[str, tuple[float, float]]  # name -> (mean, variance)
Group = list[tuple[ProbeSpec, list[Statistic]]]


# ------------------------------------------------------------------------------------- data
def groups_from_transcript(challenge: Challenge, transcript: Transcript, creg: str = "att") -> dict[int, Group]:
    """Reduce every probe of a transcript to statistics, grouped by target qubit."""
    if len(challenge.circuits) != len(transcript.results):
        raise ValueError("transcript and challenge have different numbers of circuits")
    groups: dict[int, Group] = {}
    for plan, res in zip(challenge.circuits, transcript.results):
        if not plan.specs:
            continue
        counts = res.registers[creg]
        for spec, (a, b) in zip(plan.specs, plan.spec_slices):
            stats = probes.get(spec.family).reduce(spec, split_counts(counts, a, b))
            groups.setdefault(spec.target, []).append((spec, stats))
    return groups


def _names(group: Group) -> list[str]:
    out: dict[str, None] = {}
    for spec, _ in group:
        fam = probes.get(spec.family)
        for n in (*fam.strong_params(spec), *fam.weak_params(spec)):
            out[n] = None
    return list(out)


# ------------------------------------------------------------------------------------- priors
def hypothesis_prior(
    hypothesis: str,
    names: Sequence[str],
    fingerprint: Fingerprint,
    *,
    public_now: Optional[PublicCalibration] = None,
    age_s: float = 0.0,
    stamp_changed: bool = False,
    other: Optional[Fingerprint] = None,
) -> dict[str, tuple[float, float]]:
    """Prior (mean, variance) of every name under `hypothesis`.

    `hypothesis` is "enrolled", "public", "ideal", "population" or "other" (with `other` given).
    """
    pub = (public_now or fingerprint.public).values
    est = fingerprint.param_map()
    pop = fingerprint.population
    oth = other.param_map() if other is not None else {}
    out: dict[str, tuple[float, float]] = {}

    def fluctuating(name: str) -> tuple[float, float]:
        # The verifier's best knowledge of a public-kind value: measured at enrollment, else published.
        if name in est:
            e = est[name]
            return e.mean, e.var + drift_var(name, age_s, value=e.mean)
        v = float(pub[name])
        return v, (PUBLIC_REL_SIGMA * v) ** 2

    for name in names:
        kind = pkind(name)
        hidden = is_hidden(name)
        if hypothesis == "ideal":
            out[name] = (IDEAL_VALUE[kind], 0.0)
        elif hypothesis == "public":
            if hidden:
                out[name] = (0.0, 0.0)
            else:
                v = float(pub[name])
                var = (PUBLIC_REL_SIGMA * v) ** 2
                if kind in ("e0", "e1"):
                    var += PUBLIC_READOUT_SIGMA**2
                out[name] = (v, var)
        elif not hidden:
            out[name] = fluctuating(name)
        elif hypothesis == "enrolled":
            pm, pv = pop.get(kind, (0.0, 0.0))
            if name not in est or (stamp_changed and resets_on_recalibration(name)):
                out[name] = (pm, pv)
            else:
                e = est[name]
                out[name] = (e.mean, e.var + drift_var(name, age_s, pop_var=pv))
        elif hypothesis == "population":
            out[name] = tuple(pop.get(kind, (0.0, 0.0)))  # type: ignore[assignment]
        elif hypothesis == "other":
            if other is None:
                raise ValueError("hypothesis 'other' needs the other fingerprint")
            pm, pv = other.population.get(kind, pop.get(kind, (0.0, 0.0)))
            if name in oth and not resets_on_recalibration(name):
                e = oth[name]
                out[name] = (e.mean, e.var + drift_var(name, age_s, pop_var=pv))
            else:
                out[name] = (pm, pv)
        else:
            raise ValueError(f"unknown hypothesis {hypothesis!r}")
    return out


# ------------------------------------------------------------------------------------- likelihood
def _grid(mean: float, var: float, step: float) -> tuple[np.ndarray, np.ndarray]:
    """Points and log-weights of a normal prior. A zero variance gives one point."""
    if not var > 0.0:
        return np.array([mean]), np.array([0.0])
    sd = math.sqrt(var)
    n = int(math.ceil(2 * GRID_SIGMAS * sd / step)) + 1
    n = min(max(n, 9), GRID_MAX) | 1
    x = np.linspace(mean - GRID_SIGMAS * sd, mean + GRID_SIGMAS * sd, n)
    lw = -0.5 * ((x - mean) / sd) ** 2
    return x, lw - logsumexp(lw)


def _log_normal(freq: np.ndarray | float, p: np.ndarray, n: int, extra_var: float) -> np.ndarray:
    pc = np.clip(p, 0.5 / n, 1.0 - 0.5 / n)
    v = pc * (1.0 - pc) / n + extra_var
    return -0.5 * np.log(2 * math.pi * v) - 0.5 * (freq - p) ** 2 / v


def _used(stats: Sequence[Statistic]) -> list[int]:
    return [i for i, s in enumerate(stats) if not s.label.startswith(SKIP_LABEL_PREFIXES)]


def _weak_var(spec: ProbeSpec, prior: Prior, grid_names: set[str], timing, n_stats: int) -> np.ndarray:
    """Linearised variance of each statistic from the weak parameters, at the prior means."""
    fam = probes.get(spec.family)
    means = {n: m for n, (m, _) in prior.items()}
    out = np.zeros(n_stats)
    for name in (*fam.strong_params(spec), *fam.weak_params(spec)):
        if name in grid_names:
            continue
        m, var = prior[name]
        if not var > 0.0 or not math.isfinite(m):
            continue
        h = 0.5 * math.sqrt(var)
        if not is_hidden(name):
            h = min(h, 0.5 * abs(m)) if m != 0 else h
        if h <= 0:
            continue
        hi = dict(means); hi[name] = m + h
        lo = dict(means); lo[name] = m - h
        ph = fam.predict(spec, hi, timing)
        pl = fam.predict(spec, lo, timing)
        d = np.array([float(np.asarray(a) - np.asarray(b)) for a, b in zip(ph, pl)]) / (2 * h)
        out += d**2 * var
    return out


@dataclass
class GroupResult:
    loglik: float  # log marginal likelihood of the model part (no junk mixture)
    by_family: dict[str, float]
    resid: list[float] = field(default_factory=list)  # standardised residuals at the grid maximum
    n_fitted: int = 0


def group_marginal(group: Group, prior: Prior, timing, discrepancy: Mapping[str, float]) -> GroupResult:
    """Log marginal likelihood of one target group under `prior`."""
    t = group[0][0].target
    means = {n: m for n, (m, _) in prior.items()}
    d_name, e_name = pname("delta", t), pname("eps", t)
    ramsey = [(s, st) for s, st in group if s.family == "ramsey"]
    amplify = [(s, st) for s, st in group if s.family == "amplify"]
    rest = [(s, st) for s, st in group if s.family not in ("ramsey", "amplify")]
    by_family: dict[str, float] = {}
    resid: list[float] = []
    n_fitted = 0

    def terms(spec, stats, grid_params: dict[str, np.ndarray], shape):
        """Sum over the used statistics of the log density, broadcast to `shape`."""
        fam = probes.get(spec.family)
        prm: dict[str, Any] = dict(means); prm.update(grid_params)
        ps = fam.predict(spec, prm, timing)
        wv = _weak_var(spec, prior, set(grid_params), timing, len(stats))
        disc2 = float(discrepancy.get(spec.family, 0.0)) ** 2
        total = np.zeros(shape)
        parts = []
        for i in _used(stats):
            s = stats[i]
            p = np.broadcast_to(np.asarray(ps[i], dtype=float), shape)
            total = total + _log_normal(s.k / s.n, p, s.n, wv[i] + disc2)
            parts.append((s, p, wv[i] + disc2))
        return total, parts

    def residuals(parts, index):
        for s, p, extra in parts:
            pv = float(p[index]) if p.shape else float(p)
            pc = min(max(pv, 0.5 / s.n), 1 - 0.5 / s.n)
            resid.append((s.k / s.n - pv) / math.sqrt(pc * (1 - pc) / s.n + extra))

    if ramsey:
        tau_max = max(int(s.settings["tau_dt"]) for s, _ in ramsey) * timing.dt
        step = PHASE_STEP / max(tau_max, 1e-9)
        dg, dlw = _grid(*prior[d_name], step)
        nd = len(dg)
        n_fitted += nd > 1
        total = dlw.copy()
        keep = []
        for spec, stats in (x for x in ramsey if x[0].settings.get("excite") is None):
            ll, parts = terms(spec, stats, {d_name: dg}, (nd,))
            total += ll
            keep.append((parts, None))
        for j in sorted({s.settings["excite"] for s, _ in ramsey if s.settings.get("excite") is not None}):
            z_name = pname("zz", t, j)
            zg, zlw = _grid(*prior[z_name], step)
            n_fitted += len(zg) > 1
            inner = np.broadcast_to(zlw[None, :], (nd, len(zg))).copy()
            jparts = []
            for spec, stats in (x for x in ramsey if x[0].settings.get("excite") == j):
                ll, parts = terms(spec, stats, {d_name: dg[:, None], z_name: zg[None, :]}, (nd, len(zg)))
                inner += ll
                jparts.append(parts)
            total += logsumexp(inner, axis=1)
            keep.append((jparts, inner))
        by_family["ramsey"] = float(logsumexp(total))
        di = int(np.argmax(total))
        for parts, inner in keep:
            if inner is None:
                residuals(parts, di)
            else:
                zi = int(np.argmax(inner[di]))
                for pp in parts:
                    residuals(pp, (di, zi))
    if amplify:
        n_max = max(2 * int(s.settings["n"]) + 1 for s, _ in amplify)
        eg, elw = _grid(*prior[e_name], 0.1 / n_max)
        n_fitted += len(eg) > 1
        total = elw.copy()
        keep2 = []
        for spec, stats in amplify:
            ll, parts = terms(spec, stats, {e_name: eg}, (len(eg),))
            total += ll
            keep2.append(parts)
        by_family["amplify"] = float(logsumexp(total))
        ei = int(np.argmax(total))
        for parts in keep2:
            residuals(parts, ei)
    for spec, stats in rest:
        ll, parts = terms(spec, stats, {}, ())
        by_family[spec.family] = by_family.get(spec.family, 0.0) + float(ll)
        residuals(parts, ())
    return GroupResult(loglik=float(sum(by_family.values())), by_family=by_family, resid=resid, n_fitted=int(n_fitted))


def _mix(loglik: float) -> float:
    """Group log-likelihood with the junk mixture. The flat component has density 1 per statistic."""
    return float(np.logaddexp(math.log1p(-JUNK_PRIOR) + loglik, math.log(JUNK_PRIOR)))


# ------------------------------------------------------------------------------------- evidence
def evaluate_groups(
    fingerprint: Fingerprint,
    groups: Mapping[int, Group],
    *,
    public_now: Optional[PublicCalibration] = None,
    age_s: float = 0.0,
    stamp_changed: bool = False,
    others: Sequence[Fingerprint] = (),
) -> tuple[Evidence, dict[str, Any]]:
    """Evidence from reduced statistics. Returns (Evidence, details) with per-group numbers."""
    timing = fingerprint.public.timing
    disc = fingerprint.discrepancy
    hyps: list[tuple[str, str, Optional[Fingerprint]]] = [
        ("enrolled", "enrolled", None), ("ideal", "ideal", None), ("public", "public", None), ("population", "population", None),
    ]
    hyps += [(f"other:{o.enrollment_id}", "other", o) for o in others if o.enrollment_id != fingerprint.enrollment_id]
    total = {h: 0.0 for h, _, _ in hyps}
    fam_ll: dict[str, dict[str, float]] = {h: {} for h, _, _ in hyps}
    per_group: dict[int, dict[str, float]] = {}
    resid: list[float] = []
    resid_all: list[float] = []
    n_fit = n_fit_all = n_stats = junk = 0
    for t in sorted(groups):
        group = groups[t]
        names = _names(group)
        row: dict[str, float] = {}
        for h, kind, o in hyps:
            prior = hypothesis_prior(kind, names, fingerprint, public_now=public_now, age_s=age_s, stamp_changed=stamp_changed, other=o)
            r = group_marginal(group, prior, timing, {} if kind == "ideal" else disc)
            row[h] = _mix(r.loglik)
            total[h] += row[h]
            for f, v in r.by_family.items():
                fam_ll[h][f] = fam_ll[h].get(f, 0.0) + v
            if h == "enrolled":
                p_junk = JUNK_PRIOR / math.exp(min(row[h], 700.0)) if row[h] > -700 else 1.0
                row["p_junk"] = min(1.0, p_junk)
                n_stats += len(r.resid)
                resid_all += r.resid; n_fit_all += r.n_fitted
                if row["p_junk"] > 0.5:
                    junk += 1
                else:
                    resid += r.resid; n_fit += r.n_fitted
        per_group[t] = row
    alts = [h for h, _, _ in hyps if h != "enrolled"]
    identity = {h: DB * (total["enrolled"] - total[h]) for h in alts}
    worst = min(identity, key=identity.get)  # type: ignore[arg-type]
    if not resid:  # every group looks like junk under the fingerprint: judge the fit on all of them
        resid, n_fit = resid_all, n_fit_all
    # Residuals are taken at the grid maximum. Under the enrolled prior most parameters are tightly
    # known, so they are not counted as fitted. This makes the gate slightly lenient, never strict.
    dof = max(1, len(resid))
    gof = float(_chi2.sf(float(np.sum(np.square(resid))), dof)) if resid else 1.0
    ev = Evidence(
        identity_db={h: float(v) for h, v in identity.items()},
        min_db=float(identity[worst]),
        gof_pvalue=gof,
        n_statistics=int(n_stats),
        per_family_db={f: float(DB * (v - fam_ll[worst].get(f, 0.0))) for f, v in fam_ll["enrolled"].items()},
    )
    details = {
        "groups": len(per_group),
        "junk_groups": junk,
        "worst": worst,
        "per_group_db": {t: {h: DB * (row["enrolled"] - row[h]) for h in alts} for t, row in per_group.items()},
        "p_junk": {t: row["p_junk"] for t, row in per_group.items()},
        "chi2": float(np.sum(np.square(resid))) if resid else 0.0,
        "dof": dof,
    }
    return ev, details


def compute_evidence(
    fingerprint: Fingerprint,
    challenge: Challenge,
    transcript: Transcript,
    *,
    public_now: Optional[PublicCalibration] = None,
    others: Sequence[Fingerprint] = (),
) -> Evidence:
    """Evidence of a transcript. `public_now` is the claimed backend's calibration at job time."""
    groups = groups_from_transcript(challenge, transcript)
    age = max(0.0, transcript.received_at - fingerprint.created_at)
    changed = public_now is not None and public_now.stamp != fingerprint.calibration_stamp
    return evaluate_groups(fingerprint, groups, public_now=public_now, age_s=age, stamp_changed=changed, others=others)[0]


def decide(
    evidence: Evidence,
    *,
    stale: bool = False,
    accept_db: float = ACCEPT_DB,
    reject_db: float = REJECT_DB,
    gof_min: float = GOF_MIN_PVALUE,
) -> Verdict:
    if evidence.min_db >= accept_db and evidence.gof_pvalue >= gof_min:
        return Verdict.ACCEPT
    if evidence.min_db <= reject_db:
        return Verdict.REJECT
    return Verdict.STALE if stale else Verdict.INCONCLUSIVE


# ------------------------------------------------------------------------------------- expected evidence
def expected_db(
    fingerprint: Fingerprint,
    challenge: Challenge,
    *,
    age_s: Optional[float] = None,
    stamp_changed: bool = False,
    draws: int = 5,
) -> float:
    """Median identity evidence against `population` that an honest device would give.

    Data are simulated from the fingerprint: strong parameters are drawn from the enrolled prior at
    the given age, counts are binomial with the family discrepancy added. The random stream is
    seeded by the challenge nonce, so the number is reproducible.
    """
    age = max(0.0, challenge.issued_at - fingerprint.created_at) if age_s is None else float(age_s)
    timing = fingerprint.public.timing
    rng = np.random.default_rng(int.from_bytes(bytes.fromhex(challenge.nonce)[:8], "big"))
    specs: dict[int, list[ProbeSpec]] = {}
    for plan in challenge.circuits:
        for spec in plan.specs:
            specs.setdefault(spec.target, []).append(spec)
    out = []
    for _ in range(max(1, draws)):
        groups: dict[int, Group] = {}
        for t, sl in specs.items():
            names = _names([(s, []) for s in sl])
            prior = hypothesis_prior("enrolled", names, fingerprint, age_s=age, stamp_changed=stamp_changed)
            truth = {n: (m + math.sqrt(v) * rng.standard_normal() if is_hidden(n) and v > 0 else m) for n, (m, v) in prior.items()}
            g: Group = []
            for spec in sl:
                fam = probes.get(spec.family)
                labels = [s.label for s in fam.reduce(spec, {"0" * len(spec.qubits): 1})]
                disc = float(fingerprint.discrepancy.get(spec.family, 0.0))
                stats = []
                for label, p in zip(labels, fam.predict(spec, truth, timing)):
                    pp = float(np.clip(float(np.asarray(p)) + disc * rng.standard_normal(), 0.0, 1.0))
                    stats.append(Statistic(label, int(rng.binomial(challenge.shots, pp)), challenge.shots))
                g.append((spec, stats))
            groups[t] = g
        ev, _ = evaluate_groups(fingerprint, groups, age_s=age, stamp_changed=stamp_changed)
        out.append(ev.identity_db["population"])
    return float(np.median(out))
