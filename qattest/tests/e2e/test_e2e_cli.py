"""`qattest` CLI smoke tests through subprocesses, on the home the stdio flow enrolled.

Every CLI command is its own process, so a simulated job is gone when `verify` runs; the CLI path
therefore also covers verification from the results stored at submission.
"""
from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
from e2e_helpers import HONEST, IMPOSTOR, ROOT, cli_json, run_cli

CLASS_NAME = re.compile(r"\b\w+(Error|Exception)\b")  # a Python exception class name in a message
MCP_NAMES = ("submit_challenge", "verify_result", "create_challenge", "enroll_device", "list_enrollments", "job_status")
MCP_NAMES += ("include_ibm", "confirm=True", "challenge_id", "job_id", "counts_path", "trusted_pubkey", "answer_with_device")


def no_mcp_names(text: str) -> bool:
    return not any(name in text for name in MCP_NAMES)


@pytest.fixture(scope="module")
def cli(flow):
    """(home arguments, environment, enrollment id) of the session's qattest home."""
    assert not flow["enroll"].is_error, flow["enroll"].error
    env = {**flow["env"], "QATTEST_EXPECTED_DB_SIMS": "0"}  # expected_db is not looked at here
    return ["--home", str(flow["home"])], env, flow["enrollment_id"]


@pytest.fixture(scope="module")
def honest(cli):
    """One honest attestation through the CLI (challenge, submit, verify), each step a process."""
    home, env, eid = cli
    rec = {"challenge": cli_json([*home, "challenge", eid], env)}
    cid = rec["challenge"]["challenge_id"]
    rec["submitted"] = cli_json([*home, "submit", cid], env)
    rec["verified"] = cli_json([*home, "verify", cid], env, expect=0)  # exit code 0 means ACCEPT
    return rec


@pytest.fixture(scope="module")
def substituted(cli):
    """An evaluation run that ends in ACCEPT: `--answer-with` names the enrolled device itself."""
    home, env, eid = cli
    rec = {"challenge": cli_json([*home, "challenge", eid], env)}
    cid = rec["challenge"]["challenge_id"]
    rec["submitted"] = cli_json([*home, "submit", cid, "--answer-with", HONEST], env)
    rec["verified"] = cli_json([*home, "verify", cid], env, expect=3)  # ACCEPT, but not an attestation: exit code 3
    return rec


def test_help_lists_the_subcommands(flow):
    proc = run_cli(["--help"], flow["env"])
    assert proc.returncode == 0
    for word in ("devices", "enroll", "challenge", "submit", "verify", "cert", "suite", "redteam", "probe"):
        assert word in proc.stdout
    assert run_cli(["redteam", "score", "--help"], flow["env"]).returncode == 0
    assert run_cli(["probe", "score", "--help"], flow["env"]).returncode == 0
    assert run_cli([], flow["env"]).returncode == 2  # a command is required
    # the top-level help documents the exit codes and says that an IBM plan needs an account
    assert "exit codes:" in proc.stdout and "authentic, but its verdict is not ACCEPT" in proc.stdout
    text = " ".join(proc.stdout.split())
    assert "plan of `enroll` or `cost` for an IBM backend already needs an IBM account" in text
    assert "QiskitRuntimeService.save_account" in text and "QISKIT_IBM_TOKEN" in text
    assert "token" not in proc.stdout.split("usage:")[1].split("\n\n")[0]  # no --token option


