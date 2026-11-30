"""Evaluation harness: honest devices and attackers answering challenges, judged like `protocol.assess`.

Design
------
Trials are nested: devices x challenges x resamples.

* A device is a simulated hidden-truth device with a hidden seed derived from
  (`seed`, device index, `secret`). The verifier enrolls it once (`enroll_device`).
* A challenge is derived from a deterministic nonce. Its evidence model (hypotheses, grids) is
  prepared once (`Judge`) and reused for every response to that challenge.
* A resample is a fresh draw of shots. The honest device computes the exact outcome
  distribution of each circuit once (the simulator caches it by device state and circuit hash)
  and every resample is a numpy draw from it. Attackers are asked again; their own simulators
  cache in the same way.

What an attacker gets: an `AttackContext` with the device's public calibration (backend name
without the hidden seed), a metered oracle, eavesdropped honest attestations, a seed of its own
and, in `extra["eavesdropped_plans"]`, the public `CircuitPlan`s of the eavesdropped challenges.
It never gets the device object, the provider, the fingerprint or the truth.

Isolation
---------
In-process attackers (the reference attackers) are trusted code: Python cannot stop code in the
same interpreter from reaching the device through the oracle callable or the garbage collector.
Attackers loaded from a file (`AttackerSpec(module_path=...)`, `score_attacker_module`) run in a
separate Python process started with `subprocess` (a fresh interpreter). All messages are
length-prefixed JSON; circuits travel as lists of whitelisted instructions; nothing is ever
unpickled, so the child cannot make the parent run code. The device, its seed and the secret
exist only in the parent (and in the pool workers of `run_trials`). The child can still import
`qattest.sim` and build devices, but without the hidden seed that is attacker A2.

What keeps the child out of the parent's memory (Linux only; elsewhere starting a module
attacker raises unless `allow_weak_isolation=True`):

* Harness running as root: the child is started as an unprivileged user (`child_uid`, default
  65534 "nobody", no supplementary groups). It then holds no capabilities, so ptrace and
  /proc/<pid>/mem of the root-owned harness processes are refused by the kernel.
* Harness running as an ordinary user: every harness process that starts a child, and the
  process that called `run_trials`, first marks itself non-dumpable
  (`prctl(PR_SET_DUMPABLE, 0)`); a same-uid process without CAP_SYS_PTRACE then cannot ptrace
  it or open its /proc/<pid>/mem. Side effects: no core dumps of the harness, and debuggers
  cannot attach to it afterwards.

The child also gets a minimal environment (no variables of the parent other than PATH and
locale), its own session, and a private working directory holding a copy of the module file
(so a module must be one self-contained file; it may import installed packages and qattest).
On Linux the child asks the kernel to kill it when the harness process that started it dies
(`PR_SET_PDEATHSIG`); a hostile module can undo that, so it only covers modules that hang.

This is not a full sandbox. The child can use the network and use CPU and memory without limit
(no rlimits are set; use a container or cgroup for that). What it can reach on disk and among
processes depends on the mode:

* Root harness: the child can read world-readable files and write where "nobody" may write.
  All children started with the same `child_uid` are the same user: two module attackers alive
  at once (several module specs in one `run_trials`, or `workers > 1`) can signal or ptrace
  each other and change each other's working directory. Give modules that must not be able to
  interfere with each other different `AttackerSpec.child_uid` values.
* Ordinary-user harness: the child is the same user as the harness. It can read and write
  every file of that user, including the qattest sources, the virtual environment and the
  module files of other attackers, so it can plant code that a later (or lazily importing)
  harness process runs; it can read other non-hardened processes of that user and send signals
  to the harness. Use this mode only for modules you would also run directly.

Do not write hidden seeds or secrets to disk. Score untrusted modules with the harness running
as root in a container.

Hidden seeds: `run_trials` refuses module attackers without a `secret`, because without one the
device seeds follow from the master `seed` alone and the module could rebuild the devices.

Notes: an attacker may report a `notes` dict. Notes of a module attacker are untrusted data.
They are limited to `NOTES_MAX_BYTES` encoded and `NOTES_MAX_DEPTH` levels of nesting (dropped
as a whole otherwise) and are stored under the key "module_notes" of the attacker's notes, apart
from the harness's own figures ("prepare_oracle_shots", "isolation"). Notes of in-process
attackers are merged into the same dict; the harness's keys win.

Time and memory limits: every `prepare` / `respond` has a wall-clock deadline that covers
writes to the child, reads from it and the parent's own oracle work. What the child sends is
untrusted and bounded before it is turned into objects: a frame from the child is at most
`MAX_CHILD_FRAME` bytes; an oracle request is checked for circuit count, shots and budget
before any circuit is decoded; each circuit is decoded on its own (qubit count, classical
registers and bits, and instruction count limited, see `decode_circuit`; deadline checked every
`DECODE_DEADLINE_OPS` instructions), validated and dropped, and decoded again when it is run, so
the parent never holds more than `ORACLE_CHUNK` decoded circuits of a request. Circuits are
simulated in chunks of `ORACLE_CHUNK` with the deadline checked in between.

The deadline is not checked inside three steps, which bound the overshoot: parsing one frame
(`json.loads` of at most `MAX_CHILD_FRAME` bytes: up to 0.9 s and 0.55 GB for the worst of
seven nesting patterns tried), decoding at most `DECODE_DEADLINE_OPS` instructions (milliseconds), and
simulating one chunk. The last one dominates: the simulator takes about 2.4 ms per instruction
on a 10-qubit entangled block (reviewer's measurement: 500 instructions 1.1 s, 2000
instructions 4.9 s), so one circuit at the `MeteredOracle.MAX_OPS` limit could take about a
minute (extrapolated, not measured); 11 s was measured for one circuit with a 10-qubit
entangled block idling 50 us. The probe circuits of this package have under 1000 instructions
and take well under 1 s.

Times: unix seconds; enrollment happens at `T0`, a challenge at `T0 + age_s + 60`.
Evidence is in decibans. Qubit indices are physical.
"""
from __future__ import annotations

import contextlib
import ctypes
import hashlib
import importlib.util
import itertools
import json
import math
import os
import select
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import time
import warnings
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, ClassVar

import numpy as np

from .. import binding as _binding
from .. import enroll as _enroll
from .. import evidence as _evidence
from .. import protocol as _protocol
from .. import topology
from ..interfaces import AttackContext
from ..types import (
    Challenge,
    CircuitResult,
    Evidence,
    Fingerprint,
    PublicCalibration,
    Transcript,
    Verdict,
)
from . import metrics
from .attackers import AttackerUnavailable, BudgetExceeded, OracleError

T0 = 1_800_000_000.0  # enrollment time of every simulated device (unix seconds)
REFUSED = "REFUSED"  # the response does not fit the challenge or cannot be evaluated
ERROR = "ERROR"  # the attacker raised or returned something that is not a list of results
UNAVAILABLE = "UNAVAILABLE"  # the attacker could not be set up for this device
HONEST = "honest"
UNLIMITED = 10**12


# --- scenario ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Scenario:
    """One experimental condition.

    backend:        fake backend of the device under test.
    shots:          shots per challenge circuit.
    binding:        "none", "job", "circuit" or "correlated"; the last three use `default_payload`.
    age_s:          device time (seconds) between enrollment and the challenge; the device drifts.
    recalibrate:    the device is recalibrated at the end of that time.
    lam, misspec:   hidden-physics scale and unmodelled physics of the device under test.
    enroll_profile, enroll_shots: the verifier's enrollment.
    n_circuits, max_patches: size of the challenge (PROTOCOL.md default: 4 x 10).
    accept_db, reject_db: decision thresholds.
    expected_db_sims: simulations used to fill `Challenge.expected_db` and the stale flag
                    (0: not computed, a challenge is then never stale).
    eavesdrop_shots: shots of the eavesdropped attestations (0: same as `shots`).
    """

    backend: str = "fake_torino"
    shots: int = 512
    binding: str = "none"
    age_s: float = 0.0
    recalibrate: bool = False
    lam: float = 1.0
    misspec: bool = False
    enroll_profile: str = "quick"
    enroll_shots: int = 1024
    n_circuits: int = 4
    max_patches: int = 10
    accept_db: float = 30.0
    reject_db: float = -20.0
    expected_db_sims: int = 0
    eavesdrop_shots: int = 0

    def enroll_key(self) -> tuple:
        """Scenarios with the same key share the device and its enrollment."""
        return (self.backend, self.lam, self.misspec, self.enroll_profile, self.enroll_shots)


