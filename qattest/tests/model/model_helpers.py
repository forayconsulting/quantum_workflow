"""Test helpers: public calibrations, synthetic fingerprints and an independent Aer reference.

The reference does not use `qattest.model`. It builds a compact density-matrix circuit from a
PatchProgram, attaches the gate errors with Aer's own device-noise helpers (the ones
`NoiseModel.from_backend` uses), inserts the hidden physics of docs/PROTOCOL.md section 3
explicitly, and applies the readout channel with plain numpy.
"""
from __future__ import annotations

import math
from functools import cache

import numpy as np

from qattest.program import PatchProgram, moment_duration, op_duration
from qattest.types import (
    DeviceTiming,
    Fingerprint,
    ParamEstimate,
    Patch,
    PublicCalibration,
    pname,
)

TORINO_TIMING = DeviceTiming(dt=4e-9, sx_dt=8, x_dt=8, cz_dt=17, meas_dt=390)


# ----------------------------------------------------------------------------------------------
# Calibrations and fingerprints
# ----------------------------------------------------------------------------------------------
@cache
def torino_public() -> PublicCalibration:
    """PublicCalibration read from FakeTorino (independent of qattest.sim)."""
    from qiskit_ibm_runtime.fake_provider import FakeTorino

    from qattest.timing import timing_from_target

    backend = FakeTorino()
    target = backend.target
    props = backend.properties()
    edges = sorted({(min(a, b), max(a, b)) for a, b in backend.coupling_map.get_edges() if a != b})
    values: dict[str, float] = {}
    for q in range(target.num_qubits):
        qp = target.qubit_properties[q]
        detail = props.qubit_property(q)
        values[pname("t1", q)] = float(qp.t1)
        values[pname("t2", q)] = float(qp.t2)
        values[pname("e0", q)] = float(detail["prob_meas1_prep0"][0])
        values[pname("e1", q)] = float(detail["prob_meas0_prep1"][0])
        values[pname("sxerr", q)] = float(target["sx"][(q,)].error)
    return PublicCalibration(
        backend="fake_torino",
        num_qubits=target.num_qubits,
        edges=edges,
        timing=timing_from_target(target),
        stamp="fake_torino@test",
        values=values,
    )


def synthetic_public(n_rows: int = 3, n_cols: int = 5, seed: int = 0) -> PublicCalibration:
    """A small grid-coupled device with plausible public values (qubit 0 has bad readout)."""
    rng = np.random.default_rng(seed)
    n = n_rows * n_cols
    edges = []
    for r in range(n_rows):
        for c in range(n_cols):
            q = r * n_cols + c
            if c + 1 < n_cols:
                edges.append((q, q + 1))
            if r + 1 < n_rows and c % 2 == 0:
                edges.append((q, q + n_cols))
    values: dict[str, float] = {}
    for q in range(n):
        t1 = float(rng.uniform(80e-6, 300e-6))
        values[pname("t1", q)] = t1
        values[pname("t2", q)] = float(rng.uniform(40e-6, 1.5 * t1))
        values[pname("e0", q)] = float(rng.uniform(0.005, 0.03))
        values[pname("e1", q)] = float(rng.uniform(0.005, 0.04))
        values[pname("sxerr", q)] = float(rng.uniform(1e-4, 8e-4))
    values[pname("e0", 0)] = 0.2
    return PublicCalibration(
        backend="synthetic", num_qubits=n, edges=sorted(edges), timing=TORINO_TIMING, stamp="synthetic@0", values=values
    )


def make_fingerprint(cal: PublicCalibration, seed: int = 1, enrollment_id: str = "enr-test", drop: tuple[str, ...] = ()) -> Fingerprint:
    """A fingerprint with an estimate for every hidden parameter of every patch (minus `drop`)."""
    from qattest import topology
    from qattest.model.params import default_population, stability

    rng = np.random.default_rng(seed)
    patches = topology.make_patches(cal)
    names: dict[str, float] = {}
    for p in patches:
        t = p.target
        names[pname("delta", t)] = float(rng.normal(0, 2 * math.pi * 15e3))
        names[pname("eps", t)] = float(rng.normal(0, 0.01))
        for j in p.neighbours:
            names.setdefault(pname("zz", t, j), float(2 * math.pi * 8e3 * math.exp(0.6 * rng.normal())))
            names.setdefault(pname("roc", t, j), float(0.003 * math.exp(0.5 * rng.normal())))
    params = [
        ParamEstimate(name=n, mean=v, var=(0.05 * abs(v) + 1e-9) ** 2, stability=stability(n))
        for n, v in sorted(names.items())
        if n not in drop
    ]
    return Fingerprint(
        enrollment_id=enrollment_id,
        backend=cal.backend,
        provider="simulated",
        created_at=1_700_000_000.0,
        calibration_stamp=cal.stamp,
        num_qubits=cal.num_qubits,
        patches=patches,
        params=params,
        population=default_population(True),
        discrepancy={"ramsey": 0.002, "amplify": 0.002, "readout": 0.001},
        attestability_db=0.0,
        public=cal,
    )


