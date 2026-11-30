"""Session fixture for the end-to-end tests: one MCP server process driven through a whole flow.

The flow runs once (it enrolls a simulated device, which takes most of the time) and records every
tool result; the tests assert on the record. The CLI tests then reuse the same qattest home.
Challenge nonces come from `os.urandom`, so the evidence values differ from run to run; the
assertions only use verdicts, which have a wide margin (honest answers measured at 125 to 190 dB
against the accept threshold of 30 dB, impostor answers below -2000 dB).
"""
from __future__ import annotations

import asyncio
import json
import shutil
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from e2e_helpers import HONEST, IMPOSTOR, child_env, plant_ibm_enrollment, remove_enrollment
from mcp import Client, StdioServerParameters


class Call:
    """Outcome of one tool call: `data` (structured result) or `error` (text of a tool error)."""

    def __init__(self, result, seconds: float):
        self.seconds = seconds
        self.is_error = bool(result.is_error)
        self.data: dict[str, Any] = result.structured_content or {}
        self.error = "\n".join(getattr(c, "text", "") for c in result.content) if self.is_error else ""


async def _flow(home: Path, env: dict[str, str], tmp: Path) -> dict[str, Any]:
    from qattest.mcp_server import load_qpy
    from qattest.providers.sim import SimProvider

    rec: dict[str, Any] = {"home": home, "env": env, "timing": {}}
    params = StdioServerParameters(command=sys.executable, args=["-m", "qattest.mcp_server"], env=env)
    async with Client(params) as client:

        async def call(key: str, tool: str, **arguments: Any) -> Call:
            t0 = time.perf_counter()
            out = Call(await client.call_tool(tool, arguments), 0.0)
            out.seconds = time.perf_counter() - t0
            rec[key] = out
            rec["timing"][key] = round(out.seconds, 2)
            return out

        rec["tools"] = (await client.list_tools()).tools
        rec["instructions"] = client.instructions
        await call("devices", "list_devices")
        # The suite takes about half a minute in a child process of the server. It runs while the
        # rest of the flow goes on, which also shows that a long tool does not block the others.
        suite = asyncio.create_task(call("suite", "run_adversary_suite"))
        await call("cost_enroll", "estimate_cost", backend=HONEST, profile="quick")

        enrolled = await call("enroll", "enroll_device", backend=HONEST, profile="quick")
        eid = enrolled.data["enrollment_id"]
        await call("enrollments", "list_enrollments")
        await call("cost_attest", "estimate_cost", enrollment_id=eid)

        # honest attestation
        ch = await call("challenge", "create_challenge", enrollment_id=eid)
        cid = ch.data["challenge_id"]
        # three submissions of the same challenge at once: the server runs tools in worker threads
        t0 = time.perf_counter()
        raced = await asyncio.gather(*(client.call_tool("submit_challenge", {"challenge_id": cid}) for _ in range(3)))
        rec["submit_race"] = [Call(r, time.perf_counter() - t0) for r in raced]
        rec["submit"] = next((c for c in rec["submit_race"] if not c.is_error), rec["submit_race"][0])
        rec["timing"]["submit_race"] = round(time.perf_counter() - t0, 2)
        await call("status", "job_status", challenge_id=cid)
        verified = await call("verify", "verify_result", challenge_id=cid)
        cert_path = Path(verified.data["certificate_path"])
        await call("cert_ok", "verify_certificate", path=str(cert_path))
        await call("verify_again", "verify_result", challenge_id=cid)
        await call("submit_again", "submit_challenge", challenge_id=cid)

        # tampered copy of the honest certificate: evidence raised, signature left alone
        forged = json.loads(cert_path.read_text())
        forged["body"]["evidence"]["min_db"] += 50.0
        forged_path = tmp / "forged_certificate.json"
        forged_path.write_text(json.dumps(forged))
        await call("cert_forged_file", "verify_certificate", path=str(forged_path))
        await call("cert_garbage", "verify_certificate", certificate_json='{"hello": "world"}')

        # impostor: the challenge is issued for the enrolled device; the answer is computed here,
        # in the test process, on the public-noise-only simulator and handed in as counts
        ch2 = await call("challenge_spoof", "create_challenge", enrollment_id=eid)
        circuits = load_qpy(ch2.data["circuits_qpy_path"])
        impostor = SimProvider(seed=3)
        answers = impostor.result(impostor.submit(IMPOSTOR, circuits, ch2.data["shots"]).job_id)
        counts_path = tmp / "impostor_counts.json"
        counts_path.write_text(json.dumps([r.registers["att"] for r in answers]))
        spoof = await call("verify_spoof", "verify_result", challenge_id=ch2.data["challenge_id"], counts_path=str(counts_path))
        if not spoof.is_error:
            await call("cert_reject", "verify_certificate", path=spoof.data["certificate_path"])
            relabelled = json.loads(Path(spoof.data["certificate_path"]).read_text())
            relabelled["body"]["verdict"] = "ACCEPT"
            await call("cert_relabelled_json", "verify_certificate", certificate_json=json.dumps(relabelled))

        # IBM path: an enrollment labelled "ibm" exists only as a planted file; nothing may reach the network
        planted = plant_ibm_enrollment(home, eid)
        try:
            ch3 = await call("challenge_ibm", "create_challenge", enrollment_id=planted)
            cid3 = ch3.data["challenge_id"]
            await call("cost_ibm", "estimate_cost", enrollment_id=planted)
            await call("submit_ibm_plan", "submit_challenge", challenge_id=cid3)
            await call("submit_ibm_plan_explicit", "submit_challenge", challenge_id=cid3, confirm=False)
            rec["ibm_job_file_after_plan"] = (home / "work" / "jobs" / f"{cid3}.json").exists()
            await call("verify_ibm_unsubmitted", "verify_result", challenge_id=cid3)
            await call("submit_ibm_confirm_no_account", "submit_challenge", challenge_id=cid3, confirm=True)
            rec["ibm_job_file_after_confirm"] = (home / "work" / "jobs" / f"{cid3}.json").exists()
            await call("enroll_ibm_no_account", "enroll_device", backend="ibm_e2e_unreachable", confirm=True)
            await call("devices_ibm_no_account", "list_devices", include_ibm=True)
        finally:
            remove_enrollment(home, planted)
        await call("enrollments_after", "list_enrollments")
        await suite
    rec["enrollment_id"] = eid
    rec["planted_id"] = planted
    return rec


@pytest.fixture(scope="session")
def flow(tmp_path_factory) -> dict[str, Any]:
    home = tmp_path_factory.mktemp("qattest_home")
    tmp = tmp_path_factory.mktemp("e2e_files")
    env = child_env(home, tmp_path_factory.mktemp("empty_user_home"))
    t0 = time.perf_counter()
    rec = asyncio.run(_flow(home, env, tmp))
    rec["timing"]["total"] = round(time.perf_counter() - t0, 1)
    print("\n[e2e] stdio flow timings (s):", rec["timing"])
    return rec


@pytest.fixture(scope="session")
def uv_path() -> str:
    path = shutil.which("uv")
    if path is None:
        pytest.skip("uv is not installed")
    return path