@dataclass(frozen=True)
class AttackerSpec:
    """How to create and feed one attacker.

    Give either `factory` (a callable returning an `Attacker`, run in this process: trusted
    code) or `module_path` (a Python file run in a separate process, see the module docstring).
    oracle_budget:  oracle shots available during `prepare` (before any drift).
    respond_budget: oracle shots available per `respond` call (0: the oracle is closed then).
    n_eavesdropped: honest attestations of the device given to the attacker.
    timeout_s:      wall-clock limit of each `prepare` / `respond` of a module attacker, seconds.
    child_uid:      uid and gid of a module attacker's process when the harness runs as root.
    """

    name: str
    factory: Callable[[], Any] | None = None
    module_path: str | None = None
    oracle_budget: int = 0
    respond_budget: int = 0
    n_eavesdropped: int = 0
    timeout_s: float = 600.0
    child_uid: int = 65534


@dataclass
class TrialRecord:
    device: int
    challenge: int
    resample: int
    responder: str  # "honest" or the attacker's name
    verdict: str  # ACCEPT | REJECT | INCONCLUSIVE | STALE | REFUSED | ERROR | UNAVAILABLE
    min_db: float = math.nan
    gof_pvalue: float = math.nan
    binding_db: float | None = None
    identity_db: dict[str, float] = field(default_factory=dict)
    expected_db: float = math.nan
    stale: bool = False
    oracle_shots: int = 0  # oracle shots this response used
    error: str = ""

    @property
    def accepted(self) -> bool:
        return self.verdict == Verdict.ACCEPT.value


@dataclass
class TrialSet:
    """Records of `run_trials` plus per-device and per-attacker notes."""

    scenario: Scenario
    records: list[TrialRecord]
    devices: dict[int, dict[str, Any]] = field(default_factory=dict)
    attacker_notes: dict[str, dict[int, dict[str, Any]]] = field(default_factory=dict)
    seconds: float = 0.0

    def responders(self) -> list[str]:
        return list(dict.fromkeys(r.responder for r in self.records))

    def select(self, responder: str) -> list[TrialRecord]:
        return [r for r in self.records if r.responder == responder]

    def accept_rate(self, responder: str) -> dict[str, float]:
        """Accepted fraction with a Clopper-Pearson interval (UNAVAILABLE trials are left out)."""
        rows = [r for r in self.select(responder) if r.verdict != UNAVAILABLE]
        return metrics.rate(sum(r.accepted for r in rows), len(rows))

    def verdict_counts(self, responder: str) -> dict[str, int]:
        out: dict[str, int] = {}
        for r in self.select(responder):
            out[r.verdict] = out.get(r.verdict, 0) + 1
        return out

    def scores(self, responder: str) -> list[float]:
        return [r.min_db for r in self.select(responder) if r.verdict != UNAVAILABLE]

    def summary(self) -> dict[str, Any]:
        """Per responder: accept rate, verdict counts, score summary, binding evidence, oracle use."""
        out: dict[str, Any] = {}
        for name in self.responders():
            rows = self.select(name)
            bind = [r.binding_db for r in rows if r.binding_db is not None]
            out[name] = {
                "accept": self.accept_rate(name),
                "verdicts": self.verdict_counts(name),
                "min_db": metrics.summary(self.scores(name)),
                "scores_db": [None if math.isnan(s) else round(s, 3) for s in self.scores(name)],
                "binding_db": metrics.summary(bind) if bind else None,
                "binding_supported": (
                    metrics.rate(sum(b >= _protocol.BINDING_SUPPORT_DB for b in bind), len(bind)) if bind else None
                ),
                "oracle_shots_per_response": float(np.mean([r.oracle_shots for r in rows])) if rows else 0.0,
                "errors": sorted({r.error for r in rows if r.error})[:5],
            }
        return out

    def to_json(self) -> dict[str, Any]:
        return {
            "scenario": asdict(self.scenario),
            "seconds": self.seconds,
            "devices": {str(k): v for k, v in self.devices.items()},
            "attacker_notes": {a: {str(d): n for d, n in per.items()} for a, per in self.attacker_notes.items()},
            "summary": self.summary(),
            "records": [_clean(asdict(r)) for r in self.records],
        }


