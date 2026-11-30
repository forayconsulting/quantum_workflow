"""The simulated hidden-truth device: exact probabilities per circuit, numpy shot sampling.

Bit conventions
---------------
* A probability vector over m bits has length 2**m; index i holds bit j as (i >> j) & 1.
* Count keys follow Qiskit: within a register, bit 0 is the rightmost character.
* `joint` keys cover all classical bits of the circuit in `circuit.clbits` order, clbit 0
  rightmost, without spaces between registers.
* A classical bit that no measurement writes reads 0.
"""
from __future__ import annotations

import hashlib
import threading
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

import numpy as np

from ..canonical import circuit_hash
from ..types import CircuitResult, PublicCalibration
from .compiler import (
    _NATIVE,
    DEFAULT_MAX_COMPONENT,
    DEFAULT_SLICE_S,
    CompactNoise,
    Compiled,
    PhysicsView,
    compile_circuit,
    gate_matrix,
)
from .hidden import HiddenParameters, format_float, load_snapshot, seeded_rng
from .readout_channel import apply_readout

JITTER_SAMPLES = 8  # misspec only: number of detuning-jitter realisations averaged per circuit
_CACHE_LIMIT = 50_000
_MAX_MARGINAL_BITS = 24


@dataclass(frozen=True)
class Part:
    """Exact distribution of one independent block of measured qubits."""

    qubits: tuple[int, ...]  # measured physical qubits; bit j of the index <-> qubits[j]
    clbits: tuple[int, ...]  # classical bit written by each of them
    probs: np.ndarray  # length 2**len(qubits), sums to 1


@dataclass(frozen=True)
class ExactDistribution:
    """Exact outcome distribution of a circuit as a product of independent parts."""

    circuit_hash: str
    num_clbits: int
    registers: dict[str, tuple[int, ...]]  # register name -> clbit index of each register bit
    parts: tuple[Part, ...]

    def marginal(self, clbits: Sequence[int]) -> np.ndarray:
        """Probability vector over the listed classical bits (bit j of the index <-> clbits[j])."""
        clbits = list(clbits)
        if len(set(clbits)) != len(clbits):
            raise ValueError("duplicate classical bits")
        if len(clbits) > _MAX_MARGINAL_BITS:
            raise ValueError(f"marginal over more than {_MAX_MARGINAL_BITS} bits is not supported")
        pos = {c: j for j, c in enumerate(clbits)}
        idx = np.zeros(1, dtype=np.int64)
        val = np.ones(1)
        for part in self.parts:
            sel = [(j, pos[c]) for j, c in enumerate(part.clbits) if c in pos]
            if not sel:
                continue
            src = np.arange(part.probs.size)
            dst = np.zeros(part.probs.size, dtype=np.int64)
            for j, target in sel:
                dst |= ((src >> j) & 1) << target
            keys, inv = np.unique(dst, return_inverse=True)
            sub = np.bincount(inv, weights=part.probs, minlength=keys.size)
            idx = (idx[:, None] | keys[None, :]).ravel()
            val = (val[:, None] * sub[None, :]).ravel()
        out = np.zeros(1 << len(clbits))
        np.add.at(out, idx, val)
        return out

    def register(self, name: str) -> np.ndarray:
        """Probability vector over register `name` (bit j of the index <-> register bit j)."""
        return self.marginal(self.registers[name])

    def qubit_marginal(self, qubits: Sequence[int]) -> np.ndarray:
        """Probability vector over the measured outcomes of the listed physical qubits."""
        where = {q: c for part in self.parts for q, c in zip(part.qubits, part.clbits)}
        missing = [q for q in qubits if q not in where]
        if missing:
            raise KeyError(f"qubits {missing} are not measured in this circuit")
        return self.marginal([where[q] for q in qubits])

    def sample_bits(self, shots: int, rng: np.random.Generator) -> np.ndarray:
        """Draw `shots` outcomes; returns a (shots, num_clbits) uint8 array, column = clbit."""
        bits = np.zeros((shots, self.num_clbits), dtype=np.uint8)
        for part in self.parts:
            counts = rng.multinomial(shots, part.probs)
            draws = np.repeat(np.arange(part.probs.size), counts)
            rng.shuffle(draws)  # pair outcomes of independent parts at random across shots
            for j, c in enumerate(part.clbits):
                bits[:, c] = (draws >> j) & 1
        return bits

    def sample(self, shots: int, rng: np.random.Generator) -> tuple[dict[str, dict[str, int]], dict[str, int]]:
        """Sampled counts per register and over all classical bits."""
        bits = self.sample_bits(shots, rng)
        registers = {name: _count(bits, cols) for name, cols in self.registers.items()}
        return registers, _count(bits, tuple(range(self.num_clbits)))


