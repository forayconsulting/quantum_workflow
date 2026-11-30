"""Binding of an attestation to user payload circuits (docs/PROTOCOL.md section 8).

Payload circuits are user circuits already laid out on physical qubits in the native basis
(sx, x, rz, cz, delay, barrier, measure) with all measurements at the end.

Levels
------
* L0 `job`: the standalone probe circuits of a challenge and the payload circuits are submitted
  as one job, in an order drawn from the nonce. Nothing in the data links the two.
* L1 `circuit`: every payload circuit additionally carries probe patches on spectator qubits.
  A spectator patch contains no payload qubit and no qubit coupled to a payload qubit. The patch
  programs are timed to end together with the payload's last gate, and patch and payload qubits
  are measured after one common barrier. Patch bits go to a new classical register "att"; the
  payload's own registers keep their names, sizes and bit positions.
* L2 `correlated`: as L1, and in addition up to `max_pairs` spectators s, each coupled to exactly
  one payload qubit p (which must be measured), run a Ramsey window
  sx - delay(tau_b) - rz(phi) - sx after the last payload gate while all payload qubits idle.
  The ZZ coupling shifts the phase of s by zz * tau_b when p is in |1>, so the bit of s is
  correlated with the measured bit of p.

Timeline of a bound circuit (all times in dt, as-soon-as-possible scheduling, the convention of
`cost.circuit_duration_dt`): T_body is the time at which the last payload gate ends. If a
spectator program is longer than the payload body, every payload qubit gets a leading explicit
delay so that both end together; the payload qubits are in |0> during that delay. With L2 the
window of length W = 2 * sx + tau_b follows; every payload qubit carries an explicit delay over
it. L1 patches then end at the end of the window.

L2 changes the payload's own results in two ways (L0 and L1 do not change them):

* relaxation of the payload qubits over W, about W / T1 per excited qubit (measured on the
  simulated device at tau_b = 4 us: up to 7.7 % total-variation shift with a T1 = 50 us qubit);
* correlated readout: the spectator s is measured together with its payload neighbour p, so the
  bit of p flips together with the bit of s with probability roc:s-p (measured: 3.3e-3 for a
  payload left in |0>, roc = 0.0034). L1 spectators are not coupled to payload qubits and add
  no such term.

At the defaults (tau_b = 1 us, 512 shots, enrolled zz / 2 pi of some kHz) the phase shift
zz * tau_b is small and `binding_db` is typically near or below 10 dB, the level under which
the certificate says that the correlation is not established; `binding_db` does not enter the
verdict. A longer window or more shots raises it at the price of the relaxation term above.

Barriers of the payload are kept on payload qubits only. A barrier that also spans other qubits
(for example the full-width barrier of `measure_all()`) would otherwise tie the spectators' clock
to the payload's and push the spectator programs behind the payload body, leaving the payload
idle in its final state until they finish. `compose_bound` checks the resulting timeline.

What the binding evidence is
----------------------------
`binding_evidence` compares, for the bits of every L2 pair,

* bound:        P(s reads 1 | p reads r) from the enrolled delta:s and zz:s-p (phase shift
                zz * tau_b when p is in |1>), and
* idle0:        s as if p had idled in |0> (PROTOCOL.md's alternative), and
* independent:  s independent of p: s reads 1 with the mixture (1 - w) * r0 + w * r1 of the two
                Ramsey curves whatever p read, with w the plug-in estimate of P(p in |1>) from
                p's own counts. This is what bits of s and p taken from different executions of
                the same circuit look like. (A free w with a uniform prior, used earlier, made
                this alternative pay an Occam penalty of several dB that had nothing to do with
                correlation, so a payload qubit that is almost always 1 gave positive evidence.)
                When p is (nearly) always 0 or always 1, "bound" and "independent" predict the
                same data and the evidence is near 0 dB: such a pair cannot establish binding.

`db` is the smaller of the two Bayes factors in decibans. delta:s and zz:s-p are integrated on a
deterministic grid over the enrolled prior (estimate + drift); every other parameter is fixed at
its prior mean. The probability that p is in |1> is estimated from p's own counts (plug-in), and
relaxation of p during the window is neglected (error about W / T1). An attacker who resamples s
conditional on forged p bits passes; so does one who knows zz:s-p and delta:s. The phase phi is
chosen from the enrolled estimates to maximise sensitivity, so it reveals
delta * tau_b + zz * tau_b / 2 to within pi / 16.

This module must not import `qattest.sim` or `qattest.providers.sim`.
"""
from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from scipy.special import logsumexp

from . import challenge as _challenge
from . import cost as _cost
from . import evidence as _evidence
from . import probes, topology
from .canonical import circuit_hash
from .drbg import Drbg
from .model import forward
from .program import PatchProgram, emit_program, program_duration
from .providers.base import IsaError, validate_isa, validate_readout
from .types import (
    BindingLevel,
    Challenge,
    CircuitPlan,
    CircuitResult,
    Fingerprint,
    Patch,
    ProbeSpec,
    PublicCalibration,
    Transcript,
    pname,
)

ATT_REGISTER = "att"
DEFAULT_TAU_B_S = 1.0e-6  # largest L2 Ramsey delay unless the caller asks for more (seconds)
DEFAULT_MAX_PAIRS = 2  # L2 spectator/payload pairs per payload circuit
PHI_STEPS = 16  # phi is a multiple of 2 pi / 16, as for the ramsey probe
GRID_POINTS = 33  # points per integrated parameter in `binding_evidence`
GRID_SIGMAS = 5.0  # half-width of the parameter grids in prior sd
DB_PER_NAT = _evidence.DB_PER_NAT


