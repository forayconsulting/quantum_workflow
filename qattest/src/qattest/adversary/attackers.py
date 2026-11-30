"""Reference attackers for the evaluation harness (all implement `interfaces.Attacker`).

An attacker receives an `AttackContext` (public calibration, optional metered oracle, optional
eavesdropped attestations) and must answer challenge circuits with `CircuitResult`s. It never
receives the device under test or its hidden parameters. Attackers may run simulators of their
own; those are built here from public information or from the attacker's own estimates.

| id  | class                 | knows / uses                                                         |
|-----|-----------------------|----------------------------------------------------------------------|
| A0  | `IdealSimAttacker`    | nothing: noiseless simulation                                        |
| A1  | `StockSimAttacker`    | public calibration: public noise model, hidden parameters zero       |
| A2  | `OtherDeviceAttacker` | a different hidden-truth device (other seed, or other backend)       |
| A3  | `ReplayAttacker`      | one eavesdropped transcript, replayed verbatim                       |
| A5  | `SplitRouterAttacker` | real device for spectator qubits, own simulator for the payload      |
| A5b | `SplitRouterAttacker(informed=True)` | as A5, spectator bits resampled conditional on forged payload bits |
| A6  | `InformedAttacker`    | oracle budget B spent on its own enrollment, then simulation         |
| A7  | `EavesdropFitAttacker`| M eavesdropped attestations, fitted, then simulation                 |
| A8  | `NearestReplayAttacker` | library of eavesdropped attestations, nearest probe replayed       |

Conventions: qubit indices are physical; counts follow Qiskit (bit 0 is the rightmost
character); `joint` counts cover all classical bits, clbit 0 rightmost. `ctx.public.backend`
must be the name of a fake backend (for example "fake_torino"); the harness strips the device
seed from it. Sampling is seeded by `ctx.seed`.

The simulators used here come from `qattest.sim` (attackers are outside the verifier firewall).
"""
from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

import numpy as np

from ..canonical import circuit_hash
from ..interfaces import AttackContext
from ..program import split_counts
from ..types import (
    CircuitPlan,
    CircuitResult,
    DeviceInfo,
    JobHandle,
    Patch,
    PublicCalibration,
    pname,
)

ATT = "att"  # classical register that carries the probe bits


class OracleError(RuntimeError):
    """The metered oracle refused a request."""


class BudgetExceeded(OracleError):
    """The request needs more oracle shots than are left."""


class AttackerUnavailable(RuntimeError):
    """The attacker cannot be set up for this device (for example no other backend of that size)."""


# --- counts and circuits -------------------------------------------------------------------------


def bits_from_counts(counts: Mapping[str, int], width: int) -> np.ndarray:
    """Counts -> array (shots, width) of 0/1; column j is bit j (the j-th character from the right).

    Rows are ordered by key; shuffle them before pairing with rows of another array.
    """
    rows = []
    for key in sorted(counts):
        b = key.replace(" ", "")
        if len(b) != width:
            raise ValueError(f"bitstring {key!r} does not have {width} bits")
        n = int(counts[key])
        if n > 0:
            rows.append(np.repeat(np.array([[int(ch) for ch in b[::-1]]], dtype=np.uint8), n, axis=0))
    return np.concatenate(rows, axis=0) if rows else np.zeros((0, width), dtype=np.uint8)


def counts_from_bits(bits: np.ndarray, cols: Sequence[int]) -> dict[str, int]:
    """Counts over the selected columns; the first listed column is the rightmost character."""
    cols = list(cols)
    if not cols:
        return {"": int(bits.shape[0])} if bits.shape[0] else {}
    sub = bits[:, cols[::-1]]
    rows, n = np.unique(sub, axis=0, return_counts=True)
    return {"".join("1" if b else "0" for b in row): int(c) for row, c in zip(rows, n)}


def register_columns(circuit) -> dict[str, list[int]]:
    """Register name -> clbit index (position in `circuit.clbits`) of each register bit."""
    cindex = {c: i for i, c in enumerate(circuit.clbits)}
    return {reg.name: [cindex[c] for c in reg] for reg in circuit.cregs}


