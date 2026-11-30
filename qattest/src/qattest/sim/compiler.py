"""Compile a physical-qubit circuit into small noisy circuits, one per connected component.

Why: a 133-qubit circuit object costs seconds of overhead in Aer regardless of how few qubits do
anything. Here only *active* qubits (those with at least one gate, reset or measurement) are kept,
they are grouped into connected components, and each component becomes a compact circuit with
explicit noise instructions. Qubits that only carry delays stay in |0> and are dropped.

Physics emitted (docs/PROTOCOL.md section 3):
* after each gate listed in the snapshot: the same error Aer's `NoiseModel.from_backend` attaches
  (depolarising error, then thermal relaxation for the gate duration), as one superoperator;
* explicit `Delay`s: cut into slices of at most `slice_s`; per slice and idle qubit thermal
  relaxation followed by rz(delta * d); per slice and coupled pair that is idle at the same time
  cp(zz * d) (phase exp(i zz d) on |11>). Relaxation comes before the ZZ phase in every slice;
  this order is the source of the up to 1.7e-3 difference between a Ramsey probe with an
  excited neighbour and the continuous-time kernel of PROTOCOL.md section 4.1 (symmetric
  slices would reduce it to about 1e-4, see docs/KNOWN_LIMITS.md);
* after `sx`: rx(eps); after `x`: rx(eps_x) (eps_x = 2*eps unless misspecified); these come
  before the gate's error channel;
* `misspec`: additionally after every gate of duration d: rz(delta * d) on its qubits and
  cp(zz * d) with every coupled neighbour in the component (counted once per gate).

Components: two active qubits share a component when a gate acts on both, or when they are
coupled and a term of the model correlates them: a non-zero zz while both idle at the same time
(with `misspec`: a non-zero zz at any time), or a non-zero correlated readout term while both are
measured. Coupled qubits without such a term stay separate, so a device with zz = 0 and no
correlated readout (lam = 0, `stock:`, `ideal:`) simulates each group of gate-connected qubits
on its own.

Timeline: instructions are scheduled as soon as possible with the snapshot's gate durations;
barriers synchronise their qubits. The timeline only decides which delays overlap. Times are
integer attoseconds internally so that comparisons are exact.

Supported circuits: unitary gates, reset, delay, barrier, and one terminal measurement per qubit.
Mid-circuit measurement and control flow raise `UnsupportedCircuitError`.
"""
from __future__ import annotations

import itertools
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from .hidden import Snapshot

ATTO = 10**18
DEFAULT_SLICE_S = 200e-9
DEFAULT_MAX_COMPONENT = 10

# Gate names passed to Aer unchanged (all are basis gates of Aer's density_matrix method); any
# other unitary gate is passed as its matrix.
_NATIVE = frozenset(
    ["id", "x", "y", "z", "h", "s", "sdg", "t", "tdg", "sx", "sxdg", "rx", "ry", "rz", "p", "u", "cx", "cy", "cz", "ecr", "swap", "cp", "rzz", "rxx", "ryy", "rzx", "unitary"]
)
_DELAY_UNITS = {"s": 1.0, "ms": 1e-3, "us": 1e-6, "ns": 1e-9, "ps": 1e-12}


class UnsupportedCircuitError(ValueError):
    """The circuit uses a feature the simulated device does not implement."""


class ComponentTooLargeError(ValueError):
    """A connected component of active qubits exceeds the exact-simulation limit."""


# ----------------------------------------------------------------------------------------------
# Compact noise description
# ----------------------------------------------------------------------------------------------
def relaxation_superop(t1: float, t2: float, duration: float, theta: float = 0.0) -> np.ndarray:
    """4x4 superoperator (column-stacking) of thermal relaxation to |0> followed by rz(theta).

    t1, t2, duration in seconds; t2 is truncated to 2*t1 as Aer does; NaN means "no decay".
    """
    t1 = math.inf if (t1 is None or math.isnan(t1)) else float(t1)
    t2 = 2 * t1 if (t2 is None or math.isnan(t2)) else min(float(t2), 2 * t1)
    g = 0.0 if math.isinf(t1) else 1.0 - math.exp(-duration / t1)
    c = 1.0 if math.isinf(t2) else math.exp(-duration / t2)
    ph = complex(math.cos(theta), math.sin(theta))
    return np.array(
        [[1, 0, 0, g], [0, c * ph, 0, 0], [0, 0, c * ph.conjugate(), 0], [0, 0, 0, 1 - g]],
        dtype=complex,
    )


