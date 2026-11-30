"""Signing and verification of fingerprints and attestation certificates.

Conventions
-----------
* Every signature is Ed25519 over `canonical_bytes(...)` (see `canonical.py`); hex encoded.
* Fingerprint: the signed body is the fingerprint with the fields `signature` and `signer_pubkey`
  removed. `fingerprint_hash` is SHA-256 of that same body, so it does not depend on who signed.
  `exposure` IS part of the body: changing it invalidates signature and hash (live exposure counters
  are kept by `registry.Registry`, not inside the stored fingerprint).
* Certificate: signature over `canonical_bytes(cert.body)`. `signer_pubkey` sits outside the body.
* Times are unix seconds; evidence values are decibans.

What a passing verification means: the body was signed by the holder of `signer_pubkey` and, when
transcript/fingerprint are supplied, refers to exactly those objects. It says nothing about whether
the signer is honest; pass `trusted_pubkey` to pin the signer. Canonical floats keep 12 significant
digits, so changes below that resolution are not covered by any signature or hash here.

Models are validated again before they are hashed or signed. Pydantic does not validate on
`model_copy(update=...)` or on attribute assignment, so a model can hold, for example, an int in a
float field; canonical bytes distinguish 1 from 1.0, and such a value would change type (and hash)
on a JSON round trip. Re-validation makes the signed bytes equal to those of the reloaded object.
A model whose fields do not validate raises pydantic's ValidationError (a ValueError).

This module must not import `qattest.evidence`; re-computation is injected as a callable.
"""
from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from importlib import metadata
from typing import TypeVar

from pydantic import BaseModel

from .canonical import canonical_bytes, object_hash, sha256_hex
from .keys import KeyPair, verify
from .types import (
    SCHEMA_VERSION,
    Certificate,
    CertificateBody,
    Challenge,
    Evidence,
    Fingerprint,
    Transcript,
    Verdict,
)

DEFAULT_ACCEPT_DB = 30.0  # PROTOCOL.md section 7
DEFAULT_REJECT_DB = -20.0
GOF_MIN_PVALUE = 1e-4
_FP_UNSIGNED_FIELDS = {"signature", "signer_pubkey"}

PASS, FAIL, SKIPPED = "pass", "fail", "skipped"

RecomputeFn = Callable[[CertificateBody, Transcript, Fingerprint], Evidence]


# --------------------------------------------------------------------------- fingerprints


_ModelT = TypeVar("_ModelT", bound=BaseModel)


def _revalidated(model: _ModelT) -> _ModelT:
    """A copy of `model` built by validating its dumped fields (see the module docstring)."""
    return type(model).model_validate(model.model_dump(mode="python", warnings=False))


def fingerprint_body_bytes(fp: Fingerprint) -> bytes:
    """Canonical bytes of everything in the fingerprint except `signature` and `signer_pubkey`."""
    return canonical_bytes(_revalidated(fp).model_dump(mode="python", exclude=_FP_UNSIGNED_FIELDS))


def fingerprint_hash(fp: Fingerprint) -> str:
    """SHA-256 (hex) of `fingerprint_body_bytes(fp)`; the value stored in certificates."""
    return sha256_hex(fingerprint_body_bytes(fp))


def sign_fingerprint(fp: Fingerprint, keys: KeyPair) -> Fingerprint:
    """Return a copy of `fp` with `signer_pubkey` and `signature` set. Any old signature is replaced."""
    fp = _revalidated(fp)
    sig = keys.sign(fingerprint_body_bytes(fp))
    return fp.model_copy(update={"signer_pubkey": keys.public_hex, "signature": sig})


def verify_fingerprint(fp: Fingerprint, *, trusted_pubkey: str | None = None) -> bool:
    """True iff `fp` carries a valid signature (and, if given, the signer is `trusted_pubkey`).

    Raises ValueError if the fingerprint cannot be canonicalised (non-finite number, or a field
    that does not validate).
    """
    if not fp.signer_pubkey or not fp.signature:
        return False
    if trusted_pubkey is not None and fp.signer_pubkey.lower() != trusted_pubkey.lower():
        return False
    return verify(fp.signer_pubkey, fingerprint_body_bytes(fp), fp.signature)


# --------------------------------------------------------------------------- certificates


def transcript_hash(transcript: Transcript) -> str:
    """SHA-256 (hex) of the canonical transcript. Raises ValueError or TypeError if it cannot be
    canonicalised (non-finite number, or a non-JSON object in `job_metadata`)."""
    return object_hash(_revalidated(transcript))