def measured_qubits(circuit) -> dict[int, int]:
    """Clbit index -> physical qubit whose measurement writes it."""
    qindex = {q: i for i, q in enumerate(circuit.qubits)}
    cindex = {c: i for i, c in enumerate(circuit.clbits)}
    return {
        cindex[inst.clbits[0]]: qindex[inst.qubits[0]] for inst in circuit.data if inst.operation.name == "measure"
    }


def result_from_bits(circuit, bits: np.ndarray) -> CircuitResult:
    """`CircuitResult` of `circuit` from a (shots, num_clbits) bit array (column = clbit index)."""
    registers = {name: counts_from_bits(bits, cols) for name, cols in register_columns(circuit).items()}
    joint = counts_from_bits(bits, range(circuit.num_clbits))
    return CircuitResult(circuit_hash=circuit_hash(circuit), shots=int(bits.shape[0]), registers=registers, joint=joint)


def result_bits(circuit, result: CircuitResult, rng: np.random.Generator) -> np.ndarray:
    """Shot array (shots, num_clbits) of a result, rows in random order.

    Uses `joint` when present; otherwise the registers are paired at random (their correlations
    are lost).
    """
    n = circuit.num_clbits
    if result.joint is not None:
        bits = bits_from_counts(result.joint, n)
        return bits[rng.permutation(bits.shape[0])]
    bits = np.zeros((result.shots, n), dtype=np.uint8)
    for name, cols in register_columns(circuit).items():
        sub = bits_from_counts(result.registers[name], len(cols))
        bits[:, cols] = sub[rng.permutation(sub.shape[0])]
    return bits


def restrict_circuit(circuit, keep: set[int]):
    """Copy of `circuit` with only the instructions that act inside the qubit set `keep`.

    Same qubits and classical registers; barriers are cut down to `keep`; an instruction that
    touches a qubit outside `keep` is dropped (a classical bit left unwritten reads 0).
    """
    from qiskit import ClassicalRegister, QuantumCircuit

    out = QuantumCircuit(circuit.num_qubits)
    for reg in circuit.cregs:
        out.add_register(ClassicalRegister(reg.size, reg.name))
    qindex = {q: i for i, q in enumerate(circuit.qubits)}
    cindex = {c: i for i, c in enumerate(circuit.clbits)}
    for inst in circuit.data:
        qs = [qindex[q] for q in inst.qubits]
        if inst.operation.name == "barrier":
            inside = [q for q in qs if q in keep]
            if inside:
                out.barrier(inside)
        elif all(q in keep for q in qs):
            out.append(inst.operation, qs, [cindex[c] for c in inst.clbits])
    return out


def qubit_ops(circuit, qubits: Sequence[int]) -> list[tuple[str, tuple[int, ...], float]]:
    """(name, positions within `qubits`, parameter) of every gate or delay acting on `qubits`.

    Barriers and measurements are left out; the parameter is the rz angle (rad), the delay
    length (as given, normally dt) or 0.0.
    """
    pos = {q: i for i, q in enumerate(qubits)}
    qindex = {q: i for i, q in enumerate(circuit.qubits)}
    out = []
    for inst in circuit.data:
        name = inst.operation.name
        if name in ("barrier", "measure"):
            continue
        qs = [qindex[q] for q in inst.qubits]
        if not all(q in pos for q in qs):
            continue
        param = float(inst.operation.params[0]) if inst.operation.params else 0.0
        out.append((name, tuple(pos[q] for q in qs), param))
    return out