def depolarizing_superop(p: float, num_qubits: int) -> np.ndarray:
    """Superoperator of E(rho) = (1 - p) rho + p Tr(rho) I / dim."""
    dim = 2**num_qubits
    v = np.eye(dim).reshape(-1, order="F")
    return (1.0 - p) * np.eye(dim * dim, dtype=complex) + (p / dim) * np.outer(v, v)


def _tensor(superops: list[np.ndarray]) -> np.ndarray:
    """Superoperator of independent channels; superops[0] acts on the first (least significant) qubit."""
    from qiskit.quantum_info import SuperOp

    out = SuperOp(superops[0])
    for s in superops[1:]:
        out = SuperOp(s).tensor(out)
    return out.data


def _depolarizing_parameter(error: float | None, relax: np.ndarray | None, num_qubits: int) -> float | None:
    """Depolarising probability such that depolarising + relaxation has the reported gate error.

    Same formula and clipping as qiskit_aer.noise.device.models._device_depolarizing_error.
    """
    dim = 2**num_qubits
    if relax is not None:
        relax_fid = (float(np.trace(relax).real) / dim + 1.0) / (dim + 1.0)  # average gate fidelity
    else:
        relax_fid = 1.0
    if not error or error <= 1.0 - relax_fid:
        return None
    error = min(error, dim / (dim + 1))
    p = dim * (error - (1.0 - relax_fid)) / (dim * relax_fid - 1.0)
    return min(p, 4**num_qubits / (4**num_qubits - 1))


_DEPOL_CACHE: dict = {}


class CompactNoise:
    """Per-instruction noise for a device with the snapshot's gate errors and the given T1/T2.

    The depolarising part of each gate error is fixed by the snapshot (reported error and
    snapshot T1/T2, as Aer derives it); the relaxation part uses the current `t1`/`t2` arrays.
    """

    def __init__(self, snapshot: Snapshot, t1: np.ndarray, t2: np.ndarray):
        self.snapshot = snapshot
        self.t1 = np.asarray(t1, dtype=float)
        self.t2 = np.asarray(t2, dtype=float)
        self._gate_cache: dict = {}
        self._idle_cache: dict = {}

    def _depol(self, name: str, qubits: tuple[int, ...]) -> float | None:
        s = self.snapshot
        key = (s.name, name, qubits)
        if key not in _DEPOL_CACHE:
            duration, error = s.gates[name][qubits]
            relax = None
            if duration:
                relax = _tensor([relaxation_superop(s.t1[q], s.t2[q], duration) for q in qubits])
            p = None
            if name not in s.non_gate_ops:
                p = _depolarizing_parameter(error, relax, len(qubits))
            _DEPOL_CACHE[key] = p
        return _DEPOL_CACHE[key]

    def gate_superop(self, name: str, qubits: tuple[int, ...]) -> np.ndarray | None:
        """Error superoperator applied after `name` on `qubits`, or None if the gate is noiseless."""
        entry = self.snapshot.gates.get(name, {}).get(qubits)
        if entry is None:
            return None
        duration = entry[0]
        p = self._depol(name, qubits)
        relax = None
        if duration:
            relax = _tensor([relaxation_superop(self.t1[q], self.t2[q], duration) for q in qubits])
        if relax is None and p is None:
            return None
        out = depolarizing_superop(p, len(qubits)) if p is not None else None
        if relax is not None:
            out = relax if out is None else relax @ out  # depolarising first, then relaxation
        return out

    def gate_channel(self, name: str, qubits: tuple[int, ...]):
        key = (name, qubits)
        if key not in self._gate_cache:
            from qiskit.quantum_info import SuperOp

            s = self.gate_superop(name, qubits)
            self._gate_cache[key] = None if s is None else SuperOp(s).to_instruction()
        return self._gate_cache[key]

    def idle_channel(self, q: int, duration_as: int, theta: float):
        """Relaxation of qubit q over `duration_as` attoseconds followed by rz(theta)."""
        key = (q, duration_as, theta)
        if key not in self._idle_cache:
            from qiskit.quantum_info import SuperOp

            s = relaxation_superop(self.t1[q], self.t2[q], duration_as / ATTO, theta)
            self._idle_cache[key] = SuperOp(s).to_instruction()
        return self._idle_cache[key]