class PayloadError(ValueError):
    """A payload circuit cannot be bound (not physical/native, not measured at the end, no room
    for spectators, ...)."""


# --- payload analysis ------------------------------------------------------------------------------


@dataclass(frozen=True)
class PayloadInfo:
    """What binding needs to know about one payload circuit. Times in dt, qubits physical."""

    qubits: tuple[int, ...]  # every qubit touched by an instruction other than a barrier
    measured: dict[int, int]  # qubit -> index of the clbit its measurement writes
    body_dt: int  # time at which the last non-measurement instruction ends (ASAP schedule)
    num_clbits: int


def analyse_payload(circuit, cal: PublicCalibration) -> PayloadInfo:
    """Validate one payload circuit against `cal` and return its `PayloadInfo`.

    Requirements (PayloadError otherwise):
    * physical and native: as many qubits as the device, only sx / x / rz / delay / barrier /
      measure and (on cz devices) cz on coupled pairs, delays in integer dt, no parameters, no
      control flow (`providers.base.validate_isa` with the calibration);
    * readable: at least one classical register, every clbit in exactly one register, every
      register measured (`providers.base.validate_readout`);
    * measured at the end: at least one measurement, each qubit and each clbit measured at most
      once, and no instruction other than a barrier on a qubit after its measurement;
    * no classical register named "att".

    Barriers may span any qubits. A qubit touched only by barriers is not a payload qubit, and
    `body_dt` is the payload's own timeline: the part of a barrier on non-payload qubits does not
    enter it (and is not copied into a bound circuit, see `compose_bound`).
    """
    try:
        validate_isa([circuit], cal=cal)
        validate_readout([circuit])
    except IsaError as exc:
        raise PayloadError(f"payload is not a physical, native, readable circuit: {exc}") from exc
    if any(reg.name == ATT_REGISTER for reg in circuit.cregs):
        raise PayloadError(f"payload must not have a classical register named {ATT_REGISTER!r}")
    qindex = {q: i for i, q in enumerate(circuit.qubits)}
    cindex = {c: i for i, c in enumerate(circuit.clbits)}
    clock = [0] * circuit.num_qubits
    # Payload qubits are known before the timing pass, so that a barrier synchronises payload
    # qubits only: time must not travel between payload qubits through a non-payload qubit that
    # two barriers share (that part of a barrier is not in the bound circuit either).
    active: set[int] = {qindex[q] for inst in circuit.data if inst.operation.name != "barrier" for q in inst.qubits}
    measured: dict[int, int] = {}
    written: set[int] = set()
    for pos, inst in enumerate(circuit.data):
        op = inst.operation
        qs = [qindex[q] for q in inst.qubits]
        if op.name == "barrier":
            inside = [q for q in qs if q in active]
            t = max((clock[q] for q in inside), default=0)
            for q in inside:
                if q not in measured:
                    clock[q] = t
            continue
        late = [q for q in qs if q in measured]
        if late:
            raise PayloadError(
                f"instruction {pos} ({op.name}) acts on qubit {late[0]} after its measurement; "
                "payload measurements must come last"
            )
        if op.name == "measure":
            c = cindex[inst.clbits[0]]
            if c in written:
                raise PayloadError(f"classical bit {c} is written by more than one measurement")
            written.add(c)
            measured[qs[0]] = c
            continue
        unit = getattr(op, "unit", None) if op.name == "delay" else None
        dur = _cost.instruction_duration_dt(op.name, op.params, unit, cal.timing)
        start = max(clock[q] for q in qs)
        for q in qs:
            clock[q] = start + dur
    if not measured:
        raise PayloadError("payload has no measurement")
    return PayloadInfo(
        qubits=tuple(sorted(active)),
        measured=dict(sorted(measured.items())),
        body_dt=max((clock[q] for q in active), default=0),
        num_clbits=circuit.num_clbits,
    )


def validate_payload(circuits: Sequence[Any], cal: PublicCalibration) -> list[PayloadInfo]:
    """`analyse_payload` for every circuit; the error message names the offending circuit."""
    out = []
    for i, circuit in enumerate(circuits):
        try:
            out.append(analyse_payload(circuit, cal))
        except PayloadError as exc:
            raise PayloadError(f"payload circuit {i}: {exc}") from exc
    return out


# --- spectator selection ---------------------------------------------------------------------------


def spectator_patches(
    fingerprint: Fingerprint, info: PayloadInfo, extra_blocked: Sequence[int] = ()
) -> list[Patch]:
    """Enrolled patches usable as L1 spectators of a payload, ascending by target.

    A patch qualifies when none of its qubits is a payload qubit, is coupled to a payload qubit,
    or is in `extra_blocked`.
    """
    adj = topology.neighbour_map(fingerprint.public)
    blocked = set(info.qubits).union(*(adj[q] for q in info.qubits)) | set(extra_blocked)
    out = [p for p in fingerprint.patches if not blocked & set(topology.patch_qubits(p))]
    return sorted(out, key=lambda p: p.target)


def _l1_specs(
    fingerprint: Fingerprint, info: PayloadInfo, drbg: Drbg, profile: str, max_patches: int, extra_blocked: Sequence[int]
) -> list[ProbeSpec]:
    """Nonce-chosen spectator probes for one payload circuit (same rule as a probe circuit)."""
    cal = fingerprint.public
    adj = topology.neighbour_map(cal)
    enrolled = {p.name for p in fingerprint.params}
    weighted = _challenge.family_weights(profile)
    specs: list[ProbeSpec] = []
    blocked: set[int] = set()
    for patch in drbg.child("patches").shuffle(spectator_patches(fingerprint, info, extra_blocked)):
        if len(specs) >= max_patches:
            break
        qs = set(topology.patch_qubits(patch))
        if blocked & qs:
            continue
        spec = _challenge.sample_spec(patch, drbg.child(f"patch/{patch.target}"), cal, enrolled, weighted)
        if spec is not None:
            specs.append(spec)
            blocked |= qs.union(*(adj[q] for q in qs))
    return specs