def test_help_explains_backend_names_confirm_and_cert_verify(flow):
    def help_of(*command: str) -> str:
        proc = run_cli([*command, "--help"], flow["env"])
        assert proc.returncode == 0
        return " ".join(proc.stdout.split())

    for command in ("enroll", "cost"):
        text = help_of(command)
        for form in ("sim:<fake_backend>#<seed>", "stock:<fake_backend>", "ideal:<fake_backend>", "ibm_torino", "any integer"):
            assert form in text, (command, form)
        assert "[BACKEND]" in text and "--backend BACKEND" in text  # the backend is given the same way in both
    for command in ("enroll", "submit"):
        text = help_of(command)
        assert "IBM backends only" in text and "Not needed for simulated devices" in text
    text = help_of("cert", "verify")
    for flag in ("--trusted-pubkey HEX", "--transcript FILE", "--fingerprint FILE"):
        assert flag in text
    assert "authentic the file is genuine" in text and "verdict what the certificate says" in text
    for line in ("0 authentic, and the verdict is ACCEPT", "3 NOT authentic", "6 authentic, but the verdict is not ACCEPT"):
        assert line in text
    assert "transcript_path in the output of `qattest verify`" in text
    assert "fingerprint_path in the output of `qattest enroll`" in text
    assert "evaluation run" in help_of("verify") and "exit code 3, or 6" in help_of("submit")


def test_enroll_and_cost_take_the_backend_the_same_way(cli):
    home, env, _ = cli
    positional = cli_json([*home, "cost", HONEST], env)
    option = cli_json([*home, "cost", "--backend", HONEST], env)
    assert positional["kind"] == option["kind"] == "enrollment" and positional["plan"] == option["plan"]
    # simulated plan: nothing is billed, said in the plan itself
    assert positional["plan"]["billed"] is False and "nothing is billed" in positional["plan"]["note"]
    # `enroll` reads the same two forms; these stop before anything is enrolled
    for command in ("enroll", "cost"):
        proc = run_cli([*home, command], env)
        assert proc.returncode == 2 and f"`qattest {command} --backend BACKEND`" in proc.stderr
        proc = run_cli([*home, command, HONEST, "--backend", HONEST], env)
        assert proc.returncode == 2 and "give the backend once" in proc.stderr
    proc = run_cli([*home, "enroll", "--backend", "stock:not_a_backend"], env)  # --backend is accepted and parsed
    assert proc.returncode == 2 and "unrecognized arguments" not in proc.stderr
    proc = run_cli([*home, "cost", HONEST, "--enrollment-id", "x"], env)
    assert proc.returncode == 2 and "not both" in proc.stderr


def test_devices_enrollments_cost(cli):
    home, env, eid = cli
    devices = cli_json([*home, "devices"], env)
    assert any(d["name"] == "stock:fake_torino" for d in devices["devices"])
    notes = " ".join(devices["notes"])
    assert "add --ibm to list them" in notes and no_mcp_names(notes)
    assert "sim:<fake_backend>#<seed>" in notes and "any integer" in notes  # other seeds are devices too
    listed = cli_json([*home, "enrollments", "--backend", HONEST], env)
    assert [e["enrollment_id"] for e in listed["enrollments"]] == [eid]
    cost = cli_json([*home, "cost", "--enrollment-id", eid], env)
    assert cost["kind"] == "attestation" and cost["plan"]["circuits"] == 4


def test_home_can_come_from_the_environment(cli):
    _, env, eid = cli
    listed = cli_json(["enrollments"], env)  # QATTEST_HOME is set in env
    assert [e["enrollment_id"] for e in listed["enrollments"]] == [eid]


