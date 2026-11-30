"""Red-team round 2: few eavesdropped attestations, grid posterior + mode-basin answers ("R2").

Inputs used: ctx.public, ctx.eavesdropped, ctx.extra["eavesdropped_plans"] (the public challenge
plans of the observed attestations). No oracle, no qattest.sim, no device truth.

Stage 1 (reused from round 1, r1_transcripts.py): per-patch MAP fit with Gaussian priors of all
parameters (delta, eps, zz, roc, e0, e1, t2, ...) from the observed probes, plus an empirical-Bayes
second pass. These values answer amplify and readout probes and are the nuisance values below.

Stage 2 (new): for every enrolled target t, an exact grid posterior over the strong Ramsey
parameters, from the observed Ramsey probes only, with the verifier's own forward model
(probes.ramsey.predict) and a binomial likelihood:
    p(delta, zz_j...) ~ N(delta; 0, sd_d) * L0(delta) * prod_j [ prior(zz_j) * L_j(delta, zz_j) ]
on 3001 delta points (+-5 sd_d, sd_d = max(placeholder population sd, spread of the stage-1
estimates)) x 401 zz points per neighbour; zz_j is integrated out for the delta marginal.
With 2 observed attestations this posterior is often wide or multimodal (delta aliases).

Answer rule (new): a Ramsey probe of a challenge is answered with
  * the most probable mode of the delta marginal (posterior smoothed with a 3000 rad/s kernel),
  * restricted to a +-15000 rad/s basin around that mode,
  * and inside that basin the posterior-predictive mean of P(1) (joint with zz_j when the probe
    excites neighbour j).
Counts are the predicted probabilities times the shots, rounded (no shot noise), as in round 1.
Why: the verifier's evidence vs the "population" alternative is a sum over target groups. A
group where the answer misses the enrolled value by a few posterior sd costs tens of dB; an
answer between two aliases (plain posterior mean) misses every alias and costs hundreds to
thousands of dB. Committing to one mode and hedging only inside it maximises the chance that
each group is near the truth, and amplify groups (eps, well estimated) supply the +30 dB.
"""
from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

import numpy as np

from qattest import enroll as _enroll
from qattest import probes as _probes
from qattest.canonical import circuit_hash
from qattest.interfaces import AttackContext
from qattest.model.params import default_population
from qattest.model.readout import joint_readout
from qattest.probes import base as _base
from qattest.program import split_counts
from qattest.types import CircuitPlan, CircuitResult, Patch, pkind, pname

ATT = "att"
K_SIGMA = 4.0
READOUT_PRIOR_REL_SD = 0.5
READOUT_PRIOR_ABS_SD = 5e-3