def binding_candidates(fingerprint: Fingerprint, info: PayloadInfo) -> list[tuple[int, int]]:
    """(spectator s, payload qubit p) pairs usable for L2, strongest enrolled |zz:s-p| first.

    s is not a payload qubit, is usable by the public calibration, is coupled to exactly one
    payload qubit p, p is measured, and delta:s and zz:s-p are enrolled.
    """
    cal = fingerprint.public
    adj = topology.neighbour_map(cal)
    est = fingerprint.param_map()
    payload = set(info.qubits)
    out = []
    for s in range(cal.num_qubits):
        if s in payload or not topology.is_usable(cal, s):
            continue
        near = sorted(adj[s] & payload)
        if len(near) != 1 or near[0] not in info.measured:
            continue
        p = near[0]
        if pname("delta", s) in est and pname("zz", s, p) in est:
            out.append((abs(est[pname("zz", s, p)].mean), s, p))
    return [(s, p) for _, s, p in sorted(out, key=lambda x: (-x[0], x[1]))]


def _snap_phi(angle: float) -> float:
    step = 2.0 * math.pi / PHI_STEPS
    return (round(angle / step) % PHI_STEPS) * step


def _l2_pairs(
    fingerprint: Fingerprint, info: PayloadInfo, drbg: Drbg, tau_b_s: float, max_pairs: int
) -> list[dict[str, Any]]:
    """Choose L2 pairs and their Ramsey settings for one payload circuit.

    Pairs: strongest enrolled zz first, distinct payload qubits, spectators not coupled to each
    other. tau_b is the largest multiple of 16 dt not above `tau_b_s`. phi puts the midpoint of
    the two Ramsey phases (p in |0> / |1>) at +-pi/2, where the slope is largest; the sign is
    drawn from the nonce.
    """
    cal = fingerprint.public
    adj = topology.neighbour_map(cal)
    est = fingerprint.param_map()
    grid = probes.ramsey.TAU_GRID_DT
    tau_dt = grid * math.floor(tau_b_s / (grid * cal.timing.dt) + 1e-9)
    if tau_dt <= 0:
        raise PayloadError(f"tau_b = {tau_b_s:g} s is shorter than one delay step of {grid} dt")
    tau = tau_dt * cal.timing.dt
    pairs: list[dict[str, Any]] = []
    used_p: set[int] = set()
    chosen: set[int] = set()
    for s, p in binding_candidates(fingerprint, info):
        if len(pairs) >= max_pairs:
            break
        if p in used_p or adj[s] & chosen:
            continue
        mid = (est[pname("delta", s)].mean + 0.5 * est[pname("zz", s, p)].mean) * tau
        sign = 1.0 if drbg.child(f"phi/{s}").bit() else -1.0
        pairs.append({"spectator": s, "payload_qubit": p, "tau_dt": tau_dt, "phi": _snap_phi(sign * 0.5 * math.pi - mid)})
        used_p.add(p)
        chosen.add(s)
    return pairs


def _pair_program(pair: Mapping[str, Any], cal: PublicCalibration) -> PatchProgram:
    """Ramsey program on (s, p): sx, delay, rz(phi), sx on s; p idles with explicit delays."""
    s, p = int(pair["spectator"]), int(pair["payload_qubit"])
    spec = ProbeSpec(
        family="ramsey",
        target=s,
        neighbours=[p],
        qubits=[s, p],
        settings={"tau_dt": int(pair["tau_dt"]), "phi": float(pair["phi"]), "excite": None},
    )
    return probes.get("ramsey").build(spec, cal.timing)


# --- composition -----------------------------------------------------------------------------------


def _free_times(circuit, timing, qubits: Sequence[int]) -> int:
    """Latest time (dt) at which one of `qubits` becomes free in the ASAP schedule of `circuit`
    (`cost.circuit_duration_dt` restricted to some qubits; barriers align their qubits)."""
    index = {q: i for i, q in enumerate(circuit.qubits)}
    free = [0] * circuit.num_qubits
    for inst in circuit.data:
        op = inst.operation
        qs = [index[q] for q in inst.qubits]
        unit = getattr(op, "unit", None) if op.name == "delay" else None
        start = max((free[q] for q in qs), default=0)
        dur = _cost.instruction_duration_dt(op.name, op.params, unit, timing)
        for q in qs:
            free[q] = start + dur
    return max((free[q] for q in qubits), default=0)


@dataclass(frozen=True)
class Bound:
    """A payload circuit with spectators. `att_bits[i]` is the physical qubit of bit i of "att"."""

    circuit: Any  # QuantumCircuit
    att_bits: list[int]
    spec_slices: list[tuple[int, int]]
    binding: dict[str, Any]
    duration_dt: int  # start of the first shot instruction to the start of the measurements


