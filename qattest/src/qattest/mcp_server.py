"""MCP server for qattest: enroll devices, issue challenges, submit them, verify the answers.

Run with `qattest-mcp` (stdio transport). Logging goes to stderr; stdout carries the protocol.

The tools are plain synchronous functions on top of `qattest.protocol.Verifier`. The CLI
(`qattest.cli`) calls the same functions, so both front ends behave identically. Only the wording
differs: messages name MCP tools and their arguments when the functions serve the MCP server, and
`qattest` commands and flags when the CLI calls them (`configure(front="cli")`, see `WORDS`).

Rules the tools follow
----------------------
* Provider by backend name: `sim:` / `stock:` / `ideal:` -> `SimProvider` (software, free),
  anything else -> `IBMProvider` (hardware, spends QPU time).
* Nothing is sent to an IBM backend without `confirm=True`. Without it a tool returns the plan
  (number of circuits, shots, estimated QPU seconds) and submits nothing.
* No tool takes a token. IBM credentials are read by qiskit-ibm-runtime from the saved account or
  from `QISKIT_IBM_TOKEN` / `QISKIT_IBM_INSTANCE`.
* No tool waits on a hardware queue. Tools that depend on a job report its current status and are
  called again later.
* No tool imports or executes a module chosen by the caller.

Files
-----
State lives in the qattest home (`QATTEST_HOME`, default `~/.qattest`): the verifier key, signed
fingerprints, issued challenges and the attempt log (see `qattest.registry`). The tools add a
`work/` directory:

    work/circuits/<challenge_id>.qpy        circuits of a challenge, in submission order
    work/jobs/<challenge_id>.json           job submitted for a challenge
    work/jobs/<challenge_id>.claim          written before a submission starts; left behind only if it was interrupted
    work/locks/*.lock                       lock files (flock) that serialize submissions per challenge / enrollment
    work/transcripts/<challenge_id>.json    results that were judged (or, for simulated jobs, fetched at submit)
    work/certificates/<challenge_id>.json   signed certificate
    work/enrollments/<key>.json             IBM enrollment whose jobs are submitted but not yet fitted

Environment
-----------
`QATTEST_HOME`, `QATTEST_SIM_SEED` (shot-noise seed of simulated devices; random per process if
unset; simulated job ids carry a random per-process part either way), `QATTEST_EXPECTED_DB_SIMS` (simulations behind `expected_db` of a challenge, default 4),
`QATTEST_ATTESTABILITY_SIMS` (simulations behind `attestability_db` of an enrollment, default 8),
`QATTEST_MAX_QPU_SECONDS` (refuse IBM submissions with a larger estimate),
`QATTEST_SUITE_BUDGET_S` (shorter time limit for `run_adversary_suite`; at most 60).
"""
from __future__ import annotations

import fcntl
import hashlib
import importlib.util
import inspect
import io
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, StrictBool, ValidationError

from . import certificate as _certificate
from . import challenge as _challenge
from . import cost as _cost
from . import enroll as _enroll
from .binding import build_challenge
from .canonical import circuit_hash, sha256_hex
from .keys import KEY_FILENAME, ensure_dir, resolve_home
from .protocol import (
    DEFAULT_EXPECTED_DB_SIMS,
    DEFAULT_SHOTS,
    PROVIDER_KEY,
    JobNotDone,
    SubmittedNotLogged,
    Verifier,
)
from .providers.base import ResultUnavailable
from .registry import NotFoundError, RegistryError
from .types import (
    BindingLevel,
    Certificate,
    Challenge,
    CircuitResult,
    Fingerprint,
    JobHandle,
    PublicCalibration,
    Transcript,
)

log = logging.getLogger("qattest.mcp")

SIM_PREFIXES = ("sim:", "stock:", "ideal:")
MAX_SHOTS = 100_000
MAX_CIRCUITS_PER_JOB = 300  # same chunking as `enroll.run_enrollment`
SUITE_BUDGET_S = 60.0  # the adversary suite process is stopped after this long (QATTEST_SUITE_BUDGET_S shortens it)
SUITE_PLAN_SHARE = 0.9  # share of the budget within which the suite may still start another attacker
_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_PROFILE_RE = re.compile(r"[a-z0-9_-]{1,32}")
_PUBKEY_RE = re.compile(r"[0-9a-f]{64}")

# An answer recorded by `answer_with_device` (CLI: `submit --answer-with`) is marked in two places
# that the certificate signature covers: its job id starts with EVAL_JOB_PREFIX (the job id is a
# field of the certificate body), and the transcript's job_metadata names the device that really
# answered under EVAL_KEY (the transcript hash is a field of the certificate body).
EVAL_JOB_PREFIX = "sim-evaluation-substitute-"
EVAL_KEY = "evaluation_answered_by"
EVAL_SUBMIT_EVENT = "evaluation_submit"  # attempt-log event written by `answer_with_device`
EVAL_NOTE_KEY = "evaluation_note"

# How messages refer to the operations of the front end in use: MCP tool names and arguments, or
# `qattest` commands and flags.
WORDS: dict[str, dict[str, str]] = {
    "mcp": {
        "submit_next": "submit_challenge(challenge_id)",
        "submit_confirm": "Call submit_challenge again with confirm=True to submit",
        "submit": "submit_challenge",
        "verify_next": "verify_result(challenge_id)",
        "verify_again": "call verify_result again",
        "verify": "verify_result",
        "status": "job_status",
        "enroll_again": "Call enroll_device again",
        "enroll_confirm": "Call enroll_device again with confirm=True to submit",
        "enrollments": "list_enrollments",
        "challenge": "create_challenge",
        "include_ibm": "pass include_ibm=True to list them",
        "by_challenge": "pass challenge_id instead of job_id",
        "job_id": "job_id",
        "counts": "counts_path",
        "payload": "payload_qasm3 or payload_qpy_path",
        "payload_qasm3": "payload_qasm3",
        "payload_qpy": "payload_qpy_path",
        "trusted_pubkey": "trusted_pubkey",
        "transcript": "transcript_path",
        "fingerprint": "fingerprint_path",
        "answer_with": "answer_with_device",
        "this": "This tool",
        "no_token": "No qattest tool takes a token.",
        "confirm": "confirm=True",
        "confirm_adds": "confirm=True submits and spends QPU time",
    },
    "cli": {
        "submit_next": "`qattest submit CHALLENGE_ID`",
        "submit_confirm": "Run `qattest submit CHALLENGE_ID --confirm` to submit",
        "submit": "`qattest submit`",
        "verify_next": "`qattest verify CHALLENGE_ID`",
        "verify_again": "run `qattest verify` again",
        "verify": "`qattest verify`",
        "status": "`qattest status`",
        "enroll_again": "Run `qattest enroll` again",
        "enroll_confirm": "Run the same `qattest enroll` command with --confirm added to submit",
        "enrollments": "`qattest enrollments`",
        "challenge": "`qattest challenge`",
        "include_ibm": "add --ibm to list them",
        "by_challenge": "use --challenge-id instead of --job-id",
        "job_id": "--job-id",
        "counts": "--counts",
        "payload": "--payload-qasm3 or --payload-qpy",
        "payload_qasm3": "the --payload-qasm3 file",
        "payload_qpy": "the --payload-qpy file",
        "trusted_pubkey": "--trusted-pubkey HEX",
        "transcript": "--transcript FILE",
        "fingerprint": "--fingerprint FILE",
        "answer_with": "--answer-with",
        "this": "This command",
        "no_token": "No qattest command takes a token.",
        "confirm": "--confirm",
        "confirm_adds": "adding --confirm submits and spends QPU time",
    },
}

INSTRUCTIONS = """\
qattest gathers statistical evidence that a quantum job ran on one specific, previously enrolled device.

Typical flow:
1. list_devices -> pick a backend. Names starting with sim: / stock: / ideal: are software
   simulations (free, instant). Every other name is an IBM Quantum backend (costs QPU time).
2. enroll_device(backend, profile="quick") -> enrollment_id. For IBM backends the first call returns
   a plan; repeat with confirm=True to submit, then call it again later until status is "enrolled".
   On IBM hardware prefer profile="wide". While the result says needs_calibration, run one challenge on the same
   device and judge it with verify_result(challenge_id, calibrate=True). That one answer sets
   the enrollment's noise allowance for the probe families it carries (Ramsey for the paired
   profile). It is allowed once, within 30 minutes of enrolling. Later challenges are the
   real attestations.
3. create_challenge(enrollment_id) -> challenge_id and a QPY file with the circuits.
4. submit_challenge(challenge_id) -> job_id (IBM: plan first, then confirm=True).
5. verify_result(challenge_id) -> verdict ACCEPT / REJECT / INCONCLUSIVE / STALE and a signed
   certificate. If the job is still queued the tool says so; call it again later.
6. verify_certificate(path) re-checks a certificate file. Its `authentic` says the file is genuine;
   the certificate's `verdict` is a separate field and can be REJECT in an authentic certificate.

What a verdict means: ACCEPT says the probe responses are at least accept_db decibans more probable
under the enrolled fingerprint than under each listed alternative. It is not a proof, and a
certificate whose provider is "simulated" says nothing about physical hardware. Always read the
`limitations` list of a result before reporting it.

What to tell a user about a result on real hardware:
* Without payload binding the evidence is about which device answered the probe circuits of one
  job. It says nothing about any other job.
* The margins over `population` and `other:<id>` are what separates one device from another. The
  margins over `public` and `ideal` are always large on hardware and only show that the responder
  is not a simulator built from the published calibration.
* An enrollment is short-lived. IBM Heron backends were recalibrated every 1 to 3 hours when this
  was measured, and each recalibration resets part of the fingerprint. After one, only ZZ counts.
* `expected_db` and `attestability_db` are simulated from the fingerprint. They are not measurements.
* How strong the identity claim can be depends on the device. ibm_fez pairs differ in ZZ far more
  than the measurement noise. ibm_marrakesh pairs barely do.

Credentials are never passed through tools. A challenge is single-use: once verify_result has
judged it (whatever the verdict), a new challenge is needed.
"""


# ------------------------------------------------------------------------------------------------
# Result models
# ------------------------------------------------------------------------------------------------


class _Out(BaseModel):
    pass


class DeviceEntry(_Out):
    name: str
    provider: str  # "simulated" | "ibm"
    num_qubits: int
    simulated: bool
    description: str = ""


class DeviceList(_Out):
    devices: list[DeviceEntry]
    ibm_listed: bool  # True if the IBM account was queried successfully
    notes: list[str] = []


class Plan(_Out):
    """What a submission would send. Nothing has been submitted when a tool returns only this."""

    backend: str
    jobs: int
    circuits: int
    shots: int  # per circuit
    est_qpu_seconds: float  # `cost.estimate_cost_for_circuits` per job, summed; includes the per-job overhead
    billed: bool = True  # False for simulated devices: the figure is what the circuits would take on hardware
    note: str = ""


class CostReport(_Out):
    kind: str  # "enrollment" | "attestation"
    simulated: bool
    plan: Plan
    message: str = ""


class JobState(_Out):
    job_id: str
    status: str  # QUEUED | RUNNING | DONE | ERROR | CANCELLED | UNKNOWN


class EnrollResult(_Out):
    status: str  # "enrolled" | "plan" | "submitted" | "pending" | "busy" | "failed"
    backend: str
    profile: str
    simulated: bool
    message: str
    plan: Plan | None = None
    jobs: list[JobState] = []
    enrollment_id: str | None = None
    provider: str | None = None
    patches: int | None = None
    parameters: int | None = None
    shots_total: int | None = None
    attestability_db: float | None = None
    fingerprint_path: str | None = None
    fingerprint_sha256: str | None = None  # hash of the fingerprint body, as written into certificates
    needs_calibration: bool | None = None  # True: hardware enrollment that has not had its calibrating run yet


class EnrollmentSummary(_Out):
    enrollment_id: str
    backend: str
    provider: str
    created_at: float  # unix seconds
    age_s: float
    patches: int
    attestability_db: float
    calibration_stamp: str
    fingerprint_sha256: str
    needs_calibration: bool = False  # hardware enrollment without its calibrating run


class PendingEnrollment(_Out):
    backend: str
    profile: str
    shots: int
    job_ids: list[str]
    submitted_at: float


class EnrollmentList(_Out):
    enrollments: list[EnrollmentSummary]
    pending: list[PendingEnrollment] = []
    unreadable: list[str] = []  # ids whose file failed the signature check


class ChallengeResult(_Out):
    challenge_id: str
    enrollment_id: str
    backend: str
    provider: str
    binding: str
    shots: int
    circuits: int
    circuit_kinds: list[str]
    circuit_hashes: list[str]
    circuits_qpy_path: str
    circuits_qpy_sha256: str
    est_qpu_seconds: float  # same estimate as `plan.est_qpu_seconds` of the submit step (per-job overhead included)
    est_qpu_seconds_note: str = ""
    est_shot_seconds: float = 0.0  # stored in the challenge: shots x per-shot time of the circuits, no per-job overhead
    expected_db: float
    stale: bool
    issued_at: float
    expires_at: float
    message: str
    profile: str = "default"
    recalibrated_since_enrollment: bool | None = None  # None: the current calibration could not be read
    calibration_pending: bool = False  # True: the enrollment still needs verify_result(calibrate=True)


class SubmitResult(_Out):
    status: str  # "submitted" | "plan"
    submitted: bool
    challenge_id: str
    backend: str
    simulated: bool
    plan: Plan
    job_id: str | None = None
    job_status: str | None = None
    provider: str | None = None
    # False: computed from local files; no IBM service object exists in this process. True for a
    # simulated job means the in-process simulator ran it; no network is involved.
    contacted_provider: bool
    message: str


class JobStatus(_Out):
    job_id: str
    status: str
    backend: str
    provider: str
    challenge_id: str | None = None
    message: str = ""


