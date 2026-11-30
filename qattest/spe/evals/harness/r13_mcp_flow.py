"""Round r13: the recommended hardware flow, driven only through the MCP tool functions.

  r13_mcp_flow.py BACKEND OUT     # needs QATTEST_ENV_FILE, QATTEST_HOME and QATTEST_MAX_QPU_SECONDS
"""
from __future__ import annotations

import json
import os
import sys
import time
import warnings
from pathlib import Path

warnings.simplefilter("ignore")
from dotenv import load_dotenv

load_dotenv(os.environ["QATTEST_ENV_FILE"])
from qattest import mcp_server as tools  # noqa: E402

backend, out = sys.argv[1], Path(sys.argv[2])
out.mkdir(parents=True, exist_ok=True)
log = []


def usage() -> float:
    from qiskit_ibm_runtime import QiskitRuntimeService

    return float(QiskitRuntimeService(channel="ibm_quantum_platform").usage().get("usage_consumed_seconds", 0))


def step(name, fn, keys):
    t0 = time.time()
    try:
        r = fn()
        d = r.model_dump()
        row = {"step": name, "ok": True, "seconds": round(time.time() - t0, 1), **{k: d.get(k) for k in keys}}
    except Exception as exc:  # noqa: BLE001  every failure is reported as a step result
        r, row = None, {"step": name, "ok": False, "error": f"{type(exc).__name__}: {exc}"[:600]}
    log.append(row)
    print(json.dumps(row, default=str)[:900], flush=True)
    (out / "mcp_flow.json").write_text(json.dumps(log, indent=1, default=str))
    return r


u0 = usage()
print(json.dumps({"usage_before": u0}), flush=True)
EK = ("status", "enrollment_id", "message", "patches", "est_qpu_seconds", "attestability_db")
plan = step("enroll_plan", lambda: tools.enroll_device(backend, profile="wide"), EK)
r = step("enroll_confirm", lambda: tools.enroll_device(backend, profile="wide", confirm=True), EK)
deadline = time.time() + 2400
while r is not None and getattr(r, "status", "") != "enrolled" and time.time() < deadline:
    time.sleep(30)
    r = step("enroll_poll", lambda: tools.enroll_device(backend, profile="wide", confirm=True), EK)
if r is None or r.status != "enrolled":
    sys.exit(4)
eid = r.enrollment_id
print(json.dumps({"usage_after_enroll": usage(), "discrepancy": dict(tools.service().verifier.fingerprint(eid).discrepancy)}), flush=True)
CK = ("challenge_id", "profile", "circuits", "est_qpu_seconds", "expected_db", "stale", "recalibrated_since_enrollment")
VK = ("status", "verdict", "min_db", "identity_db", "gof_pvalue", "job_status", "message")
for label, calibrate, shots in (("calibrate", True, 512), ("attest", False, 512), ("attest_2048", False, 2048)):
    c = step(f"{label}:create", lambda: tools.create_challenge(eid, shots=shots), CK)
    if c is None:
        continue
    step(f"{label}:plan", lambda: tools.submit_challenge(c.challenge_id), ("status", "message"))
    s = step(f"{label}:submit", lambda: tools.submit_challenge(c.challenge_id, confirm=True), ("status", "job_id", "message"))
    v = None
    end = time.time() + 1800
    while time.time() < end:
        v = step(f"{label}:verify", lambda: tools.verify_result(c.challenge_id, calibrate=calibrate), VK)
        if v is None or v.status != "pending":
            break
        time.sleep(20)
    print(json.dumps({"usage": usage(), "discrepancy": dict(tools.service().verifier.fingerprint(eid).discrepancy)}), flush=True)
print(json.dumps({"usage_after": usage(), "billed_total": usage() - u0}), flush=True)