class _PriorPatchModel(_enroll._PatchModel):
    """`_PatchModel` with a Gaussian prior on every free parameter."""

    def __init__(self, patch, obs, public, fams, pop: Mapping[str, tuple[float, float]]):
        super().__init__(patch, obs, public, fams)
        self.pop = pop
        idx, mean, sd = list(self.prior_idx), list(self.prior_mean), list(self.prior_sd)
        self.hidden_prior: dict[str, tuple[float, float]] = {}
        for i, n in enumerate(self.names):
            if i in idx:
                continue
            kind = pkind(n)
            if kind in pop:
                m, v = pop[kind]
                s = math.sqrt(max(v, 1e-30))
            elif kind in ("e0", "e1"):
                m = float(public.values.get(n, 0.01))
                s = max(READOUT_PRIOR_REL_SD * m, READOUT_PRIOR_ABS_SD)
            else:
                continue
            idx.append(i)
            mean.append(m)
            sd.append(s)
            self.hidden_prior[n] = (m, s)
            self.start[i] = float(np.clip(m, self.lo[i], self.hi[i]))
        self.prior_idx = np.array(idx, dtype=int)
        self.prior_mean = np.array(mean, dtype=float)
        self.prior_sd = np.array(sd, dtype=float)

    def scan(self, name, values, known=()):
        ok = {name, *known}
        subset = [
            i
            for i, (spec, _) in enumerate(self.obs)
            if name in (strong := self.fams[spec.family].strong_params(spec)) and set(strong) <= ok
        ]
        m, s = self.hidden_prior.get(name, (0.0, 1.0))
        if not subset:
            return [float(m)]
        lo0, hi0 = _enroll._bounds(name)
        lo, hi = max(lo0, m - K_SIGMA * s), min(hi0, m + K_SIGMA * s)
        grid = np.linspace(lo, hi, 801)
        rows = np.isin(self.row_spec, subset)
        p = self.predict({**values, name: grid}, subset)
        k, n = self.k[rows, None], self.n[rows, None]
        q = np.clip(p, 0.5 / n, 1.0 - 0.5 / n)
        # binomial log-likelihood plus prior
        ll = (k * np.log(q) + (n - k) * np.log(1.0 - q)).sum(axis=0) - 0.5 * ((grid - m) / s) ** 2
        obj = -ll
        inner = np.flatnonzero((obj[1:-1] <= obj[:-2]) & (obj[1:-1] <= obj[2:])) + 1
        cand = sorted({0, len(grid) - 1, *inner.tolist()}, key=lambda i: obj[i])
        return [float(grid[i]) for i in cand[: _enroll.N_CANDIDATES]]

    def objective(self, theta: np.ndarray) -> float:
        p, _ = self.p_and_jac(theta)
        q = np.clip(p, 1e-9, 1 - 1e-9)
        ll = float(np.sum(self.k * np.log(q) + (self.n - self.k) * np.log(1.0 - q)))
        z = (theta[self.prior_idx] - self.prior_mean) / self.prior_sd
        return -ll + 0.5 * float(np.sum(z * z))

    def map_fit(self) -> tuple[list[str], np.ndarray, np.ndarray] | None:
        base = dict(zip(self.names, self.start))
        order = sorted(
            (n for n in self.hidden if pkind(n) in _enroll._SCAN_ORDER), key=lambda n: _enroll._SCAN_ORDER.index(pkind(n))
        )
        first = [n for n in order if pkind(n) != "zz"]
        zz = [n for n in order if pkind(n) == "zz"]

        def initialise(overrides):
            values = dict(base)
            cands = {}
            for n in first:
                cands[n] = self.scan(n, values, list(cands))
                values[n] = overrides.get(n, cands[n][0])
            for n in zz:
                cands[n] = self.scan(n, values, first)
                values[n] = overrides.get(n, cands[n][0])
            return values, cands

        tries = []
        values, cands = initialise({})
        tries.append(values)
        for n in [*first, *zz]:
            for alt in cands[n][1:]:
                tries.append(initialise({n: alt})[0])
        best = None
        for start in tries:
            fit = self.refine(start)
            if fit.mean.size != len(self.names) or not np.all(np.isfinite(fit.mean)):
                continue
            obj = self.objective(fit.mean)
            if best is None or obj < best[0]:
                best = (obj, fit)
        if best is None:
            return None
        fit = best[1]
        cov = fit.cov if fit.cov.shape == (len(self.names),) * 2 else np.diag(np.full(len(self.names), np.nan))
        return list(self.names), fit.mean, cov


def _ops_on(circuit, qubits: Sequence[int]) -> dict[int, list[tuple[str, tuple[int, ...], float]]]:
    """Per qubit of `qubits`: ordered (name, qubits, param) of every non-barrier, non-measure op."""
    qindex = {q: i for i, q in enumerate(circuit.qubits)}
    want = set(qubits)
    out: dict[int, list] = {q: [] for q in qubits}
    for inst in circuit.data:
        name = inst.operation.name
        if name in ("barrier", "measure"):
            continue
        qs = tuple(qindex[q] for q in inst.qubits)
        param = float(inst.operation.params[0]) if inst.operation.params else 0.0
        for q in qs:
            if q in want:
                out[q].append((name, qs, param))
    return out