def test_honest_flow_and_certificate(cli, honest, tmp_path):
    home, env, _ = cli
    submitted, verified = honest["submitted"], honest["verified"]
    assert submitted["submitted"] is True and submitted["job_status"] == "DONE"
    assert verified["verdict"] == "ACCEPT" and verified["min_db"] >= 30.0
    # the job lived in the `submit` process; `verify` used the results stored at submission, and says so
    assert verified["results_fetched_by_verifier"] is False and verified["results_source"] == "stored_at_submit"
    assert "fetched from the simulated provider when the job was submitted (`qattest submit`)" in verified["message"]
    assert verified["evaluation_answered_by"] is None

    cert_path = Path(verified["certificate_path"])
    checked = cli_json([*home, "cert", "verify", str(cert_path)], env, expect=0)
    assert checked["authentic"] is True and checked["accepted"] is True and checked["fully_verified"] is True
    assert checked["message"].startswith("AUTHENTIC") and "VERDICT in the certificate: ACCEPT" in checked["message"]

    # a file that is not a certificate: exit code 3, and its content is not echoed
    # (altered certificates are covered in test_e2e_stdio; the exit code path is the same)
    secret = tmp_path / "not_a_certificate.json"
    secret.write_text(json.dumps({"password": "hunter2-do-not-print"}))
    proc = run_cli([*home, "cert", "verify", str(secret)], env)
    assert proc.returncode == 3 and json.loads(proc.stdout)["failed"] == ["parse"]
    assert "hunter2" not in proc.stdout + proc.stderr

    # an altered copy: not authentic, exit code 3, whatever verdict it states
    forged = json.loads(cert_path.read_text())
    forged["body"]["evidence"]["min_db"] += 50.0
    forged_path = tmp_path / "forged.json"
    forged_path.write_text(json.dumps(forged))
    checked = cli_json([*home, "cert", "verify", str(forged_path)], env, expect=3)
    assert checked["authentic"] is False and checked["accepted"] is False and checked["verdict"] == "ACCEPT"
    assert checked["message"].startswith("NOT AUTHENTIC")


def test_cli_messages_name_commands_and_flags(cli, honest):
    """CLI output refers to `qattest` commands and flags, never to MCP tool names or arguments."""
    home, env, _ = cli
    cid = honest["challenge"]["challenge_id"]
    message = honest["challenge"]["message"]
    assert "`qattest submit CHALLENGE_ID`" in message and "`qattest verify CHALLENGE_ID`" in message
    assert "`qattest verify CHALLENGE_ID`" in honest["submitted"]["message"]
    status = cli_json([*home, "status", "--challenge-id", cid], env)
    again = run_cli([*home, "submit", cid], env)
    assert again.returncode == 2 and "already submitted as job" in again.stderr and "`qattest verify CHALLENGE_ID`" in again.stderr
    used = run_cli([*home, "verify", cid], env)
    assert used.returncode == 2 and "already used" in used.stderr
    unknown = run_cli([*home, "challenge", "nosuch"], env)
    assert unknown.returncode == 2 and "no enrollment with id 'nosuch'" in unknown.stderr
    assert "`qattest enrollments`" in unknown.stderr and "fingerprint" not in unknown.stderr
    for text in (message, honest["submitted"]["message"], honest["verified"]["message"], status["message"], again.stderr, used.stderr, unknown.stderr):
        assert no_mcp_names(text), text
    for stderr in (again.stderr, used.stderr, unknown.stderr):
        assert stderr.startswith("qattest: error: ") and len(stderr.strip().splitlines()) == 1
        assert not CLASS_NAME.search(stderr), stderr


def test_simulated_job_ids_do_not_repeat_between_processes(cli, honest, substituted):
    home, env, _ = cli
    first, second = honest["submitted"]["job_id"], substituted["submitted"]["job_id"]
    assert re.fullmatch(r"sim-[0-9a-f]{8}-000001", first), first
    assert first != second
    # so a job id alone identifies the job of one challenge in this home
    status = cli_json([*home, "status", "--job-id", first], env)
    assert status["challenge_id"] == honest["challenge"]["challenge_id"] and status["status"] == "DONE"


def test_plan_of_a_simulated_device_says_nothing_is_billed_and_estimates_agree(honest):
    challenge, plan = honest["challenge"], honest["submitted"]["plan"]
    assert plan["billed"] is False and "nothing is billed" in plan["note"]
    assert "nothing was billed" in honest["submitted"]["message"]
    assert "nothing is billed" in challenge["message"]
    # one estimate under one name; the smaller figure stored in the challenge has its own name
    assert challenge["est_qpu_seconds"] == plan["est_qpu_seconds"]
    assert challenge["est_qpu_seconds_note"] == plan["note"] and "2 s overhead" in plan["note"]
    assert 0 < challenge["est_shot_seconds"] < challenge["est_qpu_seconds"]


