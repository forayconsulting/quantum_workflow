"""Red-team round 1: targeted low-budget characterisation ("r1_calibration").

Idea
----
The challenge only ever probes the ~12 patches of the quick enrollment, and those patches follow
from the public calibration alone (`enroll.plan_enrollment(public, "quick")`). The hidden
parameters that the challenge statistics depend on are, per patch target t:
    delta:t, eps:t, zz:t-j for each patch neighbour j   (roc and e0/e1 matter little).
Instead of re-running the verifier's enrollment plan with a few shots per circuit (A6), this
attacker spends its small oracle budget on purpose-built, high-Fisher-information circuits that
measure all 12 patches in parallel in every shot:
  * eps: long sx trains (41 and 161 gates; the challenge uses at most 21);
  * delta and delta+zz: Ramsey with delays up to ~46 us (the challenge uses at most 20 us), one
    circuit set per "which neighbour is excited" configuration.
Each parameter is estimated by a grid posterior using the verifier's own forward model
(`probes.*.predict`) and the published population priors (PROTOCOL.md section 3).
Responses are then sampled from that same forward model with the estimates.

Uses only: public calibration, the metered oracle (<= ctx.oracle_shot_budget shots), verifier-side
code (qattest.enroll / probes / model / program). It does not import qattest.sim.
"""
from __future__ import annotations

import math
import sys
from collections.abc import Sequence
from typing import Any

import numpy as np

from qattest import enroll as _enroll
from qattest import probes as _probes
from qattest.adversary.attackers import ATT, measured_groups, measured_qubits, qubit_ops, register_columns, result_from_bits
from qattest.model import forward
from qattest.model.readout import joint_readout
from qattest.probes import base
from qattest.program import assemble
from qattest.types import Patch, pname

TWO_PI = 2.0 * math.pi
DELTA_SD = TWO_PI * 15e3
EPS_SD = 0.01
ROC_MEAN = 0.003 * math.exp(0.5**2 / 2)
ZZ_LOG_SIGMA = 0.6

# Design (fractions of the budget are set in prepare)
AMP_NS = (20, 80)  # 41 and 161 sx
RAMSEY_TAUS_S = (6e-6, 18e-6, 46e-6)
RAMSEY_PHIS = (0.0, 0.5 * math.pi)


def _snap(seconds: float, dt: float) -> int:
    return 16 * max(1, round(seconds / (16 * dt)))


