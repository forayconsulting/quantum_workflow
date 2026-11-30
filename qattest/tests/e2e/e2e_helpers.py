"""Helpers for the end-to-end tests (plain module, imported explicitly)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from qattest.certificate import sign_fingerprint
from qattest.protocol import Verifier
from qattest.providers.base import ConfirmationRequired
from qattest.types import JobHandle, PublicCalibration

ROOT = Path(__file__).resolve().parents[2]
HONEST = "sim:fake_torino#1"
IMPOSTOR = "stock:fake_torino"
PLANTED_BACKEND = "ibm_e2e_planted"  # a name the IBM provider would serve; never contacted
FORBIDDEN_ARGUMENT_WORDS = ("token", "api_key", "apikey", "password", "secret", "credential", "module", "python", "import")


def child_env(home: Path, scratch_home: Path) -> dict[str, str]:
    """Environment of a server or CLI process under test.

    * `QATTEST_HOME` is the test's home.
    * `HOME` points to an empty directory and the IBM variables are removed, so qiskit-ibm-runtime
      finds no account: constructing its service fails before any network use.
    * Fewer simulations behind `expected_db` / `attestability_db` (they do not affect verdicts).
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith(("QISKIT_IBM_", "IBMQ_", "QATTEST_"))}
    env.update(
        QATTEST_HOME=str(home),
        HOME=str(scratch_home),
        QATTEST_SIM_SEED="11",
        QATTEST_EXPECTED_DB_SIMS="1",
        QATTEST_ATTESTABILITY_SIMS="2",
        QATTEST_SUITE_BUDGET_S="40",
    )
    return env


def run_cli(args: Sequence[str], env: dict[str, str], timeout: float = 150.0) -> subprocess.CompletedProcess:
    """Run `python -m qattest.cli ...` with the interpreter of the test run."""
    return subprocess.run(
        [sys.executable, "-m", "qattest.cli", *args],
        check=False,
        env=env,
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=timeout,
        stdin=subprocess.DEVNULL,
    )


def cli_json(args: Sequence[str], env: dict[str, str], expect: int = 0) -> dict[str, Any]:
    proc = run_cli(args, env)
    assert proc.returncode == expect, f"qattest {' '.join(args)} -> {proc.returncode}\n{proc.stdout}\n{proc.stderr}"
    return json.loads(proc.stdout)


def plant_ibm_enrollment(home: Path, source_enrollment_id: str) -> str:
    """Store a copy of a simulated fingerprint relabelled as an IBM enrollment of `PLANTED_BACKEND`.

    It is signed with the home's key, exactly like a fingerprint the verifier made itself. This is
    the only way to have an "ibm" enrollment without hardware; the tests use it to exercise the
    paths that must stop before the network. Remove it again with `remove_enrollment`, because a
    second enrollment with the same parameters is a perfect "other device" alternative.
    """
    v = Verifier(home, expected_db_sims=0)
    fp = v.fingerprint(source_enrollment_id)
    planted = fp.model_copy(
        update={
            "enrollment_id": "planted" + source_enrollment_id[:24],
            "backend": PLANTED_BACKEND,
            "provider": "ibm",
            "public": fp.public.model_copy(update={"backend": PLANTED_BACKEND}),
            "exposure": {},
            "signature": None,
            "signer_pubkey": None,
        }
    )
    v.registry.save_fingerprint(sign_fingerprint(planted, v.keys))
    return planted.enrollment_id


def remove_enrollment(home: Path, enrollment_id: str) -> None:
    (Path(home) / "fingerprints" / f"{enrollment_id}.json").unlink()


class QueueProvider:
    """A provider that behaves like hardware towards the tools, backed by a simulated device.

    Its backend name has no `sim:` prefix, so the tools treat it as an IBM backend: `submit`
    refuses without `confirm=True`, and jobs stay QUEUED until the test calls `finish()`.
    Everything it reports is labelled "simulated".
    """

    provider_name = "simulated"

    def __init__(self, sim, name: str, device: str):
        self.sim = sim
        self.name = name
        self.device = device
        self.finished = False
        self.submissions: list[int] = []  # number of circuits per submitted job
        self.status_calls = 0

    def finish(self) -> None:
        self.finished = True

    def list_devices(self):
        return []

    def public_calibration(self, backend: str) -> PublicCalibration:
        assert backend == self.name
        return self.sim.public_calibration(self.device).model_copy(update={"backend": self.name})

    def submit(self, backend: str, circuits, shots: int, *, tags=(), confirm: bool = False) -> JobHandle:
        assert backend == self.name
        circuits = list(circuits)
        if confirm is not True:
            from qattest.cost import estimate_cost_for_circuits

            raise ConfirmationRequired(estimate_cost_for_circuits(circuits, shots, self.public_calibration(backend).timing), backend)
        handle = self.sim.submit(self.device, circuits, shots)
        self.submissions.append(len(circuits))
        return JobHandle(job_id="hw-" + handle.job_id, backend=self.name, provider="simulated", status="QUEUED")

    def status(self, job_id: str) -> JobHandle:
        self.status_calls += 1
        self.sim.status(job_id.removeprefix("hw-"))  # KeyError for an unknown job
        state = "DONE" if self.finished else "QUEUED"
        return JobHandle(job_id=job_id, backend=self.name, provider="simulated", status=state)

    def result(self, job_id: str):
        assert self.finished, "result() must not be called before the job is done"
        return self.sim.result(job_id.removeprefix("hw-"))