@dataclass
class PhysicsView:
    """What the compiler needs to know about the device at one instant."""

    snapshot: Snapshot
    noise: CompactNoise | None  # None: no gate/idle noise (ideal device)
    delta: np.ndarray  # rad/s per qubit
    eps_sx: np.ndarray  # rad per qubit, extra rx after sx
    eps_x: np.ndarray  # rad per qubit, extra rx after x
    zz: Mapping[tuple[int, int], float]  # rad/s per edge (a < b)
    misspec: bool = False
    slice_s: float = DEFAULT_SLICE_S
    # Edges (a < b) whose readout is correlated (non-zero roc or crosstalk). Measured qubits on
    # such an edge are kept in one component. None: treat every edge as correlated.
    readout_coupled: frozenset | None = None


# ----------------------------------------------------------------------------------------------
# Compilation
# ----------------------------------------------------------------------------------------------
@dataclass
class Component:
    qubits: tuple[int, ...]  # physical qubits, ascending; compact index = position
    measured: tuple[int, ...]  # measured physical qubits, ascending; probability bit j <-> measured[j]
    clbits: tuple[int, ...]  # circuit clbit index written by each measured qubit
    circuit: object  # compact QuantumCircuit ending in save_probabilities(measured)


@dataclass
class Compiled:
    num_qubits: int
    num_clbits: int
    components: list[Component] = field(default_factory=list)


@dataclass
class _GateOp:
    seq: int
    start: int
    duration: int
    name: str
    op: object
    qubits: tuple[int, ...]


def _delay_seconds(op, dt: float) -> float:
    try:
        value = float(op.params[0])
    except (TypeError, ValueError) as exc:
        raise UnsupportedCircuitError("delay duration must be a bound number") from exc
    unit = getattr(op, "unit", "dt")
    if unit == "dt":
        return value * dt
    if unit in _DELAY_UNITS:
        return value * _DELAY_UNITS[unit]
    raise UnsupportedCircuitError(f"unsupported delay unit {unit!r}")


def gate_matrix(op) -> np.ndarray:
    """Unitary matrix of a gate; composite gates without `to_matrix` go through their definition."""
    try:
        return np.asarray(op.to_matrix(), dtype=complex)
    except Exception:  # noqa: BLE001, S110
        pass
    try:
        from qiskit.quantum_info import Operator

        return np.asarray(Operator(op).data, dtype=complex)
    except Exception as exc:
        raise UnsupportedCircuitError(f"gate {op.name!r} has no unitary matrix: {exc}") from exc


def _find(parent: dict, x: int) -> int:
    while parent[x] != x:
        parent[x] = parent[parent[x]]
        x = parent[x]
    return x


def _overlap(a: list, b: list) -> bool:
    return any(s1 < e2 and s2 < e1 for s1, e1, _ in a for s2, e2, _ in b)