def _threshold_problem(accept_db: float, reject_db: float) -> str:
    """Empty string if the thresholds can carry the meaning PROTOCOL.md section 7 gives them."""
    for name, value in (("accept_db", accept_db), ("reject_db", reject_db)):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            return f"{name} is not a finite number ({value!r})"
    if accept_db <= 0:
        # The false-accept bound 10^(-accept_db/10) is >= 1 here, i.e. no bound at all.
        return f"accept_db {accept_db:g} is not positive"
    if not reject_db < accept_db:
        return f"reject_db {reject_db:g} is not below accept_db {accept_db:g}"
    return ""


def _threshold_note(accept_db: float, reject_db: float) -> str:
    """A sentence for limitations/check details when the thresholds are not the protocol defaults."""
    if accept_db == DEFAULT_ACCEPT_DB and reject_db == DEFAULT_REJECT_DB:
        return ""
    return (
        f"decision thresholds are accept_db {accept_db:g} / reject_db {reject_db:g}, not the protocol "
        f"defaults {DEFAULT_ACCEPT_DB:g} / {DEFAULT_REJECT_DB:g}"
    )


def software_info() -> dict[str, str]:
    """Versions recorded in a certificate. Informational; not checked on verification."""
    out = {"schema": str(SCHEMA_VERSION)}
    for pkg in ("qattest", "qiskit", "qiskit-aer", "qiskit-ibm-runtime"):
        try:
            out[pkg] = metadata.version(pkg)
        except metadata.PackageNotFoundError:
            out[pkg] = "unknown"
    return out


def _verdict_problem(evidence: Evidence, verdict: Verdict, accept_db: float, reject_db: float) -> str:
    """Empty string if `verdict` is compatible with the decision rule of PROTOCOL.md section 7.

    Only the checkable directions are tested: ACCEPT needs min_db >= accept_db,
    gof_pvalue >= 1e-4 and at least one alternative in identity_db; REJECT needs
    min_db <= reject_db. Whether a non-ACCEPT result should be INCONCLUSIVE or STALE depends on
    the challenge's stale flag, which is not in the certificate. Thresholds with accept_db <= 0 or
    reject_db >= accept_db are a problem for every verdict.
    """
    problem = _threshold_problem(accept_db, reject_db)
    if problem:
        return problem
    numbers = {"min_db": evidence.min_db, "gof_pvalue": evidence.gof_pvalue,
               "accept_db": accept_db, "reject_db": reject_db}
    numbers.update({f"identity_db[{k!r}]": v for k, v in evidence.identity_db.items()})
    for name, value in numbers.items():
        # Comparisons with NaN are all False, so without this a NaN min_db would pass as ACCEPT.
        if not math.isfinite(value):
            return f"{name} is not a finite number ({value!r})"
    if evidence.identity_db:
        m = min(evidence.identity_db.values())
        if not math.isclose(m, evidence.min_db, rel_tol=1e-9, abs_tol=1e-9):
            return f"min_db {evidence.min_db!r} is not the minimum of identity_db ({m!r})"
    if verdict == Verdict.ACCEPT:
        if not evidence.identity_db:
            return "ACCEPT with an empty identity_db (no alternative was tested)"
        if evidence.min_db < accept_db:
            return f"ACCEPT with min_db {evidence.min_db:.3f} < accept_db {accept_db:.3f}"
        if evidence.gof_pvalue < GOF_MIN_PVALUE:
            return f"ACCEPT with gof_pvalue {evidence.gof_pvalue:.3g} < {GOF_MIN_PVALUE:g}"
    elif verdict == Verdict.REJECT:
        if evidence.min_db > reject_db:
            return f"REJECT with min_db {evidence.min_db:.3f} > reject_db {reject_db:.3f}"
    else:
        if evidence.min_db >= accept_db and evidence.gof_pvalue >= GOF_MIN_PVALUE:
            return f"{verdict.value} although the ACCEPT conditions hold"
        if verdict == Verdict.INCONCLUSIVE and evidence.min_db <= reject_db:
            return f"INCONCLUSIVE although min_db {evidence.min_db:.3f} <= reject_db {reject_db:.3f}"
    return ""


