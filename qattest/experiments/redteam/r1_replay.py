"""Red-team round 1: per-patch recombination of eavesdropped attestations (replay + MAP fill-in).

Uses only `ctx.public`, `ctx.eavesdropped` and `ctx.extra["eavesdropped_plans"]` (the public
challenge plans of the observed attestations). No oracle, no `qattest.sim`, no device truth.

1. Library: every probe of every observed attestation is cut out of its circuit (the plan's
   spec_slices) and stored per patch with its own shots.
2. Per patch, a MAP fit of the patch's hidden parameters (delta, eps, zz and roc to each neighbour)
   and its e0/e1/t2, from ALL observed probes of that patch, with weak Gaussian priors (so a fit
   never "fails" for lack of data, unlike the verifier's own `enroll.fit_patch`, which A7 uses).
   Ramsey frequencies are initialised by a grid search (periodogram).
3. A challenge circuit is split into patches (coupled groups of measured qubits); each patch's
   probe spec is parsed back from its gates. If an observed probe has exactly the same spec, its
   recorded shots are replayed verbatim (honest data). Otherwise shots are sampled from the
   family's own forward model at the fitted parameters.
"""
from __future__ import annotations

import json
import math
from collections.abc import Sequence
from typing import Any

import numpy as np
from scipy.optimize import least_squares

from qattest import probes
from qattest.canonical import circuit_hash
from qattest.interfaces import AttackContext
from qattest.model import forward
from qattest.model.params import get_param
from qattest.model.readout import joint_readout
from qattest.probes import base
from qattest.program import split_counts
from qattest.types import CircuitPlan, CircuitResult, Patch, pname

TWO_PI = 2.0 * math.pi
ATT = "att"


# --- circuit helpers (local copies; no simulator imports) ----------------------------------------


def _reg_cols(qc) -> dict[str, list[int]]:
    cindex = {c: i for i, c in enumerate(qc.clbits)}
    return {reg.name: [cindex[c] for c in reg] for reg in qc.cregs}


def _measured(qc) -> dict[int, int]:
    """clbit index -> physical qubit."""
    qindex = {q: i for i, q in enumerate(qc.qubits)}
    cindex = {c: i for i, c in enumerate(qc.clbits)}
    return {cindex[i.clbits[0]]: qindex[i.qubits[0]] for i in qc.data if i.operation.name == "measure"}


def _counts_from_bits(bits: np.ndarray, cols: Sequence[int]) -> dict[str, int]:
    cols = list(cols)
    if not cols:
        return {"": int(bits.shape[0])}
    sub = bits[:, cols[::-1]]
    rows, n = np.unique(sub, axis=0, return_counts=True)
    return {"".join("1" if b else "0" for b in row): int(c) for row, c in zip(rows, n)}


def _bits_from_counts(counts: dict[str, int], width: int) -> np.ndarray:
    rows = []
    for key in sorted(counts):
        b = key.replace(" ", "")
        if counts[key] > 0:
            rows.append(np.repeat(np.array([[int(ch) for ch in b[::-1]]], dtype=np.uint8), int(counts[key]), axis=0))
    return np.concatenate(rows, axis=0) if rows else np.zeros((0, width), dtype=np.uint8)


def _spec_key(spec) -> str:
    return json.dumps([spec.family, spec.target, list(spec.neighbours), _norm_settings(spec)], sort_keys=True)


def _norm_settings(spec) -> dict:
    s = dict(spec.settings)
    if spec.family == "readout":
        return {"pattern": [int(b) for b in s["pattern"]]}  # pairs only select statistics
    if spec.family == "ramsey":
        phi = float(s["phi"]) % TWO_PI
        return {"tau_dt": int(s["tau_dt"]), "phi": round(phi, 6), "excite": s.get("excite")}
    if spec.family == "amplify":
        return {"n": int(s["n"])}
    return s


# --- per-patch MAP fit ---------------------------------------------------------------------------