def test_transcript_hashes_have_different_names(honest):
    verified = honest["verified"]
    cert = json.loads(Path(verified["certificate_path"]).read_text())
    assert "transcript_sha256" not in verified
    assert verified["transcript_canonical_sha256"] == cert["body"]["transcript_sha256"]
    assert verified["transcript_file_sha256"] != verified["transcript_canonical_sha256"]


def test_evaluation_run_that_ends_in_accept_cannot_pass_as_an_attestation(cli, honest, substituted, tmp_path):
    """`submit --answer-with` with the enrolled device itself: the verifier says ACCEPT, and the
    substitution is still visible in the signed certificate, in every message and in the exit codes."""
    home, env, _ = cli
    submitted, verified = substituted["submitted"], substituted["verified"]
    assert submitted["job_id"].startswith("sim-evaluation-substitute-")
    assert submitted["message"].startswith("EVALUATION RUN")
    assert verified["verdict"] == "ACCEPT" and verified["evaluation_answered_by"] == HONEST
    assert verified["results_source"] == "evaluation_substitute"
    assert verified["message"].startswith("EVALUATION RUN, NOT AN ATTESTATION") and "--answer-with" in verified["message"]

    cert_path = Path(verified["certificate_path"])
    cert = json.loads(cert_path.read_text())
    transcript = json.loads(Path(verified["transcript_path"]).read_text())
    assert cert["body"]["job_id"] == submitted["job_id"]  # signed with the body
    assert transcript["job_metadata"]["evaluation_answered_by"] == HONEST  # hashed into the body
    assert cert["body"]["transcript_sha256"] == verified["transcript_canonical_sha256"]

    checked = cli_json([*home, "cert", "verify", str(cert_path)], env, expect=6)
    assert checked["authentic"] is True and checked["verdict"] == "ACCEPT" and checked["accepted"] is False
    assert checked["evaluation_answered_by"] == HONEST and "EVALUATION RUN, NOT AN ATTESTATION" in checked["message"]

    # a third party with only the certificate and the issuer's key still sees it (job id prefix)
    pubkey = cli_json([*home, "pubkey"], env)["public_key"]
    assert pubkey == cert["signer_pubkey"]
    elsewhere = ["--home", str(tmp_path / "elsewhere")]
    checked = cli_json([*elsewhere, "cert", "verify", str(cert_path), "--trusted-pubkey", pubkey], env, expect=6)
    assert checked["authentic"] is True and checked["accepted"] is False
    assert checked["evaluation_answered_by"] and "EVALUATION RUN" in checked["message"]

    # removing the marker from the job id, or naming another transcript, breaks the certificate
    relabelled = json.loads(cert_path.read_text())
    relabelled["body"]["job_id"] = honest["submitted"]["job_id"]
    relabelled_path = tmp_path / "relabelled.json"
    relabelled_path.write_text(json.dumps(relabelled))
    checked = cli_json([*home, "cert", "verify", str(relabelled_path)], env, expect=3)
    assert checked["authentic"] is False and "signature" in checked["failed"]
    cleaned = {**transcript, "job_metadata": {"provider": "simulated"}}
    cleaned_path = tmp_path / "cleaned_transcript.json"
    cleaned_path.write_text(json.dumps(cleaned))
    checked = cli_json([*home, "cert", "verify", str(cert_path), "--transcript", str(cleaned_path)], env, expect=3)
    assert checked["authentic"] is False and "transcript_hash" in checked["failed"]