def build_certificate(
    challenge: Challenge,
    transcript: Transcript,
    fingerprint: Fingerprint,
    evidence: Evidence,
    verdict: Verdict,
    keys: KeyPair,
    *,
    provider: str,
    limitations: Sequence[str],
    now: float,
    accept_db: float = DEFAULT_ACCEPT_DB,
    reject_db: float = DEFAULT_REJECT_DB,
) -> Certificate:
    """Assemble and sign a certificate. `now` is unix seconds and becomes `issued_at`.

    Raises ValueError when the inputs do not belong together (ids, circuit hashes, provider), the
    fingerprint is not validly signed, the thresholds are unusable (accept_db <= 0 or
    reject_db >= accept_db), the verdict contradicts the evidence and thresholds, or the transcript
    cannot be hashed (for example a datetime in `job_metadata`). If the provider reported a backend
    name other than the challenged one, or the thresholds are not the protocol defaults, the
    certificate is still issued and a limitation line records it.

    Not checked here: whether the challenge has expired or is flagged stale (PROTOCOL.md section 7
    allows ACCEPT on a stale challenge), and which key signed the fingerprint. `job_metadata`
    holding numpy scalars hashes like the plain numbers, but pydantic cannot serialise such a
    transcript to JSON; providers must store plain JSON data.
    This function does not consume the challenge; call `Registry.mark_used` before running the job.
    """
    transcript = _revalidated(transcript)
    fingerprint = _revalidated(fingerprint)
    evidence = _revalidated(evidence)
    if not verify_fingerprint(fingerprint):
        raise ValueError("fingerprint is unsigned or its signature is invalid")
    if transcript.challenge_id != challenge.challenge_id:
        raise ValueError("transcript belongs to a different challenge")
    if challenge.enrollment_id != fingerprint.enrollment_id:
        raise ValueError("challenge was issued for a different enrollment")
    if challenge.backend != fingerprint.backend:
        raise ValueError("challenge backend differs from fingerprint backend")
    if provider != fingerprint.provider:
        raise ValueError(
            f"provider {provider!r} does not match the fingerprint's provider {fingerprint.provider!r}"
        )
    planned = [c.circuit_hash for c in challenge.circuits]
    returned = [r.circuit_hash for r in transcript.results]
    if planned != returned:
        raise ValueError("transcript results do not match the challenge circuits (hashes/order)")
    verdict = Verdict(verdict)
    problem = _verdict_problem(evidence, verdict, accept_db, reject_db)
    if problem:
        raise ValueError(f"verdict inconsistent with evidence: {problem}")

    try:
        t_hash = transcript_hash(transcript)
    except TypeError as e:
        raise ValueError(f"transcript cannot be hashed: {e}") from e

    lims = [str(x) for x in limitations]
    note = _threshold_note(float(accept_db), float(reject_db))
    if note:
        lims.append(note)
    if transcript.backend_reported != challenge.backend:
        lims.append(
            f"provider reported backend {transcript.backend_reported!r}; "
            f"the challenge was for {challenge.backend!r}"
        )
    body = CertificateBody(
        challenge_id=challenge.challenge_id,
        nonce=challenge.nonce,
        job_id=transcript.job_id,
        backend_claim=challenge.backend,
        provider=provider,
        enrollment_id=fingerprint.enrollment_id,
        fingerprint_sha256=fingerprint_hash(fingerprint),
        enrollment_age_s=float(now) - fingerprint.created_at,
        circuit_hashes=planned,
        transcript_sha256=t_hash,
        binding_level=challenge.binding,
        evidence=evidence,
        accept_db=float(accept_db),
        reject_db=float(reject_db),
        verdict=verdict,
        limitations=lims,
        issued_at=float(now),
        software=software_info(),
    )
    return Certificate(
        body=body, signer_pubkey=keys.public_hex, signature=keys.sign(canonical_bytes(body))
    )


@dataclass(frozen=True)
class Check:
    name: str
    status: str  # "pass" | "fail" | "skipped"
    detail: str = ""