def compile_circuit(circuit, view: PhysicsView, max_component: int = DEFAULT_MAX_COMPONENT) -> Compiled:
    """Split `circuit` into compact per-component circuits carrying the physics of `view`."""
    from qiskit.circuit import ControlFlowOp, Gate

    snap = view.snapshot
    if circuit.num_qubits > snap.num_qubits:
        raise UnsupportedCircuitError(
            f"circuit has {circuit.num_qubits} qubits, {snap.name} has {snap.num_qubits}"
        )
    qindex = {q: i for i, q in enumerate(circuit.qubits)}
    cindex = {c: i for i, c in enumerate(circuit.clbits)}
    dt = snap.timing.dt

    clock = [0] * circuit.num_qubits
    gates: list[_GateOp] = []
    delays: dict[int, list[tuple[int, int, int]]] = {}  # qubit -> [(start, end, seq)]
    measured: dict[int, int] = {}  # qubit -> clbit
    written: set[int] = set()
    active: set[int] = set()

    # --- pass 1: schedule ------------------------------------------------------------------
    for seq, inst in enumerate(circuit.data):
        op = inst.operation
        name = op.name
        qs = tuple(qindex[q] for q in inst.qubits)
        if isinstance(op, ControlFlowOp) or getattr(op, "condition", None) is not None:
            raise UnsupportedCircuitError(f"control flow / conditional instruction {name!r} is not supported")
        if name == "barrier":
            t = max((clock[q] for q in qs), default=0)
            for q in qs:
                clock[q] = t
            continue
        if name == "delay":
            (q,) = qs
            d = round(_delay_seconds(op, dt) * ATTO)
            if d < 0:
                raise UnsupportedCircuitError("negative delay")
            if d > 0 and q not in measured:
                delays.setdefault(q, []).append((clock[q], clock[q] + d, seq))
            clock[q] += d
            continue
        hit = [q for q in qs if q in measured]
        if hit:
            raise UnsupportedCircuitError(
                f"instruction {name!r} on qubit {hit[0]} after its measurement: "
                "mid-circuit measurement is not supported"
            )
        if name == "measure":
            (q,) = qs
            c = cindex[inst.clbits[0]]
            if c in written:
                raise UnsupportedCircuitError(f"classical bit {c} is written more than once")
            written.add(c)
            measured[q] = c
            active.add(q)
            continue
        if inst.clbits:
            raise UnsupportedCircuitError(f"instruction {name!r} with classical bits is not supported")
        if name != "reset" and not isinstance(op, Gate):
            raise UnsupportedCircuitError(f"instruction {name!r} is not supported")
        if any(getattr(p, "parameters", None) for p in op.params):
            raise UnsupportedCircuitError(f"unbound parameter in {name!r}")
        duration = round(snap.gate_duration(name, qs) * ATTO)
        start = max(clock[q] for q in qs)
        gates.append(_GateOp(seq, start, duration, name, op, qs))
        for q in qs:
            clock[q] = start + duration
            active.add(q)

    # --- pass 2: connected components ------------------------------------------------------
    parent = {q: q for q in active}
    for g in gates:
        for q in g.qubits[1:]:
            parent[_find(parent, q)] = _find(parent, g.qubits[0])
    for a in sorted(active):
        for b in snap.neighbours[a]:
            if b <= a or b not in active:
                continue
            readout = (
                a in measured
                and b in measured
                and (view.readout_coupled is None or (a, b) in view.readout_coupled)
            )
            dynamic = view.zz.get((a, b), 0.0) != 0.0 and (
                view.misspec or (a in delays and b in delays and _overlap(delays[a], delays[b]))
            )
            if readout or dynamic:
                parent[_find(parent, b)] = _find(parent, a)
    groups: dict[int, list[int]] = {}
    for q in sorted(active):
        groups.setdefault(_find(parent, q), []).append(q)

    out = Compiled(num_qubits=circuit.num_qubits, num_clbits=circuit.num_clbits)
    for members in groups.values():
        meas = tuple(q for q in members if q in measured)
        if not meas:
            continue  # nothing observable depends on this component
        if len(members) > max_component:
            raise ComponentTooLargeError(
                f"connected component of {len(members)} active qubits {members} exceeds the exact "
                f"simulation limit of {max_component} qubits; the simulated device handles a circuit "
                "as independent blocks and each block must stay within the limit. A block is a set of "
                "qubits linked by gates, by overlapping delays on coupled qubits (zz), or by measuring "
                "coupled qubits (correlated readout)"
            )
        comp_circuit = _emit_component(members, meas, gates, delays, view)
        out.components.append(
            Component(tuple(members), meas, tuple(measured[q] for q in meas), comp_circuit)
        )
    return out