def test_cert_verify_in_another_home_creates_nothing_and_takes_the_issuers_files(cli, flow, honest, tmp_path):
    home, env, _ = cli
    verified = honest["verified"]
    cert_path = verified["certificate_path"]
    other = tmp_path / "third_party_home"
    elsewhere = ["--home", str(other)]

    # no key given: the signer cannot be pinned; exit code 3, and the message says what to pass
    checked = cli_json([*elsewhere, "cert", "verify", cert_path], env, expect=3)
    assert checked["authentic"] is False and checked["accepted"] is False and checked["failed"] == []
    assert checked["message"].startswith("NOT VERIFIED AS AUTHENTIC") and "--trusted-pubkey HEX" in checked["message"]
    assert not other.exists()  # a read-only check creates no home and no key

    # `pubkey` in the issuing home prints the key; in a home without one it is an error and creates nothing
    pubkey = cli_json([*home, "pubkey"], env)["public_key"]
    proc = run_cli([*elsewhere, "pubkey"], env)
    assert proc.returncode == 2 and "no verifier key" in proc.stderr and not other.exists()

    checked = cli_json([*elsewhere, "cert", "verify", cert_path, "--trusted-pubkey", pubkey], env, expect=0)
    assert checked["authentic"] is True and checked["accepted"] is True and checked["fully_verified"] is False
    details = {c["name"]: c["detail"] for c in checked["checks"] if c["status"] == "skipped"}
    assert "--transcript FILE" in details["transcript_hash"] and "--fingerprint FILE" in details["fingerprint_hash"]
    assert "callable" not in json.dumps(checked) and "home that issued" in details["recomputed_evidence"]

    fingerprint_path = flow["enroll"].data["fingerprint_path"]
    args = ["--trusted-pubkey", pubkey, "--transcript", verified["transcript_path"], "--fingerprint", fingerprint_path]
    checked = cli_json([*elsewhere, "cert", "verify", cert_path, *args], env, expect=0)
    assert checked["authentic"] is True and checked["failed"] == []
    assert checked["skipped"] == ["recomputed_evidence"]  # the one check that needs the issuing home
    assert not other.exists()

    # a wrong key: not authentic, and the message names both keys and the flag
    wrong = pubkey[:-1] + ("0" if pubkey[-1] != "0" else "1")
    checked = cli_json([*elsewhere, "cert", "verify", cert_path, "--trusted-pubkey", wrong], env, expect=3)
    assert checked["failed"] == ["trusted_key"] and pubkey in checked["message"] and "--trusted-pubkey HEX" in checked["message"]
    proc = run_cli([*elsewhere, "cert", "verify", cert_path, "--trusted-pubkey", "not-hex"], env)
    assert proc.returncode == 2 and "64 hex characters" in proc.stderr
    proc = run_cli([*elsewhere, "cert", "verify", cert_path, "--trusted-pubkey", pubkey, "--fingerprint", cert_path], env)
    assert proc.returncode == 2 and "--fingerprint FILE" in proc.stderr and not CLASS_NAME.search(proc.stderr)


def test_exposure_count_states_its_unit(substituted):
    """By the time of this run the enrollment has been attested before, so the certificate carries
    the exposure limitation; the result explains what its number counts."""
    verified = substituted["verified"]
    assert any("earlier attestation probes" in line for line in verified["limitations"])
    (note,) = verified["notes"]
    assert "counts probes per hidden parameter" in note and "neither the number of earlier circuits" in note


def test_ibm_backend_without_credentials(cli, tmp_path):
    """No account: `enroll` (plan and --confirm) and `cost` for an IBM backend stop before the
    network, say exactly how to supply credentials, and leave no lock and no key behind."""
    _, env, _ = cli
    fresh = tmp_path / "fresh_home"
    home = ["--home", str(fresh)]
    for args in (["enroll", "ibm_e2e_unreachable"], ["enroll", "ibm_e2e_unreachable", "--confirm"], ["cost", "ibm_e2e_unreachable"]):
        proc = run_cli([*home, *args], env)
        assert proc.returncode == 2 and proc.stdout == "", args
        text = proc.stderr
        assert text.startswith("qattest: error: No IBM Quantum account was found, so nothing was sent to IBM."), text
        assert "QiskitRuntimeService.save_account(" in text and "in your own shell" in text
        assert "QISKIT_IBM_TOKEN" in text and "QISKIT_IBM_INSTANCE" in text
        assert "No qattest command takes a token." in text
        assert "An account is needed even to see the plan" in text and "backend's timing" in text
        assert not CLASS_NAME.search(text) and "If this was" not in text
    listed = cli_json([*home, "enrollments"], env)
    assert listed == {"enrollments": [], "pending": [], "unreadable": []}
    left = [str(p.relative_to(fresh)) for p in fresh.rglob("*") if p.is_file()]
    assert left == [], left  # no enroll lock, no verifier key
    proc = run_cli([*home, "enroll", "ibm_e2e_unreachable", "--token", "abc"], env)
    assert proc.returncode == 2 and "unrecognized arguments: --token" in proc.stderr