def _count(bits: np.ndarray, cols: Sequence[int]) -> dict[str, int]:
    """Counts over the selected columns; the first listed column is the rightmost character."""
    if len(cols) == 0:
        return {"": int(bits.shape[0])} if bits.shape[0] else {}
    sub = bits[:, list(cols)[::-1]]
    rows, counts = np.unique(sub, axis=0, return_counts=True)
    return {"".join("1" if b else "0" for b in row): int(n) for row, n in zip(rows, counts)}


_NAME_DETERMINED = (_NATIVE - {"unitary"}) | {"measure", "reset", "delay", "barrier"}


def _matrix_digest(circuit) -> str:
    """Digest of the matrices of gates that `circuit_hash` does not identify.

    `circuit_hash` records a gate by name and numeric parameters. Custom, composite and
    `UnitaryGate` instructions can differ while sharing both, so the cache key adds their
    matrices. Returns "" for circuits made of standard gates only.
    """
    from qiskit.circuit import Gate

    h = None
    for i, inst in enumerate(circuit.data):
        op = inst.operation
        if op.name in _NAME_DETERMINED or not isinstance(op, Gate):
            continue
        if any(getattr(p, "parameters", None) for p in op.params):
            continue  # unbound parameter; the compiler rejects the circuit
        h = h or hashlib.sha256()
        m = np.ascontiguousarray(gate_matrix(op))
        h.update(f"{i}:{m.shape[0]}:".encode())
        h.update(m.tobytes())
    return h.hexdigest() if h else ""