def compose_bound(
    payload,
    info: PayloadInfo,
    specs: Sequence[ProbeSpec],
    cal: PublicCalibration,
    pairs: Sequence[Mapping[str, Any]] = (),
) -> Bound:
    """Build the bound circuit of one payload (see the module docstring for the timeline).

    The payload's gates and delays are copied unchanged and in order. Its barriers are copied
    restricted to payload qubits (dropped if none is left), so that no payload barrier touches a
    spectator. Its measurements are moved behind one barrier shared with the spectators and
    write the same clbits as before. `specs` are L1 probes (register "att", bits in spec order),
    `pairs` are L2 pairs as returned by `_l2_pairs` (their spectator bits follow in "att").

    Raises ValueError if the composed circuit does not have the intended timeline (payload gates
    ending at `t_body`, everything ready for measurement at `t_body + window`).
    """
    from qiskit import ClassicalRegister, QuantumCircuit

    timing = cal.timing
    programs = [probes.get(s.family).build(s, timing) for s in specs]
    pair_programs = [_pair_program(pair, cal) for pair in pairs]
    window = max((program_duration(p, timing) for p in pair_programs), default=0)
    if any(program_duration(p, timing) != window for p in pair_programs):
        raise ValueError("all L2 pairs of one circuit must use the same tau_dt")
    longest = max((program_duration(p, timing) for p in programs), default=0)
    t_body = max(info.body_dt, longest - window)  # payload gates end here
    t_end = t_body + window  # measurements start here
    lead = t_body - info.body_dt

    used = set(info.qubits)
    for prog in programs:
        if used & set(prog.qubits):
            raise ValueError("spectator programs overlap each other or the payload")
        used |= set(prog.qubits)
    for pair in pairs:
        s, p = int(pair["spectator"]), int(pair["payload_qubit"])
        if s in used or p not in info.measured:
            raise ValueError(f"L2 pair ({s}, {p}) is not a free spectator next to a measured payload qubit")
        used.add(s)

    att_bits: list[int] = []
    slices: list[tuple[int, int]] = []
    for prog in programs:
        slices.append((len(att_bits), len(att_bits) + len(prog.qubits)))
        att_bits.extend(prog.qubits)
    pair_meta = []
    for pair in pairs:
        pair_meta.append(
            {
                "spectator": int(pair["spectator"]),
                "payload_qubit": int(pair["payload_qubit"]),
                "tau_dt": int(pair["tau_dt"]),
                "phi": float(pair["phi"]),
                "att_bit": len(att_bits),
                "payload_clbit": int(info.measured[int(pair["payload_qubit"])]),
            }
        )
        att_bits.append(int(pair["spectator"]))

    qc = QuantumCircuit(cal.num_qubits)
    for reg in payload.cregs:
        qc.add_register(ClassicalRegister(reg.size, reg.name))
    qc.add_register(ClassicalRegister(len(att_bits), ATT_REGISTER))
    qindex = {q: i for i, q in enumerate(payload.qubits)}
    cindex = {c: i for i, c in enumerate(payload.clbits)}
    # The new registers are created in the payload's order, so clbit i of the payload is clbit i here.
    if [cindex[c] for reg in payload.cregs for c in reg] != list(range(payload.num_clbits)):
        raise PayloadError("payload classical registers must cover the clbits in order")

    payload_set = set(info.qubits)
    if lead > 0:
        for q in info.qubits:
            qc.delay(lead, q, unit="dt")
    measures: list[tuple[int, int]] = []
    for inst in payload.data:
        qs = [qindex[q] for q in inst.qubits]
        if inst.operation.name == "measure":
            measures.append((qs[0], cindex[inst.clbits[0]]))
        elif inst.operation.name == "barrier":
            inside = [q for q in qs if q in payload_set]
            if inside:
                qc.barrier(inside)
        else:
            qc.append(inst.operation, qs)
    if _free_times(qc, timing, info.qubits) != t_body:
        raise ValueError("bound circuit: the payload body does not end at the planned time")
    if pair_programs:
        partners = {int(pair["payload_qubit"]) for pair in pairs}
        for pair in pairs:
            if t_body > 0:
                qc.delay(t_body, int(pair["spectator"]), unit="dt")
        qc.barrier(sorted(set(info.qubits) | {int(pair["spectator"]) for pair in pairs}))
        for prog in pair_programs:
            emit_program(qc, prog, timing)
        for q in info.qubits:
            if q not in partners:
                qc.delay(window, q, unit="dt")
    for prog in programs:
        emit_program(qc, prog, timing, lead_dt=t_end - program_duration(prog, timing))
    # Nothing may run past t_end, and the payload must have reached it without waiting for a
    # spectator: before the final barrier every qubit is free at or before t_end, the payload
    # qubits' latest exactly at t_end.
    if _cost.circuit_duration_dt(qc, timing) != t_end or _free_times(qc, timing, info.qubits) != t_end:
        raise ValueError("bound circuit: spectators and payload do not end together at the planned time")
    qc.barrier(sorted(set(info.measured) | set(att_bits)))
    for q, c in measures:
        qc.measure(q, c)
    base = payload.num_clbits
    for i, q in enumerate(att_bits):
        qc.measure(q, base + i)

    binding: dict[str, Any] = {
        "payload_qubits": list(info.qubits),
        "payload_clbits": int(payload.num_clbits),
        "body_dt": int(info.body_dt),
        "lead_dt": int(lead),
        "window_dt": int(window),
        "pairs": pair_meta,
    }
    return Bound(circuit=qc, att_bits=att_bits, spec_slices=slices, binding=binding, duration_dt=int(t_end))


# --- challenges ------------------------------------------------------------------------------------