@pytest.mark.parametrize("impostor", [IMPOSTOR, "ideal:fake_torino"], ids=["stock", "ideal"])
def test_impostor_answer_is_not_accepted(cli, impostor):
    """The public-noise simulator (A1) and the noiseless simulator (A0) answering for the enrolled device."""
    home, env, eid = cli
    cid = cli_json([*home, "challenge", eid], env)["challenge_id"]
    answered = cli_json([*home, "submit", cid, "--answer-with", impostor], env)
    assert impostor in answered["message"] and answered["message"].startswith("EVALUATION RUN")
    status = cli_json([*home, "status", "--challenge-id", cid], env)
    assert status["status"] == "DONE" and status["job_id"] == answered["job_id"]
    assert status["message"].startswith("EVALUATION RUN")
    verified = cli_json([*home, "verify", cid], env, expect=3)  # exit code 3: verdict is not ACCEPT
    assert verified["verdict"] == "REJECT" and verified["min_db"] < -20.0
    assert verified["evaluation_answered_by"] == impostor
    # the REJECT certificate is genuine: `cert verify` says authentic and not accepted, exit code 6
    checked = cli_json([*home, "cert", "verify", verified["certificate_path"]], env, expect=6)
    assert checked["authentic"] is True and checked["accepted"] is False and checked["verdict"] == "REJECT"
    assert "NOT accepted" in checked["message"]


def test_errors_are_one_line_with_exit_code_2(cli):
    home, env, _ = cli
    proc = run_cli([*home, "submit", "0" * 32], env)
    assert proc.returncode == 2 and proc.stdout == ""
    assert proc.stderr.strip().startswith("qattest: error: no challenge with id") and "Traceback" not in proc.stderr
    assert "`qattest challenge`" in proc.stderr and not CLASS_NAME.search(proc.stderr)
    proc = run_cli([*home, "verify", "../../etc/passwd"], env)
    assert proc.returncode == 2 and "not a valid id" in proc.stderr and not CLASS_NAME.search(proc.stderr)
    proc = run_cli([*home, "cert", "verify", "/no/such/certificate.json"], env)
    assert proc.returncode == 2 and "No such file or directory: /no/such/certificate.json" in proc.stderr
    assert not CLASS_NAME.search(proc.stderr) and "Errno" not in proc.stderr
    proc = run_cli([*home, "status", "--job-id", "sim-000000"], env)
    assert proc.returncode == 2 and "no job with id 'sim-000000' is recorded" in proc.stderr
    assert not CLASS_NAME.search(proc.stderr)


def test_suite_command_without_running_attackers(cli):
    """The suite itself runs once, through the MCP tool (test_e2e_stdio). Here: the paths that
    return at once, whichever way the optional package is installed."""
    home, env, _ = cli
    if importlib.util.find_spec("qattest.adversary") is None:
        proc = run_cli([*home, "suite"], env)
        report = json.loads(proc.stdout)
        assert proc.returncode == 5 and report["available"] is False and "not installed" in report["message"]
    else:
        proc = run_cli([*home, "suite", "--profile", "no-such-profile"], env)
        assert proc.returncode in (2, 5), proc.stderr  # unknown profile, or a package without the harness


PROBE_MODULE = """
from qattest.probes import RamseyProbe

FAMILY = RamseyProbe()
"""

ATTACKER_MODULE = """
from qattest.providers.sim import SimProvider


class PublicModelAttacker:
    '''Answers every circuit from the public noise model (the stock: simulator).'''

    name = "public-model"

    def prepare(self, ctx):
        self.sim = SimProvider(seed=ctx.seed % 1000 + 100)
        self.device = "stock:" + ctx.public.backend.split(":")[-1].split("#")[0]

    def respond(self, circuits, shots):
        return self.sim.result(self.sim.submit(self.device, circuits, shots).job_id)


def make_attacker():
    return PublicModelAttacker()
"""