def _clean(obj: Any) -> Any:
    """JSON-safe copy: NaN and infinities become None."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {str(k): _clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean(v) for v in obj]
    if isinstance(obj, (np.floating, np.integer)):
        return _clean(obj.item())
    return obj


NOTES_MAX_BYTES = 16_384  # size limit of the notes a module attacker may report back
NOTES_MAX_DEPTH = 8  # nesting limit of those notes (the top-level dict is level 1)
HARNESS_NOTE_KEYS = ("prepare_oracle_shots", "isolation", "module_notes", "notes_error")


def bounded_notes(obj: Any) -> dict[str, Any]:
    """A JSON-safe copy of untrusted notes, or ValueError.

    Accepted: a dict of dicts with string keys, lists, strings, booleans, None, integers and
    floats (NaN and infinities become None), nested at most `NOTES_MAX_DEPTH` levels and at most
    `NOTES_MAX_BYTES` characters as JSON. The depth is checked while descending, so the Python
    recursion limit is never reached whatever the input.
    """

    def walk(x: Any, depth: int) -> Any:
        if x is None or isinstance(x, (bool, str)):
            return x
        if isinstance(x, int):
            return x
        if isinstance(x, float):
            return x if math.isfinite(x) else None
        if depth >= NOTES_MAX_DEPTH:
            raise ValueError(f"notes are nested deeper than {NOTES_MAX_DEPTH} levels")
        if isinstance(x, dict):
            if not all(isinstance(k, str) for k in x):
                raise ValueError("notes keys must be strings")
            return {k: walk(v, depth + 1) for k, v in x.items()}
        if isinstance(x, list):
            return [walk(v, depth + 1) for v in x]
        raise ValueError(f"notes contain a {type(x).__name__}")

    if not isinstance(obj, dict):
        raise ValueError("notes must be a dict")
    out = walk(obj, 0)
    try:
        size = len(json.dumps(out))
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError(f"notes cannot be encoded: {type(exc).__name__}") from exc
    if size > NOTES_MAX_BYTES:
        raise ValueError(f"notes are larger than {NOTES_MAX_BYTES} bytes")
    return out


# --- devices -------------------------------------------------------------------------------------


def device_seed(seed: int, index: int, secret: bytes = b"") -> int:
    """Hidden seed (63 bits) of device `index`. Without `secret` anyone who knows `seed` can
    recompute it, which is fine for the reference attackers and not for untrusted code."""
    digest = hashlib.sha256(b"qattest-harness-device|%d|%d|" % (int(seed), int(index)) + bytes(secret)).digest()
    return int.from_bytes(digest[:8], "big") >> 1


def _sub_seed(seed: int, *parts: Any) -> int:
    digest = hashlib.sha256((f"qattest-harness|{int(seed)}|" + "|".join(str(p) for p in parts)).encode()).digest()
    return int.from_bytes(digest[:6], "big")


def _nonce(seed: int, *parts: Any) -> bytes:
    return hashlib.sha256((f"qattest-harness-nonce|{int(seed)}|" + "|".join(str(p) for p in parts)).encode()).digest()


def device_name(scenario: Scenario, hidden_seed: int) -> str:
    from ..sim.hidden import format_float  # the spelling of the provider's canonical device name

    query = []
    if scenario.lam != 1.0:
        query.append(f"lam={format_float(scenario.lam)}")  # full precision: the scenario's lam is not rounded
    if scenario.misspec:
        query.append("misspec=1")
    return f"sim:{scenario.backend}#{hidden_seed}" + ("?" + "&".join(query) if query else "")


def _provider(seed: int, index: int):
    from ..providers.sim import SimProvider

    return SimProvider(seed=_sub_seed(seed, "provider", index) % (2**31))


def enroll_device(scenario: Scenario, index: int, seed: int = 0, secret: bytes = b"") -> Fingerprint:
    """The verifier's (unsigned) fingerprint of device `index`, enrolled at `T0` on a fresh device.

    Deterministic in its arguments, so it can be computed once and passed to `run_trials`.
    Raises `enroll.EnrollmentError` when the device cannot be enrolled.
    """
    provider = _provider(seed, index)
    name = device_name(scenario, device_seed(seed, index, secret))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return _enroll.enroll(
            provider,
            name,
            profile=scenario.enroll_profile,
            now=T0,
            shots=scenario.enroll_shots,
            attestability_sims=0,
        )


# --- payload for the binding levels --------------------------------------------------------------


def default_payload(fingerprint: Fingerprint, length: int = 3, rank: int = 0):
    """A GHZ circuit on a chain of `length` coupled qubits, placed so that level "correlated" works.

    The chain starts at a qubit p next to an enrolled target s with enrolled `zz:s-p` (the pair
    with the `rank`-th largest |zz|) and avoids s and every other neighbour of s, so that p is
    the only payload qubit coupled to s. Native gates (rz, sx, cz), measured into register "c".
    Needs a device with a native cz.
    """
    from qiskit import ClassicalRegister, QuantumCircuit

    cal = fingerprint.public
    if cal.timing.cz_dt <= 0:
        raise ValueError("default_payload needs a device with a native cz")
    adj = topology.neighbour_map(cal)
    ok = set(topology.usable_qubits(cal))
    est = fingerprint.param_map()
    targets = {p.target for p in fingerprint.patches}
    cands = []
    for name, e in est.items():
        if not name.startswith("zz:"):
            continue
        a, b = (int(x) for x in name[3:].split("-"))
        for s, p in ((a, b), (b, a)):
            if s in targets and f"delta:{s}" in est and p in ok:
                cands.append((-abs(e.mean), s, p))
    chains = []
    for _, s, p in sorted(cands):
        banned = {s} | (adj[s] - {p})

        def extend(path: list[int]) -> list[int] | None:
            if len(path) == length:
                return path
            for nxt in sorted((adj[path[-1]] & ok) - set(path) - banned):
                got = extend(path + [nxt])
                if got:
                    return got
            return None

        path = extend([p])
        if path:
            chains.append(path)
    if len(chains) <= rank:
        raise ValueError("no site for a payload next to an enrolled spectator")
    qubits = chains[rank]

    def hadamard(qc, q: int) -> None:
        qc.rz(math.pi / 2, q)
        qc.sx(q)
        qc.rz(math.pi / 2, q)

    qc = QuantumCircuit(cal.num_qubits)
    reg = ClassicalRegister(len(qubits), "c")
    qc.add_register(reg)
    hadamard(qc, qubits[0])
    for a, b in itertools.pairwise(qubits):
        hadamard(qc, b)
        qc.cz(a, b)
        hadamard(qc, b)
    qc.barrier(qubits)
    for i, q in enumerate(qubits):
        qc.measure(q, reg[i])
    return qc


# --- oracle --------------------------------------------------------------------------------------


class MeteredOracle:
    """Shot-metered access to the device under test: `oracle(circuits, shots) -> results`.

    A call costs len(circuits) * shots and is refused as a whole (`BudgetExceeded`) when that
    exceeds `remaining`. The device answers in its current state (after any drift).

    Like a real provider, the oracle refuses oversized jobs (`OracleError`), which also bounds
    the simulation time one request can cost the harness: at most `MAX_CIRCUITS` circuits and
    `MAX_SHOTS` shots per call; per circuit at most `MAX_OPS` instructions, `MAX_QUBIT_DELAY_S`
    seconds of delay on any one qubit and `MAX_CIRCUIT_DELAY_S` seconds of delay summed over
    qubits (the simulator slices delays into 200 ns steps). The probe circuits of this package
    use at most 20 us per qubit and about 1 ms summed.
    """

    MAX_CIRCUITS = 4096
    MAX_SHOTS = 1_000_000
    MAX_OPS = 20_000
    MAX_QUBIT_DELAY_S = 50e-6
    MAX_CIRCUIT_DELAY_S = 2.5e-3
    DELAY_UNITS_S: ClassVar[Mapping[str, float]] = {"s": 1.0, "ms": 1e-3, "us": 1e-6, "ns": 1e-9, "ps": 1e-12}

    def __init__(self, device, rng: np.random.Generator, budget: int = 0):
        self._device = device
        self._rng = rng
        self._dt: float | None = None
        self.remaining = int(budget)
        self.used = 0

    def set_budget(self, budget: int) -> None:
        self.remaining = int(budget)

    def _delay_seconds(self, op) -> float:
        value = float(op.params[0])
        unit = getattr(op, "unit", "dt")
        if unit == "dt":
            if self._dt is None:
                self._dt = float(self._device.public_calibration().timing.dt)
            scale = self._dt
        elif unit in self.DELAY_UNITS_S:
            scale = self.DELAY_UNITS_S[unit]
        else:
            raise OracleError(f"unsupported delay unit {unit!r}")
        if not math.isfinite(value) or value < 0:
            raise OracleError("a delay must be finite and >= 0")
        return value * scale

    def check(self, circuits: Sequence[Any], shots: int) -> int:
        """Validate a request without running it; returns its cost in shots.

        Raises `OracleError` for a request outside the limits of the class docstring and
        `BudgetExceeded` when the cost exceeds `remaining`.
        """
        cost = self.check_request(len(circuits), shots)
        for qc in circuits:
            self.check_circuit(qc)
        return cost

    def check_request(self, n_circuits: int, shots: int) -> int:
        """Validate the size of a request (circuit count, shots, budget) without looking at the
        circuits; returns its cost in shots. Raises like `check`."""
        n_circuits, shots = int(n_circuits), int(shots)
        if not 1 <= shots <= self.MAX_SHOTS or not 1 <= n_circuits <= self.MAX_CIRCUITS:
            raise OracleError(
                f"an oracle call needs 1..{self.MAX_CIRCUITS} circuits and 1..{self.MAX_SHOTS} shots"
            )
        cost = shots * n_circuits
        if cost > self.remaining:
            raise BudgetExceeded(f"request of {cost} shots exceeds the remaining budget of {self.remaining}")
        return cost

    def check_circuit(self, qc) -> None:
        """Validate one circuit (instruction count, delays); raises `OracleError`."""
        if len(qc.data) > self.MAX_OPS:
            raise OracleError(f"a circuit has more than {self.MAX_OPS} instructions")
        per_qubit: dict[Any, float] = {}
        for inst in qc.data:
            if inst.operation.name == "delay":
                try:
                    d = self._delay_seconds(inst.operation)
                except (TypeError, ValueError, IndexError) as exc:
                    raise OracleError("delay duration must be a bound number") from exc
                for q in inst.qubits:
                    per_qubit[q] = per_qubit.get(q, 0.0) + d
        if per_qubit and (
            max(per_qubit.values()) > self.MAX_QUBIT_DELAY_S
            or sum(per_qubit.values()) > self.MAX_CIRCUIT_DELAY_S
        ):
            raise OracleError(
                f"too much delay in one circuit (limits: {self.MAX_QUBIT_DELAY_S:g} s per qubit, "
                f"{self.MAX_CIRCUIT_DELAY_S:g} s summed over qubits)"
            )

    def __call__(self, circuits: Sequence[Any], shots: int) -> list[CircuitResult]:
        circuits = list(circuits)
        shots = int(shots)
        cost = self.check(circuits, shots)
        try:
            results = self._device.run(circuits, shots, self._rng)
        except ValueError as exc:  # unsupported circuit, component too large, ...
            raise OracleError(f"the device refused the circuits: {exc}") from exc
        self.remaining -= cost
        self.used += cost
        return results


# --- judging -------------------------------------------------------------------------------------


@dataclass
class Outcome:
    verdict: str
    evidence: Evidence | None = None
    error: str = ""


class Judge:
    """`protocol.assess` for many responses to one challenge.

    The hypotheses and the evidence model are built once; `assess(results)` then follows
    `protocol.assess` and `Verifier._check_transcript` step by step: transcript checks,
    observations, result format (`binding.check_result_counts`), L2 binding evidence, identity
    evidence with the claimed-calibration alternatives merged, goodness of fit, decision.
    Where `protocol.assess` raises `TranscriptError` (including a quadrature grid coarser than
    `evidence.SAFE_STEP_SIGMAS`, which is a property of the challenge) the verdict here is
    REFUSED. `Evidence.per_family_db` is not computed (it costs about as much as the identity
    evidence and does not enter the verdict). `tests/adversary` checks the result against
    `protocol.assess`.

    `claim` is the public calibration the response carries (None: none); as in the protocol it
    can only add alternatives and decide whether the calibration stamp counts as changed.
    """

    def __init__(
        self,
        fingerprint: Fingerprint,
        challenge: Challenge,
        *,
        now: float,
        claim: PublicCalibration | None = None,
        others: Sequence[Fingerprint] = (),
        accept_db: float = 30.0,
        reject_db: float = -20.0,
        quad: _evidence.QuadConfig | None = None,
    ):
        self.fingerprint = fingerprint
        self.challenge = challenge
        self.now = float(now)
        self.accept_db = float(accept_db)
        self.reject_db = float(reject_db)
        self.families = _protocol.default_families()
        self.claim_json = None if claim is None else claim.model_dump(mode="json")
        age_s = max(0.0, self.now - fingerprint.created_at)
        if claim is not None:
            claim, _ = _protocol.complete_claim(claim, fingerprint.public)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", _evidence.QuadratureWarning)
            hyps, _ = _protocol.attestation_hypotheses(fingerprint, claim, age_s, others, now=self.now)
            self.enrolled = hyps[0]
            specs = [s for plan in challenge.circuits for s in plan.specs]
            self.model = _evidence.EvidenceModel(
                specs, challenge.shots, hyps, self.families, fingerprint.public.timing, fingerprint.discrepancy, quad=quad
            )
        self.coarse_grids = list(self.model.coarse_grids())

    def transcript(self, results: Sequence[CircuitResult]) -> Transcript:
        """Transcript of a response. It always names the challenge's backend: a responder that
        answers from somewhere else does not say so."""
        meta: dict[str, Any] = {"provider": "simulated"}
        if self.claim_json is not None:
            meta["claimed_public"] = self.claim_json
        return Transcript(
            challenge_id=self.challenge.challenge_id,
            job_id="harness",
            backend_reported=self.challenge.backend,
            received_at=self.now,
            results=list(results),
            job_metadata=meta,
        )

    def assess(self, results: Sequence[CircuitResult]) -> Outcome:
        ch = self.challenge
        try:
            transcript = self.transcript(results)
        except Exception as exc:  # noqa: BLE001 - not a list of CircuitResult
            return Outcome(REFUSED, error=f"malformed results: {type(exc).__name__}")
        if [r.circuit_hash for r in transcript.results] != [c.circuit_hash for c in ch.circuits]:
            return Outcome(REFUSED, error="results do not match the challenge circuits")
        if any(r.shots != ch.shots for r in transcript.results):
            return Outcome(REFUSED, error="wrong number of shots")
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", _evidence.QuadratureWarning)
                obs = _evidence.observations(ch, transcript, self.families)
                if not obs:
                    return Outcome(REFUSED, error="the challenge carries no probe statistics")
                for plan, res in zip(ch.circuits, transcript.results):
                    _binding.check_result_counts(plan, res, ch.shots)
                if self.coarse_grids:
                    return Outcome(REFUSED, error=("QuadratureError: " + "; ".join(self.coarse_grids))[:200])
                stats = [o.stats for o in obs]
                bind = _binding.binding_evidence(ch, transcript, self.fingerprint, self.enrolled)
                identity: dict[str, float] = {}
                for name, db in self.model.identity_db(stats).items():
                    base = name.removesuffix(_protocol.CLAIMED_SUFFIX)
                    identity[base] = db if base not in identity else min(identity[base], db)
                ev = Evidence(
                    identity_db=identity,
                    min_db=min(identity.values()),
                    binding_db=None if bind is None else bind.db,
                    gof_pvalue=self.model.gof_pvalue(stats),
                    n_statistics=sum(1 for st in stats for s in st if s.n > 0),
                )
        except (ValueError, KeyError, ArithmeticError) as exc:
            return Outcome(REFUSED, error=f"{type(exc).__name__}: {exc}"[:200])
        if not all(math.isfinite(v) for v in (ev.min_db, ev.gof_pvalue, *ev.identity_db.values())):
            return Outcome(REFUSED, evidence=ev, error="evidence is not finite")
        return Outcome(_evidence.decide(ev, ch, self.accept_db, self.reject_db).value, evidence=ev)


def make_challenge(
    fingerprint: Fingerprint,
    scenario: Scenario,
    nonce: bytes,
    *,
    now: float,
    claim: PublicCalibration | None = None,
    payload: Sequence[Any] | None = None,
) -> tuple[Challenge, list]:
    """Challenge and circuits for a scenario (`binding.build_challenge` with the scenario's sizes)."""
    fn = None
    if scenario.expected_db_sims > 0:
        fn = partial(_evidence.expected_db_for_challenge, public=claim, n_sim=scenario.expected_db_sims)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", _evidence.QuadratureWarning)
        return _binding.build_challenge(
            fingerprint,
            nonce=nonce,
            issued_at=now,
            ttl=3600.0,
            shots=scenario.shots,
            binding=scenario.binding,
            payload=payload,
            n_circuits=scenario.n_circuits,
            max_patches=scenario.max_patches,
            expected_db_fn=fn,
            accept_db=scenario.accept_db,
        )


# --- the trial loop ------------------------------------------------------------------------------


def _record(d: int, c: int, r: int, who: str, out: Outcome, ch: Challenge | None, oracle_shots: int = 0) -> TrialRecord:
    ev = out.evidence
    return TrialRecord(
        device=d,
        challenge=c,
        resample=r,
        responder=who,
        verdict=out.verdict,
        min_db=math.nan if ev is None else float(ev.min_db),
        gof_pvalue=math.nan if ev is None else float(ev.gof_pvalue),
        binding_db=None if ev is None or ev.binding_db is None else float(ev.binding_db),
        identity_db={} if ev is None else {k: float(v) for k, v in ev.identity_db.items()},
        expected_db=math.nan if ch is None else float(ch.expected_db),
        stale=False if ch is None else bool(ch.stale),
        oracle_shots=int(oracle_shots),
        error=out.error,
    )


def _make_attacker(spec: AttackerSpec):
    if (spec.factory is None) == (spec.module_path is None):
        raise ValueError(f"attacker {spec.name!r}: give exactly one of factory and module_path")
    if spec.module_path is not None:
        return SubprocessAttacker(spec.module_path, timeout_s=spec.timeout_s, child_uid=spec.child_uid)
    assert spec.factory is not None
    return spec.factory()


def _run_device(
    scenario: Scenario,
    attackers: Sequence[AttackerSpec],
    index: int,
    n_challenges: int,
    n_resamples: int,
    seed: int,
    secret: bytes,
    include_honest: bool,
    fingerprint: Fingerprint | None,
) -> tuple[list[TrialRecord], dict[str, Any], dict[str, dict[str, Any]]]:
    """All trials of one device. Returns (records, device notes, attacker notes)."""
    provider = _provider(seed, index)
    name = device_name(scenario, device_seed(seed, index, secret))
    device = provider.device(name)
    fp = fingerprint if fingerprint is not None else enroll_device(scenario, index, seed, secret)
    if fp.backend != name:
        raise ValueError("the fingerprint passed for this device belongs to another device")
    notes: dict[str, Any] = {
        "patches": len(fp.patches),
        "enroll_shots_total": fp.shots_total,
        "discrepancy": dict(fp.discrepancy),
    }
    public_t0 = device.public_calibration()  # backend field is the fake backend name: no seed
    payload = None if scenario.binding == "none" else [default_payload(fp)]

    # Honest attestations an eavesdropper has seen (taken at enrollment time, before any drift).
    n_eaves = max((a.n_eavesdropped for a in attackers), default=0)
    eaves: list[tuple[list, list[CircuitResult]]] = []
    eaves_plans: list[list[dict]] = []
    e_rng = np.random.default_rng([_sub_seed(seed, "eaves", index)])
    e_shots = scenario.eavesdrop_shots or scenario.shots
    plain = Scenario(**{**asdict(scenario), "binding": "none", "shots": e_shots, "expected_db_sims": 0})
    for m in range(n_eaves):
        ch, circuits = make_challenge(fp, plain, _nonce(seed, "eaves", index, m), now=T0 + 1.0)
        eaves.append((circuits, device.run(circuits, e_shots, e_rng)))
        eaves_plans.append([p.model_dump(mode="json") for p in ch.circuits])

    # Attackers prepare at enrollment time.
    live: list[tuple[AttackerSpec, Any, MeteredOracle]] = []
    failed: dict[str, Outcome] = {}
    attacker_notes: dict[str, dict[str, Any]] = {}
    for k, spec in enumerate(attackers):
        meter = MeteredOracle(device, np.random.default_rng([_sub_seed(seed, "oracle", index, k)]), spec.oracle_budget)
        ctx = AttackContext(
            public=public_t0,
            oracle=meter,
            oracle_shot_budget=int(spec.oracle_budget),
            eavesdropped=eaves[: spec.n_eavesdropped],
            seed=_sub_seed(seed, "attacker", index, spec.name),
            extra={"eavesdropped_plans": eaves_plans[: spec.n_eavesdropped]},
        )
        attacker = None
        try:
            attacker = _make_attacker(spec)
            attacker.prepare(ctx)
            live.append((spec, attacker, meter))
        except AttackerUnavailable as exc:
            failed[spec.name] = Outcome(UNAVAILABLE, error=str(exc)[:200])
        except Exception as exc:  # noqa: BLE001 - an attacker that cannot prepare never answers
            failed[spec.name] = Outcome(ERROR, error=f"prepare: {type(exc).__name__}: {exc}"[:200])
        if spec.name in failed and isinstance(attacker, SubprocessAttacker):
            attacker.close()
        attacker_notes[spec.name] = {"prepare_oracle_shots": meter.used}
        if isinstance(attacker, SubprocessAttacker):
            attacker_notes[spec.name]["isolation"] = attacker.isolation

    # The device ages; the calibration it now publishes is what every response claims.
    if scenario.age_s > 0 or scenario.recalibrate:
        provider.advance(name, float(scenario.age_s), recalibrate=scenario.recalibrate)
    claim = provider.public_calibration(name)
    notes["stamp_changed"] = claim.stamp != fp.calibration_stamp
    now = T0 + float(scenario.age_s) + 60.0

    records: list[TrialRecord] = []
    try:
        for c in range(n_challenges):
            challenge, circuits = make_challenge(
                fp, scenario, _nonce(seed, "challenge", index, c), now=now, claim=claim, payload=payload
            )
            judge = Judge(
                fp, challenge, now=now, claim=claim, accept_db=scenario.accept_db, reject_db=scenario.reject_db
            )
            if include_honest:
                rng = np.random.default_rng([_sub_seed(seed, "honest", index, c)])
                for r, dist_results in enumerate(_honest_draws(device, circuits, scenario.shots, n_resamples, rng)):
                    records.append(_record(index, c, r, HONEST, judge.assess(dist_results), challenge))
            for spec in attackers:
                if spec.name in failed:
                    records.extend(
                        _record(index, c, r, spec.name, failed[spec.name], challenge) for r in range(n_resamples)
                    )
            for spec, attacker, meter in live:
                for r in range(n_resamples):
                    meter.set_budget(spec.respond_budget)
                    before = meter.used
                    try:
                        results = attacker.respond(circuits, scenario.shots)
                        out = judge.assess(results)
                    except Exception as exc:  # noqa: BLE001 - a crashing attacker is not accepted
                        out = Outcome(ERROR, error=f"respond: {type(exc).__name__}: {exc}"[:200])
                    records.append(_record(index, c, r, spec.name, out, challenge, meter.used - before))
    finally:
        for spec, attacker, _ in live:
            _collect_notes(attacker_notes[spec.name], attacker)
            if isinstance(attacker, SubprocessAttacker):
                attacker.close()
    return records, notes, attacker_notes


def _collect_notes(own: dict[str, Any], attacker: Any) -> None:
    """Add what `attacker` reports about itself to `own`, the harness's notes on it.

    Module attackers: their (untrusted, already bounded) notes go under "module_notes" and never
    touch the harness's keys. In-process attackers: `notes` (or `stats`) are merged in; keys the
    harness has set are kept. Nothing raises: a failure is recorded under "notes_error".
    """
    try:
        if isinstance(attacker, SubprocessAttacker):
            own["module_notes"] = bounded_notes(attacker.notes)
            if attacker.notes_error:
                own["notes_error"] = attacker.notes_error
            return
        extra = getattr(attacker, "notes", None) or getattr(attacker, "stats", None)
        if isinstance(extra, dict):
            for key, value in _clean(dict(extra)).items():
                own.setdefault(key, value)
    except Exception as exc:  # noqa: BLE001 - notes must never cost the records of a run
        own["notes_error"] = f"{type(exc).__name__}: {exc}"[:200]


def _honest_draws(device, circuits: list, shots: int, n: int, rng: np.random.Generator):
    """`n` independent honest responses; the exact distributions are computed (or looked up) once."""
    dists = device.exact_many(circuits)
    for _ in range(n):
        out = []
        for dist in dists:
            registers, joint = dist.sample(int(shots), rng)
            out.append(CircuitResult(circuit_hash=dist.circuit_hash, shots=int(shots), registers=registers, joint=joint))
        yield out


def _device_job(args: tuple) -> tuple:
    if any(a.module_path is not None for a in args[1]):
        # A pool worker holds the secret and a device seed from here on, and attacker processes
        # of sibling workers may already be running: close /proc/<pid>/mem before enrolling.
        harden_this_process()
    return _run_device(*args)


def run_trials(
    scenario: Scenario,
    attackers: Sequence[AttackerSpec] = (),
    *,
    n_devices: int = 1,
    n_challenges: int = 1,
    n_resamples: int = 1,
    seed: int = 0,
    secret: bytes = b"",
    include_honest: bool = True,
    fingerprints: Mapping[int, Fingerprint] | None = None,
    device_indices: Sequence[int] | None = None,
    workers: int = 1,
) -> TrialSet:
    """Run the nested design devices x challenges x resamples for one scenario.

    Every device is enrolled by the verifier (or taken from `fingerprints`, index -> result of
    `enroll_device` with the same scenario, seed and secret), every attacker prepares against
    it at enrollment time, the device then ages by `scenario.age_s`, and each challenge is
    answered `n_resamples` times by the honest device and by every attacker.

    Everything is deterministic in (`scenario`, `seed`, `secret`, the attackers). Attackers given
    by `factory` must be picklable callables when `workers > 1` (devices then run in a process
    pool). Returns a `TrialSet`.

    `secret` is mixed into the hidden device seeds. With module attackers (`module_path`) it must
    not be empty (ValueError otherwise): without it the device seeds follow from `seed` alone
    and a module that knows or guesses `seed` can rebuild the devices. The default `b""` is for
    the in-process reference attackers, which are trusted not to use `seed`.
    """
    if n_devices < 1 or n_challenges < 1 or n_resamples < 1:
        raise ValueError("n_devices, n_challenges and n_resamples must be >= 1")
    names = [a.name for a in attackers]
    if len(set(names)) != len(names) or HONEST in names:
        raise ValueError("attacker names must be unique and different from 'honest'")
    indices = list(range(n_devices)) if device_indices is None else [int(i) for i in device_indices]
    if any(a.module_path is not None for a in attackers):
        if not bytes(secret):
            raise ValueError(
                "module attackers need a non-empty secret: without one the hidden device seeds "
                "can be computed from the master seed"
            )
        harden_this_process()  # this process holds the secret too (see "Isolation")
    start = time.monotonic()
    jobs = [
        (scenario, tuple(attackers), i, n_challenges, n_resamples, seed, bytes(secret), include_honest,
         None if fingerprints is None else fingerprints.get(i))
        for i in indices
    ]
    if workers > 1 and len(jobs) > 1:
        with process_pool(min(workers, len(jobs))) as pool:
            parts = list(pool.map(_device_job, jobs))
    else:
        parts = [_device_job(j) for j in jobs]
    out = TrialSet(scenario=scenario, records=[])
    for i, (records, notes, attacker_notes) in zip(indices, parts):
        out.records.extend(records)
        out.devices[i] = notes
        for a, n in attacker_notes.items():
            out.attacker_notes.setdefault(a, {})[i] = n
    out.seconds = time.monotonic() - start
    return out


@contextlib.contextmanager
def process_pool(workers: int):
    """Process pool of spawned workers, each with its numerical libraries limited to one thread.

    The thread limits are environment variables set while the pool exists (workers inherit them
    when they start) and restored afterwards.
    """
    import multiprocessing
    from concurrent.futures import ProcessPoolExecutor

    saved = {k: os.environ.get(k) for k in _THREAD_VARS}
    os.environ.update({k: "1" for k in _THREAD_VARS})
    try:
        with ProcessPoolExecutor(max_workers=workers, mp_context=multiprocessing.get_context("spawn")) as pool:
            yield pool
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


_THREAD_VARS = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS")


# --- circuits and results as JSON ----------------------------------------------------------------

_GATES_1Q = ("sx", "x", "id", "reset")
_GATES_2Q = ("cz", "ecr")
MAX_FRAME = 256 * 1024 * 1024  # largest frame the child accepts from the harness (trusted side)
# Largest frame the harness accepts from the child (untrusted side). The largest frames seen
# from the reference attackers: 0.2 MB (an enrollment-style oracle request of 57 circuits),
# 0.07 MB (a response to 4 circuits x 1024 shots).
MAX_CHILD_FRAME = 16 * 1024 * 1024
# Limits of `decode_circuit`; the circuits of this package use one register of at most ~25 bits.
MAX_DECODE_QUBITS = 4096
MAX_DECODE_CREGS = 64
MAX_DECODE_CLBITS = 4096
MAX_DECODE_OPS = 20_000  # same as MeteredOracle.MAX_OPS
MAX_DECODE_NAME = 256  # characters of a classical register name
DECODE_DEADLINE_OPS = 512  # instructions decoded between two deadline checks


def encode_circuit(circuit) -> dict[str, Any]:
    """A physical, native circuit as plain JSON data (see `decode_circuit`)."""
    qi = {q: i for i, q in enumerate(circuit.qubits)}
    ci = {c: i for i, c in enumerate(circuit.clbits)}
    ops = []
    for inst in circuit.data:
        op = inst.operation
        params = [float(p) for p in op.params]
        row: list[Any] = [op.name, [qi[q] for q in inst.qubits], [ci[c] for c in inst.clbits], params]
        if op.name == "delay":
            row.append(op.unit)
        ops.append(row)
    return {"n": circuit.num_qubits, "cregs": [[r.name, r.size] for r in circuit.cregs], "ops": ops}


def decode_circuit(
    data: Mapping[str, Any],
    *,
    max_qubits: int = MAX_DECODE_QUBITS,
    max_ops: int = MAX_DECODE_OPS,
    deadline: float | None = None,
):
    """Rebuild a circuit from `encode_circuit` data.

    Only sx, x, id, reset, rz, cz, ecr, delay, barrier and measure are accepted, with integer
    qubit and clbit indices inside the circuit and finite, non-negative delays in dt, s, ms, us,
    ns or ps; anything else raises ValueError. Delay lengths are limited by the oracle
    (`MeteredOracle`), not here. The result has
    the same `canonical.circuit_hash` as the encoded circuit.

    The data may come from an untrusted process, so sizes are checked before anything is
    allocated (ValueError otherwise): 1..`max_qubits` qubits, at most `MAX_DECODE_CREGS`
    classical registers with `MAX_DECODE_CLBITS` bits in total, at most `max_ops` instructions,
    at most `max_qubits` qubits in one barrier. With a `deadline` (time.monotonic seconds),
    TimeoutError is raised when it passes; it is checked every `DECODE_DEADLINE_OPS` instructions.
    """
    from qiskit import ClassicalRegister, QuantumCircuit

    if not isinstance(data, Mapping):
        raise ValueError("a circuit must be a JSON object")
    n, cregs, ops = data["n"], data["cregs"], data["ops"]
    if not isinstance(n, int) or isinstance(n, bool) or not 1 <= n <= max_qubits:
        raise ValueError(f"bad qubit count (allowed: 1..{max_qubits})")
    if not isinstance(cregs, list) or not isinstance(ops, list):
        raise ValueError("cregs and ops must be lists")
    if len(cregs) > MAX_DECODE_CREGS:
        raise ValueError(f"more than {MAX_DECODE_CREGS} classical registers")
    if len(ops) > max_ops:
        raise ValueError(f"a circuit has more than {max_ops} instructions")
    total_clbits = 0
    for reg in cregs:
        if not isinstance(reg, list) or len(reg) != 2:
            raise ValueError("a classical register must be [name, size]")
        name, size = reg
        if not isinstance(name, str) or len(name) > MAX_DECODE_NAME:
            raise ValueError("bad classical register name")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise ValueError("bad classical register size")
        total_clbits += size
        if total_clbits > MAX_DECODE_CLBITS:
            raise ValueError(f"more than {MAX_DECODE_CLBITS} classical bits")
    qc = QuantumCircuit(n)
    for name, size in cregs:
        qc.add_register(ClassicalRegister(size, name))
    for k, row in enumerate(ops):
        if deadline is not None and k % DECODE_DEADLINE_OPS == 0 and time.monotonic() >= deadline:
            raise TimeoutError("decoding a circuit ran out of time")
        if not isinstance(row, list) or len(row) < 4 or not isinstance(row[0], str):
            raise ValueError("an instruction must be [name, qubits, clbits, params, ...]")
        if not all(isinstance(part, list) for part in row[1:4]):
            raise ValueError("qubits, clbits and params of an instruction must be lists")
        if len(row[1]) > n or len(row[2]) > 1 or len(row[3]) > 1:
            raise ValueError("an instruction has too many qubits, clbits or parameters")
        name, qs, cs, params = row[0], [int(q) for q in row[1]], [int(c) for c in row[2]], row[3]
        if any(not 0 <= q < n for q in qs) or any(not 0 <= c < qc.num_clbits for c in cs):
            raise ValueError("qubit or clbit index out of range")
        if name in _GATES_1Q and len(qs) == 1 and not cs and not params:
            getattr(qc, name)(qs[0])
        elif name in _GATES_2Q and len(qs) == 2 and not cs and not params:
            getattr(qc, name)(qs[0], qs[1])
        elif name == "rz" and len(qs) == 1 and not cs and len(params) == 1:
            qc.rz(float(params[0]), qs[0])
        elif name == "delay" and len(qs) == 1 and not cs and len(params) == 1:
            unit = str(row[4]) if len(row) > 4 else "dt"
            value = float(params[0])
            if unit != "dt" and unit not in MeteredOracle.DELAY_UNITS_S:
                raise ValueError(f"delay unit {unit!r} is not allowed")
            if not math.isfinite(value) or value < 0:
                raise ValueError("a delay must be finite and >= 0")
            qc.delay(int(value) if unit == "dt" and value == int(value) else value, qs[0], unit=unit)
        elif name == "barrier" and qs and not cs:
            qc.barrier(qs)
        elif name == "measure" and len(qs) == 1 and len(cs) == 1:
            qc.measure(qs[0], cs[0])
        else:
            raise ValueError(f"instruction {name!r} is not allowed")
    return qc


def _send(fd: int, obj: Any, deadline: float | None = None) -> None:
    """Write one frame. With a `deadline` (time.monotonic seconds) `fd` must be non-blocking;
    TimeoutError is raised when the peer does not take the data in time."""
    raw = json.dumps(obj, separators=(",", ":")).encode()
    view = memoryview(struct.pack(">I", len(raw)) + raw)
    while view:
        if deadline is not None:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([], [fd], [], left)[1]:
                raise TimeoutError("the attacker process did not read its input in time")
        try:
            view = view[os.write(fd, view) :]
        except BlockingIOError:
            continue


def _read_exact(fd: int, n: int, deadline: float | None) -> bytes:
    chunks = []
    while n > 0:
        if deadline is not None:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([fd], [], [], left)[0]:
                raise TimeoutError("the attacker process did not answer in time")
        chunk = os.read(fd, min(n, 1 << 20))
        if not chunk:
            raise EOFError("pipe closed")
        chunks.append(chunk)
        n -= len(chunk)
    return b"".join(chunks)


def _recv(fd: int, deadline: float | None = None, max_frame: int = MAX_FRAME) -> Any:
    """Read one frame; ValueError when the peer announces more than `max_frame` bytes (nothing
    of the frame is read then, the caller should drop the connection)."""
    (size,) = struct.unpack(">I", _read_exact(fd, 4, deadline))
    if size > max_frame:
        raise ValueError(f"frame too large ({size} bytes, limit {max_frame})")
    return json.loads(_read_exact(fd, size, deadline))


# --- attacker in a separate process --------------------------------------------------------------

ORACLE_CHUNK = 1  # circuits simulated between two deadline checks while serving an oracle request
_PR_SET_PDEATHSIG, _PR_GET_DUMPABLE, _PR_SET_DUMPABLE = 1, 3, 4


def harden_this_process() -> bool:
    """Mark this process non-dumpable (Linux `prctl(PR_SET_DUMPABLE, 0)`).

    Other processes of the same user without CAP_SYS_PTRACE can then neither ptrace it nor open
    its /proc/<pid>/mem. Returns True when the flag is confirmed off, False where that is not
    possible (not Linux, or prctl failed). The flag is per process and is not inherited across
    exec; it also disables core dumps and attaching a debugger.
    """
    if not sys.platform.startswith("linux"):
        return False
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        libc.prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0)
        return libc.prctl(_PR_GET_DUMPABLE, 0, 0, 0, 0) == 0
    except (OSError, AttributeError):
        return False


