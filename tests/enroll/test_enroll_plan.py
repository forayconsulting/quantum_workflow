"""Structure of the enrollment plan (no device runs)."""
from __future__ import annotations

import ast
import pathlib

import numpy as np
import pytest

from qattest import cost, enroll, topology
from qattest.providers.sim import SimProvider
from qattest.types import Patch


@pytest.fixture(scope="module")
def torino():
    return SimProvider().public_calibration("sim:fake_torino#3")


@pytest.fixture(scope="module")
def quick(torino):
    return enroll.plan_enrollment(torino, "quick")


def _specs_of(plan, target, role="fit"):
    return [s for cp, r in zip(plan.plans, plan.roles) if r == role for s in cp.specs if s.target == target]


def test_quick_plan_structure(torino, quick):
    assert 1 <= len(quick.patches) <= enroll.QUICK_PATCHES
    assert topology.is_conflict_free(quick.patches, torino)
    assert len(quick.circuits) == len(quick.plans) == len(quick.roles)
    assert quick.roles.count("holdout") == enroll.HOLDOUT_CIRCUITS["quick"]
    for patch in quick.patches:
        specs = _specs_of(quick, patch.target)
        by_family = {f: [s for s in specs if s.family == f] for f in ("ramsey", "amplify", "readout")}
        d = len(patch.neighbours)
        assert len(by_family["ramsey"]) == 8 * 2 * (1 + d)  # 8 delays x 2 phases x (none + each neighbour)
        assert len(by_family["amplify"]) == 5
        assert len(by_family["readout"]) == 4
        assert len(_specs_of(quick, patch.target, "holdout")) == enroll.HOLDOUT_CIRCUITS["quick"]
    # Every circuit only measures register "att", one bit per patch qubit it carries.
    for qc, cp in zip(quick.circuits, quick.plans):
        assert [r.name for r in qc.cregs] == ["att"]
        assert qc.num_clbits == len(cp.att_bits) == sum(len(s.qubits) for s in cp.specs)


def test_standard_plan_covers_every_patch_once(torino):
    plan = enroll.plan_enrollment(torino, "standard")
    all_patches = topology.make_patches(torino)
    assert [p.target for p in plan.patches] == [p.target for p in all_patches]
    for cp in plan.plans:
        patches = [Patch(target=s.target, neighbours=s.neighbours) for s in cp.specs]
        assert topology.is_conflict_free(patches, torino)
    counts = {p.target: 0 for p in all_patches}
    for cp, role in zip(plan.plans, plan.roles):
        if role == "fit":
            for s in cp.specs:
                counts[s.target] += 1
    for p in all_patches:
        assert counts[p.target] == 16 * (1 + len(p.neighbours)) + 5 + 4
    print(
        f"\n[plan] standard: {len(plan.patches)} patches in {plan.notes['groups']} groups, {len(plan.circuits)} circuits "
        f"({plan.notes['fit_circuits']} fit + {plan.notes['holdout_circuits']} held-out), est. {plan.cost.qpu_seconds:.1f} QPU s at {plan.shots} shots"
    )


def test_plan_is_deterministic_and_cost_matches(torino, quick):
    again = enroll.plan_enrollment(torino, "quick")
    assert [p.circuit_hash for p in again.plans] == [p.circuit_hash for p in quick.plans]
    ref = cost.estimate_cost_for_circuits(quick.circuits, quick.shots, torino.timing)
    assert quick.cost.qpu_seconds == pytest.approx(ref.qpu_seconds)
    assert quick.cost.circuits == len(quick.circuits) and quick.cost.shots == quick.shots
    double = enroll.plan_enrollment(torino, "quick", shots=2 * quick.shots)
    assert double.cost.qpu_seconds > 1.9 * (quick.cost.qpu_seconds - cost.DEFAULT_OVERHEAD_S)
    print(f"\n[plan] quick: {len(quick.patches)} patches, {len(quick.circuits)} circuits, est. {quick.cost.qpu_seconds:.1f} QPU s at {quick.shots} shots")


def test_plan_arguments(torino):
    with pytest.raises(ValueError):
        enroll.plan_enrollment(torino, "thorough")
    with pytest.raises(ValueError):
        enroll.plan_enrollment(torino, "quick", shots=0)
    assert enroll.plan_enrollment(torino, "quick", holdout_circuits=0).roles.count("holdout") == 0
    empty = torino.model_copy(update={"values": {}})
    with pytest.raises(enroll.EnrollmentError):
        enroll.plan_enrollment(empty, "quick")


def test_spectral_window_of_the_enrollment_grid(quick):
    taus = quick.notes["ramsey_taus_s"]
    assert len(taus) == 8
    w = quick.notes["spectral_window"]
    print(f"\n[plan] tau grid (us): {[round(t * 1e6, 3) for t in taus]}; largest sidelobe for |df| <= {2 * enroll.FREQ_MAX_HZ / 1e3:.0f} kHz: "
          f"{w['sidelobe']:.3f} at {w['sidelobe_hz'] / 1e3:.0f} kHz; main lobe {w['mainlobe_hz'] / 1e3:.1f} kHz")
    assert w["sidelobe"] < 0.6
    # A uniform grid aliases exactly at 1 / step; the non-uniform grid only at 1 / (16 dt).
    uniform = np.arange(1, 9) * 2.5e-6
    assert enroll.spectral_window(uniform, 500e3)["sidelobe"] == pytest.approx(1.0, abs=1e-3)
    assert enroll.spectral_window(uniform, 500e3)["sidelobe_hz"] == pytest.approx(400e3, rel=1e-2)
    exact_alias = 1.0 / (16 * 4e-9)
    far = enroll.spectral_window(taus, 1.01 * exact_alias, n_grid=400001)
    assert far["sidelobe"] > 0.999 and far["sidelobe_hz"] == pytest.approx(exact_alias, rel=1e-3)


def test_firewall_no_sim_imports():
    src = pathlib.Path(enroll.__file__).read_text()
    for node in ast.walk(ast.parse(src)):
        names = []
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [(node.module or "") + "." + a.name for a in node.names]
        for n in names:
            assert "sim" not in n.split("."), n