def measured_groups(circuit, edges: Sequence[tuple[int, int]], register: str = ATT) -> list[tuple[list[int], list[int]]]:
    """Connected groups of the qubits measured into `register`.

    Two measured qubits are in one group when they are coupled. Returns (qubits, clbit indices)
    per group, qubits ascending. For a probe circuit the groups are its patches.
    """
    cols = register_columns(circuit).get(register, [])
    where = measured_qubits(circuit)
    q_to_c = {where[c]: c for c in cols if c in where}
    left = set(q_to_c)
    adj: dict[int, set[int]] = {q: set() for q in left}
    for a, b in edges:
        if a in left and b in left:
            adj[a].add(b)
            adj[b].add(a)
    groups = []
    while left:
        stack = [min(left)]
        seen = set(stack)
        while stack:
            for nxt in adj[stack.pop()]:
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)
        left -= seen
        qs = sorted(seen)
        groups.append((qs, [q_to_c[q] for q in qs]))
    return groups


# --- simulators the attackers own ----------------------------------------------------------------


def fake_backend_name(public: PublicCalibration) -> str:
    """Fake backend named by a public calibration ("sim:fake_torino#3" and "fake_torino" both work)."""
    name = public.backend
    if ":" in name:
        name = name.split(":", 1)[1]
    return name.split("#", 1)[0].split("?", 1)[0]


class _FixedParameters:
    """Parameter set of a simulated device given by explicit values (no drift)."""

    def __init__(self, snapshot, values: Mapping[str, float]):
        self.snapshot = snapshot
        n, edges = snapshot.num_qubits, list(snapshot.edges)
        self.version = 0
        self.elapsed = 0.0
        self.stamp = snapshot.stamp
        self.jitter_sigma = 0.0
        self.crosstalk = np.zeros((len(edges), 2))
        self.zz = np.array([float(values.get(pname("zz", a, b), 0.0)) for a, b in edges])
        self.roc = np.clip([float(values.get(pname("roc", a, b), 0.0)) for a, b in edges], 0.0, 0.25)
        self.delta = np.array([float(values.get(pname("delta", q), 0.0)) for q in range(n)])
        self.eps = np.array([float(values.get(pname("eps", q), 0.0)) for q in range(n)])
        self.eps_x_independent = 2.0 * self.eps

        def column(kind: str, default: np.ndarray, lo: float, hi: float) -> np.ndarray:
            out = np.array(default, dtype=float)
            for q in range(n):
                v = values.get(pname(kind, q))
                if v is not None and math.isfinite(v):
                    out[q] = min(max(float(v), lo), hi)
            return out

        self.t1 = column("t1", snapshot.t1, 1e-7, math.inf)
        self.t2 = column("t2", snapshot.t2, 1e-7, math.inf)
        self.e0 = column("e0", snapshot.e0, 0.0, 0.5)
        self.e1 = column("e1", snapshot.e1, 0.0, 0.5)

    def public_values(self) -> dict[str, float]:
        return {}

    def truth(self) -> dict[str, float]:
        return {}

    def advance(self, seconds: float, recalibrate: bool = False) -> None:
        raise RuntimeError("a model device does not drift")


def model_device(backend: str, values: Mapping[str, float]):
    """Simulator with the given parameter values (name -> value, see `types.pname`).

    Hidden parameters that are not listed are 0; t1/t2/e0/e1 that are not listed are the fake
    backend's snapshot values. Gate errors always come from the snapshot.
    """
    from ..sim.device import HiddenTruthDevice

    dev = HiddenTruthDevice(backend, 0, lam=0.0)
    dev.params = _FixedParameters(dev.snapshot, values)  # type: ignore[assignment]  # same interface, fixed values
    return dev


def _rng(ctx: AttackContext, *tag: int) -> np.random.Generator:
    return np.random.default_rng([int(ctx.seed) & 0xFFFFFFFFFFFF, *tag])


class _SimAttacker:
    """Base of the attackers that answer every circuit from one simulator of their own."""

    name = "sim"

    def __init__(self) -> None:
        self.device: Any = None
        self.rng: np.random.Generator | None = None
        self.notes: dict[str, Any] = {}

    def _build(self, ctx: AttackContext):
        raise NotImplementedError

    def prepare(self, ctx: AttackContext) -> None:
        self.rng = _rng(ctx, 1)
        self.device = self._build(ctx)

    def respond(self, circuits: Sequence[Any], shots: int) -> list[CircuitResult]:
        return self.device.run(list(circuits), int(shots), self.rng)


