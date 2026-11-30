"""The tools say when a hardware enrollment still needs its calibrating run."""
from __future__ import annotations

from qattest import mcp_server as tools

DEVICE = "sim:fake_torino#3"


def test_calibration_state_follows_the_log(tmp_path, monkeypatch):
    monkeypatch.setenv("QATTEST_EXPECTED_DB_SIMS", "0")
    monkeypatch.setenv("QATTEST_ATTESTABILITY_SIMS", "2")
    svc = tools.configure(tmp_path)
    enrolled = tools.enroll_device(DEVICE, "quick")
    assert enrolled.needs_calibration is False  # a simulated enrollment never needs it
    assert "calibrating run" not in enrolled.message
    fp = svc.verifier.fingerprint(enrolled.enrollment_id)
    as_hardware = fp.model_copy(update={"provider": "ibm"})
    assert tools._needs_calibration(svc, as_hardware) is True

    ch = tools.create_challenge(enrolled.enrollment_id)
    assert ch.calibration_pending is False
    tools.submit_challenge(ch.challenge_id, confirm=True)
    verified = tools.verify_result(ch.challenge_id, calibrate=True)
    assert verified.verdict == "ACCEPT" and "CALIBRATING run" in verified.message
    assert svc.verifier.self_calibrated(enrolled.enrollment_id) is True
    assert tools._needs_calibration(svc, as_hardware) is False
    assert [e.needs_calibration for e in tools.list_enrollments().enrollments] == [False]
