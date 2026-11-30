"""Red-team round 2: adaptive (sequential Bayesian) characterisation at a very small oracle budget.

Difference from r1_calibration (fixed design, grid posteriors, sampled answers):

1. Sequential design. The oracle budget is spent one circuit at a time (1 shot per circuit by
   default). Every circuit carries one probe on each of the ~12 patches of the quick enrollment
   (the patch list follows from the public calibration). For each patch the probe setting is
   chosen to maximise the mutual information between the next target bit and the patch's
   unknown parameters, given everything measured so far. Candidate settings go beyond the
   challenge range: Ramsey delays up to 48 us (challenge <= 20 us), sx trains up to 401 gates
   (challenge <= 21).
2. Joint posterior per patch. Each patch keeps a particle cloud over (eps_t, delta_t,
   zz_t-j for every neighbour j), drawn from the published population priors and updated with
   the verifier's own forward model (`probes.<family>.predict`), with resampling and jitter.
3. Answers from the posterior predictive. For a challenge Ramsey/amplify probe the target bit
   is set in round(n * E_post[p]) of the n shots (no sampling noise); readout probes and the
   non-target bits are drawn from the point-estimate model.

Uses only: public calibration, the metered oracle (<= ctx.oracle_shot_budget shots), and
verifier-side code (qattest.enroll / probes / model / program). It does not import qattest.sim
and never sees device truth.
"""
from __future__ import annotations

import math
import sys
from collections.abc import Sequence
from typing import Any

import numpy as np

from qattest import enroll as _enroll
from qattest import probes as _probes
from qattest.adversary.attackers import ATT, measured_groups, measured_qubits, qubit_ops, result_from_bits
from qattest.model import forward
from qattest.model.readout import joint_readout
from qattest.probes import base
from qattest.program import assemble, split_counts
from qattest.types import Patch, pname

TWO_PI = 2.0 * math.pi
# Published population priors (PROTOCOL.md section 3), slightly widened.
DELTA_SD = TWO_PI * 18e3
EPS_SD = 0.012
ZZ_LOG_SIGMA = 0.65
ROC_MEAN = 0.003 * math.exp(0.5**2 / 2)

N_PART = 3000
AMP_NS = (10, 30, 90, 200)  # 21 .. 401 sx
RAMSEY_TAUS_S = (3e-6, 8e-6, 16e-6, 30e-6, 48e-6)
RAMSEY_PHIS = (0.0, 0.5 * math.pi, math.pi, 1.5 * math.pi)


def _snap(seconds: float, dt: float) -> int:
    return 16 * max(1, round(seconds / (16 * dt)))


def _h(p: np.ndarray) -> np.ndarray:
    p = np.clip(p, 1e-12, 1 - 1e-12)
    return -(p * np.log(p) + (1 - p) * np.log1p(-p))


class _PatchState:
    """Particle posterior of one patch."""

    def __init__(self, patch: Patch, zz_median: float, rng: np.random.Generator):
        self.patch = patch
        self.rng = rng
        t = patch.target
        self.names = [pname("eps", t), pname("delta", t)] + [pname("zz", t, j) for j in patch.neighbours]
        n = N_PART
        cols = [EPS_SD * rng.standard_normal(n), DELTA_SD * rng.standard_normal(n)]
        for _ in patch.neighbours:
            cols.append(np.log(zz_median) + ZZ_LOG_SIGMA * rng.standard_normal(n))  # log zz
        self.x = np.stack(cols, axis=1)
        self.logw = np.zeros(n)
        self.scale = np.array([EPS_SD, DELTA_SD] + [ZZ_LOG_SIGMA] * len(patch.neighbours))

    def values(self) -> dict[str, np.ndarray]:
        out = {self.names[0]: self.x[:, 0], self.names[1]: self.x[:, 1]}
        for i, nm in enumerate(self.names[2:]):
            out[nm] = np.exp(self.x[:, 2 + i])
        return out

    def w(self) -> np.ndarray:
        w = np.exp(self.logw - self.logw.max())
        return w / w.sum()

    def update(self, p: np.ndarray, k: int, n: int) -> None:
        p = np.clip(p, 1e-6, 1 - 1e-6)
        self.logw = self.logw + k * np.log(p) + (n - k) * np.log1p(-p)
        w = self.w()
        ess = 1.0 / np.sum(w**2)
        if ess < 0.4 * len(w):
            self._resample(w)

    def _resample(self, w: np.ndarray) -> None:
        n = len(w)
        idx = self.rng.choice(n, size=n, p=w)
        x = self.x[idx]
        # Liu-West shrinkage + jitter
        a = 0.97
        m = x.mean(axis=0)
        cov = np.cov(x.T) + np.diag((1e-6 * self.scale) ** 2)
        h2 = 1 - a * a
        try:
            chol = np.linalg.cholesky(h2 * cov)
            noise = self.rng.standard_normal(x.shape) @ chol.T
        except np.linalg.LinAlgError:
            noise = self.rng.standard_normal(x.shape) * np.sqrt(h2 * np.diag(cov))
        self.x = a * x + (1 - a) * m + noise
        self.logw = np.zeros(n)

    def mean(self) -> dict[str, float]:
        w = self.w()
        out = {self.names[0]: float(w @ self.x[:, 0]), self.names[1]: float(w @ self.x[:, 1])}
        for i, nm in enumerate(self.names[2:]):
            out[nm] = float(w @ np.exp(self.x[:, 2 + i]))
        return out


