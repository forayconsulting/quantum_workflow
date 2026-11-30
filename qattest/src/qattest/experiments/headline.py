"""Headline evaluation: honest devices and reference attackers under the conditions of the paper table.

    python -m qattest.experiments.headline --profile quick --out out/quick --git-sha $(git rev-parse HEAD)

writes `results.json`, `table.md` and `manifest.json` into the output directory.

Sections (keys of results["sections"]):
  shots         FAR / FRR at 64..1024 shots per circuit for A0, A1, A2, A3, A8
  a6_budget     informed attacker A6 against its oracle budget (total shots)
  a6_stale      A6 with a fixed budget when the device has drifted since its characterisation
  a7_m          eavesdropper A7 against the number M of observed honest attestations
  drift         honest device after drift, with and without recalibration (scenario A4)
  null          hidden-physics scale lam in {0, 0.1, 0.3, 1}: at lam = 0 the device is the stock model
  misspec       honest device with physics the verifier does not model
  binding       split routers A5 / A5b at binding levels job, circuit, correlated
  other_backend A2 with a different fake backend of the same size (device under test: fake_fez)
  far_bound     measured false-accept rate against the 10^(-T/10) bound, small challenges

Profiles: `quick` (about a minute on 4 CPUs; one device, reduced challenge of 2 circuits x 6
patches, few trials: a smoke test, its rates have wide intervals) and `standard` (three devices,
two for the drift sections; the default 4 x 10 challenge; A0 only up to 256 shots; sized for at
most 20 minutes on 4 CPUs that are otherwise idle).

Definitions: a trial is one response to one challenge. FAR = accepted fraction of an attacker's
responses, FRR = 1 - accepted fraction of honest responses. Intervals are 95 % Clopper-Pearson
over trials (which treats trials of one device as independent; the cluster-bootstrap interval
next to it does not). Scores are `Evidence.min_db` in decibans.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import platform
import sys
import time
from dataclasses import asdict, dataclass, replace
from functools import partial
from pathlib import Path
from typing import Any

from .. import enroll as _enroll
from ..adversary import attackers as A
from ..adversary import metrics
from ..adversary.harness import (
    HONEST,
    UNAVAILABLE,
    UNLIMITED,
    AttackerSpec,
    Scenario,
    TrialSet,
    _clean,
    enroll_device,
    process_pool,
    run_trials,
)
from ..types import Fingerprint

SHOTS = (64, 128, 256, 512, 1024)
LAMS = (0.0, 0.1, 0.3, 1.0)
THRESHOLDS_DB = (0.0, 3.0, 5.0, 10.0, 15.0, 20.0, 30.0)
HOUR, DAY = 3600.0, 86400.0


# --- attackers by name (so that work units stay picklable) ----------------------------------------


def attacker_spec(kind: str, label: str | None = None, **params: Any) -> AttackerSpec:
    """`AttackerSpec` of a reference attacker. `kind` is one of A0, A1, A2, A2b, A3, A5, A5b,
    A6 (param `budget`: total oracle shots), A7 (param `m`), A8 (param `m`, default 8)."""
    if kind == "A0":
        return AttackerSpec(label or "A0_ideal", A.IdealSimAttacker)
    if kind == "A1":
        return AttackerSpec(label or "A1_stock", A.StockSimAttacker)
    if kind == "A2":
        name = label or "A2_other_seed"
        return AttackerSpec(name, partial(A.OtherDeviceAttacker, None, name))
    if kind == "A2b":
        name = label or "A2b_other_backend"
        return AttackerSpec(name, partial(A.OtherDeviceAttacker, params.get("backend", "auto"), name))
    if kind == "A3":
        return AttackerSpec(label or "A3_replay", A.ReplayAttacker, n_eavesdropped=1)
    if kind == "A5":
        return AttackerSpec(label or "A5_split_naive", partial(A.SplitRouterAttacker, False), respond_budget=UNLIMITED)
    if kind == "A5b":
        return AttackerSpec(label or "A5b_split_informed", partial(A.SplitRouterAttacker, True), respond_budget=UNLIMITED)
    if kind == "A6":
        budget = int(params["budget"])
        return AttackerSpec(label or f"A6_B{budget}", A.InformedAttacker, oracle_budget=budget)
    if kind == "A7":
        m = int(params["m"])
        return AttackerSpec(label or f"A7_M{m}", A.EavesdropFitAttacker, n_eavesdropped=m)
    if kind == "A8":
        return AttackerSpec(label or "A8_nearest_replay", A.NearestReplayAttacker, n_eavesdropped=int(params.get("m", 8)))
    raise ValueError(f"unknown attacker kind {kind!r}")


@dataclass(frozen=True)
class Cell:
    """One condition of one section: a scenario, its attackers and the size of the design."""

    section: str
    key: dict[str, Any]
    scenario: Scenario
    attackers: tuple[tuple[str, str | None, tuple[tuple[str, Any], ...]], ...] = ()  # (kind, label, params)
    n_devices: int = 1
    n_challenges: int = 1
    n_resamples: int = 1

    def specs(self) -> list[AttackerSpec]:
        return [attacker_spec(kind, label, **dict(params)) for kind, label, params in self.attackers]


def _att(kind: str, label: str | None = None, **params: Any) -> tuple:
    return (kind, label, tuple(sorted(params.items())))


@dataclass(frozen=True)
class Profile:
    name: str
    n_devices: int
    n_challenges: int
    n_resamples: int
    n_circuits: int
    max_patches: int
    shots: tuple[int, ...]
    ref_shots: int  # shots of every section other than "shots"
    a6_budgets: tuple[int, ...]
    a6_stale_budget: int
    a6_stale_ages: tuple[float, ...]
    a7_m: tuple[int, ...]
    drift_ages: tuple[float, ...]
    drift_sims: int
    lams: tuple[float, ...]
    binding_levels: tuple[str, ...]
    other_backend: str | None
    far_design: tuple[int, int, int, int]  # devices, challenges, resamples, A2 instances
    drift_devices: int = 1  # devices of the drift and a6_stale sections (their evidence is the slowest)
    a0_max_shots: int = 1024  # A0 is left out above this (its evaluation is about 5x slower than the others)
    far_shots: int = 16


PROFILES = {
    "quick": Profile(
        name="quick",
        n_devices=1,
        n_challenges=2,
        n_resamples=1,
        n_circuits=2,
        max_patches=6,
        shots=(64, 256),
        ref_shots=256,
        a6_budgets=(1_000, 16_000),
        a6_stale_budget=16_000,
        a6_stale_ages=(DAY,),
        a7_m=(4, 32),
        drift_ages=(0.0, DAY),
        drift_sims=2,
        lams=(0.0, 1.0),
        binding_levels=("job", "correlated"),
        other_backend=None,
        far_design=(1, 10, 4, 2),
    ),
    "standard": Profile(
        name="standard",
        n_devices=3,
        n_challenges=2,
        n_resamples=2,
        n_circuits=4,
        max_patches=10,
        shots=SHOTS,
        ref_shots=512,
        a6_budgets=(1_000, 4_000, 16_000, 64_000, 256_000),
        a6_stale_budget=64_000,
        a6_stale_ages=(DAY, 7 * DAY),
        a7_m=(1, 4, 16, 64),
        drift_ages=(0.0, 6 * HOUR, DAY, 7 * DAY),
        drift_sims=2,
        lams=LAMS,
        binding_levels=("job", "circuit", "correlated"),
        other_backend="fake_fez",
        far_design=(3, 30, 8, 6),
        drift_devices=2,
        a0_max_shots=256,
    ),
}


def build_cells(profile: Profile) -> list[Cell]:
    """Every cell of a profile."""
    p = profile
    base = Scenario(shots=p.ref_shots, n_circuits=p.n_circuits, max_patches=p.max_patches)
    size = {"n_devices": p.n_devices, "n_challenges": p.n_challenges, "n_resamples": p.n_resamples}
    cells: list[Cell] = []
    slow = {**size, "n_devices": min(p.drift_devices, p.n_devices)}
    basic = (_att("A0"), _att("A1"), _att("A2"), _att("A3"), _att("A8"))
    for s in p.shots:
        who = basic if s <= p.a0_max_shots else basic[1:]
        cells.append(Cell("shots", {"shots": s}, replace(base, shots=s), who, **size))
    cells.append(
        Cell("a6_budget", {"shots": p.ref_shots}, base, tuple(_att("A6", budget=b) for b in p.a6_budgets), **size)
    )
    for age in p.a6_stale_ages:
        cells.append(
            Cell(
                "a6_stale",
                {"age_s": age, "budget": p.a6_stale_budget},
                replace(base, age_s=age),
                (_att("A6", budget=p.a6_stale_budget),),
                **slow,
            )
        )
    cells.append(Cell("a7_m", {"shots": p.ref_shots}, base, tuple(_att("A7", m=m) for m in p.a7_m), **size))
    for recal in (False, True):
        for age in p.drift_ages:
            sc = replace(base, age_s=age, recalibrate=recal, expected_db_sims=p.drift_sims)
            cells.append(Cell("drift", {"age_s": age, "recalibrate": recal}, sc, (), **slow))
    for lam in p.lams:
        cells.append(Cell("null", {"lam": lam}, replace(base, lam=lam), (_att("A1"),), **size))
    cells.append(Cell("misspec", {"misspec": True}, replace(base, misspec=True), (_att("A1"),), **size))
    for level in p.binding_levels:
        cells.append(Cell("binding", {"level": level}, replace(base, binding=level), (_att("A5"), _att("A5b")), **size))
    if p.other_backend:
        sc = replace(base, backend=p.other_backend)
        cells.append(
            Cell("other_backend", {"backend": p.other_backend}, sc, (_att("A2"), _att("A2b")),
                 **{**size, "n_devices": min(2, p.n_devices)})
        )
    d, c, r, k = p.far_design
    tiny = replace(base, shots=p.far_shots, n_circuits=1, max_patches=1)
    far_attackers = (_att("A1"),) + tuple(_att("A2", f"A2_other_seed_{i}") for i in range(k))
    cells.append(Cell("far_bound", {"shots": p.far_shots, "probes": 1}, tiny, far_attackers, d, c, r))
    return cells


# --- work units ----------------------------------------------------------------------------------


def _enroll_unit(args: tuple) -> tuple:
    scenario, index, seed = args
    start = time.monotonic()
    try:
        fp = enroll_device(scenario, index, seed)
        return (scenario.enroll_key(), index, fp.model_dump(mode="json"), "", time.monotonic() - start)
    except _enroll.EnrollmentError as exc:
        return (scenario.enroll_key(), index, None, f"EnrollmentError: {exc}"[:300], time.monotonic() - start)


def _trial_unit(args: tuple) -> dict[str, Any]:
    cell_index, cell, index, seed, fp_json = args
    fp = Fingerprint.model_validate(fp_json)
    start = time.monotonic()
    trials = run_trials(
        cell.scenario,
        cell.specs(),
        n_challenges=cell.n_challenges,
        n_resamples=cell.n_resamples,
        seed=seed,
        fingerprints={index: fp},
        device_indices=[index],
    )
    return {
        "cell": cell_index,
        "device": index,
        "records": [asdict(r) for r in trials.records],
        "devices": trials.devices,
        "attacker_notes": trials.attacker_notes,
        "seconds": time.monotonic() - start,
    }


def _cost(cell: Cell) -> float:
    """Rough relative cost of one device of a cell (longest units are started first)."""
    sc = cell.scenario
    responders = 1 + len(cell.attackers) + (4 if any(a[0] == "A0" for a in cell.attackers) else 0)
    per = sc.shots * sc.n_circuits * sc.max_patches * (1 + sc.expected_db_sims)
    return responders * cell.n_challenges * cell.n_resamples * per


def _summarise(cell: Cell, units: list[dict[str, Any]], failed: dict[int, str]) -> dict[str, Any]:
    from ..adversary.harness import TrialRecord

    records = [TrialRecord(**r) for u in units for r in u["records"]]
    trials = TrialSet(scenario=cell.scenario, records=records)
    summary = trials.summary()
    for name, row in summary.items():
        rows = [r for r in trials.select(name) if r.verdict != UNAVAILABLE]
        row["accept_cluster"] = metrics.cluster_bootstrap(
            [float(r.accepted) for r in rows], [r.device for r in rows], [r.challenge for r in rows], n_boot=500
        )
        if cell.section == "far_bound":
            alt = "public" if name.startswith("A1") else "population"
            row["alt"] = alt
            row["alt_db"] = [round(r.identity_db.get(alt, math.nan), 3) for r in rows]
        if cell.section == "drift":
            row["expected_db"] = metrics.summary([r.expected_db for r in rows])
            row["stale_flagged"] = metrics.rate(sum(r.stale for r in rows), len(rows))
    notes: dict[str, Any] = {}
    for u in units:
        for a, per in u["attacker_notes"].items():
            notes.setdefault(a, {}).update({str(k): v for k, v in per.items()})
    return {
        "section": cell.section,
        "key": cell.key,
        "scenario": asdict(cell.scenario),
        "design": {
            "devices": cell.n_devices,
            "devices_run": len(units),
            "challenges": cell.n_challenges,
            "resamples": cell.n_resamples,
        },
        "enrollment_failed": {str(k): v for k, v in failed.items()},
        "responders": summary,
        "devices": {str(u["device"]): next(iter(u["devices"].values())) for u in units},
        "attacker_notes": notes,
        "cpu_seconds": float(sum(u["seconds"] for u in units)),
    }


def _far_bound(cells: list[dict[str, Any]]) -> dict[str, Any]:
    """Measured FAR against the Markov bound, from the far_bound cells.

    For each attacker family the score is the evidence against the alternative that models it
    (A1: "public", A2: "population"); `min_db` can only be lower. A2 instances are pooled.
    """
    out: dict[str, Any] = {}
    for cell in cells:
        pooled: dict[str, list[float]] = {}
        pooled_min: dict[str, list[float]] = {}
        for name, row in cell["responders"].items():
            if name == HONEST:
                continue
            fam = "A1_stock" if name.startswith("A1") else "A2_other_seed"
            pooled.setdefault(fam, []).extend(row["alt_db"])
            pooled_min.setdefault(fam, []).extend(math.nan if s is None else s for s in row["scores_db"])
        for fam, scores in pooled.items():
            out[fam] = {
                "alternative": "public" if fam.startswith("A1") else "population",
                "n": len(scores),
                "vs_alternative": metrics.far_vs_threshold(scores, THRESHOLDS_DB),
                "min_db": metrics.far_vs_threshold(pooled_min[fam], THRESHOLDS_DB),
                "score_summary": metrics.summary(scores),
            }
        honest = cell["responders"].get(HONEST)
        if honest:
            out["honest_min_db"] = honest["min_db"]
    return out


def _roc(sections: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """ROC per shots value: honest scores against the pooled scores of all attackers of that cell."""
    out = []
    for cell in sections.get("shots", []):
        honest = [math.nan if s is None else s for s in cell["responders"].get(HONEST, {}).get("scores_db", [])]
        pooled: list[float] = []
        for name, row in cell["responders"].items():
            if name != HONEST:
                pooled.extend(math.nan if s is None else s for s in row["scores_db"])
        curve = metrics.roc_curve(honest, pooled)
        gap = (
            min((s for s in honest if not math.isnan(s)), default=math.nan)
            - max((s for s in pooled if not math.isnan(s)), default=math.nan)
        )
        out.append({"shots": cell["key"]["shots"], "n_honest": len(honest), "n_attacker": len(pooled),
                    "auc": curve["auc"], "separation_db": gap, "curve": curve})
    return out


def _versions() -> dict[str, str]:
    from importlib import metadata

    out = {"python": sys.version.split()[0]}
    for pkg in ("qattest", "qiskit", "qiskit-aer", "qiskit-ibm-runtime", "numpy", "scipy", "pydantic", "matplotlib"):
        try:
            out[pkg] = metadata.version(pkg)
        except metadata.PackageNotFoundError:
            out[pkg] = "not installed"
    return out


def run_headline(
    profile: str = "quick",
    out_dir: str | os.PathLike = "qattest_headline",
    *,
    seed: int = 0,
    git_sha: str = "unknown",
    workers: int | None = None,
    sections: tuple[str, ...] | None = None,
    progress: bool = False,
) -> dict[str, Any]:
    """Run a profile and write results.json, table.md and manifest.json into `out_dir`.

    Args:
        profile: "quick" or "standard".
        seed: master seed (devices, challenges, shot noise, attackers). Hidden device seeds are
            derived from it without a secret: the reference attackers are trusted not to look.
        git_sha: recorded in the manifest (this function runs no git command).
        workers: worker processes (default: min(4, CPU count)).
        sections: run only these sections (default: all).
        progress: print one line per finished work unit to stderr.

    Returns the results dict (the content of results.json).
    """
    prof = PROFILES[profile]
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    workers = int(workers or min(4, os.cpu_count() or 1))
    cells = [c for c in build_cells(prof) if sections is None or c.section in sections]
    started = time.time()
    clock = time.monotonic()

    enroll_jobs: dict[tuple, tuple] = {}
    for cell in cells:
        for i in range(cell.n_devices):
            enroll_jobs.setdefault((cell.scenario.enroll_key(), i), (cell.scenario, i, seed))
    fingerprints: dict[tuple, Any] = {}
    enroll_errors: dict[tuple, str] = {}
    unit_results: list[dict[str, Any]] = []
    with process_pool(workers) as pool:
        for key, index, fp_json, error, _ in pool.map(_enroll_unit, list(enroll_jobs.values())):
            if fp_json is None:
                enroll_errors[(key, index)] = error
            else:
                fingerprints[(key, index)] = fp_json
        enroll_seconds = time.monotonic() - clock
        jobs = []
        for ci, cell in enumerate(cells):
            for i in range(cell.n_devices):
                fp_json = fingerprints.get((cell.scenario.enroll_key(), i))
                if fp_json is not None:
                    jobs.append((ci, cell, i, seed, fp_json))
        jobs.sort(key=lambda j: -_cost(j[1]))
        futures = [pool.submit(_trial_unit, job) for job in jobs]
        for done, fut in enumerate(futures, 1):
            unit = fut.result()
            unit_results.append(unit)
            if progress:
                cell = cells[unit["cell"]]
                print(
                    f"[{time.monotonic() - clock:6.0f} s] {done}/{len(jobs)} {cell.section} {cell.key} "
                    f"device {unit['device']}: {unit['seconds']:.0f} s",
                    file=sys.stderr,
                    flush=True,
                )

    by_section: dict[str, list[dict[str, Any]]] = {}
    for ci, cell in enumerate(cells):
        units = sorted((u for u in unit_results if u["cell"] == ci), key=lambda u: u["device"])
        failed = {
            i: enroll_errors[(cell.scenario.enroll_key(), i)]
            for i in range(cell.n_devices)
            if (cell.scenario.enroll_key(), i) in enroll_errors
        }
        by_section.setdefault(cell.section, []).append(_summarise(cell, units, failed))

    results: dict[str, Any] = {
        "schema": "qattest.headline/1",
        "profile": profile,
        "seed": seed,
        "accept_db": Scenario().accept_db,
        "reject_db": Scenario().reject_db,
        "sections": by_section,
        "far_bound": _far_bound(by_section.get("far_bound", [])),
        "roc": _roc(by_section),
        "wall_seconds": time.monotonic() - clock,
        "enroll_wall_seconds": enroll_seconds,
    }
    results = _clean(results)
    manifest = {
        "schema": "qattest.headline.manifest/1",
        "profile": asdict(prof),
        "seed": seed,
        "seed_derivation": "sha256 of 'qattest-harness...|seed|labels' (see adversary/harness.py); no secret",
        "git_sha": git_sha,
        "versions": _versions(),
        "platform": platform.platform(),
        "cpu_count": os.cpu_count(),
        "workers": workers,
        "started_unix": started,
        "wall_seconds": results["wall_seconds"],
        "cpu_seconds_trials": float(sum(u["seconds"] for u in unit_results)),
        "cells": len(cells),
        "units": len(unit_results),
        "sections": sorted(by_section),
        "enrollment_errors": {f"{k[0]}#{k[1]}": v for k, v in enroll_errors.items()},
        "argv": list(sys.argv),
    }
    (out / "results.json").write_text(json.dumps(results, indent=1, sort_keys=True))
    (out / "manifest.json").write_text(json.dumps(_clean(manifest), indent=1, sort_keys=True))
    (out / "table.md").write_text(render_table(results))
    return results


# --- table ---------------------------------------------------------------------------------------


def _pct(row: dict[str, Any] | None) -> str:
    if not row or not row.get("n"):
        return "n/a"
    return f"{row['k']}/{row['n']} ({100 * row['lo']:.0f}-{100 * row['hi']:.0f}%)"


def _db(x: Any) -> str:
    return "n/a" if x is None else f"{x:.0f}"


def _age(seconds: float) -> str:
    if seconds == 0:
        return "0"
    return f"{seconds / HOUR:g} h" if seconds < DAY else f"{seconds / DAY:g} d"


def _frr(row: dict[str, Any]) -> str:
    a = row["accept"]
    if not a.get("n"):
        return "n/a"
    lo, hi = metrics.clopper_pearson(a["n"] - a["k"], a["n"])
    return f"{a['n'] - a['k']}/{a['n']} ({100 * lo:.0f}-{100 * hi:.0f}%)"


def render_table(results: dict[str, Any]) -> str:
    """Markdown tables of a results dict. Rates are "count/trials (95 % Clopper-Pearson range)"."""
    sec = results["sections"]
    lines = [
        f"# qattest headline results (profile `{results['profile']}`, seed {results['seed']})",
        "",
        "Simulated devices only. Rates are count/trials with the 95 % Clopper-Pearson range over trials;",
        "trials of one device are not independent, so with few devices the ranges are optimistic.",
        (
            f"Accept threshold {results['accept_db']:g} dB, reject threshold {results['reject_db']:g} dB. "
            "dB values are medians of `min_db`."
        ),
        "",
    ]

    def responders(cells: list[dict[str, Any]]) -> list[str]:
        return list(dict.fromkeys(n for c in cells for n in c["responders"] if n != HONEST))

    if sec.get("shots"):
        names = responders(sec["shots"])
        lines += ["## FRR and FAR against shots per circuit", "",
                  "| shots | FRR honest | honest dB | " + " | ".join(f"FAR {n}" for n in names) + " |",
                  "|---|---|---|" + "---|" * len(names)]
        for c in sec["shots"]:
            r = c["responders"]
            h = r.get(HONEST)
            cols = [_pct(r[n]["accept"]) if n in r else "n/a" for n in names]
            lines.append(
                f"| {c['key']['shots']} | {_frr(h) if h else 'n/a'} | {_db(h['min_db']['median']) if h else 'n/a'} | "
                + " | ".join(cols) + " |"
            )
        lines += ["", "| shots | " + " | ".join(f"{n} dB" for n in names) + " | ROC AUC | separation dB |",
                  "|---|" + "---|" * (len(names) + 2)]
        roc = {r["shots"]: r for r in results.get("roc", [])}
        for c in sec["shots"]:
            r = c["responders"]
            rr = roc.get(c["key"]["shots"], {})
            lines.append(
                f"| {c['key']['shots']} | " + " | ".join(_db(r[n]["min_db"]["median"]) if n in r else "n/a" for n in names)
                + f" | {rr.get('auc', float('nan')) if rr.get('auc') is not None else float('nan'):.3f} | {_db(rr.get('separation_db'))} |"
            )
        lines.append("")
        if any(n not in c["responders"] for c in sec["shots"] for n in names):
            lines += [("n/a: this attacker was not run at this shot count in this profile "
                       "(see `a0_max_shots` in the manifest); it is not a measured rate of zero."), ""]

    def simple(title: str, key: str, label: str, fmt, note: str = "") -> None:
        cells = sec.get(key)
        if not cells:
            return
        lines.extend([f"## {title}", "", f"| {label} | responder | accepted | verdicts | median dB |", "|---|---|---|---|---|"])
        for c in cells:
            if c["enrollment_failed"] and not c["responders"]:
                lines.append(f"| {fmt(c)} | (enrollment failed) | n/a | {next(iter(c['enrollment_failed'].values()))[:60]} | n/a |")
            for name, row in c["responders"].items():
                verdicts = ", ".join(f"{k} {v}" for k, v in sorted(row["verdicts"].items()))
                lines.append(f"| {fmt(c)} | {name} | {_pct(row['accept'])} | {verdicts} | {_db(row['min_db']['median'])} |")
        lines.append("")
        if note:
            lines.extend([note, ""])

    simple("Informed attacker A6 against oracle budget (total shots)", "a6_budget", "shots/circuit", lambda c: c["key"]["shots"])
    simple("A6 with a stale characterisation", "a6_stale", "device drift since characterisation", lambda c: _age(c["key"]["age_s"]))
    simple("Eavesdropper A7 against observed attestations M", "a7_m", "shots/circuit", lambda c: c["key"]["shots"])

    if sec.get("drift"):
        lines += ["## Honest device after drift (A4)", "",
                  "| age | recalibrated | accept | inconclusive | stale | reject | median dB | expected dB |",
                  "|---|---|---|---|---|---|---|---|"]
        for c in sec["drift"]:
            h = c["responders"].get(HONEST)
            if not h:
                continue
            n = max(1, h["accept"]["n"])
            v = h["verdicts"]
            frac = [f"{v.get(k, 0)}/{n}" for k in ("ACCEPT", "INCONCLUSIVE", "STALE", "REJECT")]
            lines.append(
                f"| {_age(c['key']['age_s'])} | {'yes' if c['key']['recalibrate'] else 'no'} | " + " | ".join(frac)
                + f" | {_db(h['min_db']['median'])} | {_db(h['expected_db']['median'])} |"
            )
        lines += ["",
                  ("A response to a challenge that was flagged stale when it was issued gets the verdict STALE "
                   "whenever it is not accepted, also when its evidence is below the reject threshold "
                   "(`evidence.decide`). In cells with stale challenges the reject column is therefore 0 by "
                   "construction; the median dB column shows the evidence."), ""]

    simple("Null control: hidden-physics scale lam (lam = 0 is the stock model)", "null", "lam", lambda c: c["key"]["lam"],
           note="At lam = 0 the honest device and A1 sample the same outcome distribution, so differences "
                "between their two rows (median dB, single verdicts) are sampling noise of these few trials.")
    simple("Misspecified device (physics the verifier does not model)", "misspec", "misspec", lambda c: "yes")
    simple("Other backend of the same size", "other_backend", "device under test", lambda c: c["key"]["backend"])

    if sec.get("binding"):
        lines += ["## Split routers per binding level", "",
                  ("Accepted = identity verdict ACCEPT (binding evidence does not enter the verdict). "
                   "\"binding supported\" = binding_db >= 10 dB (level correlated only)."), "",
                  "| level | responder | accepted | median dB | median binding dB | binding supported | real-device shots/response |",
                  "|---|---|---|---|---|---|---|"]
        for c in sec["binding"]:
            for name, row in c["responders"].items():
                b = row.get("binding_db")
                lines.append(
                    f"| {c['key']['level']} | {name} | {_pct(row['accept'])} | {_db(row['min_db']['median'])} | "
                    f"{'n/a' if not b else format(b['median'], '.1f')} | {_pct(row.get('binding_supported'))} | "
                    f"{row['oracle_shots_per_response']:.0f} |"
                )
        lines.append("")

    fb = results.get("far_bound") or {}
    fams = [k for k in fb if k != "honest_min_db"]
    if fams:
        cell = sec["far_bound"][0]
        lines += ["## Measured false-accept rate against the bound 10^(-T/10)", "",
                  (f"Small challenges ({cell['key']['probes']} probe, {cell['key']['shots']} shots) so that Bayes factors "
                   "near the thresholds occur at all. Score: evidence against the alternative that models the attacker."), "",
                  "| threshold T (dB) | bound | " + " | ".join(f"{f} vs {fb[f]['alternative']}" for f in fams) + " |",
                  "|---|---|" + "---|" * len(fams)]
        for i, t in enumerate(THRESHOLDS_DB):
            cols = []
            for f in fams:
                row = fb[f]["vs_alternative"][i]
                cols.append(_pct(row) + (" EXCEEDS" if row["exceeds_bound"] else ""))
            lines.append(f"| {t:g} | {metrics.markov_bound(t):.3g} | " + " | ".join(cols) + " |")
        lines.append("")
    lines.append(f"Wall time {results['wall_seconds']:.0f} s.")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--profile", choices=sorted(PROFILES), default="quick")
    parser.add_argument("--out", default="qattest_headline")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--git-sha", default="unknown")
    parser.add_argument("--workers", type=int, default=None)
    parser.add_argument("--sections", default=None, help="comma-separated subset of sections")
    parser.add_argument("--figures", action="store_true", help="also write the figures")
    args = parser.parse_args(argv)
    sections = tuple(args.sections.split(",")) if args.sections else None
    results = run_headline(args.profile, args.out, seed=args.seed, git_sha=args.git_sha, workers=args.workers, sections=sections,
                           progress=True)
    print(render_table(results))
    if args.figures:
        from .figures import make_figures

        for path in make_figures(Path(args.out) / "results.json", args.out):
            print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
