"""The MCP server over stdio: tool surface, honest flow, tampering, impostor, IBM guard rails.

All tests read the record of one session (fixture `flow` in conftest.py).
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path

import pytest
from e2e_helpers import FORBIDDEN_ARGUMENT_WORDS, HONEST, PLANTED_BACKEND, ROOT
from mcp import Client, StdioServerParameters

from qattest.canonical import sha256_hex
from qattest.registry import Registry

EXPECTED_TOOLS = {
    "list_devices",
    "estimate_cost",
    "enroll_device",
    "list_enrollments",
    "create_challenge",
    "submit_challenge",
    "job_status",
    "verify_result",
    "verify_certificate",
    "run_adversary_suite",
}


def ok(flow, key):
    call = flow[key]
    assert not call.is_error, f"{key} failed: {call.error}"
    return call.data


def failed(flow, key) -> str:
    call = flow[key]
    assert call.is_error, f"{key} unexpectedly succeeded: {call.data}"
    return call.error


# --- tool surface ---------------------------------------------------------------------------------


def test_tools_are_listed_with_descriptions_and_schemas(flow):
    tools = {t.name: t for t in flow["tools"]}
    assert set(tools) == EXPECTED_TOOLS
    for tool in tools.values():
        assert tool.description and len(tool.description) > 200, tool.name
        assert tool.input_schema["type"] == "object"
        assert tool.output_schema, f"{tool.name} has no structured output schema"
    assert "confirm" in tools["enroll_device"].input_schema["properties"]
    assert "confirm" in tools["submit_challenge"].input_schema["properties"]
    assert tools["submit_challenge"].input_schema["properties"]["confirm"]["default"] is False
    assert tools["enroll_device"].input_schema["properties"]["confirm"]["default"] is False
    assert "simulated" in flow["instructions"]


def test_no_tool_takes_a_credential_or_a_module(flow):
    for tool in flow["tools"]:
        for name in tool.input_schema["properties"]:
            assert not any(word in name.lower() for word in FORBIDDEN_ARGUMENT_WORDS), (tool.name, name)


def test_list_devices(flow):
    data = ok(flow, "devices")
    names = {d["name"] for d in data["devices"]}
    assert {"sim:fake_torino#0", "stock:fake_torino", "ideal:fake_torino"} <= names
    assert all(d["simulated"] and d["provider"] == "simulated" for d in data["devices"])
    assert data["ibm_listed"] is False


def test_adversary_suite_reports_honestly(flow):
    """The suite is optional and time-limited, so three outcomes are legitimate: not installed,
    stopped at the limit (report of the attackers that had finished, or none), or a full report.
    Each must be reported as what it is, and a report must account for every attacker of the
    profile as either run or skipped."""
    data = ok(flow, "suite")
    assert data["profile"] == "quick"
    assert data["message"]
    assert flow["suite"].seconds < 45.0  # the process is stopped at 40 s in the test environment
    if not data["available"]:
        assert data["completed"] is False and data["report"] is None and "not installed" in data["message"]
        return
    report = data["report"]
    if data["timed_out"]:
        assert data["completed"] is False and "stopped" in data["message"]
        if report is None:
            assert "no attacker was tested" in data["message"]
            return
    assert report is not None, data["message"]  # available and not stopped: there must be a report
    ran = set(report["attackers"])
    skipped = {entry["attacker"] for entry in report["skipped"]}
    assert not (ran & skipped) and (ran | skipped) == set(report["planned"]) and "A1_stock" in ran
    assert data["completed"] is (not skipped and not data["timed_out"])
    assert "simulated" in data["message"]
    for name in skipped:
        assert name in data["message"]  # what was not run is said in the text an agent reads
    # the honest device is accepted; no reference attacker without device access is
    assert report["honest"]["accept"]["k"] == report["honest"]["accept"]["n"] >= 1
    for name in ran & {"A0_ideal", "A1_stock"}:
        assert report["attackers"][name]["accept"]["k"] == 0, name
        assert name not in report["accepted_attackers"]


# --- honest flow ----------------------------------------------------------------------------------


def test_cost_estimates(flow):
    enroll = ok(flow, "cost_enroll")
    assert enroll["kind"] == "enrollment" and enroll["simulated"] is True
    assert enroll["plan"]["circuits"] > 20 and enroll["plan"]["shots"] == 1024
    assert enroll["plan"]["est_qpu_seconds"] > 0
    attest = ok(flow, "cost_attest")
    assert attest["kind"] == "attestation"
    assert attest["plan"]["circuits"] == 4 and attest["plan"]["shots"] == 512
    assert 0 < attest["plan"]["est_qpu_seconds"] < enroll["plan"]["est_qpu_seconds"]


def test_enroll_simulated_device(flow):
    data = ok(flow, "enroll")
    assert data["status"] == "enrolled"
    assert data["backend"] == HONEST and data["provider"] == "simulated" and data["simulated"] is True
    assert data["patches"] >= 8 and data["attestability_db"] > 30.0
    assert "SIMULATED" in data["message"]
    assert Path(data["fingerprint_path"]).is_file()
    listed = ok(flow, "enrollments")
    (entry,) = listed["enrollments"]
    assert entry["enrollment_id"] == data["enrollment_id"]
    assert entry["fingerprint_sha256"] == data["fingerprint_sha256"]
    assert listed["pending"] == [] and listed["unreadable"] == []


def test_challenge_artifacts(flow):
    from qattest.mcp_server import load_qpy

    data = ok(flow, "challenge")
    path = Path(data["circuits_qpy_path"])
    assert path.is_file() and (flow["home"] / "work") in path.parents
    assert sha256_hex(path.read_bytes()) == data["circuits_qpy_sha256"]
    assert data["circuits"] == len(data["circuit_hashes"]) == 4
    assert data["circuit_kinds"] == ["probe"] * 4
    assert data["stale"] is False and data["expected_db"] > 30.0
    from qattest.canonical import circuit_hash

    assert [circuit_hash(c) for c in load_qpy(path)] == data["circuit_hashes"]
    stored = Registry(flow["home"]).load_challenge(data["challenge_id"])
    assert [c.circuit_hash for c in stored.circuits] == data["circuit_hashes"]


def test_submit_and_status(flow):
    data = ok(flow, "submit")
    assert data["status"] == "submitted" and data["submitted"] is True
    assert data["job_id"] and data["job_status"] == "DONE" and data["simulated"] is True
    status = ok(flow, "status")
    assert status["job_id"] == data["job_id"] and status["status"] == "DONE"
    assert status["challenge_id"] == ok(flow, "challenge")["challenge_id"]


def test_concurrent_submissions_over_stdio_create_one_job(flow):
    """Regression: three simultaneous submit_challenge calls used to submit three jobs."""
    calls = flow["submit_race"]
    winners = [c for c in calls if not c.is_error]
    assert len(winners) == 1, [c.error or c.data for c in calls]
    job_id = winners[0].data["job_id"]
    for loser in (c for c in calls if c.is_error):
        assert f"already submitted as job {job_id}" in loser.error
    cid = winners[0].data["challenge_id"]
    record = json.loads((flow["home"] / "work" / "jobs" / f"{cid}.json").read_text())
    assert record["job_id"] == job_id
    assert not (flow["home"] / "work" / "jobs" / f"{cid}.claim").exists()
    submits = [e for e in Registry(flow["home"]).read_log() if e["record"].get("event") == "submit" and e["record"].get("challenge_id") == cid]
    assert len(submits) == 1 and submits[0]["record"]["job_id"] == job_id


def test_verify_accepts_the_enrolled_device(flow):
    data = ok(flow, "verify")
    assert data["status"] == "verified" and data["verdict"] == "ACCEPT"
    assert data["min_db"] >= data["accept_db"] == 30.0
    assert data["min_db"] == min(data["identity_db"].values())
    assert {"ideal", "public", "population"} <= set(data["identity_db"])
    assert data["provider"] == "simulated" and data["simulated"] is True
    assert data["results_fetched_by_verifier"] is True
    assert any("not evidence about any physical hardware" in line for line in data["limitations"])
    assert "SIMULATED" in data["message"]
    assert data["results_source"] == "fetched_from_provider" and data["evaluation_answered_by"] is None
    for path_key, sha_key in (("certificate_path", "certificate_sha256"), ("transcript_path", "transcript_file_sha256")):
        path = Path(data[path_key])
        assert path.is_file() and (flow["home"] / "work") in path.parents
        assert sha256_hex(path.read_bytes()) == data[sha_key]
    cert = json.loads(Path(data["certificate_path"]).read_text())
    assert cert["body"]["verdict"] == "ACCEPT" and cert["body"]["challenge_id"] == data["challenge_id"]
    # the two transcript hashes have different names: the file's bytes, and the canonical hash in the certificate
    assert "transcript_sha256" not in data
    assert data["transcript_canonical_sha256"] == cert["body"]["transcript_sha256"] != data["transcript_file_sha256"]


def test_challenge_is_single_use(flow):
    assert "already used" in failed(flow, "verify_again")
    assert "already submitted" in failed(flow, "submit_again")


def test_verify_certificate_ok(flow):
    data = ok(flow, "cert_ok")
    assert data["authentic"] is True and data["accepted"] is True and data["failed"] == []
    assert "ok" not in data  # replaced by `authentic` (the file) and `accepted` (file and verdict)
    assert data["fully_verified"] is True, data["skipped"]  # stored transcript found: evidence recomputed
    statuses = {c["name"]: c["status"] for c in data["checks"]}
    assert statuses["signature"] == statuses["trusted_key"] == statuses["recomputed_evidence"] == "pass"
    assert data["verdict"] == "ACCEPT" and data["provider"] == "simulated"
    assert data["certificate_sha256"] == ok(flow, "verify")["certificate_sha256"]
    assert "SIMULATED" in data["message"]


# --- tampering and impostors ----------------------------------------------------------------------


def test_tampered_certificate_file_fails(flow):
    data = ok(flow, "cert_forged_file")
    assert data["authentic"] is False and data["accepted"] is False and data["fully_verified"] is False
    assert "signature" in data["failed"]
    assert data["message"].startswith("NOT AUTHENTIC")


def test_garbage_certificate_fails_without_error(flow):
    data = ok(flow, "cert_garbage")
    assert data["authentic"] is False and data["accepted"] is False and data["failed"] == ["parse"]


def test_impostor_answer_is_not_accepted(flow):
    data = ok(flow, "verify_spoof")
    assert data["status"] == "verified"
    assert data["verdict"] != "ACCEPT"
    assert data["verdict"] == "REJECT" and data["min_db"] < data["reject_db"]  # measured: below -2000 dB
    assert data["results_fetched_by_verifier"] is False
    assert any("supplied by the caller" in line for line in data["limitations"])


def test_reject_certificate_relabelled_as_accept_fails(flow):
    data = ok(flow, "cert_relabelled_json")
    assert data["authentic"] is False and data["accepted"] is False
    assert "signature" in data["failed"]
    assert data["verdict"] == "ACCEPT"  # what the altered file claims; `authentic` and `accepted` are what count


def test_reject_certificate_is_authentic_but_not_accepted(flow):
    """`authentic` is about the file and `verdict` about the answer: a genuine REJECT certificate
    is authentic and not accepted, and the message says both."""
    data = ok(flow, "cert_reject")
    assert data["authentic"] is True and data["verdict"] == "REJECT" and data["accepted"] is False
    assert data["message"].startswith("AUTHENTIC") and "VERDICT in the certificate: REJECT" in data["message"]
    assert "NOT accepted" in data["message"]


def test_mcp_messages_name_tools_not_cli_commands(flow):
    """Messages of the MCP server refer to tool names and arguments, never to `qattest` commands or flags."""
    challenge = ok(flow, "challenge")["message"]
    assert "submit_challenge(challenge_id)" in challenge and "verify_result(challenge_id)" in challenge
    texts = [challenge, ok(flow, "submit")["message"], ok(flow, "status")["message"], ok(flow, "verify")["message"]]
    texts += [failed(flow, "submit_again"), failed(flow, "verify_ibm_unsubmitted"), ok(flow, "submit_ibm_plan")["message"]]
    texts += ok(flow, "devices")["notes"] + [failed(flow, "enroll_ibm_no_account"), ok(flow, "cert_forged_file")["message"]]
    assert any("include_ibm=True" in note for note in ok(flow, "devices")["notes"])
    for text in texts:
        assert "`qattest " not in text and "--confirm" not in text and "--ibm" not in text, text
        assert "--" not in text.replace("---", ""), text


def test_errors_carry_no_python_class_names(flow):
    for key in ("verify_again", "submit_again", "verify_ibm_unsubmitted", "submit_ibm_confirm_no_account", "enroll_ibm_no_account"):
        text = failed(flow, key)
        assert not re.search(r"\b\w+(Error|Exception)\b", text), text


# --- IBM guard rails ------------------------------------------------------------------------------


def test_ibm_submission_without_confirm_returns_plan_only(flow):
    challenge = ok(flow, "challenge_ibm")
    assert challenge["backend"] == PLANTED_BACKEND and challenge["provider"] == "ibm"
    assert "confirm=True" in challenge["message"]
    for key in ("submit_ibm_plan", "submit_ibm_plan_explicit"):
        data = ok(flow, key)
        assert data["status"] == "plan" and data["submitted"] is False
        assert data["job_id"] is None and data["job_status"] is None
        assert data["simulated"] is False
        assert data["contacted_provider"] is False  # no IBM service object exists in the server process
        plan = data["plan"]
        assert plan["backend"] == PLANTED_BACKEND
        assert plan["circuits"] == challenge["circuits"] == 4 and plan["shots"] == 512 and plan["jobs"] == 1
        assert 0.5 < plan["est_qpu_seconds"] < 60.0
        assert "Nothing was submitted" in data["message"]
    assert flow["ibm_job_file_after_plan"] is False
    cost = ok(flow, "cost_ibm")
    assert cost["simulated"] is False and cost["plan"]["circuits"] == 4


def test_ibm_paths_fail_cleanly_without_credentials(flow):
    assert "no job is recorded" in failed(flow, "verify_ibm_unsubmitted")
    for key in ("submit_ibm_confirm_no_account", "enroll_ibm_no_account"):
        text = failed(flow, key)
        assert "No IBM Quantum account was found, so nothing was sent to IBM." in text, text
        assert "No qattest tool takes a token." in text
        # exactly how to supply credentials, and why even a plan needs them
        assert "QiskitRuntimeService.save_account(" in text and "in your own shell" in text
        assert "QISKIT_IBM_TOKEN" in text and "QISKIT_IBM_INSTANCE" in text
        assert "plan" in text and "backend's timing" in text
    assert flow["ibm_job_file_after_confirm"] is False
    devices = ok(flow, "devices_ibm_no_account")
    assert devices["ibm_listed"] is False
    assert any("could not be listed" in note and "save_account" in note for note in devices["notes"])
    assert all(d["simulated"] for d in devices["devices"])
    # the planted enrollment is gone again and the challenge issued for it was never consumed
    after = ok(flow, "enrollments_after")
    assert [e["enrollment_id"] for e in after["enrollments"]] == [flow["enrollment_id"]]
    assert not Registry(flow["home"]).is_used(ok(flow, "challenge_ibm")["challenge_id"])


# --- .mcp.json ------------------------------------------------------------------------------------


def test_mcp_json_starts_the_server(tmp_path):
    """The command in the repository's .mcp.json, run from the repository root, serves the tools.

    qattest lives in the `qattest/` folder of its repository. `.mcp.json` is one level up and starts
    the server from the environment `.venv-qattest` there.
    """
    repo = ROOT.parent
    config = json.loads((repo / ".mcp.json").read_text())
    entry = config["mcpServers"]["qattest"]
    assert entry == {"command": ".venv-qattest/bin/qattest-mcp", "args": []}
    if not (repo / entry["command"]).exists():
        pytest.skip("the environment .venv-qattest is not built at the repository root")
    env = {k: v for k, v in os.environ.items() if not k.startswith("QATTEST_")}
    env.update(QATTEST_HOME=str(tmp_path / "home"))
    params = StdioServerParameters(command=entry["command"], args=entry["args"], env=env, cwd=repo)

    async def names() -> set[str]:
        async with Client(params) as client:
            return {t.name for t in (await client.list_tools()).tools}

    assert asyncio.run(names()) == EXPECTED_TOOLS
    assert not (tmp_path / "home" / "verifier_ed25519.key").exists()  # listing tools creates no state