class R1Calibration:
    name = "r1_calibration"

    def __init__(self, budget_split: tuple[float, float] = (0.16, 0.84)):
        self.split = budget_split
        self.notes: dict[str, Any] = {}

    # ------------------------------------------------------------------ helpers
    def _base_params(self) -> dict[str, float]:
        p = dict(self.public.values)
        for patch in self.patches:
            for j in patch.neighbours:
                p[pname("roc", patch.target, j)] = ROC_MEAN
        return p

    def _run(self, specs_per_circuit: list[list], shots: int):
        circuits = []
        for specs in specs_per_circuit:
            progs = [self.fams[s.family].build(s, self.timing) for s in specs]
            circuits.append(assemble(progs, self.public.num_qubits, self.timing))
        res = self.oracle([a.circuit for a in circuits], shots)
        self.used += shots * len(circuits)
        out = []  # list of (spec, k, n)
        for asm, specs, r in zip(circuits, specs_per_circuit, res):
            counts = r.registers[ATT]
            from qattest.program import split_counts

            for s, (a, b) in zip(specs, asm.slices):
                st = self.fams[s.family].reduce(s, split_counts(dict(counts), a, b))[0]
                out.append((s, st.k, st.n))
        return out

    @staticmethod
    def _loglik(p: np.ndarray, k: int, n: int) -> np.ndarray:
        p = np.clip(p, 1e-9, 1 - 1e-9)
        return k * np.log(p) + (n - k) * np.log1p(-p)

    def _posterior_mean(self, grid: np.ndarray, logpost: np.ndarray) -> float:
        w = np.exp(logpost - logpost.max())
        # restrict to the main mode: +-3 sd around the MAP of the dominant peak
        i = int(np.argmax(w))
        w = w / w.sum()
        mean = float(np.sum(w * grid))
        sd = float(math.sqrt(max(np.sum(w * (grid - mean) ** 2), 0.0)))
        lo, hi = grid[i] - 3 * max(sd, 1e-30), grid[i] + 3 * max(sd, 1e-30)
        m = (grid >= lo) & (grid <= hi)
        if m.sum() >= 3:
            return float(np.sum(w[m] * grid[m]) / w[m].sum())
        return float(grid[i])

    # ------------------------------------------------------------------ prepare
    def prepare(self, ctx) -> None:
        self.public = ctx.public
        self.timing = ctx.public.timing
        self.rng = np.random.default_rng([int(ctx.seed) & 0xFFFFFFFFFFFF, 41])
        self.fams = {f.name: f for f in _probes.all()}
        plan = _enroll.plan_enrollment(ctx.public, "quick", shots=1, holdout_circuits=0)
        self.patches: list[Patch] = list(plan.patches)
        self.by_qubits = {tuple(sorted([p.target, *p.neighbours])): p for p in self.patches}
        self.params = self._base_params()
        self.used = 0
        self.oracle = ctx.oracle
        budget = int(ctx.oracle_shot_budget) if ctx.oracle is not None else 0
        self.notes = {"budget": budget, "patches": len(self.patches)}
        if budget <= 0:
            return
        max_nb = max(len(p.neighbours) for p in self.patches)
        n_amp = len(AMP_NS)
        n_ram = len(RAMSEY_TAUS_S) * len(RAMSEY_PHIS) * (1 + max_nb)
        amp_shots = max(1, int(budget * self.split[0]) // n_amp)
        ram_shots = max(1, (budget - amp_shots * n_amp) // n_ram)
        self.notes.update(amp_shots=amp_shots, ram_shots=ram_shots, ramsey_circuits=n_ram)

        # --- eps from long sx trains
        obs = self._run(
            [[base.make_spec("amplify", p, {"n": n}) for p in self.patches] for n in AMP_NS], amp_shots
        )
        eps_grid = np.linspace(-6 * EPS_SD, 6 * EPS_SD, 12001)
        for p in self.patches:
            name = pname("eps", p.target)
            lp = -0.5 * (eps_grid / EPS_SD) ** 2
            for s, k, n in obs:
                if s.target != p.target:
                    continue
                prm = dict(self.params)
                prm[name] = eps_grid
                lp = lp + self._loglik(self.fams["amplify"].predict(s, prm, self.timing)[0], k, n)
            self.params[name] = self._posterior_mean(eps_grid, lp)

        # --- Ramsey, configuration c: excite the c-th neighbour (c = 0: none)
        dt = self.timing.dt
        taus = [_snap(t, dt) for t in RAMSEY_TAUS_S]
        circuits = []
        for c in range(1 + max_nb):
            for tau in taus:
                for phi in RAMSEY_PHIS:
                    specs = []
                    for p in self.patches:
                        ex = p.neighbours[c - 1] if 1 <= c <= len(p.neighbours) else None
                        specs.append(base.make_spec("ramsey", p, {"tau_dt": tau, "phi": phi, "excite": ex}))
                    circuits.append(specs)
        obs = self._run(circuits, ram_shots)
        d_grid = np.linspace(-6 * DELTA_SD, 6 * DELTA_SD, 24001)
        for p in self.patches:
            dn = pname("delta", p.target)
            lp = -0.5 * (d_grid / DELTA_SD) ** 2
            for s, k, n in obs:
                if s.target != p.target or s.settings.get("excite") is not None:
                    continue
                prm = dict(self.params)
                prm[dn] = d_grid
                lp = lp + self._loglik(self.fams["ramsey"].predict(s, prm, self.timing)[0], k, n)
            self.params[dn] = self._posterior_mean(d_grid, lp)
            for j in p.neighbours:
                zn = pname("zz", p.target, j)
                med = TWO_PI * (8e3 if "cz" in str(self._has_cz()) else 50e3)
                z_grid = np.linspace(0.0, med * math.exp(4 * ZZ_LOG_SIGMA), 24001)[1:]
                lz = -0.5 * ((np.log(z_grid) - math.log(med)) / ZZ_LOG_SIGMA) ** 2 - np.log(z_grid)
                for s, k, n in obs:
                    if s.target != p.target or s.settings.get("excite") != j:
                        continue
                    prm = dict(self.params)
                    prm[zn] = z_grid
                    lz = lz + self._loglik(self.fams["ramsey"].predict(s, prm, self.timing)[0], k, n)
                self.params[zn] = self._posterior_mean(z_grid, lz)
        self.notes["oracle_shots"] = self.used
        self.notes["sim_imported"] = "qattest.sim" in sys.modules

    def _has_cz(self) -> str:
        return "cz" if self.timing.cz_dt > 0 else "ecr"

    # ------------------------------------------------------------------ respond
    def _patch_joint(self, qc, patch: Patch, qubits: list[int]) -> np.ndarray:
        """Outcome distribution over `qubits` (bit i <-> qubits[i]) for this patch's probe."""
        prm = self.params
        g = lambda kind, *q: float(np.asarray(prm.get(pname(kind, *q), 0.0)))
        sx_s, x_s = base.sx_seconds(self.timing), base.x_seconds(self.timing)
        t = patch.target
        ops = {q: [o for o in qubit_ops(qc, [q])] for q in qubits}
        # strip the leading idle of every qubit
        for q in qubits:
            while ops[q] and ops[q][0][0] == "delay":
                ops[q].pop(0)
        xs = {q for q in qubits if any(o[0] == "x" for o in ops[q])}
        t_ops = ops[t]
        p1 = {q: 0.0 for q in qubits}
        n_sx = sum(1 for o in t_ops if o[0] == "sx")
        delays = [o[2] for o in t_ops if o[0] == "delay"]
        if n_sx == 2 and delays:
            tau = max(delays) * self.timing.dt
            rz = [o[2] for o in t_ops if o[0] == "rz"]
            phi = rz[0] if rz else 0.0
            ex = next(iter(xs - {t}), None)
            kw: dict[str, Any] = {}
            if ex is not None:
                pj = forward.x_population(g("eps", ex), g("t1", ex), g("t2", ex), g("sxerr", ex), x_s)
                pj = pj * math.exp(-sx_s / g("t1", ex))
                kw = {"zz": g("zz", t, ex), "neighbour_p1": pj, "neighbour_t1": g("t1", ex)}
                p1[ex] = float(pj * math.exp(-(tau + sx_s) / g("t1", ex)))
            p1[t] = float(
                forward.ramsey_p1(tau, phi, g("delta", t), g("eps", t), g("t1", t), g("t2", t), g("sxerr", t), sx_s, **kw)
            )
        elif n_sx > 0:
            p1[t] = float(forward.amplify_p1(n_sx, g("eps", t), g("t1", t), g("t2", t), g("sxerr", t), sx_s))
        else:
            for q in xs:
                p1[q] = float(forward.x_population(g("eps", q), g("t1", q), g("t2", q), g("sxerr", q), x_s))
        idx = {q: i for i, q in enumerate(qubits)}
        flips = []
        edges = set(map(tuple, self.public.edges))
        for a in qubits:
            for b in qubits:
                if a < b and (a, b) in edges:
                    flips.append((idx[a], idx[b], g("roc", a, b) if pname("roc", a, b) in prm else ROC_MEAN))
        joint = joint_readout([p1[q] for q in qubits], [g("e0", q) for q in qubits], [g("e1", q) for q in qubits], flips)
        joint = np.clip(np.asarray(joint, dtype=float), 0.0, None)
        return joint / joint.sum()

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
                if patch is None:  # not an enrolled patch: idle qubits read e0 only
                    patch = Patch(target=qubits[0], neighbours=list(qubits[1:]))
                joint = self._patch_joint(qc, patch, qubits)
                outcome = self.rng.choice(joint.shape[0], size=shots, p=joint)
                for i, q in enumerate(qubits):
                    bits[:, q_to_c[q]] = (outcome >> i) & 1
            out.append(result_from_bits(qc, bits))
        self.notes["sim_imported"] = "qattest.sim" in sys.modules
        return out


def make_attacker():
    return R1Calibration()