class VerifyResult(_Out):
    status: str  # "verified" | "pending"
    challenge_id: str
    message: str
    job_id: str | None = None
    job_status: str | None = None
    verdict: str | None = None
    min_db: float | None = None
    identity_db: dict[str, float] = {}
    binding_db: float | None = None
    gof_pvalue: float | None = None
    accept_db: float | None = None
    reject_db: float | None = None
    provider: str | None = None
    simulated: bool | None = None
    results_fetched_by_verifier: bool | None = None  # by this call; see results_source
    # "fetched_from_provider": read from the provider's job by this call.
    # "stored_at_submit": fetched from the simulated provider when the job was submitted and read
    #     back from this home now (simulated jobs exist only in the process that ran them).
    # "supplied_file": a results file named by the caller.
    # "evaluation_substitute": answered by another simulated device on purpose (answer_with_device).
    results_source: str | None = None
    evaluation_answered_by: str | None = None  # set for an evaluation run; such a run is not an attestation
    provider_assumed: bool | None = None  # True: supplied results named no provider; the enrollment's was assumed
    limitations: list[str] = []
    notes: list[str] = []  # explanations of terms used in `limitations`
    certificate_path: str | None = None
    certificate_sha256: str | None = None  # SHA-256 of the certificate file's bytes
    transcript_path: str | None = None
    transcript_file_sha256: str | None = None  # SHA-256 of the transcript file's bytes
    # SHA-256 of the canonical transcript: the value of `transcript_sha256` inside the certificate
    transcript_canonical_sha256: str | None = None


class CheckOut(_Out):
    name: str
    status: str  # "pass" | "fail" | "skipped"
    detail: str = ""


class CertificateCheck(_Out):
    # `authentic` is about the file: signed by the trusted key and no check failed (skipped checks
    # do not count). `verdict` is what the certificate says. `accepted` combines them: authentic,
    # verdict ACCEPT and not an evaluation run. A REJECT certificate can be authentic.
    authentic: bool
    accepted: bool
    fully_verified: bool  # authentic and nothing skipped
    checks: list[CheckOut]
    failed: list[str]
    skipped: list[str]
    message: str
    verdict: str | None = None
    evaluation_answered_by: str | None = None  # set when the certified answer came from a substitute device
    provider: str | None = None
    backend_claim: str | None = None
    enrollment_id: str | None = None
    challenge_id: str | None = None
    min_db: float | None = None
    signer_pubkey: str | None = None
    trusted_pubkey: str | None = None
    certificate_sha256: str | None = None


class SuiteResult(_Out):
    available: bool  # qattest.adversary is installed
    completed: bool
    profile: str
    elapsed_s: float
    timed_out: bool = False
    report: dict[str, Any] | None = None
    message: str = ""


# ------------------------------------------------------------------------------------------------
# Service: one qattest home, its verifier and its providers
# ------------------------------------------------------------------------------------------------


def is_simulated_name(backend: str) -> bool:
    """True for names served by `SimProvider` (prefix `sim:`, `stock:` or `ideal:`)."""
    return backend.strip().startswith(SIM_PREFIXES)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    value = int(raw)
    if value < 0:
        raise ValueError(f"{name} must be >= 0")
    return value