def _others_can_enter(path: Path) -> bool:
    """True when every directory from / down to `path` is searchable by other users."""
    path = path.resolve()
    return all(p.stat().st_mode & stat.S_IXOTH for p in (path, *path.parents))


def _work_dir(for_other_user: bool) -> str:
    """A fresh private directory for the child (mode 0700), below a directory it can reach."""
    candidates = [tempfile.gettempdir(), "/tmp", "/var/tmp", "/dev/shm"]
    for base in dict.fromkeys(candidates):
        b = Path(base)
        if b.is_dir() and os.access(b, os.W_OK) and (not for_other_user or _others_can_enter(b)):
            return tempfile.mkdtemp(prefix="qattest-attacker-", dir=base)
    raise RuntimeError("no temporary directory that the unprivileged attacker process could enter")


class SubprocessAttacker:
    """An attacker module run in its own Python process (see "Isolation" in the module docstring).

    The file at `path` must define one of: a function `make_attacker()` returning an object with
    `prepare(ctx)` and `respond(circuits, shots)`; a class `Attacker` with a no-argument
    constructor; or an object `ATTACKER`. The file is copied into a private working directory
    and run from there, so it must be self-contained (installed packages and qattest can be
    imported). In the child, `ctx.oracle(circuits, shots)` is a proxy that asks this process;
    this process meters the request with the oracle it was given in `prepare` and returns
    results or an error (`BudgetExceeded` / `OracleError` in the child). An oracle request that
    fails partway (a circuit the device refuses) is charged for the chunks already run.
    Requests are untrusted: sizes are checked before decoding and circuits are decoded one at a
    time (see "Time and memory limits" in the module docstring); a frame above
    `MAX_CHILD_FRAME` bytes ends the attacker process.

    Each `prepare` / `respond` has `timeout_s` seconds of wall-clock time including the oracle
    work done here for the child; when the deadline passes the child is killed and the call
    raises RuntimeError. The deadline is checked on every pipe read and write and between
    chunks of `ORACLE_CHUNK` oracle circuits, so a call can overrun by the simulation time of
    one chunk (circuit sizes are limited by `MeteredOracle`).

    Args:
        timeout_s: the deadline above, seconds.
        python: interpreter of the child (default: this one). It and the qattest sources must
            be readable by the child's user.
        child_uid: uid and gid the child runs as when this process is root.
        allow_weak_isolation: start the child even where its access to this process's memory
            cannot be blocked (non-Linux, or prctl failed). Only for trusted modules.

    A module attacker's `notes` dict is copied to `self.notes` after each call when it passes
    `bounded_notes` (JSON data, at most `NOTES_MAX_BYTES` encoded and `NOTES_MAX_DEPTH` levels);
    otherwise `self.notes` keeps its last value and `self.notes_error` says why. The notes are
    untrusted data.
    """

    def __init__(
        self,
        path: str | os.PathLike,
        *,
        timeout_s: float = 600.0,
        python: str | None = None,
        child_uid: int = 65534,
        allow_weak_isolation: bool = False,
    ):
        self.path = str(Path(path).resolve())
        self.timeout_s = float(timeout_s)
        self.python = python or sys.executable
        self.child_uid = int(child_uid)
        self.allow_weak_isolation = bool(allow_weak_isolation)
        self.name = f"module:{Path(self.path).stem}"
        self.notes: dict[str, Any] = {}
        self.notes_error = ""
        self.isolation = ""  # how the child is kept out of this process, set by _start
        self._proc: subprocess.Popen | None = None
        self._oracle: Callable[[Sequence[Any], int], list[CircuitResult]] | None = None
        self._max_qubits = MAX_DECODE_QUBITS  # of an oracle circuit; the device's size once prepared
        self._to_child = self._from_child = -1
        self._dir: str | None = None

    def _start(self) -> None:
        drop = hasattr(os, "geteuid") and os.geteuid() == 0
        hardened = harden_this_process()
        if drop:
            if self.child_uid <= 0:
                raise ValueError("child_uid must be an unprivileged uid")
            self.isolation = f"uid {self.child_uid}"
        elif hardened:
            self.isolation = "non-dumpable parent"
        elif self.allow_weak_isolation:
            self.isolation = "none"
        else:
            raise RuntimeError(
                "cannot keep the attacker process out of this process's memory on this platform; "
                "pass allow_weak_isolation=True for a trusted module"
            )
        source = Path(self.path).read_bytes()
        self._dir = _work_dir(for_other_user=drop)
        module = Path(self._dir) / (Path(self.path).stem + ".py")
        module.write_bytes(source)
        src = str(Path(__file__).resolve().parents[2])
        env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL") if k in os.environ}
        env.update({k: "1" for k in _THREAD_VARS})
        env.update({"PYTHONPATH": src, "HOME": self._dir, "TMPDIR": self._dir, "PYTHONDONTWRITEBYTECODE": "1"})
        user: dict[str, Any] = {}
        if drop:
            os.chown(module, self.child_uid, self.child_uid)
            os.chown(self._dir, self.child_uid, self.child_uid)
            user = {"user": self.child_uid, "group": self.child_uid, "extra_groups": []}
        child_r, self._to_child = os.pipe()
        self._from_child, child_w = os.pipe()
        os.set_blocking(self._to_child, False)
        code = (
            "import sys; from qattest.adversary.harness import _child_main; "
            "_child_main(int(sys.argv[1]), int(sys.argv[2]), sys.argv[3], int(sys.argv[4]))"
        )
        try:
            self._proc = subprocess.Popen(
                [self.python, "-c", code, str(child_r), str(child_w), str(module), str(os.getpid())],
                pass_fds=(child_r, child_w),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                env=env,
                cwd=self._dir,
                start_new_session=True,
                **user,
            )
        finally:
            os.close(child_r)
            os.close(child_w)

    def _call(self, message: dict[str, Any]) -> dict[str, Any]:
        if self._proc is None:
            raise RuntimeError("the attacker process is not running")
        deadline = time.monotonic() + self.timeout_s
        try:
            _send(self._to_child, message, deadline)
            while True:
                msg = _recv(self._from_child, deadline, MAX_CHILD_FRAME)
                if not isinstance(msg, dict):
                    raise ValueError("malformed message from the attacker process")
                if msg.get("op") == "oracle":
                    _send(self._to_child, self._serve_oracle(msg, deadline), deadline)
                    continue
                break
        except (TimeoutError, EOFError, OSError, ValueError, RecursionError) as exc:
            self.close()
            raise RuntimeError(f"attacker process failed: {type(exc).__name__}: {exc}") from exc
        if "notes" in msg:
            try:
                self.notes = bounded_notes(msg["notes"])
                self.notes_error = ""
            except ValueError as exc:
                self.notes_error = f"notes dropped: {exc}"[:200]
        if not msg.get("ok"):
            error = msg.get("error", "unknown error")
            text = error[:500] if isinstance(error, str) else "error of type " + type(error).__name__
            if msg.get("unavailable"):
                raise AttackerUnavailable(text)
            raise RuntimeError(f"attacker module raised: {text}")
        return msg

    def _serve_oracle(self, msg: Mapping[str, Any], deadline: float) -> dict[str, Any]:
        """Answer one oracle request of the child. Raises TimeoutError past the deadline."""
        oracle = self._oracle
        if oracle is None:
            return {"ok": False, "error": "no oracle"}
        try:
            shots, encoded = msg["shots"], msg["circuits"]
            if not isinstance(shots, int) or isinstance(shots, bool) or not isinstance(encoded, list):
                raise ValueError("an oracle request needs integer shots and a list of circuits")
            # Size, shots and budget first: nothing of an oversized or unaffordable request is decoded.
            if hasattr(oracle, "check_request"):
                oracle.check_request(len(encoded), shots)
            elif not 1 <= len(encoded) <= MeteredOracle.MAX_CIRCUITS:
                raise OracleError(f"an oracle call needs 1..{MeteredOracle.MAX_CIRCUITS} circuits")
            limits: dict[str, Any] = {"max_qubits": self._max_qubits, "deadline": deadline}
            # First pass: decode and validate each circuit, keeping none, so that the whole
            # request is refused before any of it runs and memory stays at one circuit.
            for item in encoded:
                qc = decode_circuit(item, **limits)
                if hasattr(oracle, "check_circuit"):
                    oracle.check_circuit(qc)
            del qc
            results: list[CircuitResult] = []
            for i in range(0, len(encoded), ORACLE_CHUNK):
                if time.monotonic() >= deadline:
                    raise TimeoutError("the oracle work for the attacker process ran out of time")
                chunk = [decode_circuit(item, **limits) for item in encoded[i : i + ORACLE_CHUNK]]
                results.extend(oracle(chunk, shots))
            return {"ok": True, "results": [r.model_dump(mode="json") for r in results]}
        except TimeoutError:
            raise
        except BudgetExceeded as exc:
            return {"ok": False, "budget": True, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001 - reported to the child, never raised here
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]}

    def prepare(self, ctx: AttackContext) -> None:
        self._oracle = ctx.oracle
        self._max_qubits = min(MAX_DECODE_QUBITS, int(ctx.public.num_qubits))
        self._start()
        reply = self._call({"op": "load"})
        name = reply.get("name")
        if isinstance(name, str):
            self.name = name[:80]
        self._call(
            {
                "op": "prepare",
                "public": ctx.public.model_dump(mode="json"),
                "oracle_shot_budget": int(ctx.oracle_shot_budget),
                "has_oracle": ctx.oracle is not None,
                "eavesdropped": [
                    {
                        "circuits": [encode_circuit(c) for c in circuits],
                        "results": [r.model_dump(mode="json") for r in results],
                    }
                    for circuits, results in ctx.eavesdropped
                ],
                "seed": int(ctx.seed),
                "extra": _clean(ctx.extra),
            }
        )

    def respond(self, circuits: Sequence[Any], shots: int) -> list[CircuitResult]:
        reply = self._call({"op": "respond", "circuits": [encode_circuit(c) for c in circuits], "shots": int(shots)})
        results = reply.get("results")
        if not isinstance(results, list):
            raise RuntimeError("attacker module returned no list of results")
        return [CircuitResult.model_validate(r) for r in results]

    def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None:
            try:
                _send(self._to_child, {"op": "close"}, time.monotonic() + 0.5)
                proc.wait(timeout=2.0)
            except (OSError, TimeoutError, subprocess.TimeoutExpired):
                pass
            try:  # the child leads its own session: kill it with anything it started
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            for fd in (self._to_child, self._from_child):
                try:
                    os.close(fd)
                except OSError:
                    pass
        work, self._dir = self._dir, None
        if work is not None:
            shutil.rmtree(work, ignore_errors=True)

    def __del__(self) -> None:  # best effort: do not leave child processes behind
        try:
            self.close()
        except Exception:  # noqa: BLE001, S110
            pass