def build_challenge(
    fingerprint: Fingerprint,
    *,
    nonce: bytes | str,
    issued_at: float,
    ttl: float,
    shots: int,
    binding: BindingLevel | str = BindingLevel.NONE,
    payload: Sequence[Any] | None = None,
    profile: str = "default",
    n_circuits: int = 4,
    max_patches: int = 10,
    n_probe_circuits: int | None = None,
    tau_b_s: float = DEFAULT_TAU_B_S,
    max_pairs: int = DEFAULT_MAX_PAIRS,
    expected_db_fn: _challenge.ExpectedDbFn | None = None,
    accept_db: float = _challenge.ACCEPT_DB,
) -> tuple[Challenge, list]:
    """Derive a challenge of any binding level; returns (Challenge, circuits in submission order).

    Args:
        nonce: at least 16 bytes (or hex). Every choice below is drawn from it.
        issued_at, ttl: unix seconds and lifetime in seconds.
        shots: shots of every circuit, payload circuits included.
        binding: "none" (no payload allowed), "job", "circuit" or "correlated" (payload required).
        payload: payload circuits (see `analyse_payload`).
        n_circuits, max_patches: as in `challenge.derive_challenge`. For "circuit" and
            "correlated", `max_patches` also limits the spectator patches per payload circuit.
        n_probe_circuits: standalone probe circuits. Default: `n_circuits` for "none" and "job";
            for "circuit" / "correlated" max(0, n_circuits - number of payload circuits), so that
            at least `n_circuits` circuits carry probes.
        tau_b_s: upper limit of the L2 Ramsey delay in seconds (default 1 us). The default
            keeps the payload perturbation small but usually does not establish the L2
            correlation at 512 shots (see the module docstring).
        max_pairs: L2 pairs per payload circuit.
        expected_db_fn: fills `expected_db` and `stale` (see `challenge.derive_challenge`); it is
            called once with the complete challenge.

    Circuit kinds in the result: "probe" (standalone), "payload" (L0, unchanged user circuit),
    "bound" (L1 / L2, payload plus spectators; `payload_index` says which). The order of the
    circuits is a nonce-derived shuffle. Raises PayloadError when a payload circuit is invalid,
    has no free spectator patch (L1 / L2) or no usable spectator next to a measured qubit (L2).
    """
    level = BindingLevel(binding)
    raw = _challenge.nonce_bytes(nonce)
    payload = list(payload or [])
    if level == BindingLevel.NONE and payload:
        raise ValueError("binding 'none' takes no payload; choose 'job', 'circuit' or 'correlated'")
    if level != BindingLevel.NONE and not payload:
        raise ValueError(f"binding {level.value!r} needs at least one payload circuit")
    if shots <= 0 or n_circuits <= 0 or max_patches <= 0:
        raise ValueError("shots, n_circuits and max_patches must be positive")
    cal = fingerprint.public
    timing = cal.timing
    infos = validate_payload(payload, cal)
    if n_probe_circuits is None:
        in_circuit = level in (BindingLevel.CIRCUIT, BindingLevel.CORRELATED)
        n_probe_circuits = max(0, n_circuits - len(payload)) if in_circuit else n_circuits
    if n_probe_circuits < 0:
        raise ValueError("n_probe_circuits must be >= 0")

    # (plan, circuit, seconds per shot)
    items: list[tuple[CircuitPlan, Any, float]] = []
    shot_overhead = timing.meas_dt * timing.dt + timing.rep_delay
    if n_probe_circuits > 0:
        base, circuits = _challenge.derive_challenge(
            fingerprint,
            nonce=raw,
            issued_at=issued_at,
            ttl=ttl,
            shots=shots,
            profile=profile,
            n_circuits=n_probe_circuits,
            max_patches=max_patches,
        )
        for plan, qc in zip(base.circuits, circuits):
            items.append((plan, qc, _cost.circuit_duration_s(qc, timing) + timing.rep_delay))

    root = Drbg(raw, f"binding|{fingerprint.enrollment_id}|{fingerprint.backend}|{level.value}|{profile}|{max_patches}")
    for i, (qc, info) in enumerate(zip(payload, infos)):
        if level == BindingLevel.JOB:
            plan = CircuitPlan(
                circuit_hash=circuit_hash(qc), kind="payload", specs=[], att_bits=[], spec_slices=[], payload_index=i
            )
            items.append((plan, qc, info.body_dt * timing.dt + shot_overhead))
            continue
        d = root.child(f"payload/{i}")
        pairs: list[dict[str, Any]] = []
        if level == BindingLevel.CORRELATED:
            pairs = _l2_pairs(fingerprint, info, d.child("pairs"), tau_b_s, max_pairs)
            if not pairs:
                raise PayloadError(
                    f"payload circuit {i}: no enrolled spectator is coupled to exactly one measured payload qubit"
                )
        adj = topology.neighbour_map(cal)
        spectators = {int(pair["spectator"]) for pair in pairs}
        extra = spectators.union(*(adj[s] for s in spectators)) if spectators else set()
        specs = _l1_specs(fingerprint, info, d, profile, max_patches, sorted(extra))
        if not specs:
            raise PayloadError(f"payload circuit {i}: no enrolled spectator patch is free of the payload qubits")
        bound = compose_bound(qc, info, specs, cal, pairs)
        plan = CircuitPlan(
            circuit_hash=circuit_hash(bound.circuit),
            kind="bound",
            specs=specs,
            att_bits=bound.att_bits,
            spec_slices=bound.spec_slices,
            payload_index=i,
            binding=bound.binding,
        )
        items.append((plan, bound.circuit, bound.duration_dt * timing.dt + shot_overhead))

    if not items:
        raise ValueError("the challenge would contain no circuit")
    items = root.child("order").shuffle(items)
    challenge = Challenge(
        challenge_id=_challenge.challenge_id(raw, fingerprint),
        nonce=raw.hex(),
        enrollment_id=fingerprint.enrollment_id,
        backend=fingerprint.backend,
        issued_at=float(issued_at),
        expires_at=float(issued_at) + float(ttl),
        binding=level,
        profile=profile,
        shots=int(shots),
        circuits=[plan for plan, _, _ in items],
        est_qpu_seconds=float(shots * sum(sec for _, _, sec in items)),
        expected_db=0.0,
        stale=False,
    )
    if expected_db_fn is not None:
        db = float(expected_db_fn(fingerprint, challenge))
        challenge = challenge.model_copy(update={"expected_db": db, "stale": bool(db < accept_db)})
    return challenge, [qc for _, qc, _ in items]


