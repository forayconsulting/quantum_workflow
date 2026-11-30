"""Enrollment, evidence and decision on the simulated device, plus the IBM provider against stubs."""
from __future__ import annotations

import ast
import math
from pathlib import Path

import pytest

from qattest_ref.drift import drift_var
from qattest_ref.enroll import enroll, plan_enrollment
from qattest_ref.evidence import evaluate_groups, groups_from_transcript, hypothesis_prior
from qattest.interfaces import Statistic
from qattest_ref.protocol import attest
from qattest.providers.sim import SimProvider
from qattest.types import Verdict, pname

A = "sim:fake_torino#1"
B = "sim:fake_torino#2"
SRC = Path(__file__).resolve().parents[1] / "qattest_ref"


@pytest.fixture(scope="module")
def world():
    p = SimProvider(seed=1)
    fa, ra = enroll(p, A, profile="quick")
    fb, _ = enroll(p, B, profile="quick")
    return p, fa, fb, ra


def test_enrollment_report_and_fingerprint(world):
    _, fa, _, report = world
    assert report["patches_kept"] == report["patches_measured"] == 12
    assert report["self_check"]["min_db"] > 30
    assert not any(e.name.startswith("roc:") for e in fa.params)  # roc is not enrolled
    assert {"zz", "delta", "eps"} <= set(fa.population)
    assert fa.attestability_db > 30


def test_honest_accept_and_impostors_reject(world):
    p, fa, fb, _ = world
    honest = attest(p, fa, others=[fb])
    assert honest.verdict is Verdict.ACCEPT
    assert honest.evidence.gof_pvalue > 1e-3
    assert abs(honest.challenge.expected_db - honest.evidence.identity_db["population"]) < 80
    for impostor in (B, "stock:fake_torino", "ideal:fake_torino"):
        bad = attest(p, fa, others=[fb], run_on=impostor)
        assert bad.verdict is Verdict.REJECT, impostor


def test_one_broken_patch_does_not_flip_an_honest_run(world):
    p, fa, _, _ = world
    a = attest(p, fa)
    groups = groups_from_transcript(a.challenge, a.transcript)
    t = sorted(groups)[0]
    # Replace one group's statistics with garbage, as an unstable qubit would.
    groups[t] = [(spec, [Statistic(s.label, s.n - s.k, s.n) for s in stats]) for spec, stats in groups[t]]
    ev, det = evaluate_groups(fa, groups)
    assert det["p_junk"][t] > 0.5
    assert det["junk_groups"] >= 1
    assert ev.min_db >= 30
    worst = min(det["per_group_db"][t].values())
    assert worst > -80  # bounded by the junk mixture, not thousands of decibans


def test_stamp_change_resets_calibration_parameters(world):
    _, fa, _, _ = world
    t = fa.patches[0].target
    name = pname("delta", t)
    kept = hypothesis_prior("enrolled", [name], fa)[name]
    reset = hypothesis_prior("enrolled", [name], fa, stamp_changed=True)[name]
    assert kept[1] < reset[1]
    assert reset == tuple(fa.population["delta"])
    zz = next(e.name for e in fa.params if e.name.startswith("zz:"))
    assert hypothesis_prior("enrolled", [zz], fa, stamp_changed=True)[zz][0] == fa.param_map()[zz].mean


def test_drift_variance_grows_and_saturates():
    v1 = drift_var("delta:0", 600.0, pop_var=1.0)
    v2 = drift_var("delta:0", 6 * 3600.0, pop_var=1.0)
    v3 = drift_var("delta:0", 1e9, pop_var=1.0)
    assert 0 < v1 < v2 < v3
    assert math.isclose(v3, 2 * 0.2**2, rel_tol=1e-6)
    assert drift_var("zz:0-1", 3600.0, pop_var=1.0) < v1


def test_plan_cost_scales_with_profile():
    cal = SimProvider(seed=1).public_calibration(A)
    quick, standard = plan_enrollment(cal, "quick"), plan_enrollment(cal, "standard")
    assert len(quick.patches) == 12 < len(standard.patches)
    assert quick.cost.qpu_seconds > 0


@pytest.mark.parametrize("module", ["evidence", "enroll", "protocol", "drift"])
def test_firewall_no_sim_imports(module):
    tree = ast.parse((SRC / f"{module}.py").read_text())
    for node in ast.walk(tree):
        names = []
        if isinstance(node, ast.ImportFrom):
            names = [node.module or ""] + [a.name for a in node.names]
        elif isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        assert not any("sim" in n.split(".") for n in names), (module, names)


# ------------------------------------------------------------------------------- IBM provider stubs
class _Props:
    last_update_date = "2026-11-29 02:37:00-08:00"

    def __init__(self, missing_t2):
        self.missing_t2 = missing_t2

    def t1(self, q):
        return 100e-6

    def t2(self, q):
        if q in self.missing_t2:
            raise RuntimeError("BackendPropertyError: no T2")
        return 80e-6

    def qubit_property(self, q, name):
        return (0.01, None)

    def gate_error(self, gate, q):
        return 3e-4


class _Backend:
    name = "stub_backend"
    num_qubits = 4

    def __init__(self):
        from qiskit_ibm_runtime.fake_provider import FakeFez

        fez = FakeFez()
        self.target = fez.target

        class _CM:
            @staticmethod
            def get_edges():
                return [(0, 1), (1, 0), (1, 2), (2, 3)]

        self.coupling_map = _CM()

    def properties(self, refresh=False):
        return _Props({2})


class _Service:
    def __init__(self):
        self.b = _Backend()

    def backend(self, name):
        return self.b


def test_ibm_provider_skips_qubits_without_published_values():
    from qattest_ref.ibm import IBMProvider
    from qattest.topology import usable_qubits

    prov = IBMProvider(service=_Service())
    cal, missing = prov.public_calibration_with_notes("stub_backend")
    assert missing == {"t2": [2]}
    assert "t2:2" not in cal.values and "t1:2" in cal.values
    assert cal.edges == [(0, 1), (1, 2), (2, 3)]
    assert 2 not in usable_qubits(cal)
    assert cal.stamp == _Props.last_update_date


def test_ibm_provider_cost_estimate_counts_shot_time():
    from qattest_ref.ibm import BILLING_OVERHEAD, IBMProvider

    prov = IBMProvider(service=_Service())
    cal = prov.public_calibration("stub_backend")
    plan = plan_enrollment(cal, "standard", shots=512)
    est = prov.estimate("stub_backend", plan.circuits, 512)
    assert est.circuits == len(plan.circuits)
    # Both estimates use the same shot-time rule and the same overhead factor.
    assert math.isclose(est.qpu_seconds, plan.cost.qpu_seconds, rel_tol=0.02)
    assert BILLING_OVERHEAD == 1.2
