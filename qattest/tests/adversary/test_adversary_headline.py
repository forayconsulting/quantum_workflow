"""The quick headline profile end to end (about a minute on 4 CPUs), figures, and probe scoring."""
from __future__ import annotations

import json

import pytest

from qattest.experiments import figures, headline, probe_score


@pytest.fixture(scope="module")
def quick(tmp_path_factory):
    out = tmp_path_factory.mktemp("headline_quick")
    results = headline.run_headline("quick", out, seed=0, git_sha="test-sha")
    return out, results


def test_quick_profile_writes_its_files(quick):
    out, results = quick
    on_disk = json.loads((out / "results.json").read_text())
    assert on_disk["profile"] == "quick" and on_disk["sections"].keys() == results["sections"].keys()
    assert set(results["sections"]) == {
        "shots", "a6_budget", "a6_stale", "a7_m", "drift", "null", "misspec", "binding", "far_bound"
    }
    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["git_sha"] == "test-sha" and manifest["seed"] == 0
    assert {"qiskit", "qiskit-aer", "numpy", "python"} <= set(manifest["versions"])
    assert manifest["enrollment_errors"] == {}
    table = (out / "table.md").read_text()
    for heading in ("FRR and FAR against shots", "Informed attacker A6", "Eavesdropper A7", "after drift",
                    "Null control", "Misspecified", "Split routers", "false-accept rate against the bound"):
        assert heading in table


def test_quick_profile_never_accepts_a0_a1_a3(quick):
    _, results = quick
    seen = {"A0_ideal": 0, "A1_stock": 0, "A3_replay": 0}
    for cells in results["sections"].values():
        for cell in cells:
            if cell["section"] == "far_bound" or cell["scenario"]["lam"] == 0.0:
                continue  # one-probe challenges and the lam = 0 control are judged below
            for name, row in cell["responders"].items():
                if name in seen:
                    assert row["accept"]["k"] == 0, (cell["section"], cell["key"], name, row["verdicts"])
                    assert set(row["verdicts"]) == {"REJECT"}
                    seen[name] += row["accept"]["n"]
    assert all(n >= 4 for n in seen.values()), seen
    # In the far_bound cell (one probe, 16 shots) nothing reaches the accept threshold either.
    for row in results["far_bound"].values():
        if "vs_alternative" in row:
            assert row["min_db"][-1]["threshold_db"] == 30.0 and row["min_db"][-1]["k"] == 0


def test_quick_profile_honest_device_and_controls(quick):
    _, results = quick
    sec = results["sections"]
    ref = next(c for c in sec["shots"] if c["key"]["shots"] == 256)
    assert ref["responders"]["honest"]["accept"]["k"] == ref["responders"]["honest"]["accept"]["n"] == 2
    # Null control: without hidden physics the device is the stock model and nobody is accepted.
    null0 = next(c for c in sec["null"] if c["key"]["lam"] == 0.0)
    for row in null0["responders"].values():
        assert row["accept"]["k"] == 0 and abs(row["min_db"]["median"]) < 30
    # A fresh recalibration without re-enrollment is not accepted.
    recal = next(c for c in sec["drift"] if c["key"]["recalibrate"] and c["key"]["age_s"] == 0)
    assert recal["responders"]["honest"]["accept"]["k"] == 0
    # The measured false-accept rate never contradicts the Markov bound.
    for row in results["far_bound"].values():
        if "vs_alternative" in row:
            assert not any(r["exceeds_bound"] for r in row["vs_alternative"])
    # ROC: honest and attacker scores are separated at both shot counts.
    assert all(r["auc"] == 1.0 and r["separation_db"] > 0 for r in results["roc"])


def test_figures_from_quick_results(quick, tmp_path):
    out, _ = quick
    written = figures.make_figures(out / "results.json", tmp_path)
    assert sorted(p.name for p in written) == sorted(figures.FIGURES)
    assert all(p.stat().st_size > 5000 for p in written)


def test_score_probe_module(tmp_path):
    """The built-in Ramsey probe scored as if it were a new module. Measured with these
    settings (seed 0): 0.50 dB per probe-shot against "public" and 0.019 against
    "population"; largest forward-model error 4.8e-4 (target 2e-3)."""
    path = tmp_path / "my_probe.py"
    path.write_text("from qattest.probes.ramsey import RamseyProbe as Family\n")
    score = probe_score.score_probe_module(str(path), shots=256, rounds=2, resamples=3)
    assert score["family"] == "ramsey" and score["strong_kinds"] == ["delta", "zz"]
    assert score["db_per_shot"]["public"] > score["db_per_shot"]["population"] > 0
    assert score["calibration"]["model_error_max"] < 2e-3
    assert score["stock"]["accept"]["k"] == 0 and score["stock"]["min_db"]["max"] < 0
    assert score["honest"]["frr"]["n"] == 3
    from qattest import probes

    assert type(probes.get("ramsey")).__name__ == "RamseyProbe"  # registry restored


NEW_FAMILY = '''
from qattest.probes.ramsey import RamseyProbe


class Family(RamseyProbe):
    name = "myramsey"

    def sample(self, patch, drbg, cal):
        return super().sample(patch, drbg, cal).model_copy(update={"family": "myramsey"})

    def enrollment_specs(self, patch, profile, cal):
        return [s.model_copy(update={"family": "myramsey"}) for s in super().enrollment_specs(patch, profile, cal)]
'''


def test_score_probe_module_with_a_new_family_name(tmp_path):
    """Regression: a family whose name is not registered yet (the intended use) crashed in the
    clean-up after scoring and stayed registered. It is the Ramsey probe under another name, so
    it must score like the test above."""
    from qattest import probes

    path = tmp_path / "new_probe.py"
    path.write_text(NEW_FAMILY)
    names = sorted(f.name for f in probes.all())
    assert "myramsey" not in names
    score = probe_score.score_probe_module(str(path), shots=256, rounds=2, resamples=3)
    assert score["family"] == "myramsey" and score["strong_kinds"] == ["delta", "zz"]
    assert 0.2 < score["db_per_shot"]["public"] < 1.0
    assert score["stock"]["accept"]["k"] == 0
    assert sorted(f.name for f in probes.all()) == names  # not left in the process-wide registry
    with pytest.raises(KeyError):
        probes.get("myramsey")
    # and when scoring itself fails, the registry is restored as well
    broken = tmp_path / "broken_probe.py"
    broken.write_text(NEW_FAMILY.replace('"myramsey"', '"broken"').replace(
        "return super().sample(patch, drbg, cal)", "raise RuntimeError('boom'); return super().sample(patch, drbg, cal)"))
    with pytest.raises(Exception, match="boom"):
        probe_score.score_probe_module(str(broken), shots=64, rounds=1, resamples=1)
    assert sorted(f.name for f in probes.all()) == names


def test_score_probe_module_rejects_non_families(tmp_path):
    path = tmp_path / "bad_probe.py"
    path.write_text("FAMILY = object()\n")
    with pytest.raises(TypeError):
        probe_score.load_family(str(path))