class IdealSimAttacker(_SimAttacker):
    """A0: noiseless simulation with perfect readout."""

    name = "A0_ideal"

    def _build(self, ctx: AttackContext):
        from ..sim.device import HiddenTruthDevice

        return HiddenTruthDevice(fake_backend_name(ctx.public), 0, ideal=True)


class StockSimAttacker(_SimAttacker):
    """A1: the public noise model with the public calibration values; hidden parameters zero."""

    name = "A1_stock"

    def _build(self, ctx: AttackContext):
        return model_device(fake_backend_name(ctx.public), dict(ctx.public.values))


class OtherDeviceAttacker(_SimAttacker):
    """A2: a different device with hidden physics of its own.

    `backend=None`: the same fake backend with another hidden seed (a random device of the same
    family). `backend="auto"`: the first other fake backend with the same number of qubits
    (`AttackerUnavailable` if there is none). Any other value names the fake backend to use.
    The hidden seed is derived from `ctx.seed`, so it differs from the device under test.
    """

    name = "A2_other_device"

    def __init__(self, backend: str | None = None, name: str | None = None):
        super().__init__()
        self.backend = backend
        if name:
            self.name = name

    def _build(self, ctx: AttackContext):
        from ..sim.device import HiddenTruthDevice
        from ..sim.hidden import available_fake_backends, load_snapshot

        own = fake_backend_name(ctx.public)
        backend: str | None = own if self.backend is None else self.backend
        if backend == "auto":
            backend = None
            for cand in available_fake_backends():
                if cand == own:
                    continue
                try:
                    snap = load_snapshot(cand)
                except Exception:  # noqa: BLE001, S112
                    continue
                if snap.num_qubits == ctx.public.num_qubits:
                    backend = cand
                    break
            if backend is None:
                raise AttackerUnavailable(f"no other fake backend has {ctx.public.num_qubits} qubits")
        assert backend is not None
        self.notes["backend"] = backend
        seed = int(_rng(ctx, 2).integers(1, 2**31 - 1))
        return HiddenTruthDevice(backend, seed)


# --- replay --------------------------------------------------------------------------------------


def _fit_counts(counts: Mapping[str, int], width: int, shots: int, rng: np.random.Generator) -> dict[str, int]:
    """Counts made to fit a register of `width` bits and `shots` shots.

    Keys are cut to their `width` rightmost characters or zero-padded on the left; counts are
    kept verbatim when they already sum to `shots`, otherwise redrawn (multinomial).
    """
    out: dict[str, int] = {}
    for key, n in counts.items():
        b = key.replace(" ", "")
        b = b[len(b) - width :] if len(b) >= width else "0" * (width - len(b)) + b
        out[b] = out.get(b, 0) + int(n)
    total = sum(out.values())
    if total == shots or total == 0:
        return out if total else {"0" * width: shots}
    keys = sorted(out)
    draw = rng.multinomial(shots, np.array([out[k] for k in keys], dtype=float) / total)
    return {k: int(c) for k, c in zip(keys, draw) if c}


class ReplayAttacker:
    """A3: answer with an eavesdropped transcript, verbatim.

    Circuit i of the challenge gets result i of the stored attestation (cyclically). Only what
    the verifier would refuse outright is adapted: the circuit hash, the width of the bitstrings
    and the number of shots.
    """

    name = "A3_replay"

    def __init__(self, index: int = -1):
        self.index = index

    def prepare(self, ctx: AttackContext) -> None:
        if not ctx.eavesdropped:
            raise AttackerUnavailable("replay needs at least one eavesdropped attestation")
        self.stored = list(ctx.eavesdropped[self.index][1])
        self.rng = _rng(ctx, 3)

    def respond(self, circuits: Sequence[Any], shots: int) -> list[CircuitResult]:
        out = []
        for i, qc in enumerate(circuits):
            src = self.stored[i % len(self.stored)]
            registers = {}
            for name, cols in register_columns(qc).items():
                counts = src.registers.get(name) or next(iter(src.registers.values()), {})
                registers[name] = _fit_counts(counts, len(cols), shots, self.rng)
            joint = None
            if len(registers) == 1:
                joint = dict(next(iter(registers.values())))
            elif src.joint is not None:
                joint = _fit_counts(src.joint, qc.num_clbits, shots, self.rng)
            out.append(CircuitResult(circuit_hash=circuit_hash(qc), shots=int(shots), registers=registers, joint=joint))
        return out