def payload_results(challenge: Challenge, transcript: Transcript) -> dict[int, dict[str, dict[str, int]]]:
    """Payload index -> the payload's own register counts (register "att" removed)."""
    out: dict[int, dict[str, dict[str, int]]] = {}
    for plan, res in zip(challenge.circuits, transcript.results):
        if plan.payload_index is not None:
            out[plan.payload_index] = {k: dict(v) for k, v in res.registers.items() if k != ATT_REGISTER}
    return out


# --- format of the counts --------------------------------------------------------------------------


def _bit_counts(counts: Mapping[str, int], shots: int, what: str, width: int | None = None) -> dict[str, int]:
    """`counts` with spaces removed from the keys. ValueError unless every key is a string of 0 / 1
    of one width (`width` if given), no count is negative and the counts add up to `shots`."""
    out: dict[str, int] = {}
    for bits, c in counts.items():
        b = str(bits).replace(" ", "")
        if b.strip("01"):
            raise ValueError(f"{what}: key {bits!r} is not a bitstring")
        if width is None:
            width = len(b)
        if len(b) != width:
            raise ValueError(f"{what}: key {bits!r} does not have {width} bits")
        if int(c) < 0:
            raise ValueError(f"{what}: negative count")
        out[b] = out.get(b, 0) + int(c)
    if sum(out.values()) != shots:
        raise ValueError(f"{what}: counts add up to {sum(out.values())}, expected {shots} shots")
    return out


def _bits_of(counts: Mapping[str, int], start: int, stop: int, width: int) -> dict[str, int]:
    """Counts of bits [start, stop) of bitstrings of `width` bits (bit 0 is the rightmost char)."""
    out: dict[str, int] = {}
    for b, c in counts.items():
        sub = b[width - stop : width - start]
        out[sub] = out.get(sub, 0) + c
    return {k: c for k, c in out.items() if c}


def check_result_counts(plan: CircuitPlan, result: CircuitResult, shots: int) -> None:
    """Check the format of one result and that its `joint` counts agree with its `registers`.

    * Every key of every register and of `joint` consists of 0 / 1 (spaces are ignored), all keys
      of one register have the same width ("att": the number of spectator bits of the plan), no
      count is negative and each set of counts adds up to `shots`.
    * A bound circuit's other registers have `payload_clbits` bits in total.
    * If `joint` is present it has one bit per register bit, its leftmost bits reproduce the
      counts of "att" (the register added last) and the bits below reproduce the counts of the
      other registers in some order of those registers. The order is searched because a result
      does not record the order in which the circuit's registers were added.

    The binding evidence reads spectator and payload bits from `joint`, while the identity
    evidence and `payload_results` read `registers`; without this check the two could be
    different data. A result without `joint` passes (L2 evidence then fails for lack of it).
    Raises ValueError.
    """
    what = f"circuit {plan.circuit_hash[:12]}"
    regs: dict[str, dict[str, int]] = {}
    widths: dict[str, int] = {}
    for name, counts in result.registers.items():
        width = len(plan.att_bits) if name == ATT_REGISTER else None
        regs[name] = _bit_counts(counts, shots, f"{what}, register {name!r}", width)
        widths[name] = len(next(iter(regs[name]), ""))
    n_att = widths.get(ATT_REGISTER, 0)
    others = sorted(name for name in regs if name != ATT_REGISTER)
    n_payload = sum(widths[name] for name in others)
    if plan.kind == "probe" and others:
        raise ValueError(f"{what}: a probe circuit has only register {ATT_REGISTER!r}, the result also has {others}")
    if plan.kind == "bound" and n_payload != int((plan.binding or {}).get("payload_clbits", n_payload)):
        raise ValueError(f"{what}: the payload registers of the result do not have the payload's number of bits")
    if result.joint is None:
        return
    total = n_payload + n_att
    joint = _bit_counts(result.joint, shots, f"{what}, joint counts", total)
    clean = lambda counts: {k: c for k, c in counts.items() if c}
    if ATT_REGISTER in regs and _bits_of(joint, n_payload, total, total) != clean(regs[ATT_REGISTER]):
        raise ValueError(f"{what}: joint counts do not agree with register {ATT_REGISTER!r}")

    # Place the other registers from bit 0 upwards. Registers of equal width that fit at one
    # offset have equal counts and are interchangeable, so only one of them is tried; states that
    # failed are remembered.
    failed: set[frozenset[str]] = set()

    def place(offset: int, remaining: frozenset[str]) -> bool:
        if not remaining:
            return True
        if remaining in failed:
            return False
        tried: set[int] = set()
        for name in sorted(remaining):
            w = widths[name]
            if w in tried:
                continue
            if _bits_of(joint, offset, offset + w, total) == clean(regs[name]):
                tried.add(w)
                if place(offset + w, remaining - {name}):
                    return True
        failed.add(remaining)
        return False

    if not place(0, frozenset(others)):
        raise ValueError(f"{what}: joint counts do not agree with the payload registers")