@dataclass
class VerificationResult:
    """Outcome of `verify_certificate`: one `Check` per item, in a fixed order.

    `ok` is True when the signature check passed and no check failed. Skipped checks do not make
    `ok` False, so read `skipped` (or use `fully_verified`) to see what was NOT checked.

    Truthiness is stricter than `ok`: `bool(result)` also requires that the signer was pinned
    (`trusted_key` passed). Without a trusted key anyone can produce a certificate with `ok` True
    by signing it themselves, so `if verify_certificate(cert):` must not accept that.
    """

    checks: list[Check] = field(default_factory=list)

    def _add(self, name: str, status: str, detail: str = "") -> None:
        self.checks.append(Check(name, status, detail))

    def status(self, name: str) -> str:
        for c in self.checks:
            if c.name == name:
                return c.status
        raise KeyError(name)

    @property
    def failed(self) -> list[str]:
        return [c.name for c in self.checks if c.status == FAIL]

    @property
    def skipped(self) -> list[str]:
        return [c.name for c in self.checks if c.status == SKIPPED]

    @property
    def passed(self) -> list[str]:
        return [c.name for c in self.checks if c.status == PASS]

    @property
    def ok(self) -> bool:
        return not self.failed and any(c.name == "signature" and c.status == PASS for c in self.checks)

    @property
    def fully_verified(self) -> bool:
        return self.ok and not self.skipped

    @property
    def signer_pinned(self) -> bool:
        return any(c.name == "trusted_key" and c.status == PASS for c in self.checks)

    def __bool__(self) -> bool:
        return self.ok and self.signer_pinned

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "fully_verified": self.fully_verified,
            "checks": [{"name": c.name, "status": c.status, "detail": c.detail} for c in self.checks],
        }


def _evidence_diff(a: Evidence, b: Evidence, db_tol: float) -> str:
    """Empty string if the two evidence objects agree (dB values within `db_tol`)."""

    def close(x: float, y: float) -> bool:
        return math.isclose(x, y, rel_tol=1e-9, abs_tol=db_tol)

    if set(a.identity_db) != set(b.identity_db):
        return "identity_db has different alternatives"
    for k in a.identity_db:
        if not close(a.identity_db[k], b.identity_db[k]):
            return f"identity_db[{k!r}]: certificate {a.identity_db[k]!r}, recomputed {b.identity_db[k]!r}"
    if not close(a.min_db, b.min_db):
        return f"min_db: certificate {a.min_db!r}, recomputed {b.min_db!r}"
    if (a.binding_db is None) != (b.binding_db is None):
        return "binding_db present on one side only"
    if a.binding_db is not None and b.binding_db is not None and not close(a.binding_db, b.binding_db):
        return f"binding_db: certificate {a.binding_db!r}, recomputed {b.binding_db!r}"
    if not math.isclose(a.gof_pvalue, b.gof_pvalue, rel_tol=1e-6, abs_tol=1e-12):
        return f"gof_pvalue: certificate {a.gof_pvalue!r}, recomputed {b.gof_pvalue!r}"
    if a.n_statistics != b.n_statistics:
        return "n_statistics differs"
    if set(a.per_family_db) != set(b.per_family_db):
        return "per_family_db has different families"
    for k in a.per_family_db:
        if not close(a.per_family_db[k], b.per_family_db[k]):
            return f"per_family_db[{k!r}] differs"
    return ""