def _emit_component(members, meas, gates, delays, view: PhysicsView):
    from qiskit import QuantumCircuit
    from qiskit.circuit.library import UnitaryGate

    local = {q: i for i, q in enumerate(members)}
    mset = set(members)
    slice_as = max(1, round(view.slice_s * ATTO))

    # Events are sorted by (time, sequence number, slice index). A gate uses its start time and
    # its position in the circuit. An idle slice uses its start time and the largest sequence
    # number of the delays it belongs to, so it follows every zero-duration instruction that
    # precedes those delays at the same instant.
    events: list[tuple[int, int, int, Any]] = []
    for g in gates:
        if g.qubits[0] in mset:
            events.append((g.start, g.seq, 0, g))

    comp_delays = [(q, s, e, seq) for q in members for (s, e, seq) in delays.get(q, ())]
    bounds = sorted({t for _, s, e, _ in comp_delays for t in (s, e)})
    for u, v in itertools.pairwise(bounds):
        idle = [(q, seq) for q, s, e, seq in comp_delays if s <= u and e >= v]
        if not idle:
            continue
        n = -(-(v - u) // slice_as)
        max_seq = max(seq for _, seq in idle)
        qs = tuple(sorted(q for q, _ in idle))
        for k in range(n):
            lo = u + (v - u) * k // n
            hi = u + (v - u) * (k + 1) // n
            events.append((lo, max_seq, k, (qs, hi - lo)))
    events.sort(key=lambda ev: ev[:3])

    qc = QuantumCircuit(len(members))
    noise = view.noise
    for _, _, _, item in events:
        if isinstance(item, _GateOp):
            _emit_gate(qc, item, local, mset, view, UnitaryGate)
            continue
        qs, d_as = item
        d = d_as / ATTO
        for q in qs:
            theta = float(view.delta[q]) * d
            if noise is not None:
                qc.append(noise.idle_channel(q, d_as, theta), [local[q]])
            elif theta != 0.0:
                qc.rz(theta, local[q])
        for i, a in enumerate(qs):
            for b in qs[i + 1 :]:
                z = view.zz.get((a, b), 0.0)
                if z != 0.0:
                    qc.cp(z * d, local[a], local[b])
    qc.save_probabilities([local[q] for q in meas])
    return qc


def _emit_gate(qc, g: _GateOp, local, mset, view: PhysicsView, UnitaryGate) -> None:
    lq = [local[q] for q in g.qubits]
    if g.name == "reset" or g.name in _NATIVE:
        qc.append(g.op, lq)
    else:
        qc.append(UnitaryGate(gate_matrix(g.op)), lq)
    if g.name == "sx" and view.eps_sx[g.qubits[0]] != 0.0:
        qc.rx(float(view.eps_sx[g.qubits[0]]), lq[0])
    elif g.name == "x" and view.eps_x[g.qubits[0]] != 0.0:
        qc.rx(float(view.eps_x[g.qubits[0]]), lq[0])
    if view.misspec and g.duration > 0:
        d = g.duration / ATTO
        pairs = set()
        for q in g.qubits:
            theta = float(view.delta[q]) * d
            if theta != 0.0:
                qc.rz(theta, local[q])
            for b in view.snapshot.neighbours[q]:
                if b in mset:
                    pairs.add((min(q, b), max(q, b)))
        for a, b in sorted(pairs):
            z = view.zz.get((a, b), 0.0)
            if z != 0.0:
                qc.cp(z * d, local[a], local[b])
    if view.noise is not None:
        ch = view.noise.gate_channel(g.name, g.qubits)
        if ch is not None:
            qc.append(ch, lq)