# ----------------------------------------------------------------------------------------------
# Independent reference
# ----------------------------------------------------------------------------------------------
def _gate_error_instruction(gate_error: float, t1: float, t2: float, duration: float):
    """Aer's device gate error: depolarising (to match the reported error) then relaxation."""
    from qiskit_aer.noise.device.models import (
        _combine_depol_and_relax_error,
        _device_depolarizing_error,
        _device_thermal_relaxation_error,
    )

    relax = _device_thermal_relaxation_error([0], duration, {0: (t1, t2, None)}, 0)
    depol = _device_depolarizing_error([0], gate_error, relax) if gate_error else None
    err = _combine_depol_and_relax_error(depol, relax)
    return None if err is None else err.to_instruction()


def _relax_instruction(t1: float, t2: float, duration: float):
    from qiskit_aer.noise import thermal_relaxation_error

    if math.isinf(t1) and math.isinf(t2):
        return None
    return thermal_relaxation_error(t1, min(t2, 2 * t1), duration).to_instruction()


def reference_circuit(
    prog: PatchProgram,
    timing: DeviceTiming,
    truth: dict[str, float],
    edges: list[tuple[int, int]],
    *,
    slice_s: float = 200e-9,
    order: str = "symmetric",
    gate_seconds: dict[int, float] | None = None,
):
    """Compact noisy circuit for `prog` ending in save_probabilities (bit i <-> prog.qubits[i]).

    truth: parameter name -> value for t1, t2, sxerr, eps, delta (per qubit) and zz (per pair).
    order: how relaxation and the hidden idle phases interleave inside one delay slice.
      "symmetric": half relaxation, phases, half relaxation (second-order accurate limit of
      continuous time); "sliced": relaxation then phases, as a simple slicing simulator does.
    gate_seconds: optional per-qubit duration of sx/x used for the gate's relaxation (default:
      the DeviceTiming value).
    Qubits that have not been driven yet are in |0>, on which idle physics does nothing; their
    idle instructions are skipped.
    """
    from qiskit import QuantumCircuit

    qubits = list(prog.qubits)
    loc = {q: i for i, q in enumerate(qubits)}
    get = lambda kind, *q: truth.get(pname(kind, *q), 0.0)
    pairs = [(a, b) for a, b in edges if a in loc and b in loc]
    qc = QuantumCircuit(len(qubits))
    driven: set[int] = set()

    def relax(q, d):
        inst = _relax_instruction(truth[pname("t1", q)], truth[pname("t2", q)], d)
        if inst is not None and d > 0:
            qc.append(inst, [loc[q]])

    def phases(idle, d):
        for q in idle:
            if get("delta", q):
                qc.rz(get("delta", q) * d, loc[q])
        for a, b in pairs:
            if a in idle and b in idle and get("zz", a, b):
                qc.cp(get("zz", a, b) * d, loc[a], loc[b])

    for moment in prog.moments:
        dur = moment_duration(moment, timing)
        gated: set[int] = set()
        for op in moment:
            d_dt = op_duration(op, timing)
            (q,) = op.qubits
            if op.name == "delay":
                continue
            gated.add(q)
            if op.name == "rz":
                qc.rz(float(op.param), loc[q])
                continue
            if d_dt != dur:
                raise NotImplementedError("reference handles moments whose gates share one duration")
            driven.add(q)
            if op.name == "sx":
                qc.sx(loc[q])
                qc.rx(get("eps", q), loc[q])
            elif op.name == "x":
                qc.x(loc[q])
                qc.rx(2 * get("eps", q), loc[q])
            else:
                raise NotImplementedError(op.name)
            seconds = (gate_seconds or {}).get(q, d_dt * timing.dt)
            inst = _gate_error_instruction(get("sxerr", q), truth[pname("t1", q)], truth[pname("t2", q)], seconds)
            if inst is not None:
                qc.append(inst, [loc[q]])
        if dur == 0:
            continue
        idle = [q for q in qubits if q not in gated and q in driven]
        if not idle:
            continue
        n = max(1, math.ceil(dur * timing.dt / slice_s - 1e-12))
        d = dur * timing.dt / n
        if order == "sliced":
            for _ in range(n):
                for q in idle:
                    relax(q, d)
                phases(idle, d)
        elif order == "symmetric":
            for q in idle:
                relax(q, d / 2)
            for k in range(n):
                phases(idle, d)
                for q in idle:
                    relax(q, d if k < n - 1 else d / 2)
        else:
            raise ValueError(order)
    qc.save_probabilities(list(range(len(qubits))))
    return qc