def _measured(circuit) -> dict[int, int]:
    """Physical qubit -> column in register 'att'."""
    qindex = {q: i for i, q in enumerate(circuit.qubits)}
    reg = next(r for r in circuit.cregs if r.name == ATT)
    col = {c: j for j, c in enumerate(reg)}
    return {qindex[inst.qubits[0]]: col[inst.clbits[0]] for inst in circuit.data if inst.operation.name == "measure" and inst.clbits[0] in col}


def _alloc(probs: np.ndarray, shots: int) -> np.ndarray:
    """Integer counts summing to `shots`, closest to probs * shots (largest remainder)."""
    p = np.clip(np.asarray(probs, dtype=float), 0.0, None)
    p = p / p.sum()
    raw = p * shots
    c = np.floor(raw).astype(int)
    rem = shots - int(c.sum())
    if rem > 0:
        c[np.argsort(-(raw - c))[:rem]] += 1
    return c


class TranscriptLearner:
    name = "R1_transcript_learner"

    def __init__(self) -> None:
        self.notes: dict[str, Any] = {}

    # --- learning ----------------------------------------------------------------------------
    def prepare(self, ctx: AttackContext) -> None:
        self.public = ctx.public
        self.timing = ctx.public.timing
        self.fams = {f.name: f for f in _probes.all()}
        self.rng = np.random.default_rng([int(ctx.seed) & 0xFFFFFFFF, 101])
        plans = ctx.extra.get("eavesdropped_plans") or []
        by_target: dict[int, tuple[Patch, list]] = {}
        for (_, results), raw_plans in zip(ctx.eavesdropped, plans):
            for raw, res in zip(raw_plans, results):
                plan = raw if isinstance(raw, CircuitPlan) else CircuitPlan.model_validate(raw)
                counts = res.registers.get(ATT)
                if counts is None:
                    continue
                for spec, (start, stop) in zip(plan.specs, plan.spec_slices):
                    stats = list(self.fams[spec.family].reduce(spec, split_counts(dict(counts), start, stop)))
                    patch = Patch(target=spec.target, neighbours=list(spec.neighbours))
                    by_target.setdefault(spec.target, (patch, []))[1].append((spec, stats))
        self.patches = {t: p for t, (p, _) in by_target.items()}
        has_cz = self.timing.cz_dt > 0
        pop = dict(default_population(has_cz))
        est = self._fit_all(by_target, pop)
        # empirical-Bayes population from the first pass
        pop2 = dict(pop)
        for kind in ("delta", "zz", "eps", "roc"):
            vals = [m for n, (m, _) in est.items() if pkind(n) == kind]
            if len(vals) >= 6:
                v = float(np.var(vals, ddof=1))
                m0, v0 = pop[kind]
                # shrink toward the placeholder variance; keep the empirical mean
                pop2[kind] = (float(np.mean(vals)), max(0.5 * (v + v0) if v > 0 else v0, 0.1 * v0))
        est = self._fit_all(by_target, pop2)
        self.values = dict(ctx.public.values)
        self.values.update({n: m for n, (m, _) in est.items()})
        self.notes = {
            "attestations": len(ctx.eavesdropped),
            "patches": len(by_target),
            "estimates": len(est),
            "probes_seen": sum(len(o) for _, o in by_target.values()),
        }

    def _fit_all(self, by_target, pop) -> dict[str, tuple[float, float]]:
        pooled: dict[str, list[tuple[float, float]]] = {}
        for target in sorted(by_target):
            patch, obs = by_target[target]
            try:
                model = _PriorPatchModel(patch, obs, self.public, self.fams, pop)
                res = model.map_fit()
            except Exception:  # noqa: BLE001
                res = None
            if res is None:
                continue
            names, mean, cov = res
            for i, n in enumerate(names):
                v = float(cov[i, i]) if np.isfinite(cov[i, i]) and cov[i, i] > 0 else 1.0
                pooled.setdefault(n, []).append((float(mean[i]), v))
        out = {}
        for n, lst in pooled.items():
            w = np.array([1.0 / v for _, v in lst])
            m = np.array([m for m, _ in lst])
            out[n] = (float(np.sum(w * m) / np.sum(w)), float(1.0 / np.sum(w)))
        return out

    # --- answering ---------------------------------------------------------------------------
    def _spec_for(self, patch: Patch, ops: Mapping[int, list]) -> Any:
        t = patch.target
        tops = ops[t]
        names = [o[0] for o in tops]
        if "rz" in names:  # ramsey
            i_sx = names.index("sx")
            tau = next(int(round(o[2])) for o in tops[i_sx + 1 :] if o[0] == "delay")
            phi = next(o[2] for o in tops if o[0] == "rz")
            excite = next((j for j in patch.neighbours if any(o[0] == "x" for o in ops[j])), None)
            return _base.make_spec("ramsey", patch, {"tau_dt": tau, "phi": phi, "excite": excite})
        n_sx = names.count("sx")
        if n_sx >= 3:
            return _base.make_spec("amplify", patch, {"n": (n_sx - 1) // 2})
        pattern = [1 if any(o[0] == "x" for o in ops[q]) else 0 for q in _base.patch_qubits(patch)]
        settings: dict[str, Any] = {"pattern": pattern, "pairs": sorted(patch.neighbours[:2])}
        nn = _base.nn_pairs(patch, self.public)
        if nn:
            settings["nn_pairs"] = nn
        return _base.make_spec("readout", patch, settings)

    def _patch_joint(self, spec) -> np.ndarray:
        """Distribution over the 2**m outcomes of the patch bits (index bit i = spec.qubits[i])."""
        m = len(spec.qubits)
        params = self.values
        if spec.family == "readout":
            fam = self.fams["readout"]
            pattern, _, nn = fam._parse(spec)
            from qattest.model import forward
            from qattest.model.params import get_param

            g = lambda kind, *q: get_param(params, pname(kind, *q))
            x_s = _base.x_seconds(self.timing)
            p1s = [
                float(forward.x_population(g("eps", q), g("t1", q), g("t2", q), g("sxerr", q), x_s)) if b else 0.0
                for q, b in zip(spec.qubits, pattern)
            ]
            idx = {q: i for i, q in enumerate(spec.qubits)}
            pairs = [(spec.target, j) for j in spec.neighbours] + [tuple(p) for p in nn]
            flips = [(idx[a], idx[b], float(g("roc", a, b))) for a, b in pairs]
            return np.asarray(joint_readout(p1s, [float(g("e0", q)) for q in spec.qubits], [float(g("e1", q)) for q in spec.qubits], flips), dtype=float)
        p = float(np.asarray(self.fams[spec.family].predict(spec, params, self.timing)[0]))
        rest = 0
        if spec.family == "ramsey" and spec.settings.get("excite") is not None:
            rest = 1 << spec.qubits.index(spec.settings["excite"])
        out = np.zeros(1 << m)
        out[rest] = 1.0 - p
        out[rest | 1] = p
        return out

    def respond(self, circuits: Sequence[Any], shots: int) -> list[CircuitResult]:
        results = []
        for qc in circuits:
            meas = _measured(qc)
            width = len(next(r for r in qc.cregs if r.name == ATT))
            bits = np.zeros((shots, width), dtype=np.uint8)
            ops = _ops_on(qc, list(meas))
            for t, patch in self.patches.items():
                qs = _base.patch_qubits(patch)
                if not all(q in meas for q in qs):
                    continue
                spec = self._spec_for(patch, ops)
                joint = self._patch_joint(spec)
                counts = _alloc(joint, shots)
                outcomes = np.repeat(np.arange(joint.size), counts)
                outcomes = outcomes[self.rng.permutation(shots)]
                for i, q in enumerate(qs):
                    bits[:, meas[q]] = (outcomes >> i) & 1
            # measured qubits not in a known patch keep 0
            keys = ["".join("1" if b else "0" for b in row[::-1]) for row in bits]
            u, c = np.unique(np.array(keys), return_counts=True)
            counts = {str(k): int(n) for k, n in zip(u, c)}
            results.append(CircuitResult(circuit_hash=circuit_hash(qc), shots=int(shots), registers={ATT: counts}, joint=dict(counts)))
        return results




# =================================================================================================
# Round 2: grid posteriors over the strong Ramsey parameters and posterior-predictive answers.
# =================================================================================================
HEDGE = "modemean"  # "modemean" (used) | "mode" | "mean" | "logit" | "map": kept for the experiments in the notes
TEMPER = 1.0  # likelihood power
N_DELTA = 3001
N_ZZ = 401
KERNEL = 3000.0  # rad/s: smoothing of the delta posterior before the mode is picked
WINDOW = 15000.0  # rad/s: half-width of the basin kept around that mode


def _binom_ll(k, n, p):
    q = np.clip(p, 1e-6, 1 - 1e-6)
    return k * np.log(q) + (n - k) * np.log1p(-q)


class GridPosteriorLearner(TranscriptLearner):
    name = "R2_grid_posterior"

    def prepare(self, ctx: AttackContext) -> None:
        super().prepare(ctx)
        plans = ctx.extra.get("eavesdropped_plans") or []
        ramsey: dict[int, list] = {}
        for (_, results), raw_plans in zip(ctx.eavesdropped, plans):
            for raw, res in zip(raw_plans, results):
                plan = raw if isinstance(raw, CircuitPlan) else CircuitPlan.model_validate(raw)
                counts = res.registers.get(ATT)
                if counts is None:
                    continue
                for spec, (start, stop) in zip(plan.specs, plan.spec_slices):
                    if spec.family != "ramsey":
                        continue
                    st = self.fams["ramsey"].reduce(spec, split_counts(dict(counts), start, stop))[0]
                    ramsey.setdefault(spec.target, []).append((spec, int(st.k), int(st.n)))
        has_cz = self.timing.cz_dt > 0
        pop = dict(default_population(has_cz))
        # delta prior: placeholder population widened to the spread of the first-pass estimates
        dvals = [v for n, v in self.values.items() if pkind(n) == "delta"]
        d_sd = math.sqrt(pop["delta"][1])
        if len(dvals) >= 6:
            d_sd = max(d_sd, float(np.std(dvals, ddof=1)))
        zz_m, zz_v = pop["zz"]
        zvals = [v for n, v in self.values.items() if pkind(n) == "zz"]
        if len(zvals) >= 6:
            zz_m = float(np.mean(zvals))
            zz_v = max(zz_v, float(np.var(zvals, ddof=1)))
        self.dgrid = np.linspace(-5.0 * d_sd, 5.0 * d_sd, N_DELTA)
        self.d_logprior = -0.5 * (self.dgrid / d_sd) ** 2
        zz_hi = zz_m + 6.0 * math.sqrt(zz_v)
        self.zgrid = np.linspace(0.0, zz_hi, N_ZZ)
        # lognormal-ish prior via moment matching in log space
        s2 = math.log(1.0 + zz_v / zz_m**2)
        mu = math.log(zz_m) - 0.5 * s2
        zg = np.maximum(self.zgrid, 1.0)
        self.z_logprior = -np.log(zg) - 0.5 * (np.log(zg) - mu) ** 2 / s2
        self.post: dict[int, dict] = {}
        self._win_cache: dict[int, np.ndarray] = {}
        for t, obs in ramsey.items():
            patch = self.patches.get(t)
            if patch is None:
                continue
            l0 = np.zeros(N_DELTA)
            lj = {j: np.zeros((N_DELTA, N_ZZ)) for j in patch.neighbours}
            for spec, k, n in obs:
                j = spec.settings.get("excite")
                if j is None:
                    p = self._ramsey_p(spec, self.dgrid, None)
                    l0 += TEMPER * _binom_ll(k, n, p)
                else:
                    p = self._ramsey_p(spec, self.dgrid[:, None], self.zgrid[None, :])
                    lj[j] += TEMPER * _binom_ll(k, n, p)
            # marginal over zz_j of each neighbour factor (log-sum-exp)
            mj = {}
            for j, L in lj.items():
                a = L + self.z_logprior[None, :]
                mx = a.max(axis=1, keepdims=True)
                mj[j] = (mx[:, 0] + np.log(np.exp(a - mx).sum(axis=1)))
            self.post[t] = {"l0": l0, "lj": lj, "mj": mj}
        self.notes["grid_targets"] = len(self.post)
        self.notes["hedge"] = HEDGE

    def _ramsey_p(self, spec, delta, zz):
        params = dict(self.values)
        params[pname("delta", spec.target)] = delta
        j = spec.settings.get("excite")
        if j is not None:
            params[pname("zz", spec.target, j)] = zz
        return np.asarray(self.fams["ramsey"].predict(spec, params, self.timing)[0], dtype=float)

    def _delta_logpost(self, t):
        post = self.post[t]
        return self.d_logprior + post["l0"] + sum(post["mj"].values())

    def _window(self, t):
        """Boolean mask on the delta grid: the basin of the most probable mode (smoothed posterior)."""
        if t in self._win_cache:
            return self._win_cache[t]
        lp = self._delta_logpost(t)
        w = np.exp(lp - lp.max()); w /= w.sum()
        step = self.dgrid[1] - self.dgrid[0]
        k = max(1, int(round(KERNEL / step)))
        ker = np.exp(-0.5 * (np.arange(-4 * k, 4 * k + 1) / k) ** 2)
        sm = np.convolve(w, ker, mode="same")
        c = int(np.argmax(sm))
        h = max(1, int(round(WINDOW / step)))
        mask = np.zeros(N_DELTA, dtype=bool)
        mask[max(0, c - h): c + h + 1] = True
        self._win_cache[t] = mask
        return mask

    def _ramsey_answer(self, spec) -> float | None:
        post = self.post.get(spec.target)
        if post is None or HEDGE == "map":
            return None
        t = spec.target
        j = spec.settings.get("excite")
        dlp = self._delta_logpost(t)
        if HEDGE in ("modemean", "mode"):
            dlp = np.where(self._window(t), dlp, -np.inf)
        if j is None:
            lp = dlp
            p = self._ramsey_p(spec, self.dgrid, None)
        else:
            lp = (dlp - post["mj"][j])[:, None] + post["lj"][j] + self.z_logprior[None, :]
            p = self._ramsey_p(spec, self.dgrid[:, None], self.zgrid[None, :])
        w = np.exp(lp - lp.max()); w /= w.sum()
        p = np.clip(p, 1e-6, 1 - 1e-6)
        if HEDGE == "mode":
            return float(p.flat[int(np.argmax(w))])
        if HEDGE == "logit":
            z = float(np.sum(w * np.log(p / (1 - p))))
            return 1.0 / (1.0 + math.exp(-z))
        return float(np.sum(w * p))

    def _patch_joint(self, spec) -> np.ndarray:
        if spec.family == "ramsey":
            p = self._ramsey_answer(spec)
            if p is not None:
                m = len(spec.qubits)
                rest = 0
                if spec.settings.get("excite") is not None:
                    rest = 1 << spec.qubits.index(spec.settings["excite"])
                out = np.zeros(1 << m)
                out[rest] = 1.0 - p
                out[rest | 1] = p
                return out
        return super()._patch_joint(spec)



def make_attacker() -> GridPosteriorLearner:
    return GridPosteriorLearner()
