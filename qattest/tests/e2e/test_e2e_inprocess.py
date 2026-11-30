"""Tool functions called in-process, where a provider can be injected and the IBM service patched.

`hardware` runs the hardware-style flow once against `e2e_helpers.QueueProvider` (a simulated
device that demands `confirm=True` and keeps jobs QUEUED until told otherwise) and records every
result; the tests assert on the record. Nothing here uses the network.
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
from pathlib import Path
from typing import Any

import pytest
from e2e_helpers import PLANTED_BACKEND, QueueProvider
from mcp.server.mcpserver.exceptions import ToolError

from qattest import mcp_server as tools
from qattest.certificate import sign_fingerprint
from qattest.protocol import Verifier
from qattest.providers.sim import SimProvider

HW_NAME = "fakehw_torino"  # no sim: prefix, so the tools route it to the "ibm" provider slot
PAYLOAD_QASM3 = """
OPENQASM 3.0;
include "stdgates.inc";
bit[2] c;
sx $20;
rz(0.5) $20;
delay[100dt] $20;
cz $20, $21;
c[0] = measure $20;
c[1] = measure $21;
"""


@pytest.fixture(scope="module")
def hardware(tmp_path_factory) -> dict[str, Any]:
    home = tmp_path_factory.mktemp("hw_home")
    saved = {k: os.environ.get(k) for k in ("QATTEST_EXPECTED_DB_SIMS", "QATTEST_ATTESTABILITY_SIMS")}
    os.environ.update(QATTEST_EXPECTED_DB_SIMS="0", QATTEST_ATTESTABILITY_SIMS="2")
    provider = QueueProvider(SimProvider(seed=7), HW_NAME, "sim:fake_torino#2")
    rec: dict[str, Any] = {"home": home, "provider": provider}
    try:
        svc = tools.configure(home, ibm=provider)
        # enrollment in steps: plan, submit, pending, enrolled
        rec["plan"] = tools.enroll_device(HW_NAME, "quick")
        rec["submissions_after_plan"] = list(provider.submissions)
        rec["submitted"] = tools.enroll_device(HW_NAME, "quick", confirm=True)
        rec["submissions_after_confirm"] = list(provider.submissions)
        rec["pending_listed"] = tools.list_enrollments()
        rec["pending"] = tools.enroll_device(HW_NAME, "quick", confirm=True)  # confirm again must not resubmit
        rec["submissions_after_pending"] = list(provider.submissions)
        provider.finish()
        rec["enrolled"] = tools.enroll_device(HW_NAME, "quick")
        rec["submissions_after_enrolled"] = list(provider.submissions)
        rec["pending_files_after"] = sorted(p.name for p in svc.work("enrollments").iterdir())
        eid = rec["enrolled"].enrollment_id

        # attestation in steps: plan, submit, pending, verified
        provider.finished = False
        rec["challenge"] = tools.create_challenge(eid)
        cid = rec["challenge"].challenge_id
        rec["submit_plan"] = tools.submit_challenge(cid)
        rec["submissions_after_submit_plan"] = list(provider.submissions)
        rec["submit"] = tools.submit_challenge(cid, confirm=True)
        rec["status_queued"] = tools.job_status(challenge_id=cid)
        rec["verify_pending"] = tools.verify_result(cid)
        rec["used_while_pending"] = svc.verifier.registry.is_used(cid)
        provider.finish()
        rec["status_done"] = tools.job_status(job_id=rec["submit"].job_id)
        rec["verify"] = tools.verify_result(cid)

        # payload-bound challenge from OpenQASM 3 (created only)
        rec["bound"] = tools.create_challenge(eid, binding="circuit", payload_qasm3=PAYLOAD_QASM3)
        rec["bound_circuits"] = tools.load_qpy(rec["bound"].circuits_qpy_path)
        rec["second_challenge"] = tools.create_challenge(eid)
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    yield rec
    tools.configure()


def test_hardware_enrollment_plan_submits_nothing(hardware):
    plan = hardware["plan"]
    assert plan.status == "plan" and plan.enrollment_id is None and plan.simulated is False
    assert plan.plan.circuits > 20 and plan.plan.shots == 1024 and plan.plan.jobs == 1
    assert plan.plan.est_qpu_seconds > 0 and "Nothing was submitted" in plan.message
    assert hardware["submissions_after_plan"] == []


def test_hardware_enrollment_submits_once_and_never_waits(hardware):
    submitted = hardware["submitted"]
    assert submitted.status == "submitted" and len(submitted.jobs) == 1
    assert hardware["submissions_after_confirm"] == [submitted.plan.circuits]
    (listed,) = hardware["pending_listed"].pending
    assert listed.backend == HW_NAME and listed.job_ids == [submitted.jobs[0].job_id]
    assert hardware["pending_listed"].enrollments == []

    pending = hardware["pending"]
    assert pending.status == "pending" and pending.enrollment_id is None
    assert [j.status for j in pending.jobs] == ["QUEUED"]
    assert hardware["submissions_after_pending"] == hardware["submissions_after_confirm"]  # nothing resubmitted


def test_hardware_enrollment_completes_when_jobs_are_done(hardware):
    enrolled = hardware["enrolled"]
    assert enrolled.status == "enrolled" and enrolled.backend == HW_NAME
    assert enrolled.provider == "simulated"  # the label the jobs carried, not the name's prefix
    assert enrolled.patches >= 8 and enrolled.attestability_db > 30.0
    assert hardware["submissions_after_enrolled"] == hardware["submissions_after_confirm"]
    assert hardware["pending_files_after"] == []


def test_hardware_attestation_in_steps(hardware):
    plan = hardware["submit_plan"]
    assert plan.status == "plan" and plan.submitted is False and plan.job_id is None
    assert plan.plan.circuits == 4 and plan.plan.shots == 512 and plan.plan.est_qpu_seconds > 0
    assert hardware["submissions_after_submit_plan"] == hardware["submissions_after_confirm"]

    submit = hardware["submit"]
    assert submit.status == "submitted" and submit.job_status == "QUEUED" and submit.simulated is False
    assert hardware["status_queued"].status == "QUEUED"

    pending = hardware["verify_pending"]
    assert pending.status == "pending" and pending.job_status == "QUEUED" and pending.verdict is None
    assert pending.certificate_path is None
    assert hardware["used_while_pending"] is False  # the challenge is not consumed by a pending job

    assert hardware["status_done"].status == "DONE"
    assert hardware["status_done"].challenge_id == hardware["challenge"].challenge_id
    verified = hardware["verify"]
    assert verified.status == "verified" and verified.verdict == "ACCEPT"
    assert verified.results_fetched_by_verifier is True and verified.provider == "simulated"
    assert Path(verified.certificate_path).is_file() and Path(verified.transcript_path).is_file()


def test_payload_from_qasm3_is_bound(hardware):
    bound = hardware["bound"]
    assert bound.binding == "circuit" and "bound" in bound.circuit_kinds
    circuits = hardware["bound_circuits"]
    assert all(c.num_qubits == 133 for c in circuits)
    carrier = circuits[bound.circuit_kinds.index("bound")]
    assert {reg.name for reg in carrier.cregs} == {"c", "att"}


def test_payload_and_binding_must_agree(hardware):
    tools.configure(hardware["home"], ibm=hardware["provider"])
    eid = hardware["enrolled"].enrollment_id
    with pytest.raises(ToolError, match="needs a payload"):
        tools.create_challenge(eid, binding="job")
    with pytest.raises(ToolError, match="needs binding"):
        tools.create_challenge(eid, payload_qasm3=PAYLOAD_QASM3)
    with pytest.raises(ToolError, match="could not be parsed"):
        tools.create_challenge(eid, binding="job", payload_qasm3="this is not qasm")
    with pytest.raises(ToolError, match="shots must be"):
        tools.create_challenge(eid, shots=0)


def test_ibm_plan_constructs_no_service(hardware, monkeypatch):
    """Without an injected provider the real `IBMProvider` is used. A plan must come back without
    `QiskitRuntimeService` ever being constructed."""
    import qiskit_ibm_runtime

    constructed = []

    class Tripwire:
        def __init__(self, *args, **kwargs):
            constructed.append((args, kwargs))
            raise AssertionError("QiskitRuntimeService must not be constructed for a plan")

    monkeypatch.setattr(qiskit_ibm_runtime, "QiskitRuntimeService", Tripwire)
    svc = tools.configure(hardware["home"])  # no injected providers
    cid = hardware["second_challenge"].challenge_id

    result = tools.submit_challenge(cid)
    assert result.status == "plan" and result.submitted is False and result.contacted_provider is False
    assert result.plan.circuits == 4 and result.plan.est_qpu_seconds > 0
    cost = tools.estimate_cost(enrollment_id=hardware["enrolled"].enrollment_id)
    assert cost.plan.circuits == 4
    assert tools.list_enrollments().enrollments[0].backend == HW_NAME
    assert constructed == [] and svc.ibm_service_constructed() is False
    assert not svc.job_path(cid).exists()

    # with confirm the provider is needed: the tripwire proves that this is where the service starts
    with pytest.raises(ToolError, match="^The operation failed: QiskitRuntimeService must not be constructed"):
        tools.submit_challenge(cid, confirm=True)
    assert len(constructed) == 1 and constructed[0] == ((), {})  # built without arguments: no token passed
    assert not svc.job_path(cid).exists()


def test_results_file_shapes(hardware, tmp_path):
    """`verify_result(counts_path=...)` input: bare counts, registers, and a wrong length."""
    svc = tools.configure(hardware["home"], ibm=hardware["provider"])
    challenge = svc.verifier.registry.load_challenge(hardware["second_challenge"].challenge_id)
    n = len(challenge.circuits)
    bare = tmp_path / "bare.json"
    bare.write_text(json.dumps([{"0": challenge.shots}] * n))
    t = tools.transcript_from_file(bare, challenge, None)
    assert [r.circuit_hash for r in t.results] == [c.circuit_hash for c in challenge.circuits]
    assert all(r.shots == challenge.shots and r.registers == {"att": {"0": challenge.shots}} for r in t.results)
    assert t.backend_reported == challenge.backend and t.job_id == "external"

    wrapped = tmp_path / "wrapped.json"
    wrapped.write_text(json.dumps({"job_id": "abc", "results": [{"registers": {"att": {"1": 5}}, "shots": 5}] * n}))
    t = tools.transcript_from_file(wrapped, challenge, "ignored")
    assert t.job_id == "abc" and t.results[0].shots == 5

    short = tmp_path / "short.json"
    short.write_text(json.dumps([{"0": 1}]))
    with pytest.raises(ValueError, match="results"):
        tools.transcript_from_file(short, challenge, None)


def test_ids_cannot_escape_the_work_directory(hardware):
    svc = tools.configure(hardware["home"], ibm=hardware["provider"])
    for bad in ("../x", "a/b", "", "x" * 200):
        with pytest.raises(ValueError):
            svc.circuits_path(bad)
        with pytest.raises(ToolError):
            tools.submit_challenge(bad)
    assert Path(hardware["verify"].certificate_path).parent == hardware["home"] / "work" / "certificates"


# --- regressions: concurrent submissions -------------------------------------------------------------


def _race(fn, n: int = 3) -> list[Any]:
    """Call `fn` from `n` threads released together; returns each result or the exception raised."""
    out: list[Any] = [None] * n
    barrier = threading.Barrier(n)

    def run(i: int) -> None:
        barrier.wait()
        try:
            out[i] = fn()
        except Exception as exc:  # noqa: BLE001 - the test inspects it
            out[i] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


def test_concurrent_submit_challenge_submits_one_job(hardware, monkeypatch):
    """Three threads confirm the same hardware challenge: one job, the others are refused with its id."""
    monkeypatch.setenv("QATTEST_EXPECTED_DB_SIMS", "0")
    provider = hardware["provider"]
    svc = tools.configure(hardware["home"], ibm=provider)
    cid = tools.create_challenge(hardware["enrolled"].enrollment_id).challenge_id
    before = len(provider.submissions)

    results = _race(lambda: tools.submit_challenge(cid, confirm=True))

    winners = [r for r in results if isinstance(r, tools.SubmitResult)]
    losers = [r for r in results if isinstance(r, ToolError)]
    assert len(winners) == 1 and len(losers) == 2, results
    assert len(provider.submissions) == before + 1
    job_id = winners[0].job_id
    assert all(f"already submitted as job {job_id}" in str(e) for e in losers)
    assert json.loads(svc.job_path(cid).read_text())["job_id"] == job_id
    assert not svc.claim_path(cid).exists()
    with pytest.raises(ToolError, match="already submitted"):
        tools.submit_challenge(cid, confirm=True)
    assert len(provider.submissions) == before + 1


def test_concurrent_enroll_device_submits_one_enrollment(hardware):
    """Three threads confirm the same hardware enrollment: its jobs are sent once."""
    provider = hardware["provider"]
    svc = tools.configure(hardware["home"], ibm=provider)
    before = len(provider.submissions)
    shots = 256  # a pending enrollment is keyed by backend/profile/shots; this one is new
    was_finished, provider.finished = provider.finished, False  # the new jobs stay QUEUED
    try:
        results = _race(lambda: tools.enroll_device(HW_NAME, "quick", confirm=True, shots=shots))
        statuses = sorted(getattr(r, "status", repr(r)) for r in results)
        assert statuses.count("submitted") == 1, statuses
        assert set(statuses) <= {"submitted", "busy", "pending"}, statuses
        assert len(provider.submissions) == before + 1
        submitted = next(r for r in results if r.status == "submitted")
        for other in (r for r in results if r.status == "busy"):
            assert other.jobs == [] and "Nothing was submitted by this call" in other.message
        (listed,) = [p for p in tools.list_enrollments().pending if p.shots == shots]
        assert listed.job_ids == [j.job_id for j in submitted.jobs]
        # a later confirm=True finds the pending enrollment and submits nothing
        assert tools.enroll_device(HW_NAME, "quick", confirm=True, shots=shots).status == "pending"
        assert len(provider.submissions) == before + 1
    finally:
        provider.finished = was_finished
        svc.pending_path(HW_NAME, "quick", shots).unlink(missing_ok=True)


def test_enrollment_lock_is_not_waited_for(hardware):
    """While another call (thread or process) holds the enrollment lock, enroll_device returns
    "busy" at once and contacts no provider."""
    provider = hardware["provider"]
    svc = tools.configure(hardware["home"], ibm=provider)
    before = (len(provider.submissions), provider.status_calls)
    key = svc.pending_path(HW_NAME, "quick", 300).stem
    with tools._exclusive(svc.lock_path("enroll", key)):
        with pytest.raises(tools.Busy), tools._exclusive(svc.lock_path("enroll", key), wait=False):
            pass
        result = tools.enroll_device(HW_NAME, "quick", confirm=True, shots=300)
    assert result.status == "busy" and result.enrollment_id is None
    assert (len(provider.submissions), provider.status_calls) == before
    assert not svc.pending_path(HW_NAME, "quick", 300).exists()


def test_interrupted_submissions_are_reported_not_repeated(hardware, monkeypatch):
    """State left by a process that died between the provider call and the job record."""
    monkeypatch.setenv("QATTEST_EXPECTED_DB_SIMS", "0")
    provider = hardware["provider"]
    svc = tools.configure(hardware["home"], ibm=provider)
    before = len(provider.submissions)

    # challenge: a claim without a job record
    cid = tools.create_challenge(hardware["enrolled"].enrollment_id).challenge_id
    svc.claim_path(cid).write_text(json.dumps({"challenge_id": cid, "started_at": 0.0, "pid": 1}))
    assert tools.submit_challenge(cid).status == "plan"
    with pytest.raises(ToolError, match="did not record a job id"):
        tools.submit_challenge(cid, confirm=True)
    assert len(provider.submissions) == before and not svc.job_path(cid).exists()

    # enrollment: fewer job ids than planned jobs
    path = svc.pending_path(HW_NAME, "quick", 128)
    pending = {"backend": HW_NAME, "profile": "quick", "shots": 128, "submitted_at": 1.0, "planned_jobs": 2, "public": {}}
    path.write_text(json.dumps({**pending, "jobs": [{"job_id": "hw-lost-1", "circuit_hashes": []}]}))
    try:
        result = tools.enroll_device(HW_NAME, "quick", confirm=True, shots=128)
        assert result.status == "failed" and "interrupted after 1 of 2" in result.message and "hw-lost-1" in result.message
        assert len(provider.submissions) == before and not path.exists()
    finally:
        path.unlink(missing_ok=True)
        path.with_suffix(".failed").unlink(missing_ok=True)


def test_failed_provider_call_records_nothing_and_can_be_retried(hardware, monkeypatch):
    monkeypatch.setenv("QATTEST_EXPECTED_DB_SIMS", "0")
    provider = hardware["provider"]
    svc = tools.configure(hardware["home"], ibm=provider)
    cid = tools.create_challenge(hardware["enrolled"].enrollment_id).challenge_id
    before = len(provider.submissions)

    def refuse(*args, **kwargs):
        raise ConnectionError("no route to provider")

    with monkeypatch.context() as patch:
        patch.setattr(provider, "submit", refuse)
        with pytest.raises(ToolError, match="no route to provider"):
            tools.submit_challenge(cid, confirm=True)
        with pytest.raises(ToolError, match="no route to provider"):
            tools.enroll_device(HW_NAME, "quick", confirm=True, shots=200)
    assert not svc.job_path(cid).exists() and not svc.claim_path(cid).exists()
    assert not svc.pending_path(HW_NAME, "quick", 200).exists()
    assert tools.submit_challenge(cid, confirm=True).status == "submitted"
    assert len(provider.submissions) == before + 1


def test_job_is_recorded_when_the_attempt_log_fails_after_submission(hardware, monkeypatch):
    """Regression: the provider accepted the job, the attempt log could not be written, the job
    handle was lost, the claim file was removed, and a second call submitted a second job."""
    monkeypatch.setenv("QATTEST_EXPECTED_DB_SIMS", "0")
    provider = hardware["provider"]
    svc = tools.configure(hardware["home"], ibm=provider)
    cid = tools.create_challenge(hardware["enrolled"].enrollment_id).challenge_id
    before = len(provider.submissions)

    def broken(record, *, now=None):
        raise OSError("log is read-only")

    with monkeypatch.context() as patch:
        patch.setattr(svc.verifier.registry, "append_attempt", broken)
        with pytest.raises(ToolError, match="was submitted, but the attempt log could not be written"):
            tools.submit_challenge(cid, confirm=True)
    assert len(provider.submissions) == before + 1
    record = json.loads(svc.job_path(cid).read_text())
    assert record["challenge_id"] == cid and not svc.claim_path(cid).exists()
    with pytest.raises(ToolError, match=f"already submitted as job {record['job_id']}"):
        tools.submit_challenge(cid, confirm=True)
    assert len(provider.submissions) == before + 1
    assert tools.job_status(challenge_id=cid).job_id == record["job_id"]


# --- regressions: results supplied as a file for a hardware ("ibm") enrollment -----------------------


@pytest.fixture
def ibm_home(hardware, tmp_path, monkeypatch):
    """A fresh home whose only enrollment is labelled "ibm": the fingerprint fitted by `hardware`
    (device sim:fake_torino#2), relabelled and signed with the new home's key. Kept in its own
    home because next to the original it would be a perfect "other device" alternative."""
    monkeypatch.setenv("QATTEST_EXPECTED_DB_SIMS", "0")
    source = Verifier(hardware["home"], expected_db_sims=0).fingerprint(hardware["enrolled"].enrollment_id)
    svc = tools.configure(tmp_path / "ibm_home")
    planted = source.model_copy(
        update={
            "enrollment_id": "planted" + source.enrollment_id[:24],
            "backend": PLANTED_BACKEND,
            "provider": "ibm",
            "public": source.public.model_copy(update={"backend": PLANTED_BACKEND}),
            "exposure": {},
            "signature": None,
            "signer_pubkey": None,
        }
    )
    svc.verifier.registry.save_fingerprint(sign_fingerprint(planted, svc.verifier.keys))
    yield svc, planted.enrollment_id
    tools.configure()


def test_counts_file_for_ibm_enrollment_is_judged_and_bad_files_consume_nothing(ibm_home, tmp_path):
    """Regression: bare counts for an "ibm" enrollment failed after the challenge was consumed."""
    svc, eid = ibm_home
    used = svc.verifier.registry.is_used
    challenge = tools.create_challenge(eid)
    cid, n = challenge.challenge_id, challenge.circuits
    circuits = tools.load_qpy(challenge.circuits_qpy_path)
    device = SimProvider(seed=5)
    answers = device.result(device.submit("sim:fake_torino#2", circuits, challenge.shots).job_id)
    counts = [r.registers["att"] for r in answers]

    def write(name: str, content: Any) -> str:
        path = tmp_path / name
        path.write_text(json.dumps(content))
        return str(path)

    # files that cannot be judged: an error that says so, and the challenge stays open
    for name, content, expect in (
        ("width.json", [{"00": challenge.shots}] * n, "does not have"),
        ("shots.json", [{k: 2 * v for k, v in c.items()} for c in counts], "shots"),
        ("label.json", {"job_metadata": {"provider": "simulated"}, "results": counts}, "labelled provider 'simulated'"),
        ("backend.json", {"backend_reported": "ibm_elsewhere", "results": counts}, "ibm_elsewhere"),
    ):
        with pytest.raises(ToolError, match=expect) as err:
            tools.verify_result(cid, counts_path=write(name, content))
        assert "Nothing was consumed" in str(err.value), name
        assert used(cid) is False, name
    with pytest.raises(ToolError, match="results"):
        tools.verify_result(cid, counts_path=write("short.json", counts[:-1]))
    assert used(cid) is False

    # the documented shape: a bare list of counts, no provider named anywhere
    result = tools.verify_result(cid, counts_path=write("counts.json", counts))
    assert result.status == "verified" and result.verdict == "ACCEPT", result.message
    assert result.provider == "ibm" and result.simulated is False
    assert result.results_fetched_by_verifier is False and result.provider_assumed is True
    assert "assumed from the enrollment" in result.message
    assert any("supplied by the caller" in line for line in result.limitations)
    assert used(cid) is True
    stored = json.loads(Path(result.transcript_path).read_text())
    assert stored["job_metadata"] == {"provider": "ibm", "provider_label_source": tools.PROVIDER_ASSUMED}
    assert tools.verify_certificate(path=result.certificate_path).fully_verified is True

    with pytest.raises(ToolError, match="already verified"):
        tools.verify_result(cid, counts_path=write("again.json", counts))


def test_provider_label_of_supplied_results(hardware, tmp_path):
    """A label in the file is kept as given; a missing one is filled from the enrollment and marked."""
    svc = tools.configure(hardware["home"], ibm=hardware["provider"])
    challenge = svc.verifier.registry.load_challenge(hardware["second_challenge"].challenge_id)
    entries = [{"registers": {"att": {"0": challenge.shots}}}] * len(challenge.circuits)

    def read(name: str, content: Any, **kwargs: Any):
        path = tmp_path / name
        path.write_text(json.dumps(content))
        return tools.transcript_from_file(path, challenge, None, **kwargs)

    labelled = read("labelled.json", {"job_id": "d1abc", "job_metadata": {"provider": "ibm", "x": 1}, "results": entries}, enrolled_provider="ibm")
    assert labelled.job_metadata == {"provider": "ibm", "x": 1} and labelled.job_id == "d1abc"
    kept = read("other.json", {"job_metadata": {"provider": "simulated"}, "results": entries}, enrolled_provider="ibm")
    assert kept.job_metadata == {"provider": "simulated"}  # not overridden; verify_result refuses the mismatch
    bare = read("bare.json", entries, enrolled_provider="ibm")
    assert bare.job_metadata == {"provider": "ibm", tools.PROVIDER_SOURCE_KEY: tools.PROVIDER_ASSUMED}
    assert read("plain.json", entries).job_metadata == {}  # no enrollment given: nothing is assumed

    full = labelled.model_copy(update={"job_metadata": {}}).model_dump(mode="json")
    assert read("full.json", full, enrolled_provider="ibm").job_metadata == bare.job_metadata
    with pytest.raises(ValueError, match="job_metadata"):
        read("meta.json", {"job_metadata": [1], "results": entries}, enrolled_provider="ibm")


def test_job_status_rejects_strings_that_are_not_job_ids(hardware):
    provider = hardware["provider"]
    tools.configure(hardware["home"], ibm=provider)
    calls = provider.status_calls
    for bad in ("../../x", "a b", ""):
        with pytest.raises(ToolError, match="not a valid job id"):
            tools.job_status(job_id=bad)
    assert provider.status_calls == calls


def test_job_status_refuses_a_job_id_shared_by_two_challenges(tmp_path):
    """Simulated job ids repeat between processes ("sim-000001" is the first job of every
    provider instance), so a job id alone must not pick one of several stored job records."""
    svc = tools.configure(tmp_path / "home", sim=SimProvider(seed=1))
    for cid in ("a" * 32, "b" * 32):
        record = {"challenge_id": cid, "job_id": "sim-000001", "backend": "sim:fake_torino#1", "provider": "simulated"}
        svc.job_path(cid).write_text(json.dumps(record))
    with pytest.raises(ToolError, match="2 challenges have a job with id 'sim-000001'.*challenge_id"):
        tools.job_status(job_id="sim-000001")
    by_challenge = tools.job_status(challenge_id="b" * 32)
    assert by_challenge.challenge_id == "b" * 32 and by_challenge.status == "DONE"
    svc.job_path("a" * 32).unlink()
    assert tools.job_status(job_id="sim-000001").challenge_id == "b" * 32


def test_verify_result_rejects_strings_that_are_not_job_ids(hardware):
    provider = hardware["provider"]
    svc = tools.configure(hardware["home"], ibm=provider)
    cid = hardware["second_challenge"].challenge_id
    calls = provider.status_calls
    for bad in ("../../x", "a b", ""):
        with pytest.raises(ToolError, match="not a valid job id"):
            tools.verify_result(cid, job_id=bad)
    assert provider.status_calls == calls  # the string never reached the provider
    assert not svc.verifier.registry.is_used(cid)


def test_stale_flag_names_shots_and_age_not_only_age(hardware, monkeypatch):
    """One shot per circuit cannot reach ACCEPT on an enrollment that is seconds old: the warning
    must not tell the user that the enrollment is old."""
    monkeypatch.setenv("QATTEST_EXPECTED_DB_SIMS", "1")
    tools.configure(hardware["home"], ibm=hardware["provider"])
    out = tools.create_challenge(hardware["enrolled"].enrollment_id, shots=1)
    assert out.stale is True and out.expected_db < 30.0
    assert "1 shots per circuit" in out.message and "more shots" in out.message
    assert "0.0 h old" in out.message
    assert "the enrollment is stale" not in out.message


def test_impostor_answer_verified_in_the_same_process_is_rejected(hardware, monkeypatch):
    """`answer_with_device` followed by `verify_result` in one process gives a REJECT certificate,
    as it does across processes (the CLI). The enrollment is a copy of the fixture's fingerprint
    under the name of the simulated device behind it; it is removed again because it is a perfect
    "other device" alternative to the fixture's enrollment. For the same reason `expected_db` is
    not simulated here: it would be about 0 dB and flag the challenge stale."""
    monkeypatch.setenv("QATTEST_EXPECTED_DB_SIMS", "0")
    svc = tools.configure(hardware["home"], sim=SimProvider(seed=5), ibm=hardware["provider"])
    v = svc.verifier
    fp = v.fingerprint(hardware["enrolled"].enrollment_id)
    backend = "sim:fake_torino#2"
    planted = fp.model_copy(
        update={
            "enrollment_id": "simcopy" + fp.enrollment_id[:24],
            "backend": backend,
            "provider": "simulated",
            "public": fp.public.model_copy(update={"backend": backend}),
            "signature": None,
            "signer_pubkey": None,
        }
    )
    v.registry.save_fingerprint(sign_fingerprint(planted, v.keys))
    try:
        cid = tools.create_challenge(planted.enrollment_id).challenge_id
        answered = tools.answer_with_device(cid, "stock:fake_torino")
        # the recorded job id marks the substitution; the impostor's own job is still in this process
        assert answered.job_id.startswith(tools.EVAL_JOB_PREFIX)
        assert svc.sim.status("sim-" + answered.job_id.removeprefix(tools.EVAL_JOB_PREFIX)).status == "DONE"
        out = tools.verify_result(cid)
        checked = tools.verify_certificate(path=out.certificate_path)
    finally:
        (Path(hardware["home"]) / "fingerprints" / f"{planted.enrollment_id}.json").unlink()
    assert out.status == "verified" and out.verdict == "REJECT" and out.min_db < out.reject_db
    assert out.results_fetched_by_verifier is False
    assert out.results_source == "evaluation_substitute" and out.evaluation_answered_by == "stock:fake_torino"
    assert out.message.startswith("EVALUATION RUN, NOT AN ATTESTATION")
    assert Path(out.certificate_path).is_file() and out.transcript_path is not None
    # both markers are inside what the certificate signs: the job id directly, the device name through the transcript hash
    body = json.loads(Path(out.certificate_path).read_text())["body"]
    transcript = json.loads(Path(out.transcript_path).read_text())
    assert body["job_id"] == answered.job_id
    assert transcript["job_metadata"][tools.EVAL_KEY] == "stock:fake_torino"
    assert body["transcript_sha256"] == out.transcript_canonical_sha256
    assert checked.authentic is True and checked.accepted is False
    assert checked.evaluation_answered_by == "stock:fake_torino" and "EVALUATION RUN" in checked.message


def test_evaluation_results_cannot_be_laundered_as_supplied_counts(hardware, monkeypatch, tmp_path):
    """Audit finding: the results of an `answer_with_device` run, passed back with `counts_path`
    under a job id of the caller's choosing, gave an ACCEPT certificate without the evaluation
    marker. Supplied counts are now refused for such a challenge, from the job record and, if
    that record is removed, from the attempt log."""
    monkeypatch.setenv("QATTEST_EXPECTED_DB_SIMS", "0")
    svc = tools.configure(hardware["home"], sim=SimProvider(seed=6), ibm=hardware["provider"])
    v = svc.verifier
    fp = v.fingerprint(hardware["enrolled"].enrollment_id)
    backend = "sim:fake_torino#2"
    planted = fp.model_copy(
        update={
            "enrollment_id": "simlaund" + fp.enrollment_id[:24],
            "backend": backend,
            "provider": "simulated",
            "public": fp.public.model_copy(update={"backend": backend}),
            "signature": None,
            "signer_pubkey": None,
        }
    )
    v.registry.save_fingerprint(sign_fingerprint(planted, v.keys))
    try:
        cid = tools.create_challenge(planted.enrollment_id).challenge_id
        answered = tools.answer_with_device(cid, backend)
        entries = [e["record"] for e in v.registry.read_log() if e["record"].get("challenge_id") == cid]
        assert any(r["event"] == tools.EVAL_SUBMIT_EVENT and r["answered_by"] == backend for r in entries)
        stored = json.loads(svc.transcript_path(cid).read_text())
        laundered = tmp_path / "laundered.json"
        laundered.write_text(json.dumps({"results": stored["results"], "job_id": "job-0001", "job_metadata": {"provider": "simulated"}}))
        with pytest.raises(ToolError, match="evaluation run"):
            tools.verify_result(cid, counts_path=str(laundered))
        svc.job_path(cid).unlink()  # the job record is not signed; the attempt log still has the entry
        with pytest.raises(ToolError, match="evaluation run"):
            tools.verify_result(cid, counts_path=str(laundered))
        assert not v.registry.is_used(cid)
        assert answered.job_id.startswith(tools.EVAL_JOB_PREFIX)
        # second audit variant: job record and stored transcript both rewritten to look honest
        stored["job_id"] = "sim-deadbeef-000001"
        stored["job_metadata"] = {"provider": "simulated"}
        svc.transcript_path(cid).write_text(json.dumps(stored))
        svc.job_path(cid).write_text(json.dumps({"challenge_id": cid, "job_id": "sim-deadbeef-000001", "backend": backend, "provider": "simulated"}))
        with pytest.raises(ToolError, match="changed after submission"):
            tools.verify_result(cid)
        assert not v.registry.is_used(cid)
    finally:
        (Path(hardware["home"]) / "fingerprints" / f"{planted.enrollment_id}.json").unlink()


def test_default_simulated_job_ids_do_not_repeat_between_provider_instances(hardware):
    """The CLI runs one process per command, each with its own simulated provider. The tools wrap
    that provider so that its job ids carry a per-process token."""
    a = tools._ProcessSim(SimProvider(seed=1), "aaaa1111")
    b = tools._ProcessSim(SimProvider(seed=1), "bbbb2222")
    circuit = tools.load_qpy(hardware["second_challenge"].circuits_qpy_path)[0]
    ja, jb = a.submit("stock:fake_torino", [circuit], 8), b.submit("stock:fake_torino", [circuit], 8)
    assert ja.job_id == "sim-aaaa1111-000001" and jb.job_id == "sim-bbbb2222-000001"
    assert a.status(ja.job_id).job_id == ja.job_id and len(a.result(ja.job_id)) == 1
    assert a.job_metadata(ja.job_id)["shots"] == 8
    for foreign in (jb.job_id, "sim-000001"):
        with pytest.raises(KeyError):
            a.status(foreign)
    # the service wraps the provider it creates itself; an injected provider is used as it is
    assert isinstance(tools.Service("unused-home").sim, tools._ProcessSim)
    injected = SimProvider(seed=1)
    assert tools.Service("unused-home", sim=injected).sim is injected


class NoAccountProvider:
    """Stands for the IBM provider on a machine without a saved account: every call that needs
    the service raises the error qiskit-ibm-runtime raises (matched by class name)."""

    def __init__(self):
        self.calls = 0

    def public_calibration(self, backend):
        self.calls += 1
        raise type("AccountNotFoundError", (Exception,), {})("Unable to find account.")

    list_devices = submit = status = result = public_calibration


@pytest.mark.parametrize("confirm", [False, True], ids=["plan", "confirm"])
def test_failed_enrollment_leaves_no_lock_and_no_key(tmp_path, confirm):
    home = tmp_path / "home"
    provider = NoAccountProvider()
    tools.configure(home, ibm=provider)
    try:
        with pytest.raises(ToolError) as err:
            tools.enroll_device("ibm_no_account", "quick", confirm=confirm)
        text = str(err.value)
        assert text.startswith("No IBM Quantum account was found, so nothing was sent to IBM.")
        assert "QiskitRuntimeService.save_account(" in text and "QISKIT_IBM_TOKEN" in text and "QISKIT_IBM_INSTANCE" in text
        assert "AccountNotFoundError" not in text and provider.calls == 1
        with pytest.raises(ToolError, match="^No IBM Quantum account was found"):
            tools.estimate_cost(backend="ibm_no_account")
        listed = tools.list_enrollments()  # read-only: creates no key either
        assert listed.enrollments == [] and listed.pending == [] and listed.unreadable == []
        files = [p for p in home.rglob("*") if p.is_file()]
        assert files == [], files  # no lock file, no verifier key, no pending enrollment
    finally:
        tools.configure()


def test_enrollment_lock_file_exists_only_while_an_enrollment_is_pending(hardware):
    """Plan only: no lock file is left. Submitted and pending: the lock file stays (the pending
    enrollment is real). Enrolled: it is removed with the pending file."""
    provider = hardware["provider"]
    svc = tools.configure(hardware["home"], ibm=provider)
    was_finished, shots = provider.finished, 310
    lock = svc.lock_path("enroll", svc.pending_path(HW_NAME, "quick", shots).stem)
    try:
        provider.finished = False
        assert tools.enroll_device(HW_NAME, "quick", shots=shots).status == "plan"
        assert not lock.exists()
        assert tools.enroll_device(HW_NAME, "quick", confirm=True, shots=shots).status == "submitted"
        assert lock.exists() and svc.pending_path(HW_NAME, "quick", shots).exists()
        # a lock file that was deleted by its holder is not mistaken for a held lock by the next caller
        with tools._exclusive(lock, remove_if=lambda: True):
            pass
        assert not lock.exists()
        assert tools.enroll_device(HW_NAME, "quick", shots=shots).status == "pending"
    finally:
        provider.finished = was_finished
        svc.pending_path(HW_NAME, "quick", shots).unlink(missing_ok=True)
        lock.unlink(missing_ok=True)


def test_cli_wording_is_selected_by_configure(hardware):
    """The same tool function names MCP tools or `qattest` commands, depending on the front end."""
    eid = hardware["enrolled"].enrollment_id
    try:
        tools.configure(hardware["home"], ibm=hardware["provider"], front="cli")
        cli_text = tools.submit_challenge(hardware["second_challenge"].challenge_id).message
        with pytest.raises(ToolError, match="no enrollment with id 'nosuch'.*`qattest enrollments`"):
            tools.create_challenge("nosuch")
        tools.configure(hardware["home"], ibm=hardware["provider"])
        mcp_text = tools.submit_challenge(hardware["second_challenge"].challenge_id).message
        with pytest.raises(ToolError, match="no enrollment with id 'nosuch'.*list_enrollments"):
            tools.create_challenge("nosuch")
        with pytest.raises(ToolError, match="no challenge with id 'nosuch'.*create_challenge"):
            tools.submit_challenge("nosuch")
    finally:
        tools.configure()
    assert "`qattest submit CHALLENGE_ID --confirm`" in cli_text and "submit_challenge" not in cli_text
    assert "submit_challenge again with confirm=True" in mcp_text and "qattest" not in mcp_text
    assert eid  # the enrollment itself was not touched
    with pytest.raises(ValueError, match="front must be one of"):
        tools.Service("unused-home", front="web")


def test_stopped_suite_returns_what_had_finished(monkeypatch):
    """The suite process is stopped at the time limit (not later) and the attackers that had
    finished by then are reported; the others are named as not tested."""
    seen: dict[str, Any] = {}
    partial = {
        "available": True,
        "completed": False,
        "partial": True,
        "planned": ["A1_stock", "A0_ideal", "A2_other_device"],
        "attackers": {"A1_stock": {"accept": {"k": 0, "n": 2}}},
        "accepted_attackers": [],
        "skipped": [],
    }

    def stopped(cmd, **kwargs):
        seen.update(cmd=cmd, timeout=kwargs["timeout"])
        if seen["write"]:
            Path(cmd[cmd.index("--progress-file") + 1]).write_text(json.dumps(partial))
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(tools, "adversary_available", lambda: True)
    monkeypatch.setattr(tools.subprocess, "run", stopped)
    monkeypatch.setenv("QATTEST_SUITE_BUDGET_S", "500")  # cannot raise the limit

    seen["write"] = True
    out = tools.run_adversary_suite()
    assert seen["timeout"] == tools.SUITE_BUDGET_S == 60.0
    assert float(seen["cmd"][seen["cmd"].index("--time-budget") + 1]) < seen["timeout"]
    assert out.timed_out is True and out.completed is False and out.available is True
    assert list(out.report["attackers"]) == ["A1_stock"]
    assert [e["attacker"] for e in out.report["skipped"]] == ["A0_ideal", "A2_other_device"]
    assert "stopped" in out.message and "NOT tested: A0_ideal, A2_other_device" in out.message

    seen["write"] = False
    out = tools.run_adversary_suite()
    assert out.timed_out is True and out.completed is False and out.report is None
    assert "no attacker was tested" in out.message


class _StubInner:
    """Inner provider of `_ReplayProvider`: records result() keywords, reports job finish times."""

    def __init__(self, stamp: str, finished: dict[str, str | None]):
        self.stamp, self.finished, self.calls = stamp, finished, []

    def public_calibration(self, backend):
        return SimProvider(seed=1).public_calibration("sim:fake_torino#1").model_copy(update={"stamp": self.stamp})

    def result(self, job_id, *, circuit_hashes=None):
        self.calls.append((job_id, circuit_hashes))
        return []

    def job_metadata(self, job_id):
        done = self.finished.get(job_id)
        return {} if done is None else {"metrics": {"timestamps": {"finished": done}}}


def test_replay_provider_passes_recorded_hashes_and_judges_recalibration_by_run_time():
    """Audit findings (hardware path): a later process re-fitting an enrollment did not pass the
    circuit hashes recorded at submission to `result`, and any stamp change between submission and
    the fit discarded the enrollment, even when every job had finished before the recalibration."""
    first = SimProvider(seed=1).public_calibration("sim:fake_torino#1").model_copy(update={"stamp": "2026-01-01T00:00:00Z"})
    jobs = [{"job_id": "j1", "circuit_hashes": ["h1", "h2"]}, {"job_id": "j2", "circuit_hashes": ["h3"]}]
    # recalibrated at 05:00, both jobs finished before: the stamp of the submission is kept
    inner = _StubInner("2026-01-01T05:00:00Z", {"j1": "2026-01-01T01:00:00Z", "j2": "2026-01-01T02:30:00.5+00:00"})
    replay = tools._ReplayProvider(inner, first, jobs, "ibm")
    assert replay.public_calibration("b").stamp == first.stamp
    assert replay.public_calibration("b").stamp == first.stamp
    replay.result("j2")
    assert inner.calls == [("j2", ["h3"])]
    # one job finished after the recalibration, or a finish time is missing: the change is reported
    for finished in ({"j1": "2026-01-01T01:00:00Z", "j2": "2026-01-01T06:00:00Z"}, {"j1": "2026-01-01T01:00:00Z"}):
        replay = tools._ReplayProvider(_StubInner("2026-01-01T05:00:00Z", finished), first, jobs, "ibm")
        replay.public_calibration("b")
        assert replay.public_calibration("b").stamp == "2026-01-01T05:00:00Z"


def test_unreadable_enrollment_results_keep_the_pending_enrollment(tmp_path, monkeypatch):
    """Audit finding: if the results of finished (paid) enrollment jobs could not be decoded, the
    pending enrollment was renamed to .failed and could not be fitted again. It is now kept."""
    from qattest.providers.base import ResultUnavailable

    class Flaky(QueueProvider):
        fail = True

        def result(self, job_id):
            if self.fail:
                raise ResultUnavailable(job_id, "inputs could not be decoded")
            return super().result(job_id)

    monkeypatch.setenv("QATTEST_EXPECTED_DB_SIMS", "0")
    monkeypatch.setenv("QATTEST_ATTESTABILITY_SIMS", "0")
    provider = Flaky(SimProvider(seed=9), "ibm_flaky", "sim:fake_torino#3")
    try:
        svc = tools.configure(tmp_path / "home", ibm=provider)
        assert tools.enroll_device("ibm_flaky", "quick", confirm=True).status == "submitted"
        provider.finish()
        failed = tools.enroll_device("ibm_flaky", "quick")
        assert failed.status == "failed" and "was kept" in failed.message
        assert [p.suffix for p in svc.work("enrollments").iterdir() if not p.name.endswith(".lock")] == [".json"]
        provider.fail = False
        done = tools.enroll_device("ibm_flaky", "quick")
        assert done.status == "enrolled" and len(provider.submissions) == 1
    finally:
        tools.configure()


def test_mcp_confirm_must_be_a_real_boolean(tmp_path):
    """Audit finding: the MCP argument validation turned "yes", 1 or "on" into confirm=True before
    the provider's `confirm is not True` check. The tool parameters are now StrictBool."""
    import asyncio

    provider = QueueProvider(SimProvider(seed=3), "ibm_strict", "sim:fake_torino#1")
    try:
        tools.configure(tmp_path / "home", ibm=provider)
        server = tools.build_server()

        async def call(value):
            try:
                await server.call_tool("enroll_device", {"backend": "ibm_strict", "confirm": value})
            except ToolError as exc:
                return str(exc)
            return "ok"

        for value in ("yes", "true", 1, "1", "on"):
            assert "valid bool" in asyncio.run(call(value))
        assert provider.submissions == []
    finally:
        tools.configure()