def _accepts_keyword(fn: Any, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


class Service:
    """Verifier and providers of one qattest home. Providers are created on first use.

    `sim` and `ibm` replace the default providers; they exist for in-process tests and are not
    reachable through any tool.
    """

    def __init__(self, home: str | os.PathLike | None = None, *, sim: Any = None, ibm: Any = None, front: str = "mcp"):
        if front not in WORDS:
            raise ValueError(f"front must be one of {sorted(WORDS)}")
        self.home: Path = resolve_home(home)
        self.front = front
        self._sim = sim
        self._ibm = ibm
        self._verifier: Verifier | None = None
        self._lock = threading.RLock()

    # --- lazily created parts ----------------------------------------------------------------------
    @property
    def verifier(self) -> Verifier:
        with self._lock:
            if self._verifier is None:
                sims = _env_int("QATTEST_EXPECTED_DB_SIMS", DEFAULT_EXPECTED_DB_SIMS)
                self._verifier = Verifier(self.home, expected_db_sims=sims)
            return self._verifier

    @property
    def sim(self) -> Any:
        with self._lock:
            if self._sim is None:
                from .providers.sim import SimProvider

                raw = os.environ.get("QATTEST_SIM_SEED")
                seed = int(raw) if raw else int.from_bytes(os.urandom(4), "big")
                log.info("simulated devices use shot-noise seed %d", seed)
                self._sim = _ProcessSim(SimProvider(seed=seed), os.urandom(4).hex())
            return self._sim

    @property
    def ibm(self) -> Any:
        """The IBM provider object. Creating it contacts nothing; its first network call builds
        `QiskitRuntimeService()` from the saved account or the QISKIT_IBM_* environment."""
        with self._lock:
            if self._ibm is None:
                from .providers.ibm import IBMProvider

                raw = os.environ.get("QATTEST_MAX_QPU_SECONDS")
                self._ibm = IBMProvider(max_qpu_seconds=float(raw) if raw else None)
            return self._ibm

    def ibm_service_constructed(self) -> bool:
        """True once an IBM service object exists in this process (i.e. the network was used)."""
        with self._lock:
            return self._ibm is not None and getattr(self._ibm, "_service", None) is not None

    def provider_for(self, backend: str) -> Any:
        return self.sim if is_simulated_name(backend) else self.ibm

    def has_key(self) -> bool:
        """True if this home holds a verifier key. Read-only operations use this to avoid
        creating a key (and the home) as a side effect: `verifier` creates both on first use."""
        return (self.home / KEY_FILENAME).is_file()

    def existing(self, sub: str) -> Path:
        """`work/<sub>` without creating it (it may not exist)."""
        return self.home / "work" / sub

    # --- work directory ----------------------------------------------------------------------------
    def work(self, sub: str) -> Path:
        return ensure_dir(ensure_dir(self.home / "work") / sub)

    def circuits_path(self, challenge_id: str) -> Path:
        return self.work("circuits") / f"{_safe_id(challenge_id)}.qpy"

    def job_path(self, challenge_id: str) -> Path:
        return self.work("jobs") / f"{_safe_id(challenge_id)}.json"

    def transcript_path(self, challenge_id: str) -> Path:
        return self.work("transcripts") / f"{_safe_id(challenge_id)}.json"

    def certificate_path(self, challenge_id: str) -> Path:
        return self.work("certificates") / f"{_safe_id(challenge_id)}.json"

    def claim_path(self, challenge_id: str) -> Path:
        return self.work("jobs") / f"{_safe_id(challenge_id)}.claim"

    def pending_path(self, backend: str, profile: str, shots: int) -> Path:
        key = hashlib.sha256(json.dumps([backend, profile, shots]).encode()).hexdigest()[:24]
        return self.work("enrollments") / f"{key}.json"

    def lock_path(self, kind: str, key: str) -> Path:
        return self.work("locks") / f"{kind}-{_safe_id(key)}.lock"


_SERVICE: Service | None = None
_SERVICE_LOCK = threading.Lock()


def configure(
    home: str | os.PathLike | None = None, *, sim: Any = None, ibm: Any = None, front: str = "mcp"
) -> Service:
    """Replace the process-wide service (used by the CLI for `--home` and by tests).

    `front` selects the wording of messages: "mcp" (tool names and arguments) or "cli"
    (`qattest` commands and flags).
    """
    global _SERVICE
    with _SERVICE_LOCK:
        _SERVICE = Service(home, sim=sim, ibm=ibm, front=front)
        return _SERVICE


def service() -> Service:
    global _SERVICE
    with _SERVICE_LOCK:
        if _SERVICE is None:
            _SERVICE = Service()
        return _SERVICE


def _w(key: str) -> str:
    """The wording of `key` for the front end in use (see `WORDS`)."""
    return WORDS[service().front][key]


class _ProcessSim:
    """The simulated provider of one process, with job ids that do not repeat between processes.

    `SimProvider` numbers its jobs "sim-000001", ... per instance. The CLI runs one process per
    command, so every challenge of a home would get the same job id. This wrapper inserts a token
    drawn at random per process: "sim-<token>-000001". Everything else goes to the wrapped provider.
    """

    provider_name = "simulated"

    def __init__(self, inner: Any, token: str):
        self._inner = inner
        self._prefix = f"sim-{token}-"

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def _inner_id(self, job_id: str) -> str:
        if not job_id.startswith(self._prefix):
            raise KeyError(f"unknown job id {job_id!r}")
        return "sim-" + job_id[len(self._prefix) :]

    def submit(
        self, backend: str, circuits: Sequence[Any], shots: int, *, tags: Sequence[str] = (), confirm: bool = False
    ) -> JobHandle:
        handle = self._inner.submit(backend, circuits, shots, tags=tags, confirm=confirm)
        return handle.model_copy(update={"job_id": self._prefix + handle.job_id.removeprefix("sim-")})

    def status(self, job_id: str) -> JobHandle:
        return self._inner.status(self._inner_id(job_id)).model_copy(update={"job_id": job_id})

    def result(self, job_id: str) -> list[CircuitResult]:
        return self._inner.result(self._inner_id(job_id))

    def job_metadata(self, job_id: str) -> dict[str, Any]:
        return self._inner.job_metadata(self._inner_id(job_id))


# ------------------------------------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------------------------------------


def _safe_id(value: str) -> str:
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise ValueError(f"not a valid id: {value!r}")
    return value


def _scrub(text: str) -> str:
    """Remove the IBM token from a message, should a library ever echo it."""
    for name in ("QISKIT_IBM_TOKEN", "IBMQ_TOKEN"):
        secret = os.environ.get(name)
        if secret and len(secret) >= 8:
            text = text.replace(secret, "***")
    return text


def _validation_text(exc: ValidationError, limit: int = 5) -> str:
    """Where and why data failed validation, without echoing the data itself (it may come from
    any file the caller named)."""
    errors = exc.errors(include_input=False, include_url=False, include_context=False)
    parts = [f"{'.'.join(str(x) for x in e['loc']) or '<root>'}: {e['type']}" for e in errors[:limit]]
    more = f" (+{len(errors) - limit} more)" if len(errors) > limit else ""
    return f"{len(errors)} validation error(s) for {exc.title}: " + "; ".join(parts) + more


def plain_error(exc: BaseException) -> str:
    """One plain sentence for an exception: its message, without the Python class name."""
    if isinstance(exc, KeyError) and exc.args:
        text = str(exc.args[0])
    elif isinstance(exc, OSError) and exc.strerror:
        text = exc.strerror + (f": {exc.filename}" if exc.filename else "")
    else:
        text = str(exc)
    text = text.strip().strip('"').strip()
    return text or "the operation failed and gave no further detail"


def _is_missing_account(exc: BaseException | None) -> bool:
    """True if `exc`, or an exception it was raised from, is qiskit-ibm-runtime finding no account."""
    seen = 0
    while exc is not None and seen < 8:
        if type(exc).__name__ == "AccountNotFoundError":
            return True
        exc, seen = exc.__cause__ or exc.__context__, seen + 1
    return False


def credentials_help() -> str:
    """What to do when no IBM Quantum account is found."""
    return (
        "No IBM Quantum account was found, so nothing was sent to IBM. Supply credentials in your own shell, "
        "outside qattest, in one of two ways: (1) save an account once with qiskit-ibm-runtime, in Python: "
        "from qiskit_ibm_runtime import QiskitRuntimeService; "
        'QiskitRuntimeService.save_account(channel="ibm_quantum_platform", token="<your API key>", '
        'instance="<your instance CRN>"); or (2) set the environment variables QISKIT_IBM_TOKEN and '
        f"QISKIT_IBM_INSTANCE for the process that runs qattest. {_w('no_token')} "
        "An account is needed even to see the plan or the cost of enrolling an IBM backend: the plan is "
        "computed from the backend's timing, which is read from IBM (that read spends no QPU time)."
    )


@contextmanager
def _errors() -> Iterator[None]:
    """Turn every failure of a tool body into a `ToolError` whose message is a plain sentence the
    caller can act on (no Python class names)."""
    try:
        yield
    except ToolError:
        raise
    except ValidationError as exc:
        raise ToolError(f"invalid data: {_validation_text(exc)}") from exc
    except Exception as exc:
        if _is_missing_account(exc):
            raise ToolError(credentials_help()) from exc
        text = _scrub(plain_error(exc))
        module = type(exc).__module__
        if isinstance(exc, (ValueError, LookupError, OSError)) or module.startswith("qattest."):
            raise ToolError(text) from exc
        log.debug("tool failed (%s)", type(exc).__name__, exc_info=True)
        if module.startswith(("qiskit_ibm_runtime", "requests", "urllib3")):
            raise ToolError(f"The IBM Quantum request failed: {text}") from exc
        raise ToolError(f"The operation failed: {text}") from exc


def _write_file(path: Path, data: bytes) -> str:
    """Write `data` to `path` through a temporary file; returns the SHA-256 of the bytes."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)
    return sha256_hex(data)


class Busy(Exception):
    """Another call (thread or process) holds the lock and the caller asked not to wait."""


@contextmanager
def _exclusive(path: Path, *, wait: bool = True, remove_if: Any = None) -> Iterator[None]:
    """Hold an exclusive `flock` on `path` for the duration of the block.

    The lock is per open file description, so it excludes other threads of this process (tools
    run in worker threads) as well as other processes using the same qattest home (the CLI runs
    one process per command). It is released when the block ends or the process dies. With
    `wait=False` a held lock raises `Busy` instead of blocking.

    `remove_if`: a callable evaluated when the block ends (also after an exception), while the
    lock is still held; if it returns true the lock file is deleted. Because lock files can be
    deleted, a lock only counts if the locked file is still the one at `path`: a caller that
    locked a file which was deleted in the meantime opens the path again.
    """
    while True:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            os.close(fd)
            raise Busy(str(path)) from None
        except BaseException:
            os.close(fd)
            raise
        try:
            current = os.stat(path, follow_symlinks=False)
            held = os.fstat(fd)
            same = (current.st_ino, current.st_dev) == (held.st_ino, held.st_dev)
        except OSError:
            same = False
        if same:
            break
        os.close(fd)  # the file was deleted by the previous holder: lock the new one
    try:
        yield
    finally:
        try:
            if remove_if is not None and remove_if():
                path.unlink(missing_ok=True)
        finally:
            os.close(fd)  # closing releases the flock


def _file_sha256(path: Path) -> str:
    return sha256_hex(path.read_bytes())


def _check_shots(shots: int) -> int:
    if isinstance(shots, bool) or not isinstance(shots, int) or not 1 <= shots <= MAX_SHOTS:
        raise ValueError(f"shots must be an integer between 1 and {MAX_SHOTS}")
    return shots


def dump_qpy(circuits: Sequence[Any]) -> bytes:
    from qiskit import qpy

    buf = io.BytesIO()
    qpy.dump(list(circuits), buf)
    return buf.getvalue()


def load_qpy(path: str | os.PathLike) -> list:
    from qiskit import qpy

    with open(path, "rb") as fh:
        return list(qpy.load(fh))


def _widen(circuit: Any, num_qubits: int) -> Any:
    """Copy `circuit` onto `num_qubits` qubits, keeping qubit indices and classical registers."""
    from qiskit import QuantumCircuit

    if circuit.num_qubits == num_qubits:
        return circuit
    if circuit.num_qubits > num_qubits:
        raise ValueError(f"payload uses qubit index {circuit.num_qubits - 1}; the device has {num_qubits} qubits")
    wide = QuantumCircuit(num_qubits)
    for reg in circuit.cregs:
        wide.add_register(reg)
    loose = [c for c in circuit.clbits if c not in set(wide.clbits)]
    if loose:
        wide.add_bits(loose)
    index = {q: i for i, q in enumerate(circuit.qubits)}
    for inst in circuit.data:
        wide.append(inst.operation, [wide.qubits[index[q]] for q in inst.qubits], list(inst.clbits))
    return wide


def load_payload(payload_qasm3: str | None, payload_qpy_path: str | None, num_qubits: int) -> list | None:
    """Payload circuits from an OpenQASM 3 program or a QPY file (not both); None if neither.

    Circuits narrower than the device are widened without moving any qubit: index i stays
    physical qubit i. They are validated later by `binding.analyse_payload`.
    """
    if payload_qasm3 and payload_qpy_path:
        raise ValueError(f"give one payload, not both ({_w('payload')})")
    if payload_qasm3:
        from qiskit import qasm3

        try:
            circuits = [qasm3.loads(payload_qasm3)]
        except Exception as exc:
            raise ValueError(f"{_w('payload_qasm3')} could not be parsed as OpenQASM 3: {plain_error(exc)}") from exc
    elif payload_qpy_path:
        try:
            circuits = load_qpy(payload_qpy_path)
        except OSError:
            raise
        except Exception as exc:
            raise ValueError(f"{_w('payload_qpy')} is not a readable QPY file: {plain_error(exc)}") from exc
        if not circuits:
            raise ValueError(f"{_w('payload_qpy')} holds no circuit")
    else:
        return None
    return [_widen(c, num_qubits) for c in circuits]


def _chunks(items: Sequence[Any], size: int) -> list[list[Any]]:
    return [list(items[i : i + size]) for i in range(0, len(items), size)]


SIMULATED_PLAN_NOTE = (
    "Simulated device: nothing is billed and no QPU time is used; est_qpu_seconds is what the same "
    "circuits would take on hardware."
)


def _plan_for(backend: str, chunks: Sequence[Sequence[Any]], shots: int, public: PublicCalibration) -> Plan:
    """Cost of sending each chunk as one job, from the circuits and the public timing.

    For a simulated device (by name) the plan says that nothing is billed.
    """
    estimates = [_cost.estimate_cost_for_circuits(chunk, shots, public.timing) for chunk in chunks]
    simulated = is_simulated_name(backend)
    note = "; ".join(e.note for e in estimates[:1]) + (f" (first of {len(estimates)} jobs)" if len(estimates) > 1 else "")
    return Plan(
        backend=backend,
        jobs=len(estimates),
        circuits=sum(e.circuits for e in estimates),
        shots=shots,
        est_qpu_seconds=float(sum(e.qpu_seconds for e in estimates)),
        billed=not simulated,
        note=note + (". " + SIMULATED_PLAN_NOTE if simulated else ""),
    )


def _fingerprint_or_error(svc: Service, enrollment_id: str) -> Fingerprint:
    eid = _safe_id(enrollment_id)
    try:
        return svc.verifier.fingerprint(eid)
    except NotFoundError:
        raise LookupError(f"no enrollment with id {eid!r} in {svc.home}; {_w('enrollments')} lists the ids") from None


def _challenge_or_error(svc: Service, challenge_id: str) -> Challenge:
    cid = _safe_id(challenge_id)
    try:
        return svc.verifier.registry.load_challenge(cid)
    except NotFoundError:
        raise LookupError(
            f"no challenge with id {cid!r} in {svc.home}; a challenge id is returned by {_w('challenge')}"
        ) from None


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text())


def _job_record(svc: Service, challenge_id: str) -> dict | None:
    path = svc.job_path(challenge_id)
    return _load_json(path) if path.is_file() else None


def _find_job_record(svc: Service, job_id: str) -> dict | None:
    """The stored job record with this job id, or None.

    Job records are stored per challenge. Simulated job ids issued by this module carry a random
    per-process token, so they do not repeat within a home. Homes written by earlier versions
    (and providers injected by tests) can hold the same id ("sim-000001") for several challenges.
    Raises ValueError when several records match; the caller then has to name the challenge.
    """
    found = []
    for path in sorted(svc.existing("jobs").glob("*.json")):
        try:
            record = _load_json(path)
        except (OSError, ValueError):
            continue
        if isinstance(record, dict) and record.get("job_id") == job_id:
            found.append(record)
    if len(found) > 1:
        raise ValueError(
            f"{len(found)} challenges have a job with id {job_id!r} (job ids of simulated jobs recorded by "
            f"earlier versions repeat between processes); {_w('by_challenge')}"
        )
    return found[0] if found else None


def _status_or_unknown(provider: Any, job_id: str) -> JobHandle | None:
    """Current job handle, or None if a simulated provider does not know the id (other process)."""
    try:
        return provider.status(job_id)
    except KeyError:
        return None


# ------------------------------------------------------------------------------------------------
# Tool bodies
# ------------------------------------------------------------------------------------------------


DEVICE_NAMES_NOTE = (
    "The simulated devices listed are examples. Any name of these forms can be used: "
    "sim:<fake_backend>#<seed> (a device with hidden parameters; <seed> is any integer and each seed is "
    "a different device, for example sim:fake_torino#1), stock:<fake_backend> (public noise model only) "
    "and ideal:<fake_backend> (noiseless). <fake_backend> is a qiskit-ibm-runtime fake backend such as "
    "fake_torino, fake_fez or fake_sherbrooke. Every other name is taken as an IBM Quantum backend "
    "(for example ibm_torino)."
)


def list_devices(include_ibm: bool = False) -> DeviceList:
    """List devices that can be enrolled and attested.

    Always lists the simulated devices (names starting with sim:, stock:, ideal:). They are
    software models: free, instant, and never evidence about real hardware. `sim:<fake_backend>#<seed>`
    is a device with hidden parameters (the stand-in for a real QPU); `stock:` and `ideal:` are the
    reference imitations an attestation should reject. The listed simulated devices are examples:
    any integer seed names a further device (`notes` gives the name forms).

    With include_ibm=True the IBM Quantum account is queried too (network call, needs saved
    credentials; costs no QPU time). If that fails the simulated devices are still returned and
    `notes` says why.
    """
    with _errors():
        svc = service()
        devices = [DeviceEntry(**d.model_dump()) for d in svc.sim.list_devices()]
        notes = [
            "Simulated devices are software models; results on them say nothing about physical hardware.",
            DEVICE_NAMES_NOTE,
        ]
        ibm_listed = False
        if include_ibm:
            try:
                devices += [DeviceEntry(**d.model_dump()) for d in svc.ibm.list_devices()]
                ibm_listed = True
            except Exception as exc:  # noqa: BLE001 - missing credentials, network, ...
                reason = credentials_help() if _is_missing_account(exc) else _scrub(plain_error(exc))
                notes.append(f"IBM Quantum devices could not be listed. {reason}")
        else:
            notes.append(f"IBM Quantum devices were not queried; {_w('include_ibm')}.")
        return DeviceList(devices=devices, ibm_listed=ibm_listed, notes=notes)


def _challenge_options(binding: str, payload: list | None) -> BindingLevel:
    level = BindingLevel(binding)
    if level == BindingLevel.NONE and payload:
        raise ValueError("a payload needs binding 'job', 'circuit' or 'correlated'")
    if level != BindingLevel.NONE and not payload:
        raise ValueError(f"binding {level.value!r} needs a payload ({_w('payload')})")
    return level


def estimate_cost(
    backend: str | None = None,
    profile: str = "quick",
    enrollment_id: str | None = None,
    shots: int | None = None,
) -> CostReport:
    """Estimate the QPU time of an enrollment or of one attestation. Submits nothing.

    Pass exactly one of:
    * backend (+ profile "quick" or "standard"): cost of enrolling that device. For an IBM backend
      this reads the public calibration over the network (no QPU time).
    * enrollment_id: cost of one default attestation (probe circuits only) of that enrollment;
      computed locally from the stored fingerprint.

    shots is per circuit (default 1024 for enrollment, 512 for attestation). The figure is an
    estimate from circuit durations and the repetition delay, not a billing quote; for simulated
    devices it is what the same circuits would cost on hardware.
    """
    with _errors():
        svc = service()
        if (backend is None) == (enrollment_id is None):
            raise ValueError("pass exactly one of backend (enrollment cost) or enrollment_id (attestation cost)")
        if backend is not None:
            n = _check_shots(_enroll.DEFAULT_SHOTS if shots is None else shots)
            if profile not in _enroll.PROFILES:
                raise ValueError(f"profile must be one of {list(_enroll.PROFILES)}")
            public = svc.provider_for(backend).public_calibration(backend)
            plan = _enroll.plan_enrollment(public, profile, shots=n)
            simulated = is_simulated_name(backend)
            return CostReport(
                kind="enrollment",
                simulated=simulated,
                plan=_plan_for(public.backend, _chunks(plan.circuits, MAX_CIRCUITS_PER_JOB), n, public),
                message=f"Enrollment profile {profile!r}: {len(plan.patches)} patches. Nothing was submitted."
                + (" Simulated device: nothing is billed." if simulated else ""),
            )
        fp = _fingerprint_or_error(svc, str(enrollment_id))
        n = _check_shots(DEFAULT_SHOTS if shots is None else shots)
        now = time.time()
        _, circuits = build_challenge(fp, nonce=os.urandom(32), issued_at=now, ttl=3600.0, shots=n)
        return CostReport(
            kind="attestation",
            simulated=fp.provider == "simulated",
            plan=_plan_for(fp.backend, [circuits], n, fp.public),
            message="Default attestation without payload; the circuits of a real challenge differ in detail. "
            "Nothing was submitted."
            + (" Simulated device: nothing is billed." if is_simulated_name(fp.backend) else ""),
        )


class _ReplayProvider:
    """Lets `enroll.run_enrollment` fit jobs that were submitted in an earlier call.

    `submit` hands out the recorded job ids instead of submitting (after checking that the
    circuits are the recorded ones); `status` and `result` go to the real provider. The first
    `public_calibration` call returns the calibration stored at submission, later calls the
    current one, so the enrollment's own "stamp changed" check compares the two.
    """

    def __init__(self, inner: Any, first: PublicCalibration, jobs: list[dict], provider_name: str):
        self._inner = inner
        self._first: PublicCalibration | None = first
        self._jobs = list(jobs)
        self._next = 0
        self.provider_name = provider_name

    def list_devices(self):
        return self._inner.list_devices()

    def public_calibration(self, backend: str) -> PublicCalibration:
        if self._first is not None:
            first, self._first = self._first, None
            self._submitted = first
            return first
        current = self._inner.public_calibration(backend)
        submitted = getattr(self, "_submitted", None)
        if submitted is not None and current.stamp != submitted.stamp and self._ran_before(current.stamp):
            # Recalibrated after every job had finished: the jobs ran under the calibration of the
            # submission, which is what the enrollment's stamp check is about.
            return current.model_copy(update={"stamp": submitted.stamp})
        return current

    def _ran_before(self, stamp: str) -> bool:
        """True if the provider reports a finish time for every job and all of them precede `stamp`
        (UTC "YYYY-MM-DDTHH:MM:SSZ"). False when anything is missing or unreadable."""
        meta_fn = getattr(self._inner, "job_metadata", None)
        new_time = _parse_utc(stamp)
        if meta_fn is None or new_time is None or not self._jobs:
            return False
        for record in self._jobs:
            try:
                finished = ((meta_fn(record["job_id"]).get("metrics") or {}).get("timestamps") or {}).get("finished")
            except Exception:  # noqa: BLE001 - no metadata means no evidence
                return False
            done = _parse_utc(finished)
            if done is None or done >= new_time:
                return False
        return True

    def submit(self, backend: str, circuits: Sequence[Any], shots: int, *, tags: Sequence[str] = ()) -> JobHandle:
        if self._next >= len(self._jobs):
            raise _enroll.EnrollmentError("the enrollment plan has more jobs than were submitted")
        record = self._jobs[self._next]
        self._next += 1
        if [circuit_hash(c) for c in circuits] != record["circuit_hashes"]:
            raise _enroll.EnrollmentError("the enrollment plan no longer matches the submitted circuits")
        return JobHandle(job_id=record["job_id"], backend=backend, provider=self.provider_name, status="QUEUED")

    def status(self, job_id: str) -> JobHandle:
        return self._inner.status(job_id)

    def result(self, job_id: str) -> list[CircuitResult]:
        # The hashes recorded at submission are passed on: in a new process the provider has no
        # record of the job and would otherwise have to decode the circuits from the job inputs.
        hashes = next((j.get("circuit_hashes") for j in self._jobs if j["job_id"] == job_id), None)
        if hashes is not None and _accepts_keyword(self._inner.result, "circuit_hashes"):
            return self._inner.result(job_id, circuit_hashes=hashes)
        return self._inner.result(job_id)


CALIBRATION_NOTE = (
    " This enrollment has NOT had its calibrating run. On real hardware, run one challenge on this device "
    "right away (create_challenge, submit_challenge) and judge it with verify_result(challenge_id, "
    "calibrate=True) before any attestation. Without that step honest answers tend to fail the "
    "goodness-of-fit test."
)


def _needs_calibration(svc: Service, fp: Fingerprint) -> bool:
    """A hardware enrollment whose discrepancy still comes from the enrollment job alone."""
    return fp.provider != "simulated" and not svc.verifier.self_calibrated(fp.enrollment_id)


def _parse_utc(value: Any) -> float | None:
    """Unix time of an ISO-8601 timestamp (a trailing Z or an offset; naive means UTC), else None."""
    from datetime import datetime, timezone

    if not isinstance(value, str) or not value:
        return None
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t.timestamp()


def _caused_by(exc: BaseException, kind: type) -> bool:
    seen: BaseException | None = exc
    for _ in range(10):
        if seen is None:
            return False
        if isinstance(seen, kind):
            return True
        seen = seen.__cause__ or seen.__context__
    return False


def _enrolled(svc: Service, fp: Fingerprint, profile: str, message: str) -> EnrollResult:
    needs = _needs_calibration(svc, fp)
    if needs:
        message += CALIBRATION_NOTE
    return EnrollResult(
        needs_calibration=needs,
        status="enrolled",
        backend=fp.backend,
        profile=profile,
        simulated=fp.provider == "simulated",
        message=message,
        enrollment_id=fp.enrollment_id,
        provider=fp.provider,
        patches=len(fp.patches),
        parameters=len(fp.params),
        shots_total=fp.shots_total,
        attestability_db=fp.attestability_db,
        fingerprint_path=str(svc.verifier.registry.home / "fingerprints" / f"{fp.enrollment_id}.json"),
        fingerprint_sha256=_certificate.fingerprint_hash(fp),
    )


def _attestability_sims() -> int:
    return _env_int("QATTEST_ATTESTABILITY_SIMS", 8)


def _resume_enrollment(svc: Service, path: Path, pending: dict) -> EnrollResult:
    """Look at the jobs of a submitted enrollment once; fit and store it if they are all done."""
    backend, profile, shots = pending["backend"], pending["profile"], int(pending["shots"])
    planned = int(pending.get("planned_jobs", len(pending["jobs"])))
    if len(pending["jobs"]) < planned:
        # The submitting call died or failed part-way. The enrollment needs all of its jobs.
        path.replace(path.with_suffix(".failed"))
        ids = ", ".join(j["job_id"] for j in pending["jobs"]) or "none recorded"
        return EnrollResult(
            status="failed",
            backend=backend,
            profile=profile,
            simulated=False,
            jobs=[JobState(job_id=j["job_id"], status="UNKNOWN") for j in pending["jobs"]],
            message=f"The submission of this enrollment was interrupted after {len(pending['jobs'])} of {planned} "
            f"job(s) (job ids: {ids}); a job whose id was not recorded may still exist at the provider (tags "
            f"'qattest', 'enroll', '{profile}'). The pending enrollment was dropped; nothing new was submitted. "
            f"{_w('enroll_again')} to plan a new one.",
        )
    provider = svc.provider_for(backend)
    handles = [provider.status(j["job_id"]) for j in pending["jobs"]]
    jobs = [JobState(job_id=h.job_id, status=h.status) for h in handles]
    common = {"backend": backend, "profile": profile, "simulated": False, "jobs": jobs}
    bad = [j for j in jobs if j.status in ("ERROR", "CANCELLED")]
    if bad:
        path.replace(path.with_suffix(".failed"))
        return EnrollResult(
            status="failed",
            message=f"Enrollment job {bad[0].job_id} ended with status {bad[0].status}. The pending enrollment "
            f"was dropped. {_w('enroll_again')} to plan a new one.",
            **common,
        )
    if any(j.status != "DONE" for j in jobs):
        return EnrollResult(
            status="pending",
            message="Enrollment jobs are still queued or running. Nothing new was submitted. "
            f"{_w('enroll_again')} later with the same backend, profile and shots.",
            **common,
        )
    label = "ibm" if all(h.provider == "ibm" for h in handles) else "simulated"
    replay = _ReplayProvider(provider, PublicCalibration.model_validate(pending["public"]), pending["jobs"], label)
    try:
        fp = svc.verifier.enroll(
            replay,
            backend,
            profile,
            shots=shots,
            # `created_at` of the fingerprint: the jobs ran at some time after they were submitted,
            # so the submission time is the earliest possible measurement time. The age used for
            # drift is then never understated, however late this call comes.
            now=float(pending["submitted_at"]),
            poll_s=0.0,
            timeout_s=0.0,
            max_circuits_per_job=MAX_CIRCUITS_PER_JOB,
            attestability_sims=_attestability_sims(),
        )
    except _enroll.EnrollmentError as exc:
        if _caused_by(exc, ResultUnavailable):
            # The jobs ran and were paid for; only reading their results failed. Keep the pending
            # enrollment so that a later call (or a fixed version) can fit the same results.
            return EnrollResult(
                status="failed",
                message=f"The jobs finished but their results could not be read: {exc}. The pending enrollment "
                f"was kept and nothing new was submitted; {_w('enroll_again')} with the same backend, profile "
                "and shots to try reading the results again.",
                **common,
            )
        path.replace(path.with_suffix(".failed"))
        return EnrollResult(
            status="failed",
            message=f"The jobs finished but the enrollment could not be completed: {exc}. The pending enrollment "
            f"was dropped. {_w('enroll_again')} to plan a new one.",
            **common,
        )
    path.unlink()
    result = _enrolled(svc, fp, profile, "Enrollment jobs finished; the fingerprint was fitted, signed and stored.")
    result.jobs = jobs
    return result


def enroll_device(backend: str, profile: str = "quick", confirm: StrictBool = False, shots: int = 1024) -> EnrollResult:
    """Enroll a device: measure its fingerprint and store it signed. Returns an enrollment_id.

    profile: "quick" (about 12 patches of qubits; roughly 70 circuits), "wide" (one conflict-free
    set of about 36 patches on a 156-qubit device for about the same circuits and QPU time as
    "quick"; the better choice on hardware, where the fit screen drops up to half the patches)
    or "standard" (every usable
    patch; many more circuits and a much longer fit). shots is per circuit.

    Simulated backends (sim:/stock:/ideal:) are enrolled immediately; confirm is ignored because
    nothing is billed. Expect roughly half a minute for "quick" and several minutes for "standard".

    IBM backends spend QPU time and are enrolled in steps; call the tool again for each step:
    1. confirm=False (default): returns status "plan" with circuits, shots and estimated QPU
       seconds. Nothing is submitted and no QPU time is spent, but the plan needs the backend's
       current public calibration, so this step already signs in to IBM and reads it (network
       call; it fails without a saved account). Only the submit_challenge plan works offline.
    2. confirm=True: submits the jobs and returns status "submitted" with the job ids.
    3. Any later call with the same backend/profile/shots: reports the job states without waiting
       ("pending"), and once all jobs are done fits, signs and stores the fingerprint ("enrolled").
       confirm is ignored in this step; nothing is submitted twice. If the backend was
       recalibrated between submission and this call the enrollment fails ("failed") and has to
       be repeated, unless the provider reports that every job finished before the new
       calibration timestamp; do not leave finished jobs waiting. If finished jobs' results
       cannot be read, the pending enrollment is kept and a later call tries again. Before the
       first job is sent, every job is checked and the summed estimate is compared with
       QATTEST_MAX_QPU_SECONDS. The fingerprint's creation time is
       the time the jobs were submitted (the earliest time they can have run).

    Steps 2 and 3 run under a lock per backend/profile/shots. A call that arrives while another
    call (in this or another process) is submitting or fitting the same enrollment returns
    status "busy" at once and does nothing; call again later.
    """
    with _errors():
        svc = service()
        _check_shots(shots)
        if profile not in _enroll.PROFILES:
            raise ValueError(f"profile must be one of {list(_enroll.PROFILES)}")
        provider = svc.provider_for(backend)
        if is_simulated_name(backend):
            fp = svc.verifier.enroll(provider, backend, profile, shots=shots, attestability_sims=_attestability_sims())
            return _enrolled(
                svc,
                fp,
                profile,
                "Enrolled a SIMULATED device. Nothing was billed. Its fingerprint and every certificate based on "
                "it are about a software model, not about physical hardware.",
            )

        path = svc.pending_path(backend, profile, shots)
        try:
            # Not waiting: the holder may be fitting for a long time, and when it is done the
            # pending file is gone, so a waiting confirm=True call would submit a second enrollment.
            # The lock file is deleted again unless an enrollment is pending when the call ends,
            # so a call that only planned, failed or finished leaves nothing behind.
            with _exclusive(svc.lock_path("enroll", path.stem), wait=False, remove_if=lambda: not path.is_file()):
                return _enroll_hardware(svc, provider, path, backend, profile, shots, confirm)
        except Busy:
            return EnrollResult(
                status="busy",
                backend=backend,
                profile=profile,
                simulated=False,
                message="Another call is submitting or fitting this enrollment right now. Nothing was submitted by "
                f"this call. {_w('enroll_again')} later with the same backend, profile and shots "
                f"(or see {_w('enrollments')}).",
            )


def _enroll_hardware(
    svc: Service, provider: Any, path: Path, backend: str, profile: str, shots: int, confirm: bool
) -> EnrollResult:
    """One step of a hardware enrollment. The caller holds the enrollment lock."""
    if path.is_file():
        return _resume_enrollment(svc, path, _load_json(path))

    public = provider.public_calibration(backend)
    plan = _enroll.plan_enrollment(public, profile, shots=shots)
    chunks = _chunks(plan.circuits, MAX_CIRCUITS_PER_JOB)
    cost_plan = _plan_for(backend, chunks, shots, public)
    if confirm is not True:
        return EnrollResult(
            status="plan",
            backend=backend,
            profile=profile,
            simulated=False,
            plan=cost_plan,
            message=f"Nothing was submitted. Enrolling {backend} would run {cost_plan.circuits} circuits x "
            f"{shots} shots in {cost_plan.jobs} job(s), about {cost_plan.est_qpu_seconds:.0f} QPU seconds "
            f"(estimate). {_w('enroll_confirm')}.",
        )
    pending: dict[str, Any] = {
        "backend": backend,
        "profile": profile,
        "shots": shots,
        "submitted_at": time.time(),
        "planned_jobs": len(chunks),
        "public": public.model_dump(mode="json"),
        "jobs": [],
    }
    # Written before the first job and after every job: a later call finds this file, never
    # submits again, and reports an interrupted submission as such.
    # Every job is checked (ISA, readout, limits, the QPU-seconds cap on the sum) before the first
    # one is sent, so an enrollment cannot stop part-way on a check after QPU time was spent.
    if hasattr(provider, "precheck_jobs"):
        provider.precheck_jobs(backend, chunks, shots)
    _write_file(path, json.dumps(pending, indent=1).encode())
    for chunk in chunks:
        kwargs: dict[str, Any] = {"tags": ("qattest", "enroll", profile)}
        if _accepts_keyword(provider.submit, "confirm"):
            kwargs["confirm"] = True
        try:
            handle = provider.submit(backend, chunk, shots, **kwargs)
        except Exception:
            if not pending["jobs"]:
                path.unlink(missing_ok=True)  # nothing was accepted by the provider: no enrollment is pending
            raise
        pending["jobs"].append({"job_id": handle.job_id, "circuit_hashes": [circuit_hash(c) for c in chunk]})
        _write_file(path, json.dumps(pending, indent=1).encode())
    return EnrollResult(
        status="submitted",
        backend=backend,
        profile=profile,
        simulated=False,
        plan=cost_plan,
        jobs=[JobState(job_id=j["job_id"], status="QUEUED") for j in pending["jobs"]],
        message=f"Submitted {len(pending['jobs'])} enrollment job(s). {_w('this')} does not wait for the queue. "
        f"{_w('enroll_again')} later with the same backend, profile and shots to finish the enrollment.",
    )


def list_enrollments(backend: str | None = None) -> EnrollmentList:
    """List stored enrollments (signed device fingerprints) of this verifier, newest first.

    backend filters by exact device name. `age_s` matters: fingerprints go stale as devices drift
    and are recalibrated; create_challenge flags a challenge as stale if the enrollment is too
    old (or the shots too few) for an honest answer to reach ACCEPT.
    `pending` lists IBM enrollments whose jobs were submitted but not yet fitted (finish them by
    calling enroll_device again with the same arguments).
    """
    with _errors():
        svc = service()
        now = time.time()
        found: list[EnrollmentSummary] = []
        unreadable: list[str] = []
        # A home without a verifier key holds no enrollment of its own. Listing must not create
        # the key (the verifier would): fingerprint files found there are reported as unreadable.
        if svc.has_key():
            ids = svc.verifier.enrollments()
        else:
            ids = []
            unreadable = sorted(p.stem for p in (svc.home / "fingerprints").glob("*.json"))
        for eid in ids:
            try:
                fp = svc.verifier.fingerprint(eid)
            except (RegistryError, ValueError):  # missing, corrupt, wrongly signed, unusable home key
                unreadable.append(eid)
                continue
            if backend is not None and fp.backend != backend:
                continue
            found.append(
                EnrollmentSummary(
                    enrollment_id=fp.enrollment_id,
                    backend=fp.backend,
                    provider=fp.provider,
                    created_at=fp.created_at,
                    age_s=max(0.0, now - fp.created_at),
                    patches=len(fp.patches),
                    attestability_db=fp.attestability_db,
                    calibration_stamp=fp.calibration_stamp,
                    fingerprint_sha256=_certificate.fingerprint_hash(fp),
                    needs_calibration=_needs_calibration(svc, fp),
                )
            )
        found.sort(key=lambda e: (-e.created_at, e.enrollment_id))
        pending = []
        for path in sorted(svc.existing("enrollments").glob("*.json")):
            try:
                p = _load_json(path)
                item = PendingEnrollment(
                    backend=p["backend"],
                    profile=p["profile"],
                    shots=int(p["shots"]),
                    job_ids=[j["job_id"] for j in p["jobs"]],
                    submitted_at=float(p["submitted_at"]),
                )
            except (OSError, ValueError, KeyError, TypeError):
                continue
            if backend is None or item.backend == backend:
                pending.append(item)
        return EnrollmentList(enrollments=found, pending=pending, unreadable=unreadable)


def create_challenge(
    enrollment_id: str,
    binding: str = "none",
    payload_qasm3: str | None = None,
    payload_qpy_path: str | None = None,
    shots: int = 512,
    profile: str = "auto",
) -> ChallengeResult:
    """Issue a fresh single-use challenge for an enrollment and write its circuits to a QPY file.

    profile chooses the probes:
    * "paired": for every enrolled patch, one Ramsey delay at two phases, without and with one
      neighbour excited. It measures ZZ whatever the detuning is, so it still works after the
      backend has been recalibrated. Measured on ibm_fez on 2026-11-29: 5 of 5 honest runs accepted
      (3 before and 2 after a calibration stamp change) and 3 of 3 runs on other devices rejected.
    * "default": random Ramsey, amplify and readout probes on up to 10 patches. On stored ibm_fez
      data it rejected the honest device in half of the attestations made 3 hours after enrollment.
      In live runs 20 minutes after enrollment it accepted, but most of that evidence came from the
      readout probes, which measure how stale the published readout errors are, not which device
      answered.
    * "auto" (the default): "paired" without a payload, "default" with one.

    The probe circuits are derived from a new random nonce. Run them unchanged (no transpilation,
    no error mitigation) on the enrolled backend with `shots` shots each; submit_challenge does that.

    binding ties the attestation to a user payload:
    * "none": probe circuits only (no payload allowed).
    * "job": payload circuits and probe circuits interleaved in one job (weak: same job only).
    * "circuit": probes on spectator qubits inside each payload circuit.
    * "correlated": additionally a spectator coupled to a payload qubit, which yields `binding_db`.
    A payload is given either as payload_qasm3 (one OpenQASM 3 program) or payload_qpy_path (a QPY
    file with one or more circuits). Payload circuits must already be physical and native: hardware
    qubits ($n in QASM 3; qubit index = physical index), only sx, x, rz, cz, delay, barrier and
    measure, and measured at the end into a classical register not named "att".

    Returns the challenge id, the path and SHA-256 of the QPY file, `est_qpu_seconds`, and
    `expected_db`: the identity evidence an honest answer is expected to give with these shots at
    the enrollment's current age. `stale` is true if that is below the accept threshold: an honest
    answer will then most likely not reach ACCEPT, and any result other than ACCEPT is reported as
    STALE. The cause is an enrollment that is too old, too few shots, or both; `message` gives the
    age and the shots. Takes several seconds (the expectation is simulated from the fingerprint).
    The challenge expires after 24 hours.
    On IBM hardware `est_qpu_seconds` is shot time only (a 4-circuit job billed 3 seconds), and
    `expected_db` is a simulation, not a measurement. IBM Heron backends were recalibrated every
    1 to 3 hours when this was measured; `recalibrated_since_enrollment` says whether that has
    happened. The 24 hour expiry is a deadline for the answer and says nothing about how long an
    enrollment stays useful.
    """
    with _errors():
        svc = service()
        _check_shots(shots)
        fp = _fingerprint_or_error(svc, enrollment_id)
        payload = load_payload(payload_qasm3, payload_qpy_path, fp.num_qubits)
        level = _challenge_options(binding, payload)
        if profile == "auto":
            profile = _challenge.PAIRED_PROFILE if not payload else "default"
        if profile not in _challenge.FAMILY_WEIGHTS:
            raise ValueError(f"profile must be 'auto' or one of {sorted(_challenge.FAMILY_WEIGHTS)}")
        try:  # the current calibration tells whether the backend was recalibrated since enrollment
            public = svc.provider_for(fp.backend).public_calibration(fp.backend)
            recalibrated: bool | None = public.stamp != fp.calibration_stamp
        except Exception:  # noqa: BLE001 - informational; the challenge is still issued
            public, recalibrated = None, None
        challenge, circuits = svc.verifier.create_challenge(
            fp.enrollment_id, binding=level, payload=payload, shots=shots, profile=profile, public=public
        )
        path = svc.circuits_path(challenge.challenge_id)
        digest = _write_file(path, dump_qpy(circuits))
        simulated = is_simulated_name(challenge.backend)
        plan = _plan_for(challenge.backend, [circuits], challenge.shots, fp.public)
        message = (
            f"Challenge issued for {challenge.backend}. Next: {_w('submit_next')}"
            + (" (simulated device: nothing is billed)" if simulated else f" (returns a plan; {_w('confirm_adds')})")
            + f", then {_w('verify_next')}."
        )
        pending_cal = _needs_calibration(svc, fp)
        if pending_cal:
            message = (
                f"Challenge issued for {challenge.backend}. This enrollment has not had its calibrating run: if this "
                "challenge is answered by the enrolled device right now, judge it with verify_result(challenge_id, "
                "calibrate=True). That run calibrates the enrollment and is not an attestation. Next: "
                "submit_challenge(challenge_id) (returns a plan; confirm=True submits and spends QPU time)."
            )
            if recalibrated:
                message += (
                    " WARNING: the backend was already recalibrated since enrollment, so a calibrating run now "
                    "would absorb that change into the noise allowance. Enrolling again is the better choice."
                )
        if recalibrated and not pending_cal:
            message += (
                " The backend was recalibrated since enrollment: detuning and over-rotation no longer count, "
                "and the evidence comes from ZZ alone."
            )
        if challenge.stale:
            age_h = max(0.0, challenge.issued_at - fp.created_at) / 3600.0
            message += (
                f" WARNING: flagged stale: the expected evidence of an honest answer ({challenge.expected_db:.1f} dB "
                f"with {challenge.shots} shots per circuit, enrollment {age_h:.1f} h old) is below the accept "
                f"threshold of {svc.verifier.accept_db:g} dB, so an honest answer will most likely not reach ACCEPT. "
                "Too few shots and an old enrollment both cause this: issue a challenge with more shots "
                "(default 512), or enroll the device again if it was enrolled long ago."
            )
        return ChallengeResult(
            challenge_id=challenge.challenge_id,
            enrollment_id=challenge.enrollment_id,
            backend=challenge.backend,
            provider=fp.provider,
            binding=challenge.binding.value,
            shots=challenge.shots,
            circuits=len(challenge.circuits),
            circuit_kinds=[c.kind for c in challenge.circuits],
            circuit_hashes=[c.circuit_hash for c in challenge.circuits],
            circuits_qpy_path=str(path),
            circuits_qpy_sha256=digest,
            est_qpu_seconds=plan.est_qpu_seconds,
            est_qpu_seconds_note=plan.note,
            est_shot_seconds=challenge.est_qpu_seconds,
            expected_db=challenge.expected_db,
            stale=challenge.stale,
            issued_at=challenge.issued_at,
            expires_at=challenge.expires_at,
            message=message,
            profile=profile,
            recalibrated_since_enrollment=recalibrated,
            calibration_pending=pending_cal,
        )


def _challenge_circuits(svc: Service, challenge: Challenge) -> list:
    path = svc.circuits_path(challenge.challenge_id)
    if not path.is_file():
        raise FileNotFoundError(
            f"the circuits of challenge {challenge.challenge_id} are not in {path}; "
            f"they are written by {_w('challenge')} and cannot be rebuilt for payload-bound challenges"
        )
    circuits = load_qpy(path)
    if [circuit_hash(c) for c in circuits] != [c.circuit_hash for c in challenge.circuits]:
        raise ValueError(f"{path} does not hold the circuits of challenge {challenge.challenge_id} (hash mismatch)")
    return circuits


def _save_job(svc: Service, challenge: Challenge, handle: JobHandle, **extra: Any) -> None:
    record = {
        "challenge_id": challenge.challenge_id,
        "job_id": handle.job_id,
        "backend": challenge.backend,
        "provider": handle.provider,
        "submitted_at": time.time(),
        **extra,
    }
    _write_file(svc.job_path(challenge.challenge_id), json.dumps(record, indent=1).encode())


def _refuse_if_submitted(svc: Service, challenge: Challenge, *, locked: bool) -> None:
    """Raise if the challenge must not be submitted (again): job recorded, an interrupted
    submission, already verified, or expired.

    Conclusive only with `locked=True` (the caller holds the challenge lock). Without the lock a
    claim file is not looked at, because it may belong to a submission that is running right now.
    """
    cid = challenge.challenge_id
    existing = _job_record(svc, cid)
    if existing is not None:
        raise ValueError(
            f"challenge {cid} was already submitted as job {existing['job_id']}; "
            f"verify that job with {_w('verify_next')}, or issue a new challenge with {_w('challenge')}"
        )
    claim = svc.claim_path(cid)
    if locked and claim.is_file():
        raise ValueError(
            f"a submission of challenge {cid} was started earlier and did not record a job id (the process was "
            "interrupted). It may have reached the provider, so it is not repeated: look for a job tagged "
            f"'qattest', 'attest', '{cid[:16]}' in the provider's job list and give its id to {_w('verify')} "
            f"as {_w('job_id')}, or issue a new challenge with {_w('challenge')}"
        )
    if svc.verifier.registry.is_used(cid):
        raise ValueError(f"challenge {cid} was already verified; issue a new challenge with {_w('challenge')}")
    if time.time() > challenge.expires_at:
        raise ValueError(f"challenge {cid} has expired; issue a new challenge with {_w('challenge')}")


@contextmanager
def _submission(svc: Service, challenge: Challenge) -> Iterator[None]:
    """Everything between "may this challenge be submitted?" and "its job is recorded".

    Holds the per-challenge lock, so of several concurrent calls (threads or processes) one
    submits and the others then see its job record and are refused. A claim file is written
    before the block runs and removed afterwards, also when the block raises an ordinary
    exception (the submission failed; it may be tried again). If the process dies or is
    interrupted in between, the claim stays and later calls refuse instead of submitting a second time.
    """
    cid = challenge.challenge_id
    with _exclusive(svc.lock_path("challenge", cid)):
        _refuse_if_submitted(svc, challenge, locked=True)
        claim = svc.claim_path(cid)
        _write_file(claim, json.dumps({"challenge_id": cid, "started_at": time.time(), "pid": os.getpid()}).encode())
        try:
            yield
        except Exception:
            claim.unlink(missing_ok=True)  # the submission failed and recorded nothing: it may be retried
            raise
        claim.unlink(missing_ok=True)  # the job record now exists


def submit_challenge(challenge_id: str, confirm: StrictBool = False) -> SubmitResult:
    """Send the circuits of a challenge to the enrolled backend as one job. Does not wait for results.

    Simulated backends: the job runs immediately (nothing is billed; confirm is ignored).

    IBM backends: without confirm=True this returns status "plan" (circuits, shots, estimated QPU
    seconds), computed from local files only; nothing is submitted and the provider is not
    contacted. With confirm=True the job is submitted exactly as stored (no transpilation, twirling
    and dynamical decoupling off) and its job_id is returned.

    A challenge can be submitted once; if a job already exists for it, this tool refuses and names
    the job. The check, the submission and the job record happen under a per-challenge lock, so
    concurrent calls for one challenge submit one job: the others wait and are then refused. If
    the provider call fails nothing is recorded and the call can be repeated (a call that failed
    with a network timeout may still have reached the provider; check its job list first).
    Afterwards call verify_result(challenge_id); use job_status to see whether a hardware job has
    finished.
    """
    with _errors():
        svc = service()
        v = svc.verifier
        challenge = _challenge_or_error(svc, challenge_id)
        fp = v.fingerprint(challenge.enrollment_id)
        circuits = _challenge_circuits(svc, challenge)
        simulated = is_simulated_name(challenge.backend)
        plan = _plan_for(challenge.backend, [circuits], challenge.shots, fp.public)
        common: dict[str, Any] = {
            "challenge_id": challenge.challenge_id,
            "backend": challenge.backend,
            "simulated": simulated,
            "plan": plan,
        }
        _refuse_if_submitted(svc, challenge, locked=False)  # early answer; decided again under the lock
        if not simulated and confirm is not True:
            return SubmitResult(
                status="plan",
                submitted=False,
                contacted_provider=svc.ibm_service_constructed(),
                message=f"Nothing was submitted. Running this challenge on {challenge.backend} takes {plan.circuits} "
                f"circuits x {plan.shots} shots, about {plan.est_qpu_seconds:.1f} QPU seconds (estimate). "
                f"{_w('submit_confirm')}.",
                **common,
            )
        with _submission(svc, challenge):
            provider = svc.provider_for(challenge.backend)
            try:
                handle = v.submit(provider, challenge, circuits, confirm=True)
            except SubmittedNotLogged as exc:
                # The job exists at the provider although the attempt log could not be written:
                # record it, so that the challenge is not submitted (and billed) a second time.
                _save_job(svc, challenge, exc.handle)
                raise
            _save_job(svc, challenge, handle)  # first thing after the provider call
            if simulated:
                # Simulated jobs live in this process only; keep their results so that a later process
                # (the CLI runs one process per command) can still verify the challenge.
                transcript = v.fetch_transcript(provider, challenge, handle.job_id)
                _write_file(svc.transcript_path(challenge.challenge_id), transcript.model_dump_json(indent=1).encode())
        return SubmitResult(
            status="submitted",
            submitted=True,
            job_id=handle.job_id,
            job_status=handle.status,
            provider=handle.provider,
            contacted_provider=True,
            message="Simulated job finished; nothing was billed. Its results were fetched and stored in this home. "
            f"Next: {_w('verify_next')}."
            if simulated
            else f"Job {handle.job_id} submitted. {_w('this')} does not wait for the queue: check {_w('status')}, "
            f"then use {_w('verify_next')} once it is DONE.",
            **common,
        )


def answer_with_device(challenge_id: str, device: str) -> SubmitResult:
    """EVALUATION ONLY, not an MCP tool: answer a simulated challenge from a different simulated
    device, as an impostor would, with the backend reported as the enrolled one.

    Used by `qattest submit --answer-with` and the tests to show that such an answer is not
    accepted. Refuses unless both the enrollment and `device` are simulated.

    The substitution is recorded where the certificate signature covers it, so the certificate
    of such a run cannot be presented as an honest attestation whatever its verdict:
    * the job id starts with `EVAL_JOB_PREFIX`; the job id is a field of the certificate body;
    * the transcript's `job_metadata[EVAL_KEY]` names the device that answered; the transcript
      hash is a field of the certificate body;
    * an `evaluation_submit` entry in the hash-chained attempt log names the device and the
      transcript hash, and `verify_result` refuses supplied counts for such a challenge (they
      would otherwise yield a certificate without the two markers above).
    The job record and the stored transcript under `<home>/work` are not signed; someone who can
    write to the home can still change them (KNOWN_LIMITS.md).
    `verify_result` and `verify_certificate` state the substitution in their messages and never
    report such a run as accepted.
    """
    with _errors():
        svc = service()
        v = svc.verifier
        challenge = _challenge_or_error(svc, challenge_id)
        fp = v.fingerprint(challenge.enrollment_id)
        if fp.provider != "simulated" or not is_simulated_name(challenge.backend) or not is_simulated_name(device):
            raise ValueError(
                f"{_w('answer_with')} only works between simulated devices (names starting with sim:, stock: or ideal:)"
            )
        circuits = _challenge_circuits(svc, challenge)
        answered_by = svc.sim.canonical_name(device)
        with _submission(svc, challenge):
            handle = svc.sim.submit(device, circuits, challenge.shots)
            job_id = EVAL_JOB_PREFIX + handle.job_id.removeprefix("sim-")
            transcript = Transcript(
                challenge_id=challenge.challenge_id,
                job_id=job_id,
                backend_reported=challenge.backend,  # an impostor does not say where it really ran
                received_at=time.time(),
                results=svc.sim.result(handle.job_id),
                job_metadata={
                    PROVIDER_KEY: "simulated",
                    EVAL_KEY: answered_by,
                    EVAL_NOTE_KEY: "Evaluation run: the challenge was answered by the device named under "
                    f"{EVAL_KEY!r}, not fetched from a job of the enrolled backend. Not an attestation.",
                },
            )
            _write_file(svc.transcript_path(challenge.challenge_id), transcript.model_dump_json(indent=1).encode())
            claimed = JobHandle(job_id=job_id, backend=challenge.backend, provider="simulated", status="DONE")
            _save_job(svc, challenge, claimed, answered_by=answered_by)
            # The hash-chained attempt log keeps the substitution even if the job record and the
            # stored transcript are later replaced; `verify_result` checks it.
            v.registry.append_attempt(
                {
                    "event": EVAL_SUBMIT_EVENT,
                    "challenge_id": challenge.challenge_id,
                    "job_id": job_id,
                    "answered_by": answered_by,
                    "transcript_sha256": _certificate.transcript_hash(transcript),
                }
            )
        return SubmitResult(
            status="submitted",
            submitted=True,
            challenge_id=challenge.challenge_id,
            backend=challenge.backend,
            simulated=True,
            plan=_plan_for(challenge.backend, [circuits], challenge.shots, fp.public),
            job_id=job_id,
            job_status="DONE",
            provider="simulated",
            contacted_provider=True,
            message=f"EVALUATION RUN: the challenge was answered by {answered_by} in place of the enrolled "
            f"{challenge.backend}. The substitution is recorded in the job id and in the transcript, both of which "
            f"the certificate signs, and in the attempt log; supplied counts are refused for this challenge. "
            f"Nothing was billed. "
            f"Next: {_w('verify_next')}.",
        )


def _refuse_counts_for_evaluation(svc: Service, challenge: Challenge) -> None:
    """Supplied counts are refused for a challenge that was answered in an evaluation run.

    Otherwise the evaluation's results could be passed back as caller-supplied counts with a
    job id of the caller's choosing, and the certificate would carry no evaluation marker.
    Looks at the job record and at the attempt log (which is hash-chained).
    """
    cid = challenge.challenge_id
    named = (_job_record(svc, cid) or {}).get("answered_by")
    if not named:
        logged = _logged_evaluation(svc, cid)
        named = None if logged is None else (logged.get("answered_by") or "a substitute device")
    if named:
        raise ValueError(
            f"challenge {cid} was answered in an evaluation run by {named}; supplied counts are not accepted for it. "
            f"Verify it without {_w('counts')} (the result is then marked as an evaluation), or issue a new "
            "challenge. Nothing was consumed."
        )


def _logged_evaluation(svc: Service, challenge_id: str) -> dict | None:
    """The attempt-log entry `answer_with_device` wrote for this challenge, if any."""
    for entry in svc.verifier.registry.read_log():
        rec = entry.get("record")
        if isinstance(rec, dict) and rec.get("event") == EVAL_SUBMIT_EVENT and rec.get("challenge_id") == challenge_id:
            return rec
    return None


def evaluation_substitute(job_id: str | None, transcript: Transcript | None = None) -> str | None:
    """The device that answered in place of the enrolled one, if this is an evaluation run made
    by `answer_with_device`; None for any other run.

    Looks at the transcript metadata (which names the device) and at the job id prefix (which
    is in the certificate body and therefore available without the transcript).
    """
    if transcript is not None:
        named = transcript.job_metadata.get(EVAL_KEY)
        if named:
            return str(named)
    if isinstance(job_id, str) and job_id.startswith(EVAL_JOB_PREFIX):
        return "a substitute simulated device (its name is in the transcript, which was not available)"
    return None


def job_status(job_id: str | None = None, challenge_id: str | None = None) -> JobStatus:
    """Report the current state of a job without waiting: QUEUED, RUNNING, DONE, ERROR or CANCELLED.

    Pass challenge_id (the job submitted for that challenge is looked up) or job_id. For IBM jobs
    this asks the service once (network call, no QPU time). Simulated jobs are DONE as soon as they
    are submitted; a simulated job from an earlier process is reported from the stored record.
    """
    with _errors():
        svc = service()
        if (job_id is None) == (challenge_id is None):
            raise ValueError("give exactly one of a job id or a challenge id")
        if challenge_id is not None:
            record = _job_record(svc, _safe_id(challenge_id))
            if record is None:
                raise LookupError(f"no job was submitted for challenge {challenge_id}; submit it with {_w('submit_next')}")
        else:
            if not _ID_RE.fullmatch(str(job_id)):
                raise ValueError(f"not a valid job id: {job_id!r}")
            record = _find_job_record(svc, str(job_id))
        if record is not None:
            jid, backend = record["job_id"], record["backend"]
        else:
            jid, backend = str(job_id), ("sim:" if str(job_id).startswith("sim-") else "")
        simulated = is_simulated_name(backend)
        handle = _status_or_unknown(svc.provider_for(backend), jid)
        cid = None if record is None else record["challenge_id"]
        if handle is None:
            if record is None:
                raise LookupError(
                    f"no job with id {jid!r} is recorded in {svc.home} (a simulated job is only known through "
                    "the challenge it was submitted for)"
                )
            substitute = record.get("answered_by")
            return JobStatus(
                job_id=jid,
                status="DONE",
                backend=backend,
                provider=record.get("provider", "simulated"),
                challenge_id=cid,
                message=(
                    f"EVALUATION RUN: answered by {substitute} in place of {backend}. "
                    if substitute
                    else "Simulated job; it finished when it was submitted. "
                )
                + f"Its results are stored with the challenge. Next: {_w('verify_next')}.",
            )
        hints = {
            "DONE": f"Finished. Next: {_w('verify_next')}." if cid else "Finished.",
            "QUEUED": f"Still queued. Check again later; {_w('this').lower()} never waits.",
            "RUNNING": "Running. Check again shortly.",
        }
        return JobStatus(
            job_id=jid,
            status=handle.status,
            backend=handle.backend or backend,
            provider=handle.provider if not simulated else "simulated",
            challenge_id=cid,
            message=hints.get(
                handle.status, f"The job did not finish; issue a new challenge with {_w('challenge')} and submit again."
            ),
        )


def _counts_like(obj: Any) -> bool:
    return isinstance(obj, dict) and bool(obj) and all(isinstance(v, int) and not isinstance(v, bool) for v in obj.values())


PROVIDER_SOURCE_KEY = "provider_label_source"  # Transcript.job_metadata key set by `transcript_from_file`
PROVIDER_ASSUMED = "assumed from the enrollment; the results file named no provider"


def transcript_from_file(
    path: str | os.PathLike, challenge: Challenge, job_id: str | None, enrolled_provider: str | None = None
) -> Transcript:
    """Read caller-supplied results for `challenge`.

    Accepted JSON shapes:
    * a full `Transcript`;
    * `{"results": [...], "job_id": ..., "backend_reported": ..., "job_metadata": {...}}`, or just
      the list. Each entry is a `CircuitResult`, or `{"registers": {name: counts}}`, or (for
      circuits whose only register is "att") a bare counts dict `{"0101": 37, ...}`.
    Entries are in the order of the challenge circuits; missing `circuit_hash` and `shots` are
    filled in from that order and from the counts. Bitstrings follow Qiskit (bit 0 rightmost).

    Provider label (`job_metadata["provider"]`, "simulated" or "ibm"): a file that states one is
    taken at its word. If it states none and `enrolled_provider` is given, that label is used and
    `job_metadata["provider_label_source"]` records that it was assumed. Either way the label of
    supplied results is the caller's claim; the verifier has not observed where they ran.
    """
    raw = json.loads(Path(path).read_text())
    if isinstance(raw, dict) and "schema_id" in raw and "results" in raw:
        transcript = Transcript.model_validate(raw)
        if enrolled_provider is not None and transcript.job_metadata.get(PROVIDER_KEY) is None:
            meta = {**transcript.job_metadata, PROVIDER_KEY: enrolled_provider, PROVIDER_SOURCE_KEY: PROVIDER_ASSUMED}
            transcript = transcript.model_copy(update={"job_metadata": meta})
        return transcript
    head = raw if isinstance(raw, dict) else {"results": raw}
    entries = head.get("results")
    if not isinstance(entries, list):
        raise ValueError("the results file must hold a Transcript, a list of results, or an object with 'results'")
    if len(entries) != len(challenge.circuits):
        raise ValueError(f"the challenge has {len(challenge.circuits)} circuits; the file has {len(entries)} results")
    results = []
    for plan, entry in zip(challenge.circuits, entries):
        if _counts_like(entry):
            entry = {"registers": {"att": entry}}
        if not isinstance(entry, dict) or not isinstance(entry.get("registers"), dict) or not entry["registers"]:
            raise ValueError("each result needs 'registers': {register name: counts}")
        entry = dict(entry)
        entry.setdefault("circuit_hash", plan.circuit_hash)
        if "shots" not in entry:
            first = next(iter(entry["registers"].values()))
            entry["shots"] = sum(first.values()) if _counts_like(first) else 0
        results.append(CircuitResult.model_validate(entry))
    meta = head.get("job_metadata") or {}
    if not isinstance(meta, dict):
        raise ValueError("'job_metadata' must be an object")
    meta = dict(meta)
    if enrolled_provider is not None and meta.get(PROVIDER_KEY) is None:
        meta[PROVIDER_KEY] = enrolled_provider
        meta[PROVIDER_SOURCE_KEY] = PROVIDER_ASSUMED
    return Transcript(
        challenge_id=challenge.challenge_id,
        job_id=str(head.get("job_id") or job_id or "external"),
        backend_reported=str(head.get("backend_reported") or challenge.backend),
        received_at=time.time(),
        results=results,
        job_metadata=meta,
    )


def _precheck_supplied(svc: Service, challenge: Challenge, transcript: Transcript, fp: Fingerprint) -> None:
    """Refuse supplied results that cannot be judged, before the challenge is consumed.

    Checks that the challenge is still open, that the provider label fits the enrollment, and
    (through `Verifier.assess`, which records nothing) that the results fit the challenge and
    their evidence can be computed. Raises ValueError naming the problem.
    """
    v = svc.verifier
    cid = challenge.challenge_id
    if v.registry.is_used(cid):
        raise ValueError(f"challenge {cid} was already verified; issue a new challenge with {_w('challenge')}")
    if time.time() > challenge.expires_at:
        raise ValueError(f"challenge {cid} has expired; issue a new challenge with {_w('challenge')}")
    label = transcript.job_metadata.get(PROVIDER_KEY)
    if label != fp.provider:
        raise ValueError(
            f"the results are labelled provider {label!r} but enrollment {fp.enrollment_id} is {fp.provider!r}; "
            "they cannot be certified against it. Nothing was consumed."
        )
    try:
        v.assess(challenge, transcript)
    except Exception as exc:  # whatever makes the results unusable: reported, nothing consumed
        raise ValueError(
            f"the supplied results cannot be judged for challenge {cid}: {plain_error(exc)}. "
            f"Nothing was consumed; correct the file and {_w('verify_again')}."
        ) from exc


def _stored_transcript(svc: Service, challenge: Challenge, job_id: str) -> Transcript | None:
    """Results a simulated job left on disk at submission, if they belong to this job and challenge."""
    path = svc.transcript_path(challenge.challenge_id)
    if not path.is_file():
        return None
    try:
        transcript = Transcript.model_validate_json(path.read_bytes())
    except (ValidationError, ValueError):
        return None
    if transcript.job_id != job_id or transcript.challenge_id != challenge.challenge_id:
        return None
    return transcript


def _hashes_match(transcript: Transcript, challenge: Challenge) -> bool:
    return [r.circuit_hash for r in transcript.results] == [c.circuit_hash for c in challenge.circuits]


EXPOSURE_NOTE = (
    "The exposure figure in `limitations` ('exposed in N earlier attestation probes') counts probes per hidden "
    "parameter: N is the largest number of probes, in earlier verified attestations of this enrollment, that "
    "involved any one of the parameters probed now. A circuit holds several probes and a probe involves one or "
    "two hidden parameters, so N is neither the number of earlier circuits nor the number of earlier attestations."
)


def _verified(
    svc: Service, cert: Certificate, transcript: Transcript, fetched: bool, job_id: str, source: str
) -> VerifyResult:
    """The result of a judged challenge. `source` is one of the `VerifyResult.results_source` values."""
    body = cert.body
    cid = body.challenge_id
    t_file = svc.transcript_path(cid)
    t_path: Path | None = None
    t_sha: str | None = None
    if _certificate.transcript_hash(transcript) == body.transcript_sha256:
        t_path, t_sha = t_file, _write_file(t_file, transcript.model_dump_json(indent=1).encode())
    else:  # not the transcript that was judged: keep nothing that would contradict the certificate
        t_file.unlink(missing_ok=True)
    c_path = svc.certificate_path(cid)
    c_sha = _write_file(c_path, cert.model_dump_json(indent=1).encode())
    ev = body.evidence
    simulated = body.provider == "simulated"
    meaning = {
        "ACCEPT": f"the responses are at least {body.accept_db:g} dB more probable under the enrolled fingerprint "
        "than under every listed alternative, and fit the fingerprint",
        "REJECT": "the responses are far more probable under an alternative than under the enrolled fingerprint",
        "INCONCLUSIVE": "the evidence reaches neither threshold; this is not an identification",
        "STALE": "the answer did not reach ACCEPT, and the challenge was flagged at issue as unlikely to reach it "
        "(expected evidence below the accept threshold: enrollment too old, backend recalibrated since, or too few "
        "shots); this is not an identification. Use more shots or enroll the device again",
    }[body.verdict.value]
    message = f"{body.verdict.value}: {meaning} (min_db = {ev.min_db:.1f})."
    substitute = evaluation_substitute(body.job_id, transcript)
    if substitute:
        source = "evaluation_substitute"
        message = (
            f"EVALUATION RUN, NOT AN ATTESTATION: the answer came from {substitute}, substituted on purpose for the "
            f"enrolled {body.backend_claim} ({_w('answer_with')}). Verdict of the verifier on that answer: " + message
        )
        if body.verdict.value == "ACCEPT":
            message += (
                " An ACCEPT here means the verifier accepted the substitute; unless the substitute is the enrolled "
                "device itself this is a false accept, and in no case is it an attestation."
            )
    if simulated:
        message += " Provider is SIMULATED: this certificate is not evidence about any physical hardware."
    assumed = transcript.job_metadata.get(PROVIDER_SOURCE_KEY) == PROVIDER_ASSUMED
    if source == "stored_at_submit":
        message += (
            f" The results were fetched from the simulated provider when the job was submitted ({_w('submit')}) and "
            "stored in this home; this call read them from that file, because a simulated job exists only in the "
            "process that ran it. The certificate's limitation 'The results were supplied by the caller' refers to that."
        )
    elif not fetched and not substitute:
        message += " The results were supplied to the verifier in a file, not fetched by it from the provider"
        if not simulated:
            message += (
                f"; provider {body.provider!r} is "
                + ("assumed from the enrollment" if assumed else "the label given with the results")
                + ", not something the verifier observed"
            )
        message += "."
    message += " Read `limitations` before relying on this."
    notes = [EXPOSURE_NOTE] if any("earlier attestation probes" in line for line in body.limitations) else []
    return VerifyResult(
        status="verified",
        challenge_id=cid,
        message=message,
        job_id=job_id,
        job_status="DONE",
        verdict=body.verdict.value,
        min_db=ev.min_db,
        identity_db=dict(ev.identity_db),
        binding_db=ev.binding_db,
        gof_pvalue=ev.gof_pvalue,
        accept_db=body.accept_db,
        reject_db=body.reject_db,
        provider=body.provider,
        simulated=simulated,
        results_fetched_by_verifier=fetched,
        results_source=source,
        evaluation_answered_by=substitute,
        provider_assumed=assumed,
        limitations=list(body.limitations),
        notes=notes,
        certificate_path=str(c_path),
        certificate_sha256=c_sha,
        transcript_path=None if t_path is None else str(t_path),
        transcript_file_sha256=t_sha,
        transcript_canonical_sha256=body.transcript_sha256,
    )


def verify_result(
    challenge_id: str, job_id: str | None = None, counts_path: str | None = None, calibrate: bool = False
) -> VerifyResult:
    """Judge the answer to a challenge and write a signed certificate. Never waits for a job.

    calibrate=True is for the first challenge after enrolling a real device, run at once on that
    same device: before judging, the enrollment's `discrepancy` (its allowance for model error) is
    recalibrated from this answer and stored. Without this step honest answers from IBM hardware
    tended to fail the goodness-of-fit test, because the value from the enrollment job itself is
    several times too small. Only the probe families of this challenge are calibrated (Ramsey for
    the paired profile). The step is refused with an error, and nothing is consumed, if the
    enrollment already had it, already has a certificate, is older than 30 minutes, or the backend
    was recalibrated since enrollment. The certificate of a calibrating run is a self-check on data the
    calibration has seen. It is not an attestation. Never use calibrate=True on an answer whose
    origin is in doubt, and not with counts_path.

    Usual call: verify_result(challenge_id) after submit_challenge; the job recorded for the
    challenge is used. job_id selects a job explicitly. If the job is still queued or running the
    result has status "pending" and nothing is consumed; call again later.

    counts_path instead verifies results obtained elsewhere: a JSON file with a Transcript, or a
    list with one entry per challenge circuit in order (a CircuitResult, {"registers": {...}}, or
    a plain counts dict for the "att" register), or {"results": [that list], "job_id": ...,
    "job_metadata": {...}}. Such results are marked as supplied by the caller: the verifier did
    not fetch them, so where they ran is the caller's claim. In particular the certificate's
    provider ("ibm" or "simulated") is then the enrollment's provider by assumption, unless the
    file states job_metadata.provider itself (which must equal the enrollment's provider); the
    result has provider_assumed=true and `limitations` says the results were supplied. Do not
    present such a certificate as the verifier having observed a hardware job.

    Verdicts: ACCEPT (min_db >= accept_db and the data fit the fingerprint), REJECT (min_db <=
    reject_db), INCONCLUSIVE (in between), STALE (not ACCEPT on a challenge that create_challenge
    flagged `stale`: enrollment too old, backend recalibrated since, or too few shots). `identity_db` is the
    evidence in decibans against each alternative (ideal, public, population, other:<id>, and on
    real hardware `unmodelled`: counts that follow no model, such as all zeros or noise);
    `min_db` is the smallest. `limitations` lists what the certificate does not cover and is part
    of the answer. Certificate and transcript are written to files; paths and SHA-256 are returned.
    Two transcript hashes are returned: `transcript_file_sha256` is the hash of the file's bytes,
    `transcript_canonical_sha256` the hash of the canonical transcript, which is the value the
    certificate holds in its field `transcript_sha256`.

    The challenge is consumed by this call whatever the verdict; a consumed challenge cannot be
    verified again. It is not consumed when no verdict is reached: a pending job, or supplied
    results that are malformed or do not fit the challenge (wrong number of results, wrong
    bitstring width or shots, wrong provider label). Those return an error saying so and the call
    can be repeated with a corrected file.
    """
    with _errors():
        svc = service()
        v = svc.verifier
        challenge = _challenge_or_error(svc, challenge_id)
        if calibrate and counts_path is not None:
            raise ValueError("calibrate=True needs a job the verifier fetches itself, not counts_path. Nothing was consumed.")
        if counts_path is not None:
            _refuse_counts_for_evaluation(svc, challenge)
            fp = v.fingerprint(challenge.enrollment_id)
            transcript = transcript_from_file(counts_path, challenge, job_id, enrolled_provider=fp.provider)
            _precheck_supplied(svc, challenge, transcript, fp)
            cert = v.verify(challenge.challenge_id, transcript)
            return _verified(svc, cert, transcript, False, transcript.job_id, "supplied_file")

        if job_id is not None and not (isinstance(job_id, str) and _ID_RE.fullmatch(job_id)):
            raise ValueError(f"not a valid job id: {job_id!r}. Nothing was consumed.")
        record = _job_record(svc, challenge.challenge_id)
        jid = job_id or (record or {}).get("job_id")
        if not jid:
            raise LookupError(
                f"no job is recorded for challenge {challenge.challenge_id}; use {_w('submit_next')} first, "
                f"or give {_w('job_id')} or {_w('counts')}"
            )
        simulated = is_simulated_name(challenge.backend)
        provider = svc.provider_for(challenge.backend)
        fetched: Transcript | None
        now = time.time()
        # An answer recorded by `answer_with_device` is judged from the transcript stored with it,
        # as in a later process. Its job still exists in this process's simulator under the
        # impostor's device name; fetching it would end in an error instead of a verdict.
        impostor = simulated and bool((record or {}).get("answered_by")) and jid == (record or {}).get("job_id")
        try:
            fetched = None if impostor else v.fetch_transcript(provider, challenge, jid, now=now)
        except JobNotDone as exc:
            return VerifyResult(
                status="pending",
                challenge_id=challenge.challenge_id,
                job_id=jid,
                job_status=exc.status,
                message=f"Job {jid} is {exc.status}. Nothing was consumed; {_w('verify_again')} when it is DONE.",
            )
        except KeyError:
            if not simulated:
                raise
            fetched = None  # simulated job of another process
        uncalibrated = (not simulated) and not v.self_calibrated(challenge.enrollment_id)
        if calibrate and not (fetched is not None and _hashes_match(fetched, challenge)):
            raise ValueError(
                "calibrate=True needs a job the verifier can fetch for this challenge, and it could not. "
                "Nothing was consumed and nothing was calibrated."
            )
        if calibrate:
            # Refused (nothing consumed, fingerprint unchanged) when the enrollment already had this
            # step, has certificates, is older than 30 minutes, or the backend was recalibrated.
            assert fetched is not None  # checked just above
            v.apply_self_attestation(challenge, fetched, now=now)
        if fetched is not None and _hashes_match(fetched, challenge):
            # `verify` fetches the finished job itself (so the certificate can say so). With the
            # same `now` its transcript equals `fetched` unless the provider's job metadata
            # changed in between; `_verified` only stores a transcript whose hash is in the
            # certificate.
            cert = v.verify(challenge.challenge_id, provider=provider, job_id=jid, now=now)
            result = _verified(svc, cert, fetched, True, jid, "fetched_from_provider")
            if calibrate:
                result.message += (
                    " This was a CALIBRATING run: the enrollment's noise allowance was set from this same answer, "
                    "so this certificate is a self-check and not an attestation. Later challenges are attestations."
                )
            elif uncalibrated:
                result.message += (
                    " NOTE: this hardware enrollment never had its calibrating run (verify_result with "
                    "calibrate=True on the first answer after enrolling). A verdict other than ACCEPT, and a low "
                    "gof_pvalue in particular, may come from that and not from the device."
                )
            return result
        stored = _stored_transcript(svc, challenge, jid) if simulated else None
        logged = _logged_evaluation(svc, challenge.challenge_id) if stored is not None else None
        if stored is not None and logged is not None and logged.get("transcript_sha256") != _certificate.transcript_hash(stored):
            raise ValueError(
                f"the stored results of challenge {challenge.challenge_id} differ from the evaluation run recorded "
                "in the attempt log; they were changed after submission. Nothing was consumed."
            )
        if stored is None:
            raise LookupError(
                f"job {jid} does not hold the circuits of challenge {challenge.challenge_id}"
                + (" and no stored results of a simulated job were found" if simulated else "")
                + ". Nothing was consumed."
            )
        cert = v.verify(challenge.challenge_id, stored)
        return _verified(svc, cert, stored, False, jid, "evaluation_substitute" if impostor else "stored_at_submit")


def _check_details(result: Any) -> list[CheckOut]:
    """The checks of a `certificate.VerificationResult`, with the reasons for skipped checks
    written for the front end in use (which argument or flag supplies the missing material)."""
    reasons = {
        "no trusted public key supplied; signer is not pinned": "no trusted key: this home has no verifier key and "
        f"none was given ({_w('trusted_pubkey')})",
        "no transcript supplied": f"no transcript was given ({_w('transcript')}) and none is stored in this home",
        "no fingerprint supplied": f"no fingerprint was given ({_w('fingerprint')}) and none is stored in this home",
        "no recompute callable supplied": "the evidence can be recomputed only in the home that issued the "
        "certificate, with the transcript and the fingerprint (it needs the challenge stored there)",
        "signer is not the trusted key": "the key that signed the certificate is not the trusted key",
    }
    return [CheckOut(name=c.name, status=c.status, detail=reasons.get(c.detail, c.detail)) for c in result.checks]


def verify_certificate(
    path: str | None = None,
    certificate_json: str | dict[str, Any] | None = None,
    transcript_path: str | None = None,
    trusted_pubkey: str | None = None,
    fingerprint_path: str | None = None,
) -> CertificateCheck:
    """Check a qattest certificate given as a file path or as its JSON (text or object).

    Checks, each reported as pass / fail / skipped: the Ed25519 signature over the certificate
    body, that the signer is the trusted key, that the verdict follows from the evidence and
    thresholds in the body, and - when the material is available - the fingerprint hash and
    signature, the transcript hash and circuit hashes, and a recomputation of the evidence.

    Trusted key: by default this home's own verifier key, so a certificate from another verifier
    fails `trusted_key`. To check a certificate issued elsewhere pass trusted_pubkey: the issuer's
    Ed25519 public key as 64 hex characters, obtained from the issuer through a channel you trust
    (not copied from the certificate). In a home without a verifier key no key is created; without
    trusted_pubkey the signer is then not pinned and the certificate is reported as not authentic.

    Material: the transcript and fingerprint stored in this home are used automatically.
    transcript_path and fingerprint_path name files instead (the transcript written by
    verify_result, the fingerprint file written by enroll_device); a third party needs them from
    the issuer to run the transcript and fingerprint checks. The evidence can only be recomputed
    in the issuing home, which holds the challenge.

    Result: `authentic` is about the file (signature valid, signer is the trusted key, no check
    failed; skipped checks are listed and are NOT verified). `verdict` is what the certificate
    says about the attested answer. `accepted` is true only for an authentic certificate with
    verdict ACCEPT that is not an evaluation run. An authentic certificate can carry verdict
    REJECT: `authentic` alone does not mean the device was accepted. Also read the provider
    ("simulated" is never hardware). A malformed certificate, or one whose values were altered,
    gives authentic=false, not an error. Authenticity refers to the parsed values: a file whose
    numbers were rewritten as JSON strings of the same values still verifies.
    """
    with _errors():
        svc = service()
        if (path is None) == (certificate_json is None):
            raise ValueError("give exactly one certificate: a file path or the certificate JSON")
        if path is not None:
            raw = Path(path).read_bytes()
        elif isinstance(certificate_json, str):
            raw = certificate_json.encode()
        else:  # MCP clients may deliver JSON text already parsed
            raw = json.dumps(certificate_json).encode()
        digest = sha256_hex(raw)
        given_key = trusted_pubkey.strip().lower() if trusted_pubkey else None
        if given_key is not None and not _PUBKEY_RE.fullmatch(given_key):
            raise ValueError("the trusted public key must be an Ed25519 public key written as 64 hex characters")
        try:
            cert = Certificate.model_validate_json(raw)
        except (ValidationError, ValueError) as exc:
            detail = _validation_text(exc) if isinstance(exc, ValidationError) else "the file is not valid JSON"
            return CertificateCheck(
                authentic=False,
                accepted=False,
                fully_verified=False,
                checks=[CheckOut(name="parse", status="fail", detail=detail)],
                failed=["parse"],
                skipped=[],
                certificate_sha256=digest,
                message="Not a qattest certificate (the JSON does not have the certificate structure).",
            )
        body = cert.body
        # A home without a key (for example the empty default home of a third party) is left as
        # it is: nothing is created there, and the certificate is checked from the files given.
        v = svc.verifier if svc.has_key() else None
        own = None if v is None else v.public_key
        trusted = given_key or own
        note = ""

        transcript = None
        t_path = Path(transcript_path).expanduser() if transcript_path else None
        if t_path is None and _ID_RE.fullmatch(body.challenge_id or ""):
            candidate = svc.existing("transcripts") / f"{body.challenge_id}.json"
            t_path = candidate if candidate.is_file() else None
        if t_path is not None:
            try:
                transcript = Transcript.model_validate_json(t_path.read_bytes())
            except (ValidationError, ValueError) as exc:
                if transcript_path:
                    raise ValueError(f"{_w('transcript')}: the file does not hold a qattest transcript") from exc
                note += " The stored transcript could not be read and was not used."
        fingerprint = None
        if fingerprint_path:
            try:
                fingerprint = Fingerprint.model_validate_json(Path(fingerprint_path).expanduser().read_bytes())
            except (ValidationError, ValueError) as exc:
                raise ValueError(f"{_w('fingerprint')}: the file does not hold a qattest fingerprint") from exc

        if v is not None and trusted == own:
            if fingerprint is None:
                result = v.check_certificate(cert, transcript)
            else:
                result = _certificate.verify_certificate(
                    cert,
                    trusted_pubkey=own,
                    transcript=transcript,
                    fingerprint=fingerprint,
                    recompute=v.recompute if transcript is not None else None,
                )
        else:
            result = _certificate.verify_certificate(
                cert, trusted_pubkey=trusted, transcript=transcript, fingerprint=fingerprint
            )
        checks = _check_details(result)
        pinned = trusted is not None
        authentic = bool(result.ok) and pinned
        substitute = evaluation_substitute(body.job_id, transcript)
        accepted = authentic and body.verdict.value == "ACCEPT" and substitute is None
        whose = "the key given" if given_key else "this home's verifier key"
        if authentic:
            message = (
                f"AUTHENTIC: signed by the trusted key ({whose}) and no check failed. "
                f"VERDICT in the certificate: {body.verdict.value} for backend {body.backend_claim!r}, "
                f"provider {body.provider!r}."
            )
            if body.verdict.value != "ACCEPT":
                message += (
                    f" The certificate is genuine, but it records that the answer was NOT accepted as coming from "
                    f"{body.backend_claim!r}."
                )
            if result.skipped:
                message += f" Not checked (skipped): {', '.join(result.skipped)}."
        elif result.ok:  # nothing failed, but no trusted key to compare the signer with
            message = (
                "NOT VERIFIED AS AUTHENTIC: the signature matches the public key written in the certificate "
                f"({cert.signer_pubkey}), but there is no trusted key to compare that key with: this home ({svc.home}) "
                f"has no verifier key and none was given. Give the issuer's public key ({_w('trusted_pubkey')}), "
                "obtained from the issuer through a channel you trust and not copied from the certificate. "
                f"The certificate states verdict {body.verdict.value}; do not rely on it until the key is checked."
            )
        else:
            message = (
                f"NOT AUTHENTIC: failed checks: {', '.join(result.failed) or 'signature'}. Do not rely on this "
                f"certificate (it states verdict {body.verdict.value})."
            )
            if "trusted_key" in result.failed:
                message += (
                    f" It was signed by key {cert.signer_pubkey}, which is not {whose} ({trusted}). If another "
                    f"verifier issued it, give that verifier's public key ({_w('trusted_pubkey')}), obtained from "
                    "the issuer through a channel you trust and not copied from the certificate."
                )
        if substitute:
            message += (
                f" EVALUATION RUN, NOT AN ATTESTATION: the certified answer came from {substitute}, substituted on "
                f"purpose for the enrolled device. Its verdict {body.verdict.value} is the verifier's judgement of "
                "that substitute and must not be reported as an attestation of the enrolled device."
            )
        if body.provider == "simulated":
            message += " Provider is SIMULATED: not evidence about physical hardware."
        return CertificateCheck(
            authentic=authentic,
            accepted=accepted,
            fully_verified=authentic and bool(result.fully_verified),
            checks=checks,
            failed=result.failed,
            skipped=result.skipped,
            message=message + note,
            verdict=body.verdict.value,
            evaluation_answered_by=substitute,
            provider=body.provider,
            backend_claim=body.backend_claim,
            enrollment_id=body.enrollment_id,
            challenge_id=body.challenge_id,
            min_db=body.evidence.min_db,
            signer_pubkey=cert.signer_pubkey,
            trusted_pubkey=trusted,
            certificate_sha256=digest,
        )


def _suite_stopped(profile: str, budget: float, elapsed: float, progress: Path) -> SuiteResult:
    """Result of a suite run that was stopped at the time limit, from the report it left behind."""
    try:
        partial = json.loads(progress.read_text())
    except (OSError, ValueError):
        partial = None
    ran = partial.get("attackers") if isinstance(partial, dict) else None
    if not isinstance(ran, dict) or not ran:
        return SuiteResult(
            available=True,
            completed=False,
            profile=profile,
            elapsed_s=elapsed,
            timed_out=True,
            message=f"The suite was stopped at the time limit of {budget:.0f} s before any attacker had finished; "
            "no report, no attacker was tested. Run `qattest suite` from a shell for a full run.",
        )
    skipped = [e for e in partial.get("skipped") or [] if isinstance(e, dict)]
    listed = set(ran) | {e.get("attacker") for e in skipped}
    for name in partial.get("planned") or []:
        if name not in listed:
            skipped.append({"attacker": name, "reason": "stopped at the time limit"})
    partial.update(skipped=skipped, completed=False, partial=True)
    not_run = ", ".join(str(e.get("attacker")) for e in skipped)
    accepted = partial.get("accepted_attackers") or []
    message = (
        f"The suite was stopped at the time limit of {budget:.0f} s. Finished before the stop: {', '.join(ran)}"
        + (f" (accepted at least once: {', '.join(map(str, accepted))})" if accepted else " (none was accepted)")
        + (f". NOT tested: {not_run}" if not_run else "")
        + ". Simulated attackers against a simulated device only; few trials, so these are not error rates. "
        "Run `qattest suite` from a shell for a full run."
    )
    partial["message"] = message
    return SuiteResult(
        available=True, completed=False, profile=profile, elapsed_s=elapsed, timed_out=True, report=partial, message=message
    )


def adversary_available() -> bool:
    try:
        return importlib.util.find_spec("qattest.adversary") is not None
    except (ImportError, ValueError):
        return False


def run_adversary_suite(profile: str = "quick") -> SuiteResult:
    """Run the built-in adversary suite: reference attackers answer challenges for a simulated
    enrolled device, and the report says how the verifier judged each of them.

    Profile "quick" lists five attackers, run in this order: public noise model (A1_stock), ideal
    simulator (A0_ideal), another device (A2_other_device), an attacker with oracle access to the
    device (A6_informed), replay (A3_replay). The call is limited to 60 seconds, and how many of
    them fit depends on the machine: on a slow or busy machine only the first one or two run.
    `report.attackers` holds the attackers that ran and `report.skipped` the ones that did not;
    `completed` is true only if all of them ran. An attacker under `skipped` was NOT tested by
    this call. For all attackers run `qattest suite --time-budget SECONDS` from a shell.

    Only simulated devices are involved; nothing is billed and nothing touches IBM. The run does
    not use this verifier's enrollments. If the run reaches the 60 seconds it is stopped
    (`timed_out` true); `report` then holds the attackers that had finished, or is null if none
    had. The suite is an optional component: if it is not installed, `available` is false and
    `message` says so.

    Read `report.attackers` per attacker (accept rate with confidence interval, verdict counts,
    min_db). With one or two challenges these are illustrations, not error rates, and they say
    nothing about physical hardware. An attacker that measures the enrolled device itself through
    an oracle can be accepted; the protocol does not claim otherwise.
    """
    with _errors():
        if not _PROFILE_RE.fullmatch(profile or ""):
            raise ValueError("profile must be a short lower-case name such as 'quick'")
        if not adversary_available():
            return SuiteResult(
                available=False,
                completed=False,
                profile=profile,
                elapsed_s=0.0,
                message="The adversary suite (module qattest.adversary) is not installed in this environment; "
                "no attacker was run. The attestation tools work without it.",
            )
        budget = min(SUITE_BUDGET_S, float(os.environ.get("QATTEST_SUITE_BUDGET_S") or SUITE_BUDGET_S))
        start = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="qattest-suite-") as scratch:
            progress = Path(scratch) / "progress.json"
            # The suite checks its budget between attackers and never interrupts one, so it plans
            # with less than the limit; the process is stopped at the limit. It writes its report
            # so far to `progress` after every attacker, which is what is returned after a stop.
            cmd = [sys.executable, "-m", "qattest.cli", "suite", "--profile", profile]
            cmd += ["--time-budget", str(SUITE_PLAN_SHARE * budget), "--progress-file", str(progress)]
            try:
                proc = subprocess.run(
                    cmd, check=False, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=budget
                )
            except subprocess.TimeoutExpired:
                return _suite_stopped(profile, budget, time.monotonic() - start, progress)
        elapsed = time.monotonic() - start
        try:
            report = json.loads(proc.stdout)
        except ValueError:
            report = None
        if not isinstance(report, dict) or (proc.returncode != 0 and report.get("available", True)):
            tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-3:]
            return SuiteResult(
                available=True,
                completed=False,
                profile=profile,
                elapsed_s=elapsed,
                report=report if isinstance(report, dict) else None,
                message=_scrub("The suite failed: " + " | ".join(tail))[:1000],
            )
        return SuiteResult(
            available=bool(report.get("available", True)),
            completed=bool(report.get("completed", True)),
            profile=profile,
            elapsed_s=elapsed,
            report=report,
            message=str(report.get("message", "Suite finished; simulated attackers only.")),
        )


# ------------------------------------------------------------------------------------------------
# Server
# ------------------------------------------------------------------------------------------------

TOOLS = (
    list_devices,
    estimate_cost,
    enroll_device,
    list_enrollments,
    create_challenge,
    submit_challenge,
    job_status,
    verify_result,
    verify_certificate,
    run_adversary_suite,
)


def build_server() -> MCPServer:
    """A new MCP server with the qattest tools registered."""
    server = MCPServer(name="qattest", instructions=INSTRUCTIONS, log_level="WARNING")
    for fn in TOOLS:
        server.add_tool(fn)
    return server


def main() -> None:
    """Entry point of `qattest-mcp`: serve the tools over stdio until the client disconnects."""
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    logging.getLogger("qattest").setLevel(logging.INFO)
    logging.captureWarnings(True)
    build_server().run("stdio")


if __name__ == "__main__":
    main()