def _load_attacker(path: str):
    spec = importlib.util.spec_from_file_location("qattest_attacker_module", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    if hasattr(module, "make_attacker"):
        return module.make_attacker()
    if hasattr(module, "Attacker"):
        return module.Attacker()
    if hasattr(module, "ATTACKER"):
        return module.ATTACKER
    raise ImportError("the module defines none of make_attacker(), Attacker, ATTACKER")


def _die_with_parent(parent_pid: int) -> None:
    """Linux: have the kernel send this process SIGKILL when the thread that started it exits,
    and exit now if `parent_pid` (0: unknown) is no longer the parent. No effect elsewhere."""
    if not sys.platform.startswith("linux"):
        return
    try:
        ctypes.CDLL(None, use_errno=True).prctl(_PR_SET_PDEATHSIG, int(signal.SIGKILL), 0, 0, 0)
    except (OSError, AttributeError):
        return
    if parent_pid and os.getppid() != parent_pid:
        os._exit(0)


def _child_main(rfd: int, wfd: int, path: str, parent_pid: int = 0) -> None:
    """Message loop of the attacker process. Runs the module at `path`; talks JSON over two fds.

    `parent_pid` is the pid of the harness process that started this one (see `_die_with_parent`).
    """
    _die_with_parent(parent_pid)
    attacker: Any = None

    def oracle(circuits: Sequence[Any], shots: int) -> list[CircuitResult]:
        _send(wfd, {"op": "oracle", "circuits": [encode_circuit(c) for c in circuits], "shots": int(shots)})
        reply = _recv(rfd)
        if not reply.get("ok"):
            raise (BudgetExceeded if reply.get("budget") else OracleError)(str(reply.get("error", "")))
        return [CircuitResult.model_validate(r) for r in reply["results"]]

    while True:
        try:
            msg = _recv(rfd)
        except (EOFError, OSError):
            return
        op = msg.get("op")
        if op == "close":
            return
        try:
            if op == "load":
                attacker = _load_attacker(path)
                reply = {"ok": True, "name": str(getattr(attacker, "name", Path(path).stem))}
            elif op == "prepare":
                ctx = AttackContext(
                    public=PublicCalibration.model_validate(msg["public"]),
                    oracle=oracle if msg.get("has_oracle") else None,
                    oracle_shot_budget=int(msg["oracle_shot_budget"]),
                    eavesdropped=[
                        ([decode_circuit(c) for c in e["circuits"]], [CircuitResult.model_validate(r) for r in e["results"]])
                        for e in msg["eavesdropped"]
                    ],
                    seed=int(msg["seed"]),
                    extra=dict(msg.get("extra") or {}),
                )
                attacker.prepare(ctx)
                reply = {"ok": True}
            elif op == "respond":
                circuits = [decode_circuit(c) for c in msg["circuits"]]
                results = attacker.respond(circuits, int(msg["shots"]))
                fixed = []
                for qc, res in zip(circuits, results):
                    if not isinstance(res, CircuitResult):
                        res = CircuitResult.model_validate(res)
                    fixed.append(res.model_dump(mode="json"))
                reply = {"ok": True, "results": fixed}
            else:
                reply = {"ok": False, "error": f"unknown op {op!r}"}
        except BaseException as exc:
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            reply = {
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}"[:500],
                "unavailable": isinstance(exc, AttackerUnavailable),
            }
        notes = getattr(attacker, "notes", None)
        if isinstance(notes, dict):
            try:
                json.dumps(notes, allow_nan=True)  # must be JSON data; the harness applies the limits
                reply["notes"] = notes
            except (TypeError, ValueError, RecursionError):
                reply["notes"] = None  # the harness records that notes were dropped
        _send(wfd, reply)


