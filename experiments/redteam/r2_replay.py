"""Red-team round 2 ("R2_replay"): pooled replay of recorded per-patch outcomes + model fill-in.

Inputs: ctx.public, ctx.eavesdropped (circuits and results of observed honest attestations) and
ctx.extra["eavesdropped_plans"] (their public CircuitPlans). No oracle, no qattest.sim, no device
truth.

Challenge sampling makes exact repeats common: a readout probe is a bit pattern on the patch
(2**(d+1) circuits; the "pairs" setting only selects statistics and does not change the circuit),
an amplify probe is one of N_MAX-N_MIN+1 sx-train lengths. After 4 observed attestations about
half of the readout probes and a third of the amplify probes of a fresh challenge are circuits
whose outcomes on that patch were already recorded (measured: 37/75 readout, 26/78 amplify,
0/167 Ramsey over 8 challenges).

1. Library: every observed probe is cut out of its circuit (spec_slices) and its joint outcome
   counts on the patch are pooled per (family, target, circuit-defining settings).
2. Fit: per-patch MAP fit with Gaussian priors (same code as round 1, r1_transcripts.py) for all
   probes that are not in the library (all Ramsey probes, the rest of readout/amplify).
3. Answer: for a probe in the library the patch outcome distribution is the pooled empirical
   distribution of the recorded shots, shrunk toward the fitted model with weight W_MODEL shots;
   otherwise the fitted model. Counts are allocated noise-free (largest remainder) and the
   patch columns are written into the challenge circuit's register.
"""
import os

import math
import os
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




W_MODEL = float(os.environ.get("R2_W_MODEL", "128"))
REPLAY = os.environ.get("R2_REPLAY", "1") == "1"


def _norm_key(spec) -> tuple:
    s = dict(spec.settings)
    if spec.family == "readout":
        st = tuple(int(b) for b in s["pattern"])
    elif spec.family == "amplify":
        st = (int(s["n"]),)
    elif spec.family == "ramsey":
        st = (int(s["tau_dt"]), round(float(s["phi"]) % (2 * math.pi), 6), s.get("excite"))
    else:
        return (spec.family, spec.target, repr(sorted(s.items())))
    return (spec.family, spec.target, tuple(spec.qubits), st)


class R2Replay(TranscriptLearner):
    name = "R2_replay"

    def prepare(self, ctx: AttackContext) -> None:
        super().prepare(ctx)
        plans = ctx.extra.get("eavesdropped_plans") or []
        self.library: dict[tuple, np.ndarray] = {}
        for (_, results), raw_plans in zip(ctx.eavesdropped, plans):
            for raw, res in zip(raw_plans, results):
                plan = raw if isinstance(raw, CircuitPlan) else CircuitPlan.model_validate(raw)
                counts = res.registers.get(ATT)
                if counts is None:
                    continue
                for spec, (start, stop) in zip(plan.specs, plan.spec_slices):
                    sub = split_counts(dict(counts), start, stop)
                    m = len(spec.qubits)
                    vec = self.library.setdefault(_norm_key(spec), np.zeros(1 << m))
                    for key, c in sub.items():
                        vec[int(key, 2)] += c
        self.stats = {"replayed": 0, "model": 0}
        self.notes.update({"library_keys": len(self.library), "w_model": W_MODEL, "replay": REPLAY})

    def _patch_joint(self, spec) -> np.ndarray:
        model = super()._patch_joint(spec)
        rec = self.library.get(_norm_key(spec)) if REPLAY else None
        if rec is None or rec.sum() <= 0:
            self.stats["model"] += 1
            return model
        self.stats["replayed"] += 1
        model = np.clip(model, 0, None)
        model = model / model.sum()
        return (rec + W_MODEL * model) / (rec.sum() + W_MODEL)

    def respond(self, circuits, shots):
        out = super().respond(circuits, shots)
        self.notes.update(self.stats)
        return out


def make_attacker():
    return R2Replay()


ATTACKER = R2Replay()