class PatchFit:
    def __init__(self, patch: Patch, obs: list, public, fams):
        self.patch = patch
        self.obs = obs  # list of (spec, stats)
        self.public = public
        self.fams = fams
        self.timing = public.timing
        t = patch.target
        nb = list(patch.neighbours)
        pv = public.values
        names, mu, sd, lo, hi = [], [], [], [], []

        def add(n, m, s, a, b):
            names.append(n); mu.append(m); sd.append(s); lo.append(a); hi.append(b)

        add(pname("delta", t), 0.0, TWO_PI * 40e3, -TWO_PI * 400e3, TWO_PI * 400e3)
        add(pname("eps", t), 0.0, 0.02, -0.2, 0.2)
        for j in nb:
            add(pname("zz", t, j), TWO_PI * 8e3, TWO_PI * 15e3, -TWO_PI * 300e3, TWO_PI * 300e3)
        for j in nb:
            add(pname("roc", t, j), 0.003, 0.004, 0.0, 0.25)
        for q in [t, *nb]:
            for k in ("e0", "e1"):
                v = float(pv.get(pname(k, q), 0.01))
                add(pname(k, q), v, 0.5 * v + 0.005, 0.0, 0.5)
        t2 = float(pv[pname("t2", t)])
        add(pname("t2", t), t2, 0.3 * t2, 0.05 * t2, 5.0 * t2)
        self.names = names
        self.mu = np.array(mu)
        self.sd = np.array(sd)
        self.lo = np.array(lo)
        self.hi = np.array(hi)
        self.base = {k: float(v) for k, v in pv.items()}
        self.theta = self.mu.copy()

    def params(self, theta) -> dict:
        p = dict(self.base)
        for n, v in zip(self.names, theta):
            p[n] = float(v)
        return p

    def _resid(self, theta, subset=None):
        p = self.params(theta)
        out = []
        for spec, stats in (self.obs if subset is None else subset):
            pred = self.fams[spec.family].predict(spec, p, self.timing)
            for st, pr in zip(stats, pred):
                n, k = st.n, st.k
                q = float(np.clip(pr, 1e-6, 1 - 1e-6))
                ll = 0.0
                if k > 0:
                    ll += k * math.log(k / (n * q))
                if n - k > 0:
                    ll += (n - k) * math.log((n - k) / (n * (1 - q)))
                out.append(math.copysign(math.sqrt(max(2.0 * ll, 0.0)), k - n * q))
        return np.array(out)

    def _cost_grid(self, idx: int, values: np.ndarray, theta, subset) -> np.ndarray:
        costs = np.zeros(len(values))
        p = self.params(theta)
        p[self.names[idx]] = values
        for spec, stats in subset:
            pred = self.fams[spec.family].predict(spec, p, self.timing)
            for st, pr in zip(stats, pred):
                q = np.clip(np.broadcast_to(pr, values.shape), 1e-6, 1 - 1e-6)
                costs -= st.k * np.log(q) + (st.n - st.k) * np.log(1 - q)
        costs += 0.5 * ((values - self.mu[idx]) / self.sd[idx]) ** 2
        return costs

    def fit(self):
        t = self.patch.target
        ramsey0 = [(s, st) for s, st in self.obs if s.family == "ramsey" and s.settings.get("excite") is None]
        theta0 = self.mu.copy()
        starts = []
        i_d = self.names.index(pname("delta", t))
        grid = np.linspace(-TWO_PI * 150e3, TWO_PI * 150e3, 1201)
        if ramsey0:
            c = self._cost_grid(i_d, grid, theta0, ramsey0)
            loc = [i for i in range(1, len(c) - 1) if c[i] <= c[i - 1] and c[i] <= c[i + 1]]
            loc = sorted(loc, key=lambda i: c[i])[:4]
            starts = [grid[i] for i in loc]
        if not starts:
            starts = [0.0]
        best = None
        for d0 in starts:
            th = theta0.copy()
            th[i_d] = d0
            # zz per neighbour by grid, given delta
            for j in self.patch.neighbours:
                sub = [(s, st) for s, st in self.obs if s.family == "ramsey" and s.settings.get("excite") == j]
                if sub:
                    i_z = self.names.index(pname("zz", t, j))
                    zg = np.linspace(-TWO_PI * 100e3, TWO_PI * 100e3, 801)
                    cz = self._cost_grid(i_z, zg, th, sub)
                    th[i_z] = zg[int(np.argmin(cz))]
            i_e = self.names.index(pname("eps", t))
            sub = [(s, st) for s, st in self.obs if s.family == "amplify"]
            if sub:
                eg = np.linspace(-0.1, 0.1, 801)
                ce = self._cost_grid(i_e, eg, th, sub)
                th[i_e] = eg[int(np.argmin(ce))]
            z0 = np.clip((th - self.mu) / self.sd, (self.lo - self.mu) / self.sd + 1e-9, (self.hi - self.mu) / self.sd - 1e-9)

            def fun(z):
                theta = self.mu + self.sd * z
                return np.concatenate([self._resid(theta), z])

            try:
                r = least_squares(fun, z0, bounds=((self.lo - self.mu) / self.sd, (self.hi - self.mu) / self.sd), x_scale=1.0, max_nfev=200)
            except Exception:  # noqa: BLE001
                continue
            if best is None or r.cost < best.cost:
                best = r
        if best is not None:
            self.theta = self.mu + self.sd * best.x
            self.cost = float(best.cost)
            self.nres = len(best.fun)
        return self


