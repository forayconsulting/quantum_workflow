"""Tiny moment-based IR for probe circuits and its assembly into a QuantumCircuit.

A PatchProgram is a sequence of moments on a fixed set of physical qubits. Within a moment every
qubit carries at most one op; the moment lasts as long as its longest op and all other qubits are
padded with explicit delays, so the timeline is unambiguous and nothing is left to a scheduler.
Circuits built here are already ISA for sx/x/rz/cz/delay/measure backends and must never be passed
through an optimising transpiler (it would cancel the probe structure).
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from .types import DeviceTiming

OP_NAMES = ("sx", "x", "rz", "delay", "cz")


@dataclass(frozen=True)
class Op:
    name: str  # one of OP_NAMES
    qubits: tuple[int, ...]  # physical qubits
    param: float | int | None = None  # rz angle (rad) or delay length (dt)


@dataclass(frozen=True)
class PatchProgram:
    qubits: tuple[int, ...]  # physical qubits, measured in this order (bit i <-> qubits[i])
    moments: tuple[tuple[Op, ...], ...]


def op_duration(op: Op, timing: DeviceTiming) -> int:
    if op.name == "sx":
        return timing.sx_dt
    if op.name == "x":
        return timing.x_dt
    if op.name == "cz":
        return timing.cz_dt
    if op.name == "delay":
        return int(op.param or 0)
    if op.name == "rz":
        return 0
    raise ValueError(f"unknown op {op.name!r}")


def moment_duration(moment: Sequence[Op], timing: DeviceTiming) -> int:
    return max((op_duration(o, timing) for o in moment), default=0)


def program_duration(prog: PatchProgram, timing: DeviceTiming) -> int:
    return sum(moment_duration(m, timing) for m in prog.moments)


def validate_program(prog: PatchProgram) -> None:
    qs = set(prog.qubits)
    if len(qs) != len(prog.qubits):
        raise ValueError("duplicate qubits in program")
    for m in prog.moments:
        seen: set[int] = set()
        for o in m:
            if o.name not in OP_NAMES:
                raise ValueError(f"unknown op {o.name!r}")
            for q in o.qubits:
                if q not in qs:
                    raise ValueError(f"op on qubit {q} outside patch")
                if q in seen:
                    raise ValueError(f"qubit {q} used twice in one moment")
                seen.add(q)


def emit_program(circuit, prog: PatchProgram, timing: DeviceTiming, *, lead_dt: int = 0) -> None:
    """Append `prog` to `circuit` (physical indices), preceded by `lead_dt` of idle on its qubits."""
    validate_program(prog)
    qubits = list(prog.qubits)
    if lead_dt > 0:
        for q in qubits:
            circuit.delay(lead_dt, q, unit="dt")
        circuit.barrier(qubits)
    for moment in prog.moments:
        dur = moment_duration(moment, timing)
        busy: dict[int, int] = {}
        for o in moment:
            d = op_duration(o, timing)
            if o.name == "sx":
                circuit.sx(o.qubits[0])
            elif o.name == "x":
                circuit.x(o.qubits[0])
            elif o.name == "rz":
                circuit.rz(float(o.param or 0.0), o.qubits[0])
            elif o.name == "cz":
                circuit.cz(o.qubits[0], o.qubits[1])
            elif o.name == "delay" and d > 0:
                circuit.delay(d, o.qubits[0], unit="dt")
            for q in o.qubits:
                busy[q] = d
        if dur > 0:
            for q in qubits:
                pad = dur - busy.get(q, 0)
                if pad > 0:
                    circuit.delay(pad, q, unit="dt")
        circuit.barrier(qubits)


@dataclass(frozen=True)
class Assembled:
    circuit: object  # QuantumCircuit
    att_bits: list[int]  # physical qubit per bit of register "att"
    slices: list[tuple[int, int]]  # [start, stop) within "att" for each program


def assemble(programs: Sequence[PatchProgram], num_qubits: int, timing: DeviceTiming, *, creg: str = "att") -> Assembled:
    """Combine disjoint patch programs into one circuit, aligned so all patches end together."""
    from qiskit import ClassicalRegister, QuantumCircuit

    used: set[int] = set()
    for p in programs:
        if used & set(p.qubits):
            raise ValueError("patch programs overlap")
        used |= set(p.qubits)
    total = max((program_duration(p, timing) for p in programs), default=0)
    att_bits: list[int] = []
    slices: list[tuple[int, int]] = []
    for p in programs:
        slices.append((len(att_bits), len(att_bits) + len(p.qubits)))
        att_bits.extend(p.qubits)
    qc = QuantumCircuit(num_qubits)
    reg = ClassicalRegister(len(att_bits), creg)
    qc.add_register(reg)
    for p in programs:
        emit_program(qc, p, timing, lead_dt=total - program_duration(p, timing))
    if att_bits:
        qc.barrier(att_bits)
        qc.measure(att_bits, list(range(len(att_bits))))
    return Assembled(circuit=qc, att_bits=att_bits, slices=slices)


def split_counts(counts: dict[str, int], start: int, stop: int) -> dict[str, int]:
    """Marginalise register counts onto bits [start, stop). Bit 0 is the rightmost character."""
    out: dict[str, int] = {}
    for bits, n in counts.items():
        b = bits.replace(" ", "")
        L = len(b)
        sub = b[L - stop : L - start]
        out[sub] = out.get(sub, 0) + n
    return out
