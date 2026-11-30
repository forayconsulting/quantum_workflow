"""Round r05 replay: stored hardware jobs scored by the build session's enroll.py and evidence.py.

  r05_replay.py cost OUT                 # plan_enrollment cost on stored calibrations, no job
  r05_replay.py enroll OUT               # fit_enrollment on fez_A (two discrepancy sources)
  r05_replay.py cell NAME OUT            # one cell of 40 trials, written to OUT/cell_NAME.json
  r05_replay.py summary OUT
"""
from __future__ import annotations

import json
import sys
import time
import warnings
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
import r03_replay as R  # noqa: E402
import r04_replay as R4  # noqa: E402

from qattest import enroll as CE  # noqa: E402
from qattest import evidence as EV  # noqa: E402
from qattest import protocol as CP  # noqa: E402
from qattest.types import CircuitResult, CostEstimate, Fingerprint, PublicCalibration  # noqa: E402

ROUND = "r05"
TRIALS = 40
SEED = 11
HOLDOUT_IDX = (3, 12, 19, 27, 38, 45)
UNSTABLE = (0, 20, 32, 96, 138)
FAMS = CP.default_families()
warnings.simplefilter("ignore")


def cloud_fit(holdout: str):
    """fit_enrollment on fez_A. holdout='same_job' marks 6 of its circuits as held-out,
    'second_job' appends every fez_A2 circuit as held-out."""
    cal, myplan, run_a, rec_a = R.load("fez_A")
    _, _, run_b, rec_b = R.load("fez_A2")
    plans, circuits, roles, results = [], [], [], []
    for i, specs in enumerate(myplan.layout):
        cp, qc = CE._plan_circuit(list(specs), cal, FAMS)
        plans.append(cp); circuits.append(qc)
        roles.append("holdout" if (holdout == "same_job" and i in HOLDOUT_IDX) else "fit")
        results.append(CircuitResult(circuit_hash=cp.circuit_hash, shots=run_a[i].shots, registers=run_a[i].registers))
    if holdout == "second_job":
        n = len(plans)
        for i in range(n):
            plans.append(plans[i]); circuits.append(circuits[i]); roles.append("holdout")
            results.append(CircuitResult(circuit_hash=plans[i].circuit_hash, shots=run_b[i].shots, registers=run_b[i].registers))
    plan = CE.EnrollmentPlan(profile="standard", shots=512, patches=sorted(myplan.patches, key=lambda p: p.target), circuits=circuits,
                             plans=plans, roles=roles, cost=CostEstimate(circuits=len(circuits), shots=512, qpu_seconds=0.0))
    t0 = time.time()
    fit = CE.fit_enrollment(cal, plan, results, attestability_sims=0)
    fp = CE._fingerprint(cal, fit, enrollment_id=f"replay-fez-{holdout}", provider="ibm", created_at=rec_a["submitted_at"], job_ids=[rec_a["job_id"]])
    report = {
        "holdout": holdout, "fit_seconds": round(time.time() - t0, 1), "patches_measured": len(plan.patches), "patches_kept": len(fit.patches),
        "dropped": {str(k): v for k, v in fit.dropped.items()},
        "unstable_targets_kept": [t for t in UNSTABLE if t in {p.target for p in fit.patches}],
        "discrepancy": fit.discrepancy, "diagnostics": fit.diagnostics,
        "population_khz": {k: [v[0] / 6283.185, v[1] ** 0.5 / 6283.185] for k, v in fit.population.items() if k in ("zz", "delta")},
        "population_other": {k: list(v) for k, v in fit.population.items() if k not in ("zz", "delta")},
    }
    return fp, report


def cmd_enroll(out: Path) -> None:
    rep = {}
    for h in ("same_job", "second_job"):
        fp, report = cloud_fit(h)
        (out / f"fingerprint_cloud_{h}.json").write_text(fp.model_dump_json())
        rep[h] = report
        print(json.dumps({k: report[k] for k in ("holdout", "patches_kept", "unstable_targets_kept", "discrepancy", "dropped", "fit_seconds")}, default=str), flush=True)
    (out / "enroll.json").write_text(json.dumps(rep, indent=1, default=str))


def cmd_cost(out: Path) -> None:
    rep = {}
    for label, b in (("fez_A", "ibm_fez"), ("marrakesh", "ibm_marrakesh"), ("kingston", "ibm_kingston")):
        cal, myplan, _, _ = R.load(label)
        row = {}
        for prof in ("quick", "standard"):
            plan = CE.plan_enrollment(cal, prof)
            row[prof] = {"circuits": len(plan.circuits), "shots": plan.shots, "patches": len(plan.patches), "groups": plan.notes.get("groups"),
                         "estimate_s": plan.cost.qpu_seconds, "note": plan.cost.note}
        row["reference_standard_one_run_s"] = myplan.cost.qpu_seconds
        rep[b] = row
        print(b, json.dumps(row), flush=True)
    (out / "cost.json").write_text(json.dumps(rep, indent=1))