class HiddenTruthDevice:
    """A fake backend with hidden per-qubit and per-pair physics (docs/PROTOCOL.md section 3).

    Args:
        backend_name: fake backend, e.g. "fake_torino".
        seed: selects the hidden parameters and the drift history.
        lam: scale of all hidden physics; 0 reproduces the public noise model of the snapshot
            (with asymmetric readout errors e0/e1 from the public calibration).
        misspec: add physics the verifier does not model (see `compiler` and `readout_channel`).
        ideal: no noise of any kind and perfect readout (forces lam = 0).
        max_component: largest block of interacting active qubits simulated exactly.
    """

    def __init__(
        self,
        backend_name: str,
        seed: int = 0,
        lam: float = 1.0,
        misspec: bool = False,
        *,
        ideal: bool = False,
        max_component: int = DEFAULT_MAX_COMPONENT,
        slice_s: float = DEFAULT_SLICE_S,
    ):
        self.snapshot = load_snapshot(backend_name)
        self.backend_name = self.snapshot.name
        self.seed = int(seed)
        self.ideal = bool(ideal)
        self.lam = 0.0 if ideal else float(lam)
        self.misspec = bool(misspec) and not ideal
        self.max_component = int(max_component)
        self.slice_s = float(slice_s)
        self.params = HiddenParameters(self.snapshot, self.seed, self.lam)
        self._lock = threading.RLock()
        # (state_id, hash, matrix digest) -> (pre-readout, post-readout)
        self._cache: OrderedDict = OrderedDict()
        self._view: PhysicsView | None = None
        self._public: PublicCalibration | None = None
        self._sim = None
        self._default_rng = seeded_rng(self.backend_name, self.seed, "shots")
        self.stats = {"simulated": 0, "cache_hits": 0}

    # --- identity ------------------------------------------------------------------------------
    @property
    def state_id(self) -> str:
        """Changes whenever the device's true parameters change (every advance() with an effect)."""
        kind = "ideal" if self.ideal else f"lam{format_float(self.lam)}{'m' if self.misspec else ''}"
        return f"{self.backend_name}#{self.seed}:{kind}:v{self.params.version}"

    @property
    def num_qubits(self) -> int:
        return self.snapshot.num_qubits

    def public_calibration(self) -> PublicCalibration:
        """Public calibration at the current device time (the snapshot before any advance())."""
        with self._lock:
            if self._public is None:
                s = self.snapshot
                self._public = PublicCalibration(
                    backend=s.name,
                    num_qubits=s.num_qubits,
                    edges=[(a, b) for a, b in s.edges],
                    timing=s.timing,
                    stamp=self.params.stamp,
                    values=self.params.public_values(),
                )
            return self._public

    def truth(self) -> dict[str, float]:
        """True parameter values by name. For tests and the evaluation harness only."""
        return self.params.truth()

    def advance(self, seconds: float, recalibrate: bool = False) -> None:
        """Let device time pass (parameters drift); optionally recalibrate at the end."""
        with self._lock:
            self.params.advance(seconds, recalibrate=recalibrate)
            self._view = None
            self._public = None
            self._cache.clear()

    # --- physics view --------------------------------------------------------------------------
    def _base_view(self) -> PhysicsView:
        if self._view is None:
            p, s = self.params, self.snapshot
            eps = p.eps
            if self.ideal:
                coupled: frozenset = frozenset()
            else:
                corr = p.roc != 0.0
                if self.misspec:
                    corr = corr | (p.crosstalk != 0.0).any(axis=1)
                coupled = frozenset(e for e, c in zip(s.edges, corr) if c)
            self._view = PhysicsView(
                snapshot=s,
                noise=None if self.ideal else CompactNoise(s, p.t1, p.t2),
                delta=p.delta,
                eps_sx=eps,
                eps_x=p.eps_x_independent if self.misspec else 2.0 * eps,
                zz={e: float(z) for e, z in zip(s.edges, p.zz)},
                misspec=self.misspec,
                slice_s=self.slice_s,
                readout_coupled=coupled,
            )
        return self._view

    def _views(self, chash: str) -> list[PhysicsView]:
        base = self._base_view()
        sigma = self.params.jitter_sigma
        if not self.misspec or sigma == 0.0:
            return [base]
        rng = seeded_rng(self.backend_name, self.seed, "jitter", chash)
        n = self.snapshot.num_qubits
        return [replace(base, delta=base.delta + sigma * rng.standard_normal(n)) for _ in range(JITTER_SAMPLES)]

    def _simulator(self):
        if self._sim is None:
            from qiskit_aer import AerSimulator

            self._sim = AerSimulator(method="density_matrix")
        return self._sim

    # --- exact probabilities -------------------------------------------------------------------
    def _readout(self, qubits: tuple[int, ...], probs: np.ndarray) -> np.ndarray:
        if self.ideal:
            return probs
        p, s = self.params, self.snapshot
        e0, e1 = p.e0, p.e1
        local = {q: j for j, q in enumerate(qubits)}
        roc, xt = p.roc, p.crosstalk
        pairs, cross = [], []
        for k, (a, b) in enumerate(s.edges):  # ascending (a, b)
            if a in local and b in local:
                pairs.append((local[a], local[b], float(roc[k])))
                if self.misspec:
                    cross.append((local[a], local[b], float(xt[k, 0])))
                    cross.append((local[b], local[a], float(xt[k, 1])))
        return apply_readout(probs, [e0[q] for q in qubits], [e1[q] for q in qubits], pairs, cross)

    def _compute(self, todo: list[tuple[tuple[str, str], Any]]) -> None:
        """Simulate the listed ((hash, matrix digest), circuit) pairs in one Aer call and fill the cache."""
        compiled: list[list[Compiled]] = []
        flat: list = []
        for (chash, _), circuit in todo:
            variants = [compile_circuit(circuit, v, self.max_component) for v in self._views(chash)]
            compiled.append(variants)
            flat.extend(c.circuit for variant in variants for c in variant.components)
        data = []
        if flat:
            result = self._simulator().run(flat, shots=1).result()
            if not result.success:
                raise RuntimeError(f"Aer simulation failed: {result.status}")
            data = [np.asarray(result.data(i)["probabilities"], dtype=float) for i in range(len(flat))]
        cursor = 0
        state = self.state_id
        for ((chash, extra), circuit), variants in zip(todo, compiled):
            ncomp = len(variants[0].components)
            acc = [np.zeros(1 << len(c.measured)) for c in variants[0].components]
            for _ in variants:
                for j in range(ncomp):
                    acc[j] += data[cursor]
                    cursor += 1
            pre, post = [], []
            for comp, total in zip(variants[0].components, acc):
                probs = np.clip(total / len(variants), 0.0, None)
                probs /= probs.sum()
                noisy = np.clip(self._readout(comp.measured, probs), 0.0, None)
                noisy = noisy / noisy.sum()
                # Cached distributions are shared between callers; make the arrays read-only.
                probs.setflags(write=False)
                noisy.setflags(write=False)
                pre.append(Part(comp.measured, comp.clbits, probs))
                post.append(Part(comp.measured, comp.clbits, noisy))
            cindex = {c: i for i, c in enumerate(circuit.clbits)}
            registers = {r.name: tuple(cindex[c] for c in r) for r in circuit.cregs}
            self._cache[(state, chash, extra)] = tuple(
                ExactDistribution(chash, circuit.num_clbits, registers, tuple(parts)) for parts in (pre, post)
            )
            self.stats["simulated"] += 1
        while len(self._cache) > _CACHE_LIMIT:
            self._cache.popitem(last=False)

    def exact_many(self, circuits: Sequence[object], *, readout: bool = True) -> list[ExactDistribution]:
        """Exact outcome distributions, cached by (state_id, circuit hash, matrix digest).

        The returned objects are shared with the cache; their arrays are read-only.

        `readout=False` returns the distribution of the true pre-measurement state (no readout
        errors); it exists for tests and model validation.
        """
        with self._lock:
            state = self.state_id
            keys = [(circuit_hash(c), _matrix_digest(c)) for c in circuits]
            todo, seen = [], set()
            for k, c in zip(keys, circuits):
                if (state, *k) in self._cache:
                    self.stats["cache_hits"] += 1
                elif k not in seen:
                    seen.add(k)
                    todo.append((k, c))
            if todo:
                self._compute(todo)
            return [self._cache[(state, *k)][1 if readout else 0] for k in keys]

    def exact(self, circuit, *, readout: bool = True) -> ExactDistribution:
        """Exact outcome distribution of one circuit (see `exact_many`)."""
        return self.exact_many([circuit], readout=readout)[0]

    # --- shots ---------------------------------------------------------------------------------
    def run(
        self, circuits: Sequence[object], shots: int, rng: np.random.Generator | None = None
    ) -> list[CircuitResult]:
        """Sample `shots` outcomes per circuit. `rng=None` uses the device's own seeded stream."""
        if shots < 1:
            raise ValueError("shots must be >= 1")
        circuits = list(circuits)
        with self._lock:
            rng = self._default_rng if rng is None else rng
            out = []
            for dist in self.exact_many(circuits):
                registers, joint = dist.sample(int(shots), rng)
                out.append(
                    CircuitResult(circuit_hash=dist.circuit_hash, shots=int(shots), registers=registers, joint=joint)
                )
            return out