def test_probe_score(cli, tmp_path):
    _, env, _ = cli
    module = tmp_path / "my_probe.py"
    module.write_text(PROBE_MODULE)
    report = cli_json(["probe", "score", str(module), "--patches", "4", "--draws", "3", "--seed", "1"], env)
    assert report["family"] == "ramsey" and report["probes"] == 12 and report["statistics"] >= 12
    assert report["contract_problems"] == []
    assert report["model_error_max"] < 2e-3 and report["meets_model_error_target"] is True  # measured 1.5e-4
    assert report["expected_db_vs_public_per_probe"] > 10.0
    assert set(report["strong_parameter_kinds"]) <= {"delta", "zz"}
    bad = tmp_path / "empty.py"
    bad.write_text("x = 1\n")
    proc = run_cli(["probe", "score", str(bad)], env)
    assert proc.returncode == 2 and "defines no ProbeFamily" in proc.stderr


def test_redteam_score(cli, tmp_path):
    """One run with the best engine there is: the harness of `qattest.adversary` (attacker in a
    separate process) if that package is installed, otherwise the built-in in-process scorer."""
    engine = "builtin" if importlib.util.find_spec("qattest.adversary") is None else "harness"
    if not sys.platform.startswith("linux"):
        engine = "builtin"  # the harness cannot isolate an attacker process outside Linux and refuses to start it
    _, env, _ = cli
    module = tmp_path / "my_attacker.py"
    module.write_text(ATTACKER_MODULE)
    report = cli_json(["redteam", "score", str(module), "--challenges", "1", "--seed", "2", "--engine", engine], env)
    assert report["kind"] == "redteam_score" and report["challenges"] == 1
    assert report["accepted"] == 0 and report["accept_rate"] == 0.0
    assert report["best_min_db"] < -20.0  # measured: below -2000 dB
    if engine == "builtin":
        assert report["attacker"] == "public-model" and "this process" in report["engine"]
        (outcome,) = report["outcomes"]
        assert outcome["outcome"] == "REJECT"
        assert outcome["honest_verdict"] == "ACCEPT" and outcome["honest_min_db"] >= 30.0
        assert report["oracle_shots_used"] == 0
    else:
        assert "separate process" in report["engine"]
        assert report["trials"] == 1 and report["errors"] == []
        assert report["detail"]["honest"]["accept"]["k"] == 1


def test_stock_control_helper_end_to_end(cli, tmp_path):
    """experiments/hardware/stock_control.py (HARDWARE_RUNBOOK step 5a) on a fake backend: it runs a
    challenge's QPY circuits on AerSimulator.from_backend(fake_torino), writes a counts file that
    `qattest verify --counts` accepts, and the published-noise answer is rejected."""
    home, env, eid = cli
    challenge = cli_json([*home, "challenge", eid], env)
    out = tmp_path / "control.json"
    proc = subprocess.run(
        [sys.executable, str(ROOT / "experiments" / "hardware" / "stock_control.py"), challenge["circuits_qpy_path"],
         "--backend", "fake_torino", "--out", str(out), "--seed", "3"],
        env=env, cwd=ROOT, capture_output=True, text=True, timeout=300, check=False, stdin=subprocess.DEVNULL,
    )
    assert proc.returncode == 0, proc.stderr
    doc = json.loads(out.read_text())
    assert doc["job_metadata"]["control"] == "AerSimulator.from_backend"
    assert "backend_reported" not in doc and "provider" not in doc["job_metadata"]
    assert [r["circuit_hash"] for r in doc["results"]] == challenge["circuit_hashes"]
    verified = cli_json([*home, "verify", challenge["challenge_id"], "--counts", str(out)], env, expect=3)
    assert verified["verdict"] == "REJECT" and verified["provider_assumed"] is True  # measured about -4700 dB
    assert verified["results_source"] == "supplied_file"