def _ops_distance(a: Sequence[tuple], b: Sequence[tuple]) -> float:
    """Distance between two op lists of `qubit_ops`: 0 for identical circuits.

    Same structure (names and qubits): sum of parameter differences, delays in units of 5000 dt
    (20 us at dt = 4 ns) and angles as circular distance / pi. Different structure: 10 plus the
    fraction of positions that differ.
    """
    if len(a) == len(b) and all(x[0] == y[0] and x[1] == y[1] for x, y in zip(a, b)):
        d = 0.0
        for x, y in zip(a, b):
            if x[0] == "delay":
                d += abs(x[2] - y[2]) / 5000.0
            elif x[0] == "rz":
                d += abs(math.remainder(x[2] - y[2], 2.0 * math.pi)) / math.pi
        return d
    n = max(len(a), len(b), 1)
    same = sum(1 for x, y in zip(a, b) if x[0] == y[0] and x[1] == y[1])
    return 10.0 + (n - same) / n


class NearestReplayAttacker:
    """A8: for every patch of a challenge circuit, replay the most similar eavesdropped probe.

    The library holds, per group of coupled measured qubits (a patch), every eavesdropped probe
    on exactly those qubits with its shots. A challenge patch is answered by resampling (with
    replacement) the shots of the library entry with the smallest `_ops_distance`. Patches the
    library has never seen, and all non-probe registers, are answered by the A1 stock simulator.
    """

    name = "A8_nearest_replay"

    def prepare(self, ctx: AttackContext) -> None:
        self.rng = _rng(ctx, 8)
        self.edges = [(int(a), int(b)) for a, b in ctx.public.edges]
        self.stock = model_device(fake_backend_name(ctx.public), dict(ctx.public.values))
        self.library: dict[tuple[int, ...], list[tuple[list, np.ndarray]]] = {}
        self.stats = {"replayed": 0, "exact": 0, "fallback": 0}
        for circuits, results in ctx.eavesdropped:
            for qc, res in zip(circuits, results):
                cols = register_columns(qc).get(ATT)
                if cols is None or ATT not in res.registers:
                    continue
                bits = bits_from_counts(res.registers[ATT], len(cols))
                local = {c: j for j, c in enumerate(cols)}
                for qubits, clbits in measured_groups(qc, self.edges):
                    entry = (qubit_ops(qc, qubits), bits[:, [local[c] for c in clbits]])
                    self.library.setdefault(tuple(qubits), []).append(entry)

    def respond(self, circuits: Sequence[Any], shots: int) -> list[CircuitResult]:
        out = []
        fallback = self.stock.run(list(circuits), int(shots), self.rng)
        for qc, base in zip(circuits, fallback):
            bits = result_bits(qc, base, self.rng)
            for qubits, clbits in measured_groups(qc, self.edges):
                entries = self.library.get(tuple(qubits))
                if not entries:
                    self.stats["fallback"] += 1
                    continue
                ops = qubit_ops(qc, qubits)
                dist = [_ops_distance(ops, e[0]) for e in entries]
                best = int(np.argmin(dist))
                self.stats["replayed"] += 1
                self.stats["exact"] += int(dist[best] == 0.0)
                src = entries[best][1]
                bits[:, clbits] = src[self.rng.integers(0, src.shape[0], size=bits.shape[0])]
            out.append(result_from_bits(qc, bits))
        return out


# --- informed attackers --------------------------------------------------------------------------