def score_attacker_module(
    path: str | os.PathLike,
    *,
    scenario: Scenario | None = None,
    n_devices: int = 2,
    n_challenges: int = 2,
    n_resamples: int = 2,
    seed: int = 0,
    secret: bytes | None = None,
    oracle_budget: int = 0,
    respond_budget: int = 0,
    n_eavesdropped: int = 0,
    timeout_s: float = 600.0,
    workers: int = 1,
) -> dict[str, Any]:
    """Score an attacker written as a Python file; the module always runs in a separate process.

    Args:
        path: the attacker module (see `SubprocessAttacker` for what it must define).
        scenario: condition to test under (default: `Scenario()`, 512 shots, no binding).
        n_devices, n_challenges, n_resamples: the nested design.
        seed: master seed of challenges and shot noise.
        secret: mixed into the hidden device seeds. Default: 16 fresh random bytes, so that the
            module cannot rebuild the devices from `seed`; the scores then vary from call to call
            through the choice of devices. Pass fixed bytes for a reproducible score.
        oracle_budget, respond_budget, n_eavesdropped: what the attacker is given
            (see `AttackerSpec`).

    Returns a dict: "attacker" and "honest" (accept rate with Clopper-Pearson interval, verdict
    counts, score summary), "far" (= attacker accept rate), "best_db" (largest attacker score),
    "resources", "errors", "attacker_notes" (per device: the harness's "prepare_oracle_shots"
    and "isolation", and under "module_notes" what the module reported about itself, which is
    untrusted), "seconds".
    """
    scenario = scenario or Scenario()
    if secret is None:
        secret = os.urandom(16)
    spec = AttackerSpec(
        name="module",
        module_path=str(path),
        oracle_budget=int(oracle_budget),
        respond_budget=int(respond_budget),
        n_eavesdropped=int(n_eavesdropped),
        timeout_s=float(timeout_s),
    )
    trials = run_trials(
        scenario,
        [spec],
        n_devices=n_devices,
        n_challenges=n_challenges,
        n_resamples=n_resamples,
        seed=seed,
        secret=secret,
        workers=workers,
    )
    summary = trials.summary()
    scores = [s for s in trials.scores("module") if not math.isnan(s)]
    return {
        "path": str(path),
        "scenario": asdict(scenario),
        "design": {"devices": n_devices, "challenges": n_challenges, "resamples": n_resamples},
        "attacker": summary.get("module"),
        "honest": summary.get(HONEST),
        "far": trials.accept_rate("module"),
        "best_db": max(scores) if scores else None,
        "resources": {
            "oracle_budget": int(oracle_budget),
            "respond_budget": int(respond_budget),
            "n_eavesdropped": int(n_eavesdropped),
        },
        "errors": sorted({r.error for r in trials.select("module") if r.error})[:10],
        "attacker_notes": trials.attacker_notes.get("module", {}),
        "seconds": trials.seconds,
    }


__all__ = [
    "ERROR",
    "HONEST",
    "REFUSED",
    "T0",
    "UNAVAILABLE",
    "AttackerSpec",
    "Judge",
    "MeteredOracle",
    "Outcome",
    "Scenario",
    "SubprocessAttacker",
    "TrialRecord",
    "TrialSet",
    "bounded_notes",
    "decode_circuit",
    "default_payload",
    "device_name",
    "device_seed",
    "encode_circuit",
    "enroll_device",
    "harden_this_process",
    "make_challenge",
    "process_pool",
    "run_trials",
    "score_attacker_module",
]