# --- L2 evidence -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class PairCounts:
    """Shots of one L2 pair in one circuit, split by the read bit r of the payload qubit."""

    n: tuple[int, int]  # shots with r = 0, r = 1
    k: tuple[int, int]  # of those, shots in which the spectator read 1


@dataclass(frozen=True)
class PairEvidence:
    spectator: int
    payload_qubit: int
    circuits: int
    shots: int
    vs_idle0_db: float
    vs_independent_db: float


@dataclass(frozen=True)
class BindingEvidence:
    """Bayes factors in decibans; `db` = min(vs_idle0_db, vs_independent_db), summed over pairs."""

    db: float
    vs_idle0_db: float
    vs_independent_db: float
    pairs: list[PairEvidence] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "db": self.db,
            "vs_idle0_db": self.vs_idle0_db,
            "vs_independent_db": self.vs_independent_db,
            "pairs": [vars(p) for p in self.pairs],
        }


def pair_counts(joint: Mapping[str, int], spectator_bit: int, payload_bit: int, shots: int) -> PairCounts:
    """Split joint counts (Qiskit order over all clbits, bit 0 rightmost) for one L2 pair.

    Raises ValueError for a key with characters other than 0, 1 and spaces, negative counts, a
    bitstring too short for the two bit positions, or counts that do not add up to `shots`.
    """
    n = [0, 0]
    k = [0, 0]
    for bits, c in joint.items():
        b = bits.replace(" ", "")
        if b.strip("01"):
            raise ValueError(f"joint key {bits!r} is not a bitstring")
        c = int(c)
        if c < 0:
            raise ValueError("negative count in joint counts")
        if len(b) <= max(spectator_bit, payload_bit):
            raise ValueError(f"joint bitstring {bits!r} is too short")
        r = 1 if b[len(b) - 1 - payload_bit] == "1" else 0
        n[r] += c
        if b[len(b) - 1 - spectator_bit] == "1":
            k[r] += c
    if n[0] + n[1] != shots:
        raise ValueError(f"joint counts add up to {n[0] + n[1]}, expected {shots} shots")
    return PairCounts(n=(n[0], n[1]), k=(k[0], k[1]))


def conditional_read_probability(s1_given_b, pi1, e0s, e1s, e0p, e1p, roc):
    """P(s reads 1 | p reads r) for r = 0, 1.

    `s1_given_b = (S0, S1)`: P(s is 1 before readout | p is b); `pi1`: P(p is 1). Readout: each
    bit flips independently (e0 = P(read 1 | 0), e1 = P(read 0 | 1)), then with probability `roc`
    both bits flip together. All arguments broadcast. Returns (P_r0, P_r1).
    """
    s0, s1 = (np.asarray(x, dtype=float) for x in s1_given_b)
    read_s = lambda st: e0s + (1.0 - e0s - e1s) * st  # P(s reads 1 | true P(1) = st)
    pb = (1.0 - pi1, pi1)
    read_p1 = (e0p, 1.0 - e1p)  # P(p reads 1 | b)
    j = {}  # (s_read, p_read) -> probability, before the pair flip
    for sr in (0, 1):
        for pr in (0, 1):
            total = 0.0
            for b, sb in ((0, s0), (1, s1)):
                ps = read_s(sb) if sr else 1.0 - read_s(sb)
                pp = read_p1[b] if pr else 1.0 - read_p1[b]
                total = total + pb[b] * ps * pp
            j[(sr, pr)] = total
    out = []
    for pr in (0, 1):
        one = (1.0 - roc) * j[(1, pr)] + roc * j[(0, 1 - pr)]
        zero = (1.0 - roc) * j[(0, pr)] + roc * j[(1, 1 - pr)]
        out.append(one / np.maximum(one + zero, 1e-300))
    return out[0], out[1]


def _axis(mean: float, var: float) -> tuple[np.ndarray, np.ndarray]:
    """Grid points and normalised log-weights of a Gaussian prior (one point if var == 0)."""
    if var <= 0.0:
        return np.array([mean]), np.zeros(1)
    sd = math.sqrt(var)
    u = (np.arange(GRID_POINTS) + 0.5) / GRID_POINTS * 2.0 * GRID_SIGMAS - GRID_SIGMAS
    logw = -0.5 * u * u
    return mean + sd * u, logw - logsumexp(logw)