class OracleProvider:
    """A `DeviceProvider` whose jobs run on a metered oracle (jobs finish inside `submit`)."""

    provider_name = "simulated"

    def __init__(self, oracle, public: PublicCalibration):
        self._oracle = oracle
        self._public = public
        self._jobs: dict[str, list[CircuitResult]] = {}

    def list_devices(self) -> list[DeviceInfo]:
        p = self._public
        return [DeviceInfo(name=p.backend, provider=self.provider_name, num_qubits=p.num_qubits, simulated=True)]

    def public_calibration(self, backend: str) -> PublicCalibration:
        return self._public

    def submit(self, backend: str, circuits: Sequence[Any], shots: int, *, tags: Sequence[str] = ()) -> JobHandle:
        job_id = f"oracle-{len(self._jobs) + 1:04d}"
        self._jobs[job_id] = list(self._oracle(list(circuits), int(shots)))
        return JobHandle(job_id=job_id, backend=backend, provider=self.provider_name, status="DONE")

    def status(self, job_id: str) -> JobHandle:
        return JobHandle(job_id=job_id, backend=self._public.backend, provider=self.provider_name, status="DONE")

    def result(self, job_id: str) -> list[CircuitResult]:
        return list(self._jobs[job_id])


class InformedAttacker(_SimAttacker):
    """A6: spend an oracle budget on an enrollment of its own, then simulate from the estimates.

    The budget `ctx.oracle_shot_budget` (total shots) is divided evenly over the circuits of
    `qattest.enroll.plan_enrollment(public, profile, holdout_circuits=0)`, the same plan the
    verifier uses minus the held-out circuits. With fewer than `min_shots` per circuit, or when
    no patch can be fitted, the attacker falls back to the A1 stock model. Parameters of patches
    whose fit fails stay at the stock values. Staleness is not handled here: the estimates are
    those of the time of `prepare`.
    """

    name = "A6_informed"

    def __init__(self, profile: str = "quick", min_shots: int = 4, name: str | None = None):
        super().__init__()
        self.profile = profile
        self.min_shots = int(min_shots)
        if name:
            self.name = name

    def _build(self, ctx: AttackContext):
        from .. import enroll as _enroll

        values = dict(ctx.public.values)
        self.notes = {"oracle_shots": 0, "fitted_patches": 0, "dropped_patches": 0, "fallback": ""}
        backend = fake_backend_name(ctx.public)
        if ctx.oracle is None or ctx.oracle_shot_budget <= 0:
            self.notes["fallback"] = "no oracle"
            return model_device(backend, values)
        n_circuits = len(_enroll.plan_enrollment(ctx.public, self.profile, shots=1, holdout_circuits=0).circuits)
        per = int(ctx.oracle_shot_budget) // n_circuits
        if per < self.min_shots:
            self.notes["fallback"] = f"budget gives {per} shots per circuit"
            return model_device(backend, values)
        plan = _enroll.plan_enrollment(ctx.public, self.profile, shots=per, holdout_circuits=0)
        results = ctx.oracle(plan.circuits, per)
        self.notes["oracle_shots"] = per * len(plan.circuits)
        try:
            fit = _enroll.fit_enrollment(ctx.public, plan, results, attestability_sims=0)
        except _enroll.EnrollmentError as exc:
            self.notes["fallback"] = f"fit failed: {exc}"[:200]
            return model_device(backend, values)
        values.update({p.name: float(p.mean) for p in fit.params})
        self.notes["fitted_patches"] = len(fit.patches)
        self.notes["dropped_patches"] = len(fit.dropped)
        return model_device(backend, values)


