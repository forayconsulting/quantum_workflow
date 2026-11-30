"""Frozen data contracts shared by every qattest module.

Conventions
-----------
* Qubit indices are physical indices on the backend.
* Times are seconds; delays inside specs/programs are integer multiples of the backend `dt`.
* Angular rates (ZZ `zeta`, detuning `delta`) are rad/s; rotation errors (`eps`) are rad.
* Parameter names (see `pname`):
    hidden:  "zz:a-b" (a<b)  "delta:q"  "eps:q"  "roc:a-b" (a<b, correlated readout double-flip excess)
    public:  "t1:q" "t2:q" "e0:q" (P(read 1|prep 0)) "e1:q" (P(read 0|prep 1)) "sxerr:q"
* Bitstrings follow Qiskit: the LAST listed bit is the leftmost character; bit 0 is rightmost.
  For a ProbeSpec, bit i corresponds to spec.qubits[i].
"""
from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

SCHEMA_VERSION = 1


def pname(kind: str, *qubits: int) -> str:
    if kind in ("zz", "roc"):
        a, b = sorted(qubits)
        return f"{kind}:{a}-{b}"
    (q,) = qubits
    return f"{kind}:{q}"


def pkind(name: str) -> str:
    return name.split(":", 1)[0]


def pqubits(name: str) -> tuple[int, ...]:
    return tuple(int(x) for x in name.split(":", 1)[1].split("-"))


HIDDEN_KINDS = ("zz", "delta", "eps", "roc")
PUBLIC_KINDS = ("t1", "t2", "e0", "e1", "sxerr")


class _M(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Stability(str, Enum):
    INTRINSIC = "intrinsic"  # fixed by fabrication: zz, roc
    CALIBRATION = "calibration_epoch"  # reset by recalibration: delta, eps
    FLUCTUATING = "fluctuating"  # t1, t2, readout


class Verdict(str, Enum):
    ACCEPT = "ACCEPT"
    REJECT = "REJECT"
    INCONCLUSIVE = "INCONCLUSIVE"
    STALE = "STALE"


class BindingLevel(str, Enum):
    NONE = "none"
    JOB = "job"  # L0: probe circuits interleaved with payload circuits in one job
    CIRCUIT = "circuit"  # L1: spectator probes inside every payload circuit
    CORRELATED = "correlated"  # L2: spectator Ramsey coupled to a payload qubit


class DeviceTiming(_M):
    dt: float
    sx_dt: int
    x_dt: int
    cz_dt: int = 0  # 0 when the backend has no cz (e.g. ecr devices)
    meas_dt: int
    rep_delay: float = 250e-6


class PublicCalibration(_M):
    """What anyone can read from the provider. Values a spoofer is assumed to know."""

    backend: str
    num_qubits: int
    edges: list[tuple[int, int]]  # undirected, a<b, deduplicated
    timing: DeviceTiming
    stamp: str  # provider's last calibration time, or snapshot id
    values: dict[str, float]  # public parameter name -> value (t1,t2,e0,e1,sxerr per qubit)


class Patch(_M):
    target: int
    neighbours: list[int]


class ProbeSpec(_M):
    family: str
    target: int
    neighbours: list[int]
    qubits: list[int]  # measured qubits; bit i of this probe's bitstring is qubits[i]
    settings: dict[str, Any] = Field(default_factory=dict)  # JSON scalars / lists only


class ParamEstimate(_M):
    name: str
    mean: float
    var: float
    stability: Stability


class Fingerprint(_M):
    schema_id: str = "qattest.fingerprint/1"
    enrollment_id: str
    backend: str
    provider: str  # "simulated" | "ibm"
    created_at: float  # unix seconds
    calibration_stamp: str
    num_qubits: int
    patches: list[Patch]
    params: list[ParamEstimate]  # hidden AND public-kind estimates measured at enrollment
    population: dict[str, tuple[float, float]]  # kind -> (mean, var) across this device's patches
    discrepancy: dict[str, float]  # probe family -> extra std-dev of a probability (model error)
    attestability_db: float  # expected identity evidence of a default attestation
    exposure: dict[str, int] = Field(default_factory=dict)  # param -> times probed since enrollment
    public: PublicCalibration
    job_ids: list[str] = Field(default_factory=list)
    shots_total: int = 0
    signer_pubkey: str | None = None
    signature: str | None = None

    def param_map(self) -> dict[str, ParamEstimate]:
        return {p.name: p for p in self.params}


class CircuitPlan(_M):
    """One circuit of a challenge."""

    circuit_hash: str
    kind: str  # "probe" | "payload" | "bound"
    specs: list[ProbeSpec]  # probes carried by this circuit (empty for a pure payload circuit)
    att_bits: list[int]  # physical qubit for each bit of classical register "att"
    spec_slices: list[tuple[int, int]]  # [start, stop) of each spec's bits within "att"
    payload_index: int | None = None  # index into the user's payload list
    binding: dict[str, Any] | None = None  # L2 metadata: spectator, payload qubit, tau_dt, phi, ...


class Challenge(_M):
    schema_id: str = "qattest.challenge/1"
    challenge_id: str
    nonce: str  # hex
    enrollment_id: str
    backend: str
    issued_at: float
    expires_at: float
    binding: BindingLevel
    profile: str
    shots: int
    circuits: list[CircuitPlan]  # in submission (PUB) order
    est_qpu_seconds: float
    expected_db: float  # pre-computed expected identity evidence at current enrollment age
    stale: bool = False


class CircuitResult(_M):
    circuit_hash: str
    shots: int
    registers: dict[str, dict[str, int]]  # classical register name -> counts
    joint: dict[str, int] | None = None  # counts over all clbits (needed for L2 binding)


class Transcript(_M):
    schema_id: str = "qattest.transcript/1"
    challenge_id: str
    job_id: str
    backend_reported: str
    received_at: float
    results: list[CircuitResult]  # same order as Challenge.circuits
    job_metadata: dict[str, Any] = Field(default_factory=dict)


class Evidence(_M):
    """All values in decibans: 10*log10(P(data|enrolled)/P(data|alternative))."""

    identity_db: dict[str, float]  # keys: "ideal", "public", "population", "other:<enrollment_id>"
    min_db: float
    binding_db: float | None = None
    gof_pvalue: float
    n_statistics: int
    per_family_db: dict[str, float] = Field(default_factory=dict)  # vs the strongest alternative


class CertificateBody(_M):
    schema_id: str = "qattest.certificate/1"
    challenge_id: str
    nonce: str
    job_id: str
    backend_claim: str
    provider: str  # "simulated" certificates can never pass as hardware ones
    enrollment_id: str
    fingerprint_sha256: str
    enrollment_age_s: float
    circuit_hashes: list[str]
    transcript_sha256: str
    binding_level: BindingLevel
    evidence: Evidence
    accept_db: float
    reject_db: float
    verdict: Verdict
    limitations: list[str]
    issued_at: float
    software: dict[str, str]


class Certificate(_M):
    body: CertificateBody
    signer_pubkey: str  # hex Ed25519 public key
    signature: str  # hex signature over canonical_bytes(body)


class DeviceInfo(_M):
    name: str
    provider: str
    num_qubits: int
    simulated: bool
    description: str = ""


class JobHandle(_M):
    job_id: str
    backend: str
    provider: str
    status: str = "DONE"  # QUEUED | RUNNING | DONE | ERROR | CANCELLED


class CostEstimate(_M):
    circuits: int
    shots: int
    qpu_seconds: float
    note: str = ""
