"""`enroll` against providers with the behaviours of a real one: confirmation keyword, limits on
circuits per job, asynchronous jobs, failures, recalibration during the run."""
from __future__ import annotations

import pytest

from qattest import enroll
from qattest.providers.sim import SimProvider
from qattest.types import JobHandle

NAME = "sim:fake_torino#3"


class FussyProvider:
    """SimProvider behind an interface that needs `confirm=True`, limits circuits per job and
    reports each job as RUNNING for the first `pending` status calls."""

    provider_name = "simulated"

    def __init__(self, max_circuits=1000, pending=0, fail_job=None, recalibrate_after=None):
        self.sim = SimProvider(seed=31)
        self.max_circuits, self.pending = max_circuits, pending
        self.fail_job, self.recalibrate_after = fail_job, recalibrate_after
        self.submits: list[tuple[int, int, tuple, dict]] = []
        self.status_calls: dict[str, int] = {}

    def list_devices(self):
        return self.sim.list_devices()

    def public_calibration(self, backend):
        return self.sim.public_calibration(backend)

    def submit(self, backend, circuits, shots, *, tags=(), confirm=False, note=None):
        if confirm is not True:
            raise PermissionError("confirm=True required")
        if len(circuits) > self.max_circuits:
            raise ValueError("too many circuits")
        self.submits.append((len(circuits), shots, tuple(tags), {"note": note}))
        handle = self.sim.submit(backend, circuits, shots, tags=tags)
        if self.recalibrate_after == len(self.submits):
            self.sim.advance(backend, 3600.0, recalibrate=True)
        return handle

    def status(self, job_id):
        n = self.status_calls.get(job_id, 0)
        self.status_calls[job_id] = n + 1
        if self.fail_job is not None and len(self.status_calls) > self.fail_job:
            return JobHandle(job_id=job_id, backend=NAME, provider="simulated", status="ERROR")
        if n < self.pending:
            return JobHandle(job_id=job_id, backend=NAME, provider="simulated", status="RUNNING")
        return self.sim.status(job_id)

    def result(self, job_id):
        return self.sim.result(job_id)


def test_submit_keywords_chunking_and_polling():
    prov = FussyProvider(max_circuits=25, pending=2)
    with pytest.raises(PermissionError):
        enroll.enroll(prov, NAME, profile="quick", attestability_sims=0)
    with pytest.raises(ValueError, match="too many"):
        enroll.enroll(prov, NAME, profile="quick", attestability_sims=0, confirm=True)
    fp = enroll.enroll(
        prov, NAME, profile="quick", now=5.0, shots=256, attestability_sims=0,
        max_circuits_per_job=25, poll_s=0.0, confirm=True, note="hello",
    )
    assert [s[0] for s in prov.submits] == [25, 25, 19]
    assert all(s[1] == 256 and s[2] == ("qattest", "enroll", "quick") and s[3] == {"note": "hello"} for s in prov.submits)
    assert len(fp.job_ids) == 3 and fp.shots_total == 69 * 256
    assert all(prov.status_calls[j] == 3 for j in fp.job_ids)  # two RUNNING polls, then DONE
    assert fp.created_at == 5.0 and len(fp.patches) == 12
    # Same data in one job gives the same parameters: chunking does not change the fit.
    one = enroll.enroll(FussyProvider(), NAME, profile="quick", now=5.0, shots=256, attestability_sims=0, confirm=True)
    assert [(p.name, p.mean, p.var) for p in one.params] == [(p.name, p.mean, p.var) for p in fp.params]
    assert one.enrollment_id != fp.enrollment_id  # the id covers the job ids


def test_failed_job_and_timeout():
    with pytest.raises(enroll.EnrollmentError, match="ERROR"):
        enroll.enroll(FussyProvider(fail_job=0), NAME, profile="quick", attestability_sims=0, confirm=True, poll_s=0.0)
    with pytest.raises(enroll.EnrollmentError, match="did not finish"):
        enroll.enroll(FussyProvider(pending=10**9), NAME, profile="quick", attestability_sims=0, confirm=True, poll_s=0.0, timeout_s=0.0)
    with pytest.raises(ValueError):
        enroll.enroll(FussyProvider(), NAME, profile="quick", confirm=True, max_circuits_per_job=0)


def test_recalibration_during_enrollment_is_refused():
    prov = FussyProvider(recalibrate_after=1)
    with pytest.raises(enroll.EnrollmentError, match="calibration stamp changed"):
        enroll.enroll(prov, NAME, profile="quick", attestability_sims=0, confirm=True)