class R2Calibration:
    name = "r2_calibration"

    def __init__(self, shots_per_round: int = 1):
        self.spr = int(shots_per_round)
        self.notes: dict[str, Any] = {}

    # ------------------------------------------------------------------ model helpers
    def _params(self, st: _PatchState | None = None) -> dict[str, Any]:
        p = dict(self.fixed)
        if st is not None:
            p.update(st.values())
        return p

    def _candidates(self, patch: Patch) -> list:
        dt = self.timing.dt
        out = [base.make_spec("amplify", patch, {"n": n}) for n in AMP_NS]
        for ex in [None, *patch.neighbours]:
            for tau in RAMSEY_TAUS_S:
                for phi in RAMSEY_PHIS:
                    out.append(base.make_spec("ramsey", patch, {"tau_dt": _snap(tau, dt), "phi": phi, "excite": ex}))
        return out

    def _pred(self, spec, params) -> np.ndarray:
        return np.asarray(self.fams[spec.family].predict(spec, params, self.timing)[0], dtype=float)

    def _choose(self, st: _PatchState):
        params = self._params(st)
        w = st.w()
        best, best_mi = None, -1.0
        for spec in self.cands[st.patch.target]:
            p = np.broadcast_to(self._pred(spec, params), w.shape)
            mi = float(_h(np.array(w @ p)) - w @ _h(p))
            if mi > best_mi:
                best, best_mi = spec, mi
        return best

    # ------------------------------------------------------------------ prepare
    def prepare(self, ctx) -> None:
        self.public = ctx.public
        self.timing = ctx.public.timing
        self.rng = np.random.default_rng([int(ctx.seed) & 0xFFFFFFFFFFFF, 52])
        self.fams = {f.name: f for f in _probes.all()}
        plan = _enroll.plan_enrollment(ctx.public, "quick", shots=1, holdout_circuits=0)
        self.patches: list[Patch] = list(plan.patches)
        self.by_qubits = {tuple(sorted([p.target, *p.neighbours])): p for p in self.patches}
        self.fixed: dict[str, float] = dict(ctx.public.values)
        for a, b in ctx.public.edges:
            self.fixed[pname("roc", a, b)] = ROC_MEAN
            self.fixed[pname("roc", b, a)] = ROC_MEAN
        zz_med = TWO_PI * (8e3 if self.timing.cz_dt > 0 else 50e3)
        self.states = {p.target: _PatchState(p, zz_med, np.random.default_rng([int(ctx.seed) & 0xFFFF, 7, p.target])) for p in self.patches}
        self.cands = {p.target: self._candidates(p) for p in self.patches}
        self.est: dict[str, float] = {}
        budget = int(ctx.oracle_shot_budget) if ctx.oracle is not None else 0
        used = 0
        rounds = 0
        hist: dict[str, int] = {}
        while budget - used >= self.spr:
            specs = [self._choose(self.states[p.target]) for p in self.patches]
            for s in specs:
                key = s.family if s.family == "amplify" else f"r{'x' if s.settings.get('excite') is not None else ''}{s.settings['tau_dt']}"
                hist[key] = hist.get(key, 0) + 1
            asm = assemble([self.fams[s.family].build(s, self.timing) for s in specs], self.public.num_qubits, self.timing)
            res = ctx.oracle([asm.circuit], self.spr)[0]
            used += self.spr
            rounds += 1
            counts = dict(res.registers[ATT])
            for s, (a, b) in zip(specs, asm.slices):
                stat = self.fams[s.family].reduce(s, split_counts(counts, a, b))[0]
                st = self.states[s.target]
                st.update(self._pred(s, self._params(st)), int(stat.k), int(stat.n))
        for st in self.states.values():
            self.est.update(st.mean())
        self.notes = {"budget": budget, "oracle_shots": used, "rounds": rounds, "patches": len(self.patches),
                      "design": dict(sorted(hist.items())), "sim_imported": "qattest.sim" in sys.modules}

    # ------------------------------------------------------------------ respond
    def _point(self) -> dict[str, float]:
        p = dict(self.fixed)
        p.update(self.est)
        return p

    def _parse(self, qc, patch: Patch, qubits: list[int]):
        """(spec or None, per-qubit p1 dict) for the probe of `patch` in `qc`."""
        prm = self._point()
        g = lambda kind, *q: float(np.asarray(prm.get(pname(kind, *q), 0.0)))
        sx_s, x_s = base.sx_seconds(self.timing), base.x_seconds(self.timing)
        t = patch.target
        ops = {q: list(qubit_ops(qc, [q])) for q in qubits}
        for q in qubits:
            while ops[q] and ops[q][0][0] == "delay":
                ops[q].pop(0)
        xs = {q for q in qubits if any(o[0] == "x" for o in ops[q])}
        t_ops = ops[t]
        p1 = {q: 0.0 for q in qubits}
        n_sx = sum(1 for o in t_ops if o[0] == "sx")
        delays = [o[2] for o in t_ops if o[0] == "delay"]
        spec = None
        if n_sx == 2 and delays:
            tau_dt = int(round(max(delays)))
            rz = [o[2] for o in t_ops if o[0] == "rz"]
            phi = rz[0] if rz else 0.0
            ex = next(iter(xs - {t}), None)
            spec = base.make_spec("ramsey", patch, {"tau_dt": tau_dt, "phi": phi, "excite": ex})
            if ex is not None:
                pj = forward.x_population(g("eps", ex), g("t1", ex), g("t2", ex), g("sxerr", ex), x_s)
                pj = pj * math.exp(-sx_s / g("t1", ex))
                p1[ex] = float(pj * math.exp(-(tau_dt * self.timing.dt + sx_s) / g("t1", ex)))
        elif n_sx > 0 and n_sx % 2 == 1:
            spec = base.make_spec("amplify", patch, {"n": (n_sx - 1) // 2})
        else:
            for q in xs:
                p1[q] = float(forward.x_population(g("eps", q), g("t1", q), g("t2", q), g("sxerr", q), x_s))
        return spec, p1, prm

    def _joint(self, qubits, p1, prm) -> np.ndarray:
        g = lambda kind, *q: float(np.asarray(prm.get(pname(kind, *q), 0.0)))
        idx = {q: i for i, q in enumerate(qubits)}
        edges = set(map(tuple, self.public.edges))
        flips = [(idx[a], idx[b], ROC_MEAN) for a in qubits for b in qubits if a < b and (a, b) in edges]
        joint = joint_readout([p1[q] for q in qubits], [g("e0", q) for q in qubits], [g("e1", q) for q in qubits], flips)
        joint = np.clip(np.asarray(joint, dtype=float), 0.0, None)
        return joint / joint.sum()

    def _det_counts(self, probs: np.ndarray, n: int) -> np.ndarray:
        """Largest-remainder rounding of n * probs, returned as a shuffled outcome array."""
        raw = probs * n
        c = np.floor(raw).astype(int)
        rest = n - int(c.sum())
        if rest > 0:
            c[np.argsort(-(raw - c))[:rest]] += 1
        out = np.repeat(np.arange(len(probs)), c)
        return out[self.rng.permutation(n)]

    def respond(self, circuits: Sequence[Any], shots: int):
        shots = int(shots)
        edges = [(int(a), int(b)) for a, b in self.public.edges]
        out = []
        for qc in circuits:
            bits = np.zeros((shots, qc.num_clbits), dtype=np.uint8)
            where = measured_qubits(qc)
            q_to_c = {q: c for c, q in where.items()}
            for qubits, _cl in measured_groups(qc, edges):
                patch = self.by_qubits.get(tuple(sorted(qubits)))
                if patch is None:
                    patch = Patch(target=qubits[0], neighbours=list(qubits[1:]))
                spec, p1, prm = self._parse(qc, patch, qubits)
                st = self.states.get(patch.target)
                if spec is not None and st is not None:
                    # target bit: posterior predictive, deterministic count
                    p = np.broadcast_to(self._pred(spec, self._params(st)), (N_PART,))
                    pt = float(st.w() @ p)
                    others = [q for q in qubits if q != patch.target]
                    # other qubits: model joint with target excluded
                    j = self._joint(others, p1, prm) if others else np.ones(1)
                    tcol = self._det_counts(np.array([1 - pt, pt]), shots)
                    ocol = self._det_counts(j, shots)
                    bits[:, q_to_c[patch.target]] = tcol
                    for i, q in enumerate(others):
                        bits[:, q_to_c[q]] = (ocol >> i) & 1
                else:
                    joint = self._joint(qubits, p1, prm)
                    outcome = self._det_counts(joint, shots)
                    for i, q in enumerate(qubits):
                        bits[:, q_to_c[q]] = (outcome >> i) & 1
            out.append(result_from_bits(qc, bits))
        self.notes["sim_imported"] = "qattest.sim" in sys.modules
        return out


def make_attacker():
    return R2Calibration()