def pair_evidence(
    counts: Sequence[PairCounts],
    settings: Sequence[tuple[int, float]],
    spectator: int,
    payload_qubit: int,
    prior: _evidence.Hypothesis,
    cal: PublicCalibration,
    discrepancy: float = 0.0,
) -> PairEvidence:
    """Binding evidence of one (spectator, payload qubit) pair over its circuits.

    `counts[c]` and `settings[c] = (tau_dt, phi)` belong to circuit c. `prior` supplies (mean,
    var) of every parameter (the "enrolled" hypothesis). `discrepancy` is the model-error sd of a
    probability (the ramsey family's), used as beta-binomial over-dispersion.
    """
    s, p = spectator, payload_qubit
    timing = cal.timing
    mean = lambda name: prior.prior(name)[0]
    delta, logw_d = _axis(*prior.prior(pname("delta", s)))
    zz, logw_z = _axis(*prior.prior(pname("zz", s, p)))
    delta = delta[:, None, None]
    zz = zz[None, :, None]
    eps, t1, t2, err = (mean(pname(k, s)) for k in ("eps", "t1", "t2", "sxerr"))
    e0s, e1s, e0p, e1p = mean(pname("e0", s)), mean(pname("e1", s)), mean(pname("e0", p)), mean(pname("e1", p))
    roc = mean(pname("roc", s, p))
    sx_s = timing.sx_dt * timing.dt

    def loglik(k: int, n: int, prob) -> np.ndarray:
        if n == 0:
            return np.zeros(np.shape(prob))
        pc = np.clip(prob, _evidence.P_FLOOR, 1.0 - _evidence.P_FLOOR)
        rho = np.minimum(discrepancy**2 / (pc * (1.0 - pc)), _evidence.RHO_MAX)
        return _evidence.stat_logpmf(k, n, pc, rho)

    ll_bound = np.zeros((delta.shape[0], zz.shape[1]))
    ll_idle = np.zeros_like(ll_bound)
    ll_indep = np.zeros_like(ll_bound)
    shots = 0
    for c, (tau_dt, phi) in zip(counts, settings):
        tau = tau_dt * timing.dt
        r0 = forward.ramsey_p1(tau, phi, delta, eps, t1, t2, err, sx_s)
        r1 = forward.ramsey_p1(
            tau, phi, delta, eps, t1, t2, err, sx_s, zz=zz, neighbour_p1=1.0, neighbour_t1=mean(pname("t1", p))
        )
        total = c.n[0] + c.n[1]
        shots += total
        frac = c.n[1] / total if total else 0.0
        pi1 = min(max((frac - e0p) / max(1.0 - e0p - e1p, 1e-9), 0.0), 1.0)
        models = {
            "bound": (r0, r1),
            "idle": (r0, r0),
            "indep": ((1.0 - pi1) * r0 + pi1 * r1,) * 2,
        }
        ll = {}
        for name, s1b in models.items():
            q0, q1 = conditional_read_probability(s1b, pi1, e0s, e1s, e0p, e1p, roc)
            ll[name] = loglik(c.k[0], c.n[0], q0) + loglik(c.k[1], c.n[1], q1)
        ll_bound = ll_bound + np.broadcast_to(ll["bound"], ll_bound.shape + (1,))[..., 0]
        ll_idle = ll_idle + np.broadcast_to(ll["idle"], ll_idle.shape + (1,))[..., 0]
        ll_indep = ll_indep + np.broadcast_to(ll["indep"], ll_indep.shape + (1,))[..., 0]
    logw = logw_d[:, None] + logw_z[None, :]
    marg = {name: float(logsumexp(v + logw)) for name, v in (("bound", ll_bound), ("idle", ll_idle), ("indep", ll_indep))}
    return PairEvidence(
        spectator=s,
        payload_qubit=p,
        circuits=len(counts),
        shots=shots,
        vs_idle0_db=DB_PER_NAT * (marg["bound"] - marg["idle"]),
        vs_independent_db=DB_PER_NAT * (marg["bound"] - marg["indep"]),
    )


def binding_evidence(
    challenge: Challenge,
    transcript: Transcript,
    fingerprint: Fingerprint,
    prior: _evidence.Hypothesis,
) -> BindingEvidence | None:
    """L2 binding evidence of a transcript, or None if the challenge has no L2 pairs.

    `prior` is the "enrolled" hypothesis of `evidence.build_hypotheses` for this attestation.
    Circuits of the same (spectator, payload qubit) pair share delta and zz. Raises ValueError
    when a result has no joint counts or they do not fit the plan.
    """
    groups: dict[tuple[int, int], tuple[list[PairCounts], list[tuple[int, float]]]] = {}
    for plan, res in zip(challenge.circuits, transcript.results):
        meta = plan.binding or {}
        for pair in meta.get("pairs", []):
            if res.joint is None:
                raise ValueError(f"result of circuit {plan.circuit_hash[:12]} has no joint counts (needed for L2)")
            base = int(meta["payload_clbits"])
            counts = pair_counts(res.joint, base + int(pair["att_bit"]), int(pair["payload_clbit"]), challenge.shots)
            key = (int(pair["spectator"]), int(pair["payload_qubit"]))
            groups.setdefault(key, ([], []))
            groups[key][0].append(counts)
            groups[key][1].append((int(pair["tau_dt"]), float(pair["phi"])))
    if not groups:
        return None
    disc = float(fingerprint.discrepancy.get("ramsey", 0.0))
    pairs = [
        pair_evidence(counts, settings, s, p, prior, fingerprint.public, disc)
        for (s, p), (counts, settings) in sorted(groups.items())
    ]
    idle = float(sum(x.vs_idle0_db for x in pairs))
    indep = float(sum(x.vs_independent_db for x in pairs))
    return BindingEvidence(db=min(idle, indep), vs_idle0_db=idle, vs_independent_db=indep, pairs=pairs)


def binding_parameters(challenge: Challenge) -> list[str]:
    """Hidden parameters probed by the L2 pairs of a challenge (one entry per pair and circuit)."""
    out = []
    for plan in challenge.circuits:
        for pair in (plan.binding or {}).get("pairs", []):
            s, p = int(pair["spectator"]), int(pair["payload_qubit"])
            out += [pname("delta", s), pname("zz", s, p)]
    return out


__all__ = [
    "ATT_REGISTER",
    "BindingEvidence",
    "Bound",
    "PairCounts",
    "PairEvidence",
    "PayloadError",
    "PayloadInfo",
    "analyse_payload",
    "binding_candidates",
    "binding_evidence",
    "binding_parameters",
    "build_challenge",
    "check_result_counts",
    "compose_bound",
    "conditional_read_probability",
    "pair_counts",
    "pair_evidence",
    "payload_results",
    "spectator_patches",
    "validate_payload",
]
