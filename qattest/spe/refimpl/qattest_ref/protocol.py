"""Attestation flow: derive a challenge, run it, compute evidence, decide.

`attest` is the whole flow in one call. `run_on` lets a caller run the challenge on a different
backend than the fingerprint claims, which is how the tests and the hardware evaluation play an
impostor device.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Optional, Sequence

from qattest.challenge import derive_challenge, make_nonce
from .evidence import ACCEPT_DB, REJECT_DB, decide, evaluate_groups, expected_db, groups_from_transcript
from qattest.interfaces import DeviceProvider
from qattest.types import Challenge, Evidence, Fingerprint, Transcript, Verdict

DEFAULT_SHOTS = 512
DEFAULT_TTL_S = 3600.0

LIMITATIONS = (
    "The verdict compares this job's probe results with one enrolled fingerprint. It does not show which circuits other jobs ran on.",
    "Without binding, the probes show which device answered the probe circuits, not which device ran any payload.",
    "Detuning and over-rotation count as evidence only until the backend's next calibration. After that the evidence comes from ZZ alone.",
    "The margins over `public` and `ideal` show the responder is not a simulator of the published calibration. Only the margins over `population` and `other:<id>` separate one device from another.",
    "A group of probes that does not follow the model is set aside by the junk mixture and adds no evidence either way.",
)


@dataclass
class Attestation:
    challenge: Challenge
    transcript: Transcript
    evidence: Evidence
    verdict: Verdict
    details: dict[str, Any]


def issue_challenge(
    fingerprint: Fingerprint,
    *,
    shots: int = DEFAULT_SHOTS,
    ttl: float = DEFAULT_TTL_S,
    now: Optional[float] = None,
    stamp_changed: bool = False,
    nonce: Optional[bytes] = None,
    n_circuits: int = 4,
    max_patches: int = 10,
    external_entropy: bytes = b"",
):
    """Fresh challenge and its circuits. `expected_db` assumes ZZ-only evidence when the stamp changed."""
    now = time.time() if now is None else float(now)
    raw = nonce or make_nonce(fingerprint.backend, fingerprint.enrollment_id, now, external_entropy)
    return derive_challenge(
        fingerprint, nonce=raw, issued_at=now, ttl=ttl, shots=shots, n_circuits=n_circuits, max_patches=max_patches,
        expected_db_fn=lambda fp, ch: expected_db(fp, ch, stamp_changed=stamp_changed),
    )


def _wait(provider: DeviceProvider, job_id: str, poll_s: float, timeout_s: float) -> str:
    deadline = time.time() + timeout_s
    st = provider.status(job_id).status
    while st not in ("DONE", "ERROR", "CANCELLED") and time.time() < deadline:
        time.sleep(poll_s)
        st = provider.status(job_id).status
    return st


def attest(
    provider: DeviceProvider,
    fingerprint: Fingerprint,
    *,
    others: Sequence[Fingerprint] = (),
    shots: int = DEFAULT_SHOTS,
    run_on: Optional[str] = None,
    n_circuits: int = 4,
    max_patches: int = 10,
    poll_s: float = 5.0,
    timeout_s: float = 3600.0,
    accept_db: float = ACCEPT_DB,
    reject_db: float = REJECT_DB,
) -> Attestation:
    """Challenge the claimed backend and judge the response against `fingerprint`."""
    public_now = provider.public_calibration(fingerprint.backend)
    changed = public_now.stamp != fingerprint.calibration_stamp
    challenge, circuits = issue_challenge(fingerprint, shots=shots, stamp_changed=changed, n_circuits=n_circuits, max_patches=max_patches)
    handle = provider.submit(run_on or fingerprint.backend, circuits, shots, tags=("qattest", "attest"))
    status = _wait(provider, handle.job_id, poll_s, timeout_s)
    if status != "DONE":
        raise RuntimeError(f"attestation job {handle.job_id} ended with status {status}")
    results = provider.result(handle.job_id)
    meta = provider.job_metadata(handle.job_id) if hasattr(provider, "job_metadata") else {}
    transcript = Transcript(
        challenge_id=challenge.challenge_id, job_id=handle.job_id, backend_reported=handle.backend,
        received_at=time.time(), results=results, job_metadata=meta,
    )
    return judge(fingerprint, challenge, transcript, public_now=public_now, others=others, accept_db=accept_db, reject_db=reject_db)


def judge(
    fingerprint: Fingerprint,
    challenge: Challenge,
    transcript: Transcript,
    *,
    public_now=None,
    others: Sequence[Fingerprint] = (),
    accept_db: float = ACCEPT_DB,
    reject_db: float = REJECT_DB,
) -> Attestation:
    """Evidence and verdict for a finished job."""
    groups = groups_from_transcript(challenge, transcript)
    age = max(0.0, transcript.received_at - fingerprint.created_at)
    changed = public_now is not None and public_now.stamp != fingerprint.calibration_stamp
    evidence, details = evaluate_groups(fingerprint, groups, public_now=public_now, age_s=age, stamp_changed=changed, others=others)
    details["stamp_changed"] = changed
    details["age_s"] = age
    verdict = decide(evidence, stale=challenge.stale, accept_db=accept_db, reject_db=reject_db)
    return Attestation(challenge=challenge, transcript=transcript, evidence=evidence, verdict=verdict, details=details)