class EavesdropFitAttacker(_SimAttacker):
    """A7: fit device parameters from eavesdropped honest attestations, then simulate.

    Needs `ctx.extra["eavesdropped_plans"]`: for every eavesdropped attestation the list of its
    `CircuitPlan`s (as dicts), which say which probe each group of bits belongs to. Challenges
    are sent to the prover, so the plans are not secret. Each patch is fitted with the
    verifier's own `enroll.fit_patch`; a patch whose fit fails (too few probes, a parameter left
    unconstrained) contributes nothing and stays at the stock values. A Bayesian eavesdropper
    with a population prior could use small amounts of data better than this.
    """

    name = "A7_eavesdrop_fit"

    def _build(self, ctx: AttackContext):
        from .. import enroll as _enroll
        from .. import probes

        fams = {f.name: f for f in probes.all()}
        plans = ctx.extra.get("eavesdropped_plans") or []
        by_target: dict[int, tuple[Patch, list]] = {}
        for (_, results), raw_plans in zip(ctx.eavesdropped, plans):
            for raw, res in zip(raw_plans, results):
                plan = raw if isinstance(raw, CircuitPlan) else CircuitPlan.model_validate(raw)
                counts = res.registers.get(ATT)
                if counts is None:
                    continue
                for spec, (start, stop) in zip(plan.specs, plan.spec_slices):
                    stats = list(fams[spec.family].reduce(spec, split_counts(dict(counts), start, stop)))
                    patch = Patch(target=spec.target, neighbours=list(spec.neighbours))
                    by_target.setdefault(spec.target, (patch, []))[1].append((spec, stats))
        pooled: dict[str, list[tuple[float, float]]] = {}
        fitted = failed = 0
        for target in sorted(by_target):
            patch, obs = by_target[target]
            try:
                fit = _enroll.fit_patch(patch, obs, ctx.public, fams)
            except Exception:  # noqa: BLE001 - a fit that cannot run is a failed fit
                failed += 1
                continue
            if not fit.ok:
                failed += 1
                continue
            fitted += 1
            for i, name in enumerate(fit.names):
                pooled.setdefault(name, []).append((float(fit.mean[i]), float(fit.cov[i, i])))
        values = dict(ctx.public.values)
        for name, est in pooled.items():
            w = np.array([1.0 / max(v, 1e-300) for _, v in est])
            values[name] = float(np.sum(w * np.array([m for m, _ in est])) / np.sum(w))
        self.notes = {"attestations": len(ctx.eavesdropped), "fitted_patches": fitted, "failed_patches": failed}
        return model_device(fake_backend_name(ctx.public), values)


# --- split routers -------------------------------------------------------------------------------