def draw_default(rng, group):
    """The build code's default weights: Ramsey 2, amplify 1, readout 1."""
    fam = {f: [x for x in group if x[0].family == f] for f in ("ramsey", "amplify", "readout")}
    out, used = [], set()
    while len(out) < 4:
        f = ("ramsey", "ramsey", "amplify", "readout")[int(rng.integers(4))]
        i = int(rng.integers(len(fam[f])))
        if (f, i) in used:
            continue
        used.add((f, i)); out.append(fam[f][i])
    return out


CELLS = {
    # name: (fingerprint, source label, impostor shift or None, design, stamp_changed)
    "same_epoch_default": ("same_job", "fez_A2", None, "default", False),
    "c0_honest": ("same_job", "fez_C", None, "default", True),
    "c0_kingston": ("same_job", "kingston_C", 0, "default", True),
    "c0_honest_noreadout": ("same_job", "fez_C", None, "default_noreadout", True),
    "c3_honest": ("same_job", "fez_C", None, "paired", True),
    "c3_kingston": ("same_job", "kingston_C", 0, "paired", True),
    "c3_shuffled": ("same_job", "fez_C", 1, "paired", True),
}


def cmd_cell(name: str, out: Path) -> None:
    fpname, label, shift, design, changed = CELLS[name]
    fp = Fingerprint.model_validate_json((out / f"fingerprint_cloud_{fpname}.json").read_text())
    src, rec = R.honest_source(label) if shift is None else R.impostor_source(label, shift=shift)
    age = max(0.0, rec["submitted_at"] - fp.created_at)
    rng = np.random.default_rng(SEED)
    hyps = EV.build_hypotheses(fp, None, age, (), changed)
    rows = []
    for k in range(TRIALS):
        m = len(fp.patches) if design == "paired" else min(10, len(fp.patches))
        idx = rng.choice(len(fp.patches), size=m, replace=False)
        obs = []
        for i in idx:
            p = fp.patches[int(i)]
            g = src(p, k)
            if design == "paired":
                items = R4.paired(rng, g, fp.public.timing, True)
            elif design == "default_noreadout":
                items = R.draw(rng, g)  # Ramsey 2, amplify 1
            else:
                items = draw_default(rng, g)
            obs += [EV.Observation(spec, list(stats)) for spec, stats in items]
        t0 = time.time()
        try:
            ev = EV.compute_evidence(obs, hyps, FAMS, fp.public.timing, fp.discrepancy)
            row = {"verdict": EV.decide(ev).value, "min_db": ev.min_db, "gof": ev.gof_pvalue, **{f"db_{a}": v for a, v in ev.identity_db.items()}}
        except Exception as exc:  # noqa: BLE001  an evaluation failure is an outcome, not a harness crash
            row = {"verdict": "ERROR", "error": f"{type(exc).__name__}: {exc}"[:300]}
        row["seconds"] = round(time.time() - t0, 1)
        rows.append(row)
        print(name, k, row["verdict"], round(row.get("db_population", float("nan")), 1), row["seconds"], flush=True)
    (out / f"cell_{name}.json").write_text(json.dumps({"cell": name, "age_s": age, "stamp_changed": changed, "patches": len(fp.patches), "rows": rows}))


def cmd_summary(out: Path) -> None:
    m = {}
    for name in CELLS:
        p = out / f"cell_{name}.json"
        if not p.exists():
            continue
        rows = json.loads(p.read_text())["rows"]
        v = [r["verdict"] for r in rows]
        ok = [r for r in rows if r["verdict"] != "ERROR"]
        s = {"n": len(rows), **{f"share_{x.lower()}": float(np.mean([y == x for y in v])) for x in ("ACCEPT", "REJECT", "INCONCLUSIVE", "ERROR")}}
        if ok:
            for a in ("population", "public"):
                x = np.array([r[f"db_{a}"] for r in ok])
                s[f"db_{a}"] = [float(np.percentile(x, 5)), float(np.median(x)), float(np.percentile(x, 95))]
            s["gof_pass_share"] = float(np.mean([r["gof"] >= 1e-4 for r in ok]))
            s["seconds_median"] = float(np.median([r["seconds"] for r in ok]))
        s["errors"] = sorted({r["error"] for r in rows if r["verdict"] == "ERROR"})[:3]
        m[name] = s
        print(name, json.dumps(s))
    (out / "replay.json").write_text(json.dumps(m, indent=1))


if __name__ == "__main__":
    cmd = sys.argv[1]
    out = Path(sys.argv[-1]); out.mkdir(parents=True, exist_ok=True)
    {"cost": lambda: cmd_cost(out), "enroll": lambda: cmd_enroll(out), "cell": lambda: cmd_cell(sys.argv[2], out), "summary": lambda: cmd_summary(out)}[cmd]()