# --- the attacker --------------------------------------------------------------------------------


class RecombineAttacker:
    name = "R1_recombine"

    def prepare(self, ctx: AttackContext) -> None:
        self.public = ctx.public
        self.timing = ctx.public.timing
        self.rng = np.random.default_rng([int(ctx.seed) & 0xFFFFFFFF, 0x5EED])
        self.fams = {f.name: f for f in probes.all()}
        plans = ctx.extra.get("eavesdropped_plans") or []
        self.library: dict[str, list[dict[str, int]]] = {}
        self.patches: dict[frozenset, Patch] = {}
        by_target: dict[int, tuple[Patch, list]] = {}
        for (_, results), raw_plans in zip(ctx.eavesdropped, plans):
            for raw, res in zip(raw_plans, results):
                plan = raw if isinstance(raw, CircuitPlan) else CircuitPlan.model_validate(raw)
                counts = res.registers.get(ATT)
                if counts is None:
                    continue
                for spec, (a, b) in zip(plan.specs, plan.spec_slices):
                    sub = split_counts(dict(counts), a, b)
                    self.library.setdefault(_spec_key(spec), []).append(sub)
                    patch = Patch(target=spec.target, neighbours=list(spec.neighbours))
                    self.patches[frozenset(spec.qubits)] = patch
                    stats = list(self.fams[spec.family].reduce(spec, sub))
                    by_target.setdefault(spec.target, (patch, []))[1].append((spec, stats))
        self.params = {k: float(v) for k, v in ctx.public.values.items()}
        self.fits = {}
        for t in sorted(by_target):
            patch, obs = by_target[t]
            f = PatchFit(patch, obs, ctx.public, self.fams).fit()
            self.fits[t] = f
            self.params.update(f.params(f.theta))
        self.used: set[tuple[str, int]] = set()
        self.notes = {"patches": len(self.fits), "library_specs": len(self.library), "exact": 0, "model": 0, "unknown": 0}

    # parse a patch's probe back from the circuit
    def _parse(self, qc, patch: Patch):
        qindex = {q: i for i, q in enumerate(qc.qubits)}
        qs = set([patch.target, *patch.neighbours])
        ops = []
        for inst in qc.data:
            nm = inst.operation.name
            if nm in ("barrier", "measure"):
                continue
            q = [qindex[x] for x in inst.qubits]
            if not all(x in qs for x in q):
                continue
            ops.append((nm, q[0], float(inst.operation.params[0]) if inst.operation.params else 0.0))
        t = patch.target
        gates = [o for o in ops if o[0] != "delay"]
        if all(o[0] == "x" for o in gates):
            xs = {o[1] for o in gates}
            pattern = [1 if q in xs else 0 for q in [t, *patch.neighbours]]
            pairs = list(patch.neighbours)[: min(2, len(patch.neighbours))]
            return base.make_spec("readout", patch, {"pattern": pattern, "pairs": pairs})
        if all(o[0] == "sx" and o[1] == t for o in gates):
            return base.make_spec("amplify", patch, {"n": (len(gates) - 1) // 2})
        excite = next((o[1] for o in gates if o[0] == "x"), None)
        phi = next(o[2] for o in gates if o[0] == "rz")
        tau = 0
        seen_sx = False
        for o in ops:
            if o[1] != t:
                continue
            if o[0] == "sx":
                if seen_sx:
                    break
                seen_sx = True
            elif o[0] == "rz":
                break
            elif o[0] == "delay" and seen_sx:
                tau += int(round(o[2]))
        return base.make_spec("ramsey", patch, {"tau_dt": tau, "phi": phi % TWO_PI, "excite": excite})

    def _model_bits(self, spec, shots: int) -> np.ndarray:
        """(shots, m) bits in spec.qubits order, from the forward model at the fitted params."""
        p = self.params
        g = lambda kind, *q: get_param(p, pname(kind, *q))
        m = len(spec.qubits)
        if spec.family == "readout":
            pattern = [int(b) for b in spec.settings["pattern"]]
            x_s = base.x_seconds(self.timing)
            p1s = [forward.x_population(g("eps", q), g("t1", q), g("t2", q), g("sxerr", q), x_s) if b else 0.0
                   for q, b in zip(spec.qubits, pattern)]
            idx = {q: i for i, q in enumerate(spec.qubits)}
            flips = [(idx[spec.target], idx[j], g("roc", spec.target, j)) for j in spec.neighbours]
            joint = np.clip(np.asarray(joint_readout(p1s, [g("e0", q) for q in spec.qubits], [g("e1", q) for q in spec.qubits], flips), float), 0, None)
            joint = joint / joint.sum()
            outs = self.rng.choice(len(joint), size=shots, p=joint)
            return ((outs[:, None] >> np.arange(m)[None, :]) & 1).astype(np.uint8)
        p1 = float(np.clip(self.fams[spec.family].predict(spec, p, self.timing)[0], 0, 1))
        bits = np.zeros((shots, m), dtype=np.uint8)
        bits[:, 0] = self.rng.random(shots) < p1
        exc = spec.settings.get("excite") if spec.family == "ramsey" else None
        for i, q in enumerate(spec.qubits[1:], start=1):
            if q == exc:
                bits[:, i] = self.rng.random(shots) >= float(g("e1", q))
            else:
                bits[:, i] = self.rng.random(shots) < float(g("e0", q))
        return bits

    def respond(self, circuits: Sequence[Any], shots: int) -> list[CircuitResult]:
        out = []
        for qc in circuits:
            nclb = qc.num_clbits
            bits = np.zeros((shots, nclb), dtype=np.uint8)
            where = _measured(qc)
            q2c = {q: c for c, q in where.items()}
            measured = set(q2c)
            done = set()
            for key, patch in sorted(self.patches.items(), key=lambda kv: kv[1].target):
                if not set(key) <= measured or set(key) & done:
                    continue
                if len(set(key)) != len(key):
                    continue
                spec = self._parse(qc, patch)
                lib = self.library.get(_spec_key(spec)) or []
                pb = None
                for k, cnt in enumerate(lib):
                    if (_spec_key(spec), k) in self.used and k < len(lib) - 1:
                        continue
                    if sum(cnt.values()) == shots:
                        pb = _bits_from_counts(cnt, len(spec.qubits))
                        pb = pb[self.rng.permutation(shots)]
                        self.used.add((_spec_key(spec), k))
                        break
                if pb is None:
                    pb = self._model_bits(spec, shots)
                    self.notes["model"] += 1
                else:
                    self.notes["exact"] += 1
                for i, q in enumerate(spec.qubits):
                    bits[:, q2c[q]] = pb[:, i]
                done |= set(key)
            for q in measured - done:  # patches never observed
                self.notes["unknown"] += 1
                bits[:, q2c[q]] = self.rng.random(shots) < float(self.params.get(pname("e0", q), 0.02))
            regs = {name: _counts_from_bits(bits, cols) for name, cols in _reg_cols(qc).items()}
            joint = _counts_from_bits(bits, range(nclb))
            out.append(CircuitResult(circuit_hash=circuit_hash(qc), shots=int(shots), registers=regs, joint=joint))
        return out


Attacker = RecombineAttacker