def run_exact(circuits: list) -> list[np.ndarray]:
    """Exact outcome probabilities of reference circuits (density-matrix method)."""
    from qiskit_aer import AerSimulator

    sim = AerSimulator(method="density_matrix")
    res = sim.run(circuits, shots=1).result()
    return [np.asarray(res.data(i)["probabilities"], dtype=float) for i in range(len(circuits))]


def reference_readout(p: np.ndarray, qubits: list[int], truth: dict[str, float], edges: list[tuple[int, int]]) -> np.ndarray:
    """Independent flips with e0/e1, then double flips of coupled pairs (a<b ascending)."""
    m = len(qubits)
    idx = np.arange(1 << m)
    out = np.zeros_like(p)
    for s in range(1 << m):  # true outcome s -> read outcome r
        w = np.full(1 << m, p[s])
        for i, q in enumerate(qubits):
            true = (s >> i) & 1
            read = (idx >> i) & 1
            e0, e1 = truth[pname("e0", q)], truth[pname("e1", q)]
            flip = e1 if true else e0
            w = w * np.where(read == true, 1 - flip, flip)
        out += w
    loc = {q: i for i, q in enumerate(qubits)}
    for a, b in sorted(edges):
        if a in loc and b in loc:
            r = truth.get(pname("roc", a, b), 0.0)
            out = (1 - r) * out + r * out[idx ^ ((1 << loc[a]) | (1 << loc[b]))]
    return out


def statistic_probabilities(family, spec, probs: np.ndarray) -> list[float]:
    """Exact probability of each statistic of `family.reduce`, using that every statistic here is
    a count of shots in a fixed set of bitstrings (so reduce is linear in the counts)."""
    m = len(spec.qubits)
    out = None
    for s in range(1 << m):
        stats = family.reduce(spec, {format(s, f"0{m}b"): 1})
        if out is None:
            out = [0.0] * len(stats)
        for i, st in enumerate(stats):
            assert st.n == 1
            out[i] += probs[s] * st.k
    return out


def random_truth(rng: np.random.Generator, patch: Patch, edges, *, zz_median_hz: float = 8e3) -> dict[str, float]:
    """Random public and hidden parameters for the qubits of a patch (wide but physical ranges)."""
    truth: dict[str, float] = {}
    for q in [patch.target, *patch.neighbours]:
        t1 = float(rng.uniform(30e-6, 300e-6))
        truth[pname("t1", q)] = t1
        truth[pname("t2", q)] = float(rng.uniform(20e-6, 2.5 * t1))  # sometimes above 2*T1
        truth[pname("e0", q)] = float(rng.uniform(0.002, 0.05))
        truth[pname("e1", q)] = float(rng.uniform(0.002, 0.08))
        truth[pname("sxerr", q)] = float(10 ** rng.uniform(-5, -2.3))  # sometimes below relaxation
        truth[pname("eps", q)] = float(rng.normal(0, 0.01))
        truth[pname("delta", q)] = float(rng.normal(0, 2 * math.pi * 15e3))
    for a, b in edges:
        if {a, b} <= {patch.target, *patch.neighbours}:
            truth[pname("zz", a, b)] = float(2 * math.pi * zz_median_hz * math.exp(0.6 * rng.normal()))
            truth[pname("roc", a, b)] = float(0.003 * math.exp(0.5 * rng.normal()))
    return truth