def verify_certificate(
    cert: Certificate,
    *,
    trusted_pubkey: str | None = None,
    transcript: Transcript | None = None,
    fingerprint: Fingerprint | None = None,
    recompute: RecomputeFn | None = None,
    db_tol: float = 1e-6,
) -> VerificationResult:
    """Check a certificate. Never raises on bad certificates; failures are reported as checks.

    This includes certificates, transcripts and fingerprints holding NaN or infinity: those fail
    the `signature` / hash checks (and `verdict_consistency` when they sit in the evidence or the
    thresholds). The thresholds are read from the body. `verdict_consistency` fails when they are
    unusable (accept_db <= 0 or reject_db >= accept_db). Thresholds that are usable but differ
    from the protocol defaults (30 / -20 dB) do not fail a check; the detail of
    `verdict_consistency` then states them, and a relying party must decide whether to accept them.

    Checks, in order (each "pass", "fail" or "skipped"):
      signature            Ed25519 signature of canonical_bytes(body) under cert.signer_pubkey
      trusted_key          signer equals `trusted_pubkey`                 (skipped if not given)
      verdict_consistency  verdict agrees with evidence and the thresholds in the body; the
                           thresholds are usable
      transcript_hash      body.transcript_sha256 matches `transcript`    (skipped if not given)
      transcript_fields    challenge_id and job_id match `transcript`     (skipped if not given)
      circuit_hashes       transcript result hashes equal body.circuit_hashes, in order (skipped ...)
      fingerprint_hash     body.fingerprint_sha256 matches `fingerprint`  (skipped if not given)
      fingerprint_fields   enrollment_id, backend, provider match         (skipped if not given)
      fingerprint_signature  fingerprint is validly signed; by `trusted_pubkey` when that is given
      recomputed_evidence  `recompute(body, transcript, fingerprint)` returns evidence equal to
                           body.evidence within `db_tol` decibans (skipped if not given)

    `recompute` requires both `transcript` and `fingerprint` (ValueError otherwise). It is only
    called when their hash checks passed; otherwise the check fails without calling it. An
    exception raised by `recompute` is reported as a failed check.
    """
    if recompute is not None and (transcript is None or fingerprint is None):
        raise ValueError("recompute needs both transcript and fingerprint")
    res = VerificationResult()
    body = cert.body

    # A body that cannot be canonicalised (NaN/inf, which pydantic accepts from JSON and from
    # Python data) can never have been signed by build_certificate: report it, do not raise.
    try:
        body_bytes: bytes | None = canonical_bytes(_revalidated(body))
    except (ValueError, TypeError) as e:
        body_bytes = None
        res._add("signature", FAIL, f"body cannot be canonicalised: {type(e).__name__}")
    if body_bytes is not None:
        sig_ok = verify(cert.signer_pubkey, body_bytes, cert.signature)
        res._add("signature", PASS if sig_ok else FAIL, "" if sig_ok else "invalid Ed25519 signature")

    if trusted_pubkey is None:
        res._add("trusted_key", SKIPPED, "no trusted public key supplied; signer is not pinned")
    elif cert.signer_pubkey.lower() == trusted_pubkey.lower():
        res._add("trusted_key", PASS)
    else:
        res._add("trusted_key", FAIL, "signer is not the trusted key")

    problem = _verdict_problem(body.evidence, body.verdict, body.accept_db, body.reject_db)
    res._add("verdict_consistency", FAIL if problem else PASS, problem or _threshold_note(body.accept_db, body.reject_db))

    if transcript is None:
        for name in ("transcript_hash", "transcript_fields", "circuit_hashes"):
            res._add(name, SKIPPED, "no transcript supplied")
    else:
        try:
            ok = transcript_hash(transcript) == body.transcript_sha256
        except (ValueError, TypeError):  # non-finite float or non-JSON object in job_metadata
            ok = False
        res._add("transcript_hash", PASS if ok else FAIL, "" if ok else "transcript hash mismatch")
        bad = [
            n
            for n, a, b in (
                ("challenge_id", transcript.challenge_id, body.challenge_id),
                ("job_id", transcript.job_id, body.job_id),
            )
            if a != b
        ]
        res._add("transcript_fields", FAIL if bad else PASS, ("mismatch: " + ", ".join(bad)) if bad else "")
        ok = [r.circuit_hash for r in transcript.results] == list(body.circuit_hashes)
        res._add("circuit_hashes", PASS if ok else FAIL, "" if ok else "circuit hashes differ from transcript")

    if fingerprint is None:
        for name in ("fingerprint_hash", "fingerprint_fields", "fingerprint_signature"):
            res._add(name, SKIPPED, "no fingerprint supplied")
    else:
        try:
            ok = fingerprint_hash(fingerprint) == body.fingerprint_sha256
        except (ValueError, TypeError):
            ok = False
        res._add("fingerprint_hash", PASS if ok else FAIL, "" if ok else "fingerprint hash mismatch")
        bad = [
            n
            for n, a, b in (
                ("enrollment_id", fingerprint.enrollment_id, body.enrollment_id),
                ("backend", fingerprint.backend, body.backend_claim),
                ("provider", fingerprint.provider, body.provider),
            )
            if a != b
        ]
        res._add("fingerprint_fields", FAIL if bad else PASS, ("mismatch: " + ", ".join(bad)) if bad else "")
        try:
            ok = verify_fingerprint(fingerprint, trusted_pubkey=trusted_pubkey)
        except (ValueError, TypeError):
            ok = False
        res._add(
            "fingerprint_signature",
            PASS if ok else FAIL,
            "" if ok else "fingerprint is unsigned, badly signed, or not signed by the trusted key",
        )

    if recompute is None:
        res._add("recomputed_evidence", SKIPPED, "no recompute callable supplied")
    elif res.status("transcript_hash") != PASS or res.status("fingerprint_hash") != PASS:
        res._add("recomputed_evidence", FAIL, "inputs do not match the certificate; not recomputed")
    else:
        assert transcript is not None and fingerprint is not None  # checked at the top
        try:
            again = recompute(body, transcript, fingerprint)
            diff = _evidence_diff(body.evidence, again, db_tol)
        except Exception as e:  # noqa: BLE001 - foreign callable; report it, do not crash verification
            diff = f"recompute raised {type(e).__name__}: {e}"
        res._add("recomputed_evidence", FAIL if diff else PASS, diff)
    return res