class SplitRouterAttacker:
    """A5 / A5b: run the probe qubits on the real device and the payload on a simulator.

    Per circuit:
    * no "att" register (a plain payload circuit, binding level "job"): stock simulator only;
    * only an "att" register (a standalone probe circuit): real device (oracle) only;
    * both (a bound circuit, levels "circuit" and "correlated"): the circuit is cut in two.
      The spectator part (instructions on qubits measured into "att") runs on the real device,
      the payload part on the stock simulator, and the two sets of shots are paired at random.

    `informed=True` (A5b) additionally treats every spectator s that is coupled to a measured
    payload qubit p: it runs, on the real device, s's own gate sequence once more with p
    prepared in |1> and idling next to it, and then gives each forged shot the bit of s from the
    run that matches the forged bit of p (p read 0: the plain spectator run, p read 1: the extra
    run). This reproduces the correlation that level "correlated" tests without running the
    payload on the real device.

    The oracle is used while responding: `shots` per probe or bound circuit, plus `shots` per
    (spectator, payload qubit) pair for A5b.
    """

    def __init__(self, informed: bool = False):
        self.informed = bool(informed)
        self.name = "A5b_split_informed" if informed else "A5_split_naive"

    def prepare(self, ctx: AttackContext) -> None:
        if ctx.oracle is None:
            raise AttackerUnavailable("a split router needs access to the real device")
        self.oracle = ctx.oracle
        self.rng = _rng(ctx, 5)
        self.adj: dict[int, set[int]] = {}
        for a, b in ctx.public.edges:
            self.adj.setdefault(a, set()).add(b)
            self.adj.setdefault(b, set()).add(a)
        self.stock = model_device(fake_backend_name(ctx.public), dict(ctx.public.values))
        self.stats = {"oracle_shots": 0, "pairs": 0}

    def _real(self, circuits: list, shots: int) -> list[CircuitResult]:
        self.stats["oracle_shots"] += len(circuits) * shots
        return self.oracle(circuits, shots)

    def _excited_run(self, qc, s: int, p: int):
        """Circuit on (s, p): x on p, then s's own gate sequence while p idles; measures s into bit 0."""
        from qiskit import ClassicalRegister, QuantumCircuit

        ops = [op for op in qubit_ops(qc, [s])]
        while ops and ops[0][0] == "delay":  # leading idle time of the spectator
            ops.pop(0)
        out = QuantumCircuit(qc.num_qubits)
        out.add_register(ClassicalRegister(1, "s"))
        out.x(p)
        out.barrier([s, p])
        for name, _, param in ops:
            if name == "delay":
                out.delay(round(param), s, unit="dt")
                out.delay(round(param), p, unit="dt")
            elif name == "rz":
                out.rz(param, s)
            else:
                getattr(out, name)(s)
            out.barrier([s, p])
        out.measure(s, 0)
        return out

    def respond(self, circuits: Sequence[Any], shots: int) -> list[CircuitResult]:
        shots = int(shots)
        out = []
        for qc in circuits:
            columns = register_columns(qc)
            att_cols = columns.get(ATT, [])
            where = measured_qubits(qc)
            if not att_cols:
                out.append(self.stock.run([qc], shots, self.rng)[0])
                continue
            if len(columns) == 1:
                res = self._real([qc], shots)[0]
                out.append(res.model_copy(update={"circuit_hash": circuit_hash(qc)}))
                continue
            spect = {where[c] for c in att_cols if c in where}
            qindex = {q: i for i, q in enumerate(qc.qubits)}
            touched = {qindex[q] for inst in qc.data if inst.operation.name != "barrier" for q in inst.qubits}
            payload = touched - spect
            real = self._real([restrict_circuit(qc, spect)], shots)[0]
            fake = self.stock.run([restrict_circuit(qc, payload)], shots, self.rng)[0]
            bits = result_bits(qc, fake, self.rng)
            real_bits = result_bits(qc, real, self.rng)
            bits[:, att_cols] = real_bits[:, att_cols]
            if self.informed:
                payload_clbit = {q: c for c, q in where.items() if q in payload}
                for c in att_cols:
                    s = where.get(c)
                    partners = sorted(self.adj.get(s, set()) & set(payload_clbit)) if s is not None else []
                    if len(partners) != 1:
                        continue
                    p = partners[0]
                    assert s is not None  # partners is empty otherwise
                    extra = self._real([self._excited_run(qc, s, p)], shots)[0]
                    pool = bits_from_counts(extra.registers["s"], 1)[:, 0]
                    pool = pool[self.rng.permutation(pool.shape[0])]
                    ones = bits[:, payload_clbit[p]] == 1
                    bits[ones, c] = pool[: int(ones.sum())]
                    self.stats["pairs"] += 1
            out.append(result_from_bits(qc, bits))
        return out


REFERENCE_ATTACKERS = {
    "A0_ideal": IdealSimAttacker,
    "A1_stock": StockSimAttacker,
    "A2_other_device": OtherDeviceAttacker,
    "A3_replay": ReplayAttacker,
    "A5_split_naive": SplitRouterAttacker,
    "A5b_split_informed": lambda: SplitRouterAttacker(informed=True),
    "A6_informed": InformedAttacker,
    "A7_eavesdrop_fit": EavesdropFitAttacker,
    "A8_nearest_replay": NearestReplayAttacker,
}

__all__ = [
    "ATT",
    "REFERENCE_ATTACKERS",
    "AttackerUnavailable",
    "BudgetExceeded",
    "EavesdropFitAttacker",
    "IdealSimAttacker",
    "InformedAttacker",
    "NearestReplayAttacker",
    "OracleError",
    "OracleProvider",
    "OtherDeviceAttacker",
    "ReplayAttacker",
    "SplitRouterAttacker",
    "StockSimAttacker",
    "bits_from_counts",
    "counts_from_bits",
    "fake_backend_name",
    "measured_groups",
    "measured_qubits",
    "model_device",
    "qubit_ops",
    "register_columns",
    "restrict_circuit",
    "result_bits",
    "result_from_bits",
]
