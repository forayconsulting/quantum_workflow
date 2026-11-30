"""`qattest` command line: the MCP tools as subcommands, plus local evaluation commands.

    qattest devices [--ibm]
    qattest cost (BACKEND [--profile quick] | --enrollment-id ID) [--shots N]
    qattest enroll BACKEND [--profile quick] [--shots 1024] [--confirm]
    qattest enrollments [--backend NAME]
    qattest challenge ENROLLMENT_ID [--binding none] [--payload-qasm3 FILE | --payload-qpy FILE] [--shots 512]
    qattest submit CHALLENGE_ID [--confirm] [--answer-with SIM_DEVICE]
    qattest status (--challenge-id ID | --job-id ID)
    qattest verify CHALLENGE_ID [--job-id ID | --counts FILE]
    qattest cert verify FILE [--trusted-pubkey HEX] [--transcript FILE] [--fingerprint FILE]
    qattest pubkey
    qattest suite [--profile quick] [--time-budget 60] [--progress-file FILE]
    qattest redteam score MODULE.py [--backend sim:fake_torino#0] [--challenges 3] ...
    qattest probe score MODULE.py [--backend sim:fake_torino#0] [--patches 6] ...

Every command prints one JSON document on stdout; diagnostics go to stderr. `--home DIR` (before
the subcommand) selects the qattest home, otherwise `QATTEST_HOME` or `~/.qattest`.

`enroll` and `cost` take the backend the same way: as the positional BACKEND or as
`--backend BACKEND`. Backend names are described by `BACKEND_HELP`.

Exit codes (`EXIT_CODES_HELP`): 0 success; 2 error (one plain sentence on stderr); 3 the answer
is negative (`verify`: verdict other than ACCEPT, or an evaluation run made with
`submit --answer-with`; `cert verify`: the certificate is not authentic); 4 not finished yet
(`verify` or `enroll` waiting for a hardware job); 5 the optional adversary package is not
installed (`suite`); 6 `cert verify`: the certificate is authentic but its verdict is not ACCEPT
(or it certifies an evaluation run).

Hardware: commands that would spend IBM QPU time print the plan and submit nothing unless
`--confirm` is given; `--confirm` has no effect on simulated devices, where nothing is billed.
The plan of `enroll` and `cost` for an IBM backend is computed from the backend's timing, which
is read from IBM, so it needs an IBM account although it spends no QPU time. No command takes a
token: credentials come from the account saved with `QiskitRuntimeService.save_account` or from
`QISKIT_IBM_TOKEN` / `QISKIT_IBM_INSTANCE`.

`redteam score` and `probe score` run the Python file named on the command line (`redteam score`
in a separate process when `qattest.adversary` is installed, otherwise in this one). That is why
they exist only here and not as MCP tools. They work on simulated devices and never touch the
enrollments in `--home`. An attacker file defines `make_attacker()`, a class `Attacker` or an
object `ATTACKER` with `prepare(ctx)` and `respond(circuits, shots)` (`interfaces.Attacker`); a
probe file defines `FAMILY` or `make_family()` (`interfaces.ProbeFamily`).
"""
from __future__ import annotations

import argparse
import dataclasses
import importlib.util
import inspect
import json
import math
import os
import statistics
import sys
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pydantic import BaseModel

EXIT_OK = 0
EXIT_ERROR = 2
EXIT_NEGATIVE = 3
EXIT_PENDING = 4
EXIT_UNAVAILABLE = 5
EXIT_NOT_ACCEPTED = 6

EXIT_CODES_HELP = """\
exit codes:
  0  success. `verify`: verdict ACCEPT. `cert verify`: certificate authentic and verdict ACCEPT.
  2  error; one sentence on stderr, nothing on stdout.
  3  negative answer. `verify`: verdict REJECT, INCONCLUSIVE or STALE, or an evaluation run
     (`submit --answer-with`). `cert verify`: the certificate is NOT authentic (a check failed,
     or there is no trusted key to check the signer against).
  4  not finished: `enroll` or `verify` is waiting for an IBM job; run the command again later.
  5  `suite`: the optional adversary package is not installed.
  6  `cert verify`: the certificate is authentic, but its verdict is not ACCEPT (or it certifies
     an evaluation run). The file is genuine; the device was not accepted.
"""

BACKEND_HELP = (
    "device name. Simulated devices (software; nothing is billed): sim:<fake_backend>#<seed> is a device with "
    "hidden parameters, where <seed> is any integer and each seed is a different device (sim:fake_torino#0, "
    "sim:fake_torino#1, ...); stock:<fake_backend> is the public noise model only; ideal:<fake_backend> is "
    "noiseless. <fake_backend> is a qiskit-ibm-runtime fake backend such as fake_torino, fake_fez or "
    "fake_sherbrooke. Any other name is an IBM Quantum backend, for example ibm_torino: it needs an IBM account "
    "and spends QPU time. Quote names that contain # in a shell."
)
CONFIRM_HELP = (
    "IBM backends only: really submit and spend QPU time (without it the plan is printed and nothing is "
    "submitted). Not needed for simulated devices and ignored there: they run at once and nothing is billed."
)

MODEL_ERROR_TARGET = 2e-3  # docs/PROTOCOL.md section 4: forward model within 2e-3 of the truth device
PSEUDO_SHOTS = 10**9  # exact probabilities are handed to `ProbeFamily.reduce` as counts of this many shots


# ------------------------------------------------------------------------------------------------
# Loading user modules (CLI only)
# ------------------------------------------------------------------------------------------------


def load_module(path: str):
    """Import the Python file at `path` under a private module name and return the module."""
    file = Path(path).expanduser().resolve()
    if not file.is_file() or file.suffix != ".py":
        raise ValueError(f"{path!r} is not a Python file")
    name = f"qattest_user_{file.stem}"
    spec = importlib.util.spec_from_file_location(name, file)
    if spec is None or spec.loader is None:
        raise ValueError(f"cannot import {path!r}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def find_object(module, protocol: type, names: Sequence[str], factories: Sequence[str]):
    """The object of `module` that implements `protocol`.

    Looked up in this order: a module attribute from `names`; the result of a function from
    `factories` called without arguments; an instance of a class defined in the module (built
    without arguments) that implements the protocol. Raises ValueError if there is none.
    """
    for name in names:
        obj = getattr(module, name, None)
        if obj is not None and not inspect.isclass(obj) and isinstance(obj, protocol):
            return obj
    for name in factories:
        fn = getattr(module, name, None)
        if callable(fn):
            obj = fn()
            if isinstance(obj, protocol):
                return obj
    for obj in vars(module).values():
        if inspect.isclass(obj) and obj.__module__ == module.__name__:
            try:
                instance = obj()
            except TypeError:
                continue
            if isinstance(instance, protocol):
                return instance
    raise ValueError(
        f"{module.__file__} defines no {protocol.__name__}: expected an attribute {' / '.join(names)}, "
        f"a function {' / '.join(factories)}(), or a class with the {protocol.__name__} methods and a "
        "no-argument constructor"
    )


# ------------------------------------------------------------------------------------------------
# redteam score
# ------------------------------------------------------------------------------------------------


def score_attacker(
    module_path: str,
    *,
    backend: str = "sim:fake_torino#0",
    challenges: int = 3,
    shots: int = 512,
    oracle_shots: int = 0,
    eavesdrop: int = 0,
    seed: int = 0,
) -> dict[str, Any]:
    """Run the `Attacker` defined in `module_path` against a freshly enrolled simulated device.

    Setup: a scratch home, `backend` enrolled with the "quick" profile. The attacker gets an
    `interfaces.AttackContext` with the public calibration, optionally a metered oracle on the
    real device (`oracle_shots` shots in total) and `eavesdrop` honest attestation transcripts
    (circuits and results). It then answers `challenges` fresh challenges; each answer is recorded
    as coming from the enrolled backend and judged by `Verifier.verify`.

    Returned figures: per challenge the verdict and `min_db` of the attacker's answer and, for
    reference, of an honest answer to the same challenge; `accepted` / `accept_rate`; `best_min_db`.
    With a handful of challenges `accept_rate` is a coarse number, not a false-accept probability.

    Not isolated: the attacker runs in this process, so it can reach the provider (through the
    oracle closure, `sys.argv` or the interpreter's objects) and with it the device's hidden
    parameters. The public calibration it is handed carries only the fake backend name, not the
    hidden seed, but that removes only the most direct leak. A score from this engine is not
    meaningful against an adversarial module; use the harness engine for that.
    """
    from .interfaces import AttackContext, Attacker
    from .protocol import ProtocolError, Verifier
    from .providers.sim import SimProvider
    from .registry import RegistryError
    from .types import CircuitResult, Transcript

    if challenges < 1 or shots < 1 or oracle_shots < 0 or eavesdrop < 0:
        raise ValueError("challenges and shots must be >= 1; oracle_shots and eavesdrop must be >= 0")
    if not backend.startswith("sim:"):
        raise ValueError("redteam score runs against a simulated hidden-truth device (sim:<fake_backend>#<seed>)")
    attacker = find_object(load_module(module_path), Attacker, ("ATTACKER", "attacker"), ("make_attacker", "build_attacker"))

    with tempfile.TemporaryDirectory(prefix="qattest-redteam-") as home:
        sim = SimProvider(seed=seed)
        verifier = Verifier(home, expected_db_sims=0)
        started = time.monotonic()
        fp = verifier.enroll(sim, backend, "quick", attestability_sims=0)
        # The canonical name (`sim:<fake>#<seed>...`) names the hidden seed: hand the attacker the
        # fake backend name only, as the harness does.
        fake_name = backend.split(":", 1)[-1].split("#", 1)[0].split("?", 1)[0]
        public = sim.public_calibration(backend).model_copy(update={"backend": fake_name})
        used = {"shots": 0}

        def oracle(circuits: Sequence[Any], n: int) -> list[CircuitResult]:
            cost = len(circuits) * int(n)
            if used["shots"] + cost > oracle_shots:
                raise RuntimeError(f"oracle shot budget exhausted ({used['shots']} of {oracle_shots} used, {cost} asked)")
            used["shots"] += cost
            return sim.result(sim.submit(backend, list(circuits), int(n)).job_id)

        def transcript(challenge, job_id: str, results) -> Transcript:
            return Transcript(
                challenge_id=challenge.challenge_id,
                job_id=job_id,
                backend_reported=challenge.backend,
                received_at=time.time(),
                results=list(results),
                job_metadata={"provider": "simulated"},
            )

        overheard = []
        for _ in range(eavesdrop):
            challenge, circuits = verifier.create_challenge(fp.enrollment_id, shots=shots)
            job = verifier.submit(sim, challenge, circuits)
            verifier.verify(challenge.challenge_id, provider=sim, job_id=job.job_id)
            overheard.append((list(circuits), sim.result(job.job_id)))

        ctx = AttackContext(
            public=public,
            oracle=oracle if oracle_shots > 0 else None,
            oracle_shot_budget=oracle_shots,
            eavesdropped=overheard,
            seed=seed,
        )
        attacker.prepare(ctx)

        outcomes = []
        for i in range(challenges):
            challenge, circuits = verifier.create_challenge(fp.enrollment_id, shots=shots)
            honest = sim.result(sim.submit(backend, circuits, challenge.shots).job_id)
            reference = verifier.assess(challenge, transcript(challenge, f"honest-{i}", honest))
            row: dict[str, Any] = {
                "challenge": i,
                "honest_verdict": reference.verdict.value,
                "honest_min_db": reference.evidence.min_db,
            }
            t0 = time.monotonic()
            try:
                answer = [CircuitResult.model_validate(r, from_attributes=True) for r in attacker.respond(list(circuits), challenge.shots)]
            except Exception as exc:  # noqa: BLE001 - the attacker's own failure
                row.update(outcome="ATTACKER_ERROR", detail=f"{type(exc).__name__}: {exc}")
                outcomes.append(row)
                continue
            row["respond_seconds"] = time.monotonic() - t0
            try:
                cert = verifier.verify(challenge.challenge_id, transcript(challenge, f"attack-{i}", answer))
            except (ProtocolError, RegistryError) as exc:
                row.update(outcome="REFUSED", detail=f"{type(exc).__name__}: {exc}")
            else:
                ev = cert.body.evidence
                row.update(
                    outcome=cert.body.verdict.value,
                    min_db=ev.min_db,
                    identity_db=dict(ev.identity_db),
                    gof_pvalue=ev.gof_pvalue,
                )
            outcomes.append(row)

        accepted = sum(1 for r in outcomes if r["outcome"] == "ACCEPT")
        scored = [r["min_db"] for r in outcomes if "min_db" in r]
        return {
            "kind": "redteam_score",
            "attacker": str(getattr(attacker, "name", type(attacker).__name__)),
            "module": str(Path(module_path).resolve()),
            "backend": backend,
            "enrollment_patches": len(fp.patches),
            "shots": shots,
            "challenges": challenges,
            "eavesdropped_transcripts": eavesdrop,
            "oracle_shot_budget": oracle_shots,
            "oracle_shots_used": used["shots"],
            "accepted": accepted,
            "accept_rate": accepted / challenges,
            "best_min_db": max(scored) if scored else None,
            "honest_min_db_median": statistics.median(r["honest_min_db"] for r in outcomes),
            "accept_db": verifier.accept_db,
            "outcomes": outcomes,
            "elapsed_s": time.monotonic() - started,
            "notes": [
                "Simulated device and scratch home; nothing here concerns physical hardware.",
                f"accept_rate is {accepted} of {challenges} challenges: a coarse figure, not a false-accept probability.",
                "The attacker's answers were recorded as coming from the enrolled backend.",
                (
                    "Builtin engine: the attacker ran in this process without isolation and could reach the "
                    "device's hidden parameters; the score is not meaningful against an adversarial module."
                ),
            ],
            "isolated": False,
        }


def score_attacker_with_harness(
    module_path: str,
    *,
    backend: str = "sim:fake_torino#0",
    challenges: int = 3,
    shots: int = 512,
    oracle_shots: int = 0,
    eavesdrop: int = 0,
    seed: int = 0,
) -> dict[str, Any]:
    """Score an attacker file with `qattest.adversary.score_attacker_module`.

    The file runs in a separate Python process there, and the device's hidden seed is mixed with
    fresh random bytes, so the scores vary from call to call. Only the fake backend of `backend`
    is used (the harness picks the hidden seed). One device, `challenges` challenges, one answer
    each. Raises ImportError if the package is not installed.
    """
    from qattest import adversary

    fake = backend.split(":", 1)[-1].split("#", 1)[0].split("?", 1)[0]
    file = Path(module_path).expanduser().resolve()
    if not file.is_file() or file.suffix != ".py":
        raise ValueError(f"{module_path!r} is not a Python file")
    started = time.monotonic()
    result = adversary.score_attacker_module(
        file,
        scenario=adversary.Scenario(backend=fake, shots=shots),
        n_devices=1,
        n_challenges=challenges,
        n_resamples=1,
        seed=seed,
        oracle_budget=oracle_shots,
        n_eavesdropped=eavesdrop,
    )
    far = result.get("far") or {}
    return {
        "kind": "redteam_score",
        "engine": "qattest.adversary.score_attacker_module (attacker in a separate process)",
        "module": str(file),
        "backend": fake,
        "shots": shots,
        "challenges": challenges,
        "eavesdropped_transcripts": eavesdrop,
        "oracle_shot_budget": oracle_shots,
        "accepted": far.get("k"),
        "trials": far.get("n"),
        "accept_rate": far.get("rate"),
        "accept_rate_interval_95": [far.get("lo"), far.get("hi")],
        "best_min_db": result.get("best_db"),
        "errors": result.get("errors", []),
        "detail": _jsonable(result),
        "elapsed_s": time.monotonic() - started,
        "notes": [
            "Simulated devices; nothing here concerns physical hardware.",
            "A few trials give a coarse accept rate (see the interval), not a false-accept probability.",
        ],
    }


def redteam_score(module_path: str, *, engine: str = "auto", **options: Any) -> dict[str, Any]:
    """`score_attacker_with_harness` or the built-in `score_attacker`, by `engine`.

    "harness" and "auto" need `qattest.adversary` (attacker in a separate process); "builtin"
    runs the attacker in this process, without isolation (see `score_attacker`). "auto" does not
    fall back to "builtin": a module that is not trusted must not get the in-process scorer by
    accident.
    """
    if engine not in ("auto", "harness", "builtin"):
        raise ValueError("engine must be 'auto', 'harness' or 'builtin'")
    if engine != "builtin":
        try:
            import qattest.adversary  # noqa: F401 - availability check
        except ImportError as exc:
            raise ImportError(
                f"qattest.adversary is not installed ({exc}); pass --engine builtin to run the attacker "
                "in this process without isolation (its score is then not meaningful against an adversarial module)"
            ) from exc
        return score_attacker_with_harness(module_path, **options)
    report = score_attacker(module_path, **options)
    report["engine"] = "builtin (attacker in this process, not isolated: not meaningful against an adversarial module)"
    return report


# ------------------------------------------------------------------------------------------------
# probe score
# ------------------------------------------------------------------------------------------------


def _bernoulli_kl(p: float, q: float) -> float:
    """KL(Bernoulli(p) || Bernoulli(q)) in nats, with q kept away from 0 and 1."""
    q = min(max(q, 1e-9), 1.0 - 1e-9)
    out = 0.0
    if p > 0.0:
        out += p * math.log(p / q)
    if p < 1.0:
        out += (1.0 - p) * math.log((1.0 - p) / (1.0 - q))
    return out


def score_probe(
    module_path: str,
    *,
    backend: str = "sim:fake_torino#0",
    patches: int = 6,
    draws: int = 4,
    shots: int = 512,
    seed: int = 0,
) -> dict[str, Any]:
    """Check the `ProbeFamily` defined in `module_path` against the simulated truth device.

    For `draws` circuits, each carrying one sampled probe on each of up to `patches`
    conflict-free patches:

    * the exact outcome distribution of the circuit on the truth device is reduced to the
      family's statistics (the probabilities are handed to `reduce` as counts of 1e9 shots,
      which is exact for statistics that are ratios of counts);
    * `predict` is evaluated at the device's true parameters: `model_error_*` is the absolute
      difference in probability (target 2e-3, docs/PROTOCOL.md section 4);
    * `predict` is evaluated with the hidden (strong) parameters set to 0 and the public (weak)
      ones at their published values: `expected_db_vs_public_per_probe` is the expected log
      likelihood ratio, in decibans at `shots` shots, between the true distribution and that
      prediction, summed over the probe's statistics as if they were independent.

    The second figure compares two fixed predictions. It is an indication of how much a probe can
    tell this device from its public noise model, not the evidence the protocol would report
    (which integrates over priors and adds model discrepancy), and it is 0 for a family whose
    statistics do not depend on hidden parameters.
    """
    import numpy as np

    from . import topology
    from .drbg import Drbg
    from .interfaces import ProbeFamily
    from .program import assemble, program_duration
    from .providers.sim import SimProvider

    if patches < 1 or draws < 1 or shots < 1:
        raise ValueError("patches, draws and shots must be >= 1")
    if not backend.startswith("sim:"):
        raise ValueError("probe score needs a simulated hidden-truth device (sim:<fake_backend>#<seed>)")
    family = find_object(load_module(module_path), ProbeFamily, ("FAMILY", "family", "PROBE", "probe"), ("make_family", "make_probe"))

    sim = SimProvider(seed=seed)
    device = sim.device(backend)
    public = sim.public_calibration(backend)
    timing = public.timing
    truth = device.truth()
    selected = topology.greedy_select(topology.make_patches(public), public, patches)
    if not selected:
        raise ValueError("the device has no usable patch")
    root = Drbg(seed.to_bytes(8, "big"), "qattest-probe-score/1")

    problems: list[str] = []
    errors: list[float] = []
    info_db: list[float] = []
    durations_s: list[float] = []
    kinds: set[str] = set()
    n_stats = 0
    worst: dict[str, Any] | None = None
    started = time.monotonic()
    for d in range(draws):
        specs = [family.sample(p, root.child(f"{d}/{p.target}"), public) for p in selected]
        programs = [family.build(s, timing) for s in specs]
        for spec, prog in zip(specs, programs):
            if list(prog.qubits) != list(spec.qubits):
                problems.append(f"{spec.family}: program qubits {list(prog.qubits)} differ from spec.qubits {spec.qubits}")
            durations_s.append(program_duration(prog, timing) * timing.dt)
        assembled = assemble(programs, public.num_qubits, timing)
        dist = device.exact(assembled.circuit)
        att = dist.registers["att"]
        for spec, (start, stop) in zip(specs, assembled.slices):
            width = stop - start
            probs = dist.marginal(att[start:stop])
            counts = {format(i, f"0{width}b"): round(float(p) * PSEUDO_SHOTS) for i, p in enumerate(probs)}
            counts = {k: v for k, v in counts.items() if v > 0}
            stats = family.reduce(spec, counts)
            strong, weak = tuple(family.strong_params(spec)), tuple(family.weak_params(spec))
            kinds.update(name.split(":", 1)[0] for name in strong)
            if len(strong) > 2:
                problems.append(f"{spec.family}: {len(strong)} strong parameters (the evidence code handles at most 2)")
            missing = [n for n in (*strong, *weak) if n not in truth]
            if missing:
                problems.append(f"{spec.family}: parameters unknown to the device: {missing}")
                continue
            at_truth = {n: truth[n] for n in (*strong, *weak)}
            at_public = {**{n: 0.0 for n in strong}, **{n: public.values.get(n, truth[n]) for n in weak}}
            pred_truth = [float(np.asarray(x)) for x in family.predict(spec, at_truth, timing)]
            pred_public = [float(np.asarray(x)) for x in family.predict(spec, at_public, timing)]
            if not (len(stats) == len(pred_truth) == len(pred_public)):
                problems.append(f"{spec.family}: reduce gives {len(stats)} statistics, predict {len(pred_truth)}")
                continue
            if strong:
                grid = np.array([0.5, 1.0, 1.5]) * (at_truth[strong[0]] or 1.0)
                shaped = family.predict(spec, {**at_truth, strong[0]: grid}, timing)
                if any(np.broadcast_shapes(np.shape(x), grid.shape) != grid.shape for x in shaped):
                    problems.append(f"{spec.family}: predict does not broadcast over an array parameter")
            db = 0.0
            for stat, p_model, p_pub in zip(stats, pred_truth, pred_public):
                if stat.n <= 0:
                    continue
                p_exact = stat.k / stat.n
                err = abs(p_model - p_exact)
                errors.append(err)
                n_stats += 1
                if worst is None or err > worst["error"]:
                    worst = {"error": err, "statistic": stat.label, "exact": p_exact, "predicted": p_model, "spec": spec.model_dump()}
                effective_shots = shots * stat.n / PSEUDO_SHOTS
                db += effective_shots * _bernoulli_kl(p_exact, p_pub) * 10.0 / math.log(10.0)
            info_db.append(db)

    if not errors:
        raise ValueError("no statistic could be evaluated: " + "; ".join(sorted(set(problems))[:5]))
    rms = math.sqrt(sum(e * e for e in errors) / len(errors))
    return {
        "kind": "probe_score",
        "family": str(family.name),
        "module": str(Path(module_path).resolve()),
        "backend": backend,
        "patches": len(selected),
        "draws": draws,
        "probes": len(info_db),
        "statistics": n_stats,
        "strong_parameter_kinds": sorted(kinds),
        "model_error_max": max(errors),
        "model_error_rms": rms,
        "model_error_target": MODEL_ERROR_TARGET,
        "meets_model_error_target": max(errors) <= MODEL_ERROR_TARGET,
        "worst_statistic": worst,
        "shots": shots,
        "expected_db_vs_public_per_probe": sum(info_db) / len(info_db),
        "mean_probe_duration_us": 1e6 * sum(durations_s) / len(durations_s),
        "contract_problems": sorted(set(problems)),
        "elapsed_s": time.monotonic() - started,
        "notes": [
            "Simulated truth device without the unmodelled physics of misspec=1; real hardware will differ.",
            "expected_db_vs_public_per_probe compares two fixed predictions; it is not protocol evidence.",
        ],
    }


# ------------------------------------------------------------------------------------------------
# suite
# ------------------------------------------------------------------------------------------------

# Attackers of each suite profile: (name in `adversary.attackers.REFERENCE_ATTACKERS`, resources).
# Resources are `AttackerSpec` fields: oracle shots on the enrolled device before the challenge,
# and eavesdropped honest attestations. Ordered so that the cheapest run first.
SUITE_PROFILES: dict[str, dict[str, Any]] = {
    "quick": {
        "n_challenges": 1,
        "n_resamples": 2,
        "attackers": [
            ("A1_stock", {}),
            ("A0_ideal", {}),
            ("A2_other_device", {}),
            ("A6_informed", {"oracle_budget": 20000}),
            ("A3_replay", {"n_eavesdropped": 2}),
        ],
    },
    "standard": {
        "n_challenges": 3,
        "n_resamples": 3,
        "attackers": [
            ("A1_stock", {}),
            ("A0_ideal", {}),
            ("A2_other_device", {}),
            ("A6_informed", {"oracle_budget": 20000}),
            ("A3_replay", {"n_eavesdropped": 2}),
            ("A7_eavesdrop_fit", {"n_eavesdropped": 4}),
            ("A8_nearest_replay", {"n_eavesdropped": 4}),
        ],
    },
}
SUITE_ATTACKER_ESTIMATE_S = 8.0  # lower bound of the assumed duration of one attacker
SUITE_SEED = 0
SUITE_SECRET = b"qattest-suite/1"  # fixed: the reference attackers are trusted code and the run is reproducible


def _jsonable(obj: Any) -> Any:
    if isinstance(obj, BaseModel):
        return obj.model_dump(mode="json")
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return _jsonable(dataclasses.asdict(obj))
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return _jsonable(obj.to_dict())
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else str(obj)
    if obj is None or isinstance(obj, (bool, int, str)):
        return obj
    if hasattr(obj, "value") and obj.__class__.__module__ != "builtins":  # Enum
        return _jsonable(obj.value)
    if hasattr(obj, "item"):  # numpy scalar
        return _jsonable(obj.item())
    return str(obj)


def _first_line(obj: Any) -> str:
    doc = inspect.getdoc(obj) or ""
    return doc.strip().splitlines()[0] if doc.strip() else ""


def run_suite(
    profile: str = "quick", time_budget_s: float = 60.0, progress_path: str | os.PathLike | None = None
) -> dict[str, Any]:
    """Run reference attackers of `qattest.adversary` against one simulated enrolled device.

    The package is optional and imported only here. If it offers `run_suite(profile=...,
    time_budget_s=...)` that is called. Otherwise the suite is assembled from its harness: one
    device (default `Scenario`: fake_torino, quick enrollment, 512 shots, no binding) is enrolled
    once, then each attacker of `SUITE_PROFILES[profile]` answers the same challenges through
    `run_trials`. The first attacker always runs (its call also answers for the honest device and
    carries the one-off costs). Before each later attacker the time used so far plus an estimate
    for one attacker (the slowest attacker so far, at least `SUITE_ATTACKER_ESTIMATE_S`) is
    compared with `time_budget_s`; attackers that no longer fit are listed under `skipped`. A
    started attacker is never interrupted, so the run can exceed the budget.

    If `progress_path` is given, the report as it stands (`partial` true, `completed` false) is
    written to that file after the enrollment and after every attacker, so that a caller that
    stops this process at a deadline still has the results of the attackers that finished.

    Returns a JSON-safe dict: `available`, `completed` (every attacker of the profile ran),
    `honest` and `attackers` (accept rate with Clopper-Pearson interval, verdict counts, summary
    of `min_db`), `skipped`, `message`. With one or two challenges the accept rates are coarse:
    0 of 2 accepted has a 95 % upper limit of 0.84.
    """
    base: dict[str, Any] = {"kind": "adversary_suite", "profile": profile, "time_budget_s": time_budget_s}
    try:
        from qattest import adversary
        from qattest.adversary import attackers as reference
    except ImportError as exc:
        return {
            **base,
            "available": False,
            "completed": False,
            "message": f"The adversary suite (module qattest.adversary) is not installed: {exc}. No attacker was run.",
        }
    started = time.monotonic()
    own = getattr(adversary, "run_suite", None)
    if callable(own):
        result = own(profile=profile, time_budget_s=time_budget_s)
        return {
            **base,
            "available": True,
            "completed": True,
            "engine": "qattest.adversary.run_suite",
            "elapsed_s": time.monotonic() - started,
            "message": "Adversary suite finished. It ran simulated attackers against a simulated device only.",
            "result": _jsonable(result),
        }
    needed = ("Scenario", "AttackerSpec", "run_trials")
    missing = [n for n in needed if not hasattr(adversary, n)]
    if missing or not hasattr(reference, "REFERENCE_ATTACKERS") or not hasattr(adversary.harness, "enroll_device"):
        return {
            **base,
            "available": False,
            "completed": False,
            "message": "qattest.adversary is present but lacks the harness this command needs "
            f"({', '.join(missing) or 'REFERENCE_ATTACKERS / harness.enroll_device'}); no attacker was run.",
        }
    if profile not in SUITE_PROFILES:
        raise ValueError(f"unknown suite profile {profile!r}; known: {sorted(SUITE_PROFILES)}")
    plan = SUITE_PROFILES[profile]
    scenario = adversary.Scenario()
    fingerprint = adversary.harness.enroll_device(scenario, 0, SUITE_SEED, SUITE_SECRET)
    enroll_s = time.monotonic() - started

    honest: dict[str, Any] | None = None
    ran: dict[str, Any] = {}
    skipped: list[dict[str, str]] = []
    slowest = SUITE_ATTACKER_ESTIMATE_S

    def report(final: bool) -> dict[str, Any]:
        accepted = sorted(n for n, r in ran.items() if (r.get("accept") or {}).get("k", 0) > 0)
        message = (
            f"Ran {len(ran)} of {len(plan['attackers'])} reference attackers against one simulated device "
            f"({plan['n_challenges']} challenge(s) x {plan['n_resamples']} answers each). "
            + (f"Accepted at least once: {', '.join(accepted)}. " if accepted else "None was accepted. ")
            + (f"Skipped: {', '.join(s['attacker'] for s in skipped)}. " if skipped else "")
            + "Few trials on a simulated device: this shows how the verifier treats these attackers, not error rates, "
            "and nothing about physical hardware. An attacker with oracle access measures the enrolled device itself; "
            "the protocol does not claim to exclude it."
        )
        return _jsonable(
            {
                **base,
                "available": True,
                "completed": final and not skipped,
                "partial": not final,
                "engine": "qattest.adversary.run_trials",
                "scenario": dataclasses.asdict(scenario),
                "design": {"devices": 1, "challenges": plan["n_challenges"], "resamples": plan["n_resamples"]},
                "planned": [name for name, _ in plan["attackers"]],
                "enroll_seconds": enroll_s,
                "honest": honest,
                "attackers": ran,
                "accepted_attackers": accepted,
                "skipped": skipped,
                "elapsed_s": time.monotonic() - started,
                "message": message,
            }
        )

    def checkpoint() -> None:
        if progress_path is None:
            return
        target = Path(progress_path)
        scratch = target.with_name(target.name + ".tmp")
        scratch.write_text(json.dumps(report(final=False)))
        os.replace(scratch, target)  # the reader sees the previous or the new report, never half of one

    checkpoint()
    for name, resources in plan["attackers"]:
        factory: Any = reference.REFERENCE_ATTACKERS.get(name)
        if factory is None:
            skipped.append({"attacker": name, "reason": "not among the reference attackers"})
            continue
        if ran and time.monotonic() - started + slowest > time_budget_s:
            skipped.append({"attacker": name, "reason": "time budget"})
            continue
        t0 = time.monotonic()
        trials = adversary.run_trials(
            scenario,
            [adversary.AttackerSpec(name=name, factory=factory, **resources)],
            n_devices=1,
            n_challenges=plan["n_challenges"],
            n_resamples=plan["n_resamples"],
            seed=SUITE_SEED,
            secret=SUITE_SECRET,
            include_honest=honest is None,
            fingerprints={0: fingerprint},
        )
        seconds = time.monotonic() - t0
        summary = trials.summary()
        if honest is None:
            honest = summary.get("honest")
        slowest = max(slowest, seconds)
        ran[name] = {
            "description": _first_line(factory),
            "resources": dict(resources),
            "seconds": seconds,
            **{k: v for k, v in (summary.get(name) or {}).items() if k != "scores_db"},
        }
        checkpoint()
    return report(final=True)


# ------------------------------------------------------------------------------------------------
# Argument parsing and dispatch
# ------------------------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    raw = argparse.RawDescriptionHelpFormatter
    parser = argparse.ArgumentParser(
        prog="qattest",
        formatter_class=raw,
        description="Quantum hardware attestation: enroll a device, challenge it, verify the answer.\n\n"
        "Usual order: devices, enroll BACKEND, challenge ENROLLMENT_ID, submit CHALLENGE_ID, verify CHALLENGE_ID,\n"
        "cert verify FILE. Every command prints one JSON document on stdout.",
        epilog="Simulated devices (names starting with sim:, stock: or ideal:) are software: nothing is billed.\n"
        "Every other backend name is an IBM Quantum backend. Commands that would spend IBM QPU time print a\n"
        "plan and submit nothing without --confirm. Viewing the plan of `enroll` or `cost` for an IBM backend\n"
        "already needs an IBM account, because the plan is computed from the backend's timing, which is read\n"
        "from IBM (no QPU time is spent). No command takes a token: save an account in your own shell with\n"
        "QiskitRuntimeService.save_account(...) of qiskit-ibm-runtime, or set QISKIT_IBM_TOKEN and\n"
        "QISKIT_IBM_INSTANCE.\n\n" + EXIT_CODES_HELP,
    )
    parser.add_argument("--home", help="qattest home directory (default: $QATTEST_HOME or ~/.qattest)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def backend_arguments(p: argparse.ArgumentParser, what: str) -> None:
        """BACKEND as a positional or as --backend; `_backend_of` reads whichever was given."""
        p.add_argument("backend", nargs="?", metavar="BACKEND", help=f"{what}: {BACKEND_HELP}")
        p.add_argument("--backend", dest="backend_option", metavar="BACKEND", help="the same, given as an option")

    p = sub.add_parser(
        "devices",
        help="list devices",
        description="List example simulated devices and, with --ibm, the backends of the IBM account. "
        "The simulated list is not exhaustive: " + BACKEND_HELP,
    )
    p.add_argument("--ibm", action="store_true", help="also query the IBM Quantum account (network; needs an account)")

    p = sub.add_parser(
        "cost",
        help="estimate QPU time of an enrollment or an attestation",
        description="Estimate the QPU time of enrolling BACKEND, or of one attestation of an enrollment "
        "(--enrollment-id). Submits nothing. For an IBM backend the estimate needs an IBM account, because it "
        "reads the backend's timing; for simulated devices the figure is what the circuits would take on "
        "hardware, and nothing is billed.",
    )
    backend_arguments(p, "device whose enrollment is estimated")
    p.add_argument("--enrollment-id", help="estimate one attestation of this enrollment instead (no BACKEND then)")
    p.add_argument("--profile", default="quick", choices=("quick", "wide", "standard"), help="enrollment profile (default quick)")
    p.add_argument("--shots", type=int, help="shots per circuit (default 1024 for enrollment, 512 for attestation)")

    p = sub.add_parser(
        "enroll",
        help="enroll a device (IBM: plan, then --confirm, then run again to finish)",
        formatter_class=raw,
        description="Enroll BACKEND: measure its fingerprint and store it signed; prints an enrollment_id.\n"
        "Simulated devices are enrolled at once (about half a minute for the quick profile).\n"
        "IBM backends take three runs of the same command: without --confirm (prints the plan; needs an IBM\n"
        "account because the plan reads the backend's timing), with --confirm (submits the jobs, exit code 4),\n"
        "and again later until the jobs are done (exit code 0 when enrolled).",
        epilog="exit codes: 0 enrolled, or plan printed; 2 error; 3 the enrollment failed; 4 jobs submitted or still running.",
    )
    backend_arguments(p, "device to enroll")
    p.add_argument("--profile", default="quick", choices=("quick", "wide", "standard"), help="quick: about 12 patches (default)")
    p.add_argument("--shots", type=int, default=1024, help="shots per circuit (default 1024)")
    p.add_argument("--confirm", action="store_true", help=CONFIRM_HELP)

    p = sub.add_parser("enrollments", help="list stored enrollments")
    p.add_argument("--backend", help="only enrollments of exactly this device name")

    p = sub.add_parser("challenge", help="issue a challenge for an enrollment")
    p.add_argument("enrollment_id", help="id printed by `qattest enroll` (see `qattest enrollments`)")
    p.add_argument("--binding", default="none", choices=("none", "job", "circuit", "correlated"))
    group = p.add_mutually_exclusive_group()
    group.add_argument("--payload-qasm3", metavar="FILE", help="OpenQASM 3 file with one physical, native circuit")
    group.add_argument("--payload-qpy", metavar="FILE", help="QPY file with physical, native circuits")
    p.add_argument("--shots", type=int, default=512, help="shots per circuit (default 512)")

    p = sub.add_parser(
        "submit",
        help="submit the circuits of a challenge",
        description="Send the circuits of a challenge to the enrolled backend as one job. A simulated device "
        "runs it at once and nothing is billed. For an IBM backend the plan is printed (from local files, no "
        "account needed) and nothing is submitted unless --confirm is given.",
    )
    p.add_argument("challenge_id", help="id printed by `qattest challenge`")
    p.add_argument("--confirm", action="store_true", help=CONFIRM_HELP)
    p.add_argument(
        "--answer-with",
        metavar="SIM_DEVICE",
        help="evaluation only: let another simulated device (for example stock:fake_torino or sim:fake_torino#2) "
        "answer a simulated challenge in place of the enrolled one. The substitution is written into the job id "
        "and the transcript, which the certificate signs: `verify` and `cert verify` state it, and such a run "
        "never counts as accepted (exit code 3, or 6 from `cert verify`)",
    )

    p = sub.add_parser("status", help="state of a job (never waits)")
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--challenge-id", help="the job submitted for this challenge")
    group.add_argument("--job-id", help="a job id printed by `qattest submit`")

    p = sub.add_parser(
        "verify",
        help="judge the answer to a challenge and write a certificate",
        formatter_class=raw,
        description="Judge the answer to a challenge and write a signed certificate. The challenge is consumed.\n"
        "The output names two transcript hashes: transcript_file_sha256 (the bytes of the transcript file) and\n"
        "transcript_canonical_sha256 (the value the certificate holds in its field transcript_sha256).",
        epilog="exit codes: 0 verdict ACCEPT; 2 error; 3 verdict REJECT, INCONCLUSIVE or STALE, or an evaluation run\n"
        "(submit --answer-with); 4 the IBM job has not finished, nothing was consumed.",
    )
    p.add_argument("challenge_id", help="id printed by `qattest challenge`")
    p.add_argument(
        "--calibrate", action="store_true",
        help="first challenge after enrolling a real device: recalibrate the enrollment from this honest answer",
    )
    group = p.add_mutually_exclusive_group()
    group.add_argument("--job-id", help="judge this job instead of the one recorded for the challenge")
    group.add_argument(
        "--counts",
        metavar="FILE",
        help="results obtained elsewhere (JSON), marked as supplied by the caller: a list with one "
        '{"registers": {name: counts}} per challenge circuit in order, or {"results": [...], "job_id": ..., '
        '"job_metadata": {...}}, or a Transcript',
    )

    p = sub.add_parser("cert", help="certificate commands")
    cert = p.add_subparsers(dest="cert_command", required=True, metavar="SUBCOMMAND")
    p = cert.add_parser(
        "verify",
        help="check a certificate file",
        formatter_class=raw,
        description="Check a certificate file. Two separate answers are printed:\n"
        "  authentic  the file is genuine: signed by the trusted key, and no check failed;\n"
        "  verdict    what the certificate says about the attested answer (ACCEPT, REJECT, ...).\n"
        "An authentic certificate can carry verdict REJECT. `accepted` is true only if both are positive.\n\n"
        "In the home that issued the certificate nothing else is needed. Anywhere else (a third party):\n"
        "give the issuer's public key with --trusted-pubkey, and the transcript and fingerprint files with\n"
        "--transcript and --fingerprint to run the checks that need them. Without those files the checks are\n"
        "listed as skipped. The evidence can be recomputed only in the issuing home. This command creates no\n"
        "key and no directory in the home.",
        epilog="exit codes:\n"
        "  0  authentic, and the verdict is ACCEPT\n"
        "  2  error (for example the file cannot be read)\n"
        "  3  NOT authentic: a check failed, the file is not a certificate, or there is no trusted key\n"
        "  6  authentic, but the verdict is not ACCEPT, or the certificate is of an evaluation run\n"
        "     (submit --answer-with)",
    )
    p.add_argument("path", metavar="FILE", help="certificate file (written by `qattest verify`, see certificate_path)")
    p.add_argument(
        "--trusted-pubkey",
        metavar="HEX",
        help="the issuer's Ed25519 public key, 64 hex characters, as printed by `qattest pubkey` in the issuing "
        "home. Get it from the issuer through a channel you trust, not from the certificate. Default: the "
        "verifier key of this home, if it has one",
    )
    p.add_argument(
        "--transcript",
        metavar="FILE",
        help="transcript of the certified job (transcript_path in the output of `qattest verify`). Enables the "
        "checks transcript_hash, transcript_fields and circuit_hashes. Default: the transcript stored in this home",
    )
    p.add_argument(
        "--fingerprint",
        metavar="FILE",
        help="fingerprint of the enrollment (fingerprint_path in the output of `qattest enroll`). Enables the "
        "checks fingerprint_hash, fingerprint_fields and fingerprint_signature. Default: the fingerprint stored "
        "in this home",
    )

    sub.add_parser(
        "pubkey",
        help="print the public key of this home's verifier key",
        description="Print the Ed25519 public key that signs the certificates of this home. Hand it to whoever "
        "checks your certificates elsewhere (cert verify --trusted-pubkey). Creates nothing: a home without a "
        "key is an error.",
    )

    p = sub.add_parser("suite", help="run the adversary suite (optional component, simulation only)")
    p.add_argument("--profile", default="quick")
    p.add_argument("--time-budget", type=float, default=60.0, metavar="SECONDS")
    p.add_argument("--progress-file", metavar="FILE", help="also write the report so far to FILE after every attacker")

    def scoring_options(p: argparse.ArgumentParser) -> None:
        p.add_argument("module", metavar="MODULE.py", help="Python file to import and run")
        p.add_argument("--backend", default="sim:fake_torino#0", help="simulated device (default sim:fake_torino#0)")
        p.add_argument("--shots", type=int, default=512)
        p.add_argument("--seed", type=int, default=0)

    p = sub.add_parser("redteam", help="score an attacker (runs the given Python file)")
    red = p.add_subparsers(dest="redteam_command", required=True, metavar="SUBCOMMAND")
    p = red.add_parser("score", help="let an interfaces.Attacker answer challenges for a simulated device")
    scoring_options(p)
    p.add_argument("--challenges", type=int, default=3)
    p.add_argument("--oracle-shots", type=int, default=0, help="shots the attacker may run on the real device")
    p.add_argument("--eavesdrop", type=int, default=0, help="honest attestations the attacker gets to see")
    p.add_argument(
        "--engine",
        default="auto",
        choices=("auto", "harness", "builtin"),
        help="harness: qattest.adversary (attacker in a separate process); builtin: in this process, "
        "not isolated (the attacker can reach the hidden device); auto: harness, never builtin",
    )

    p = sub.add_parser("probe", help="score a probe family (runs the given Python file)")
    probe = p.add_subparsers(dest="probe_command", required=True, metavar="SUBCOMMAND")
    p = probe.add_parser("score", help="compare an interfaces.ProbeFamily with the simulated truth device")
    scoring_options(p)
    p.add_argument("--patches", type=int, default=6)
    p.add_argument("--draws", type=int, default=4, help="circuits, each with one probe per patch")
    return parser


def _read_text(path: str) -> str:
    return Path(path).expanduser().read_text()


def _run(args: argparse.Namespace) -> tuple[Any, int]:
    """Execute the parsed command; returns (JSON-able result, exit code)."""
    command = args.command
    if command == "suite":
        report = run_suite(args.profile, args.time_budget, args.progress_file)
        if not report["available"]:
            return report, EXIT_UNAVAILABLE
        return report, EXIT_OK  # attackers left out for lack of time are listed in the report
    if command == "redteam":
        return (
            redteam_score(
                args.module,
                engine=args.engine,
                backend=args.backend,
                challenges=args.challenges,
                shots=args.shots,
                oracle_shots=args.oracle_shots,
                eavesdrop=args.eavesdrop,
                seed=args.seed,
            ),
            EXIT_OK,
        )
    if command == "probe":
        return (
            score_probe(args.module, backend=args.backend, patches=args.patches, draws=args.draws, shots=args.shots, seed=args.seed),
            EXIT_OK,
        )

    from . import mcp_server as tools

    svc = tools.configure(args.home, front="cli")
    if command == "pubkey":
        return public_key_report(svc.home), EXIT_OK
    if command == "devices":
        return tools.list_devices(include_ibm=args.ibm), EXIT_OK
    if command == "cost":
        backend = _backend_of(args, required=args.enrollment_id is None)
        if backend is not None and args.enrollment_id is not None:
            raise ValueError("give either BACKEND (cost of enrolling it) or --enrollment-id (cost of one attestation), not both")
        return tools.estimate_cost(backend=backend, profile=args.profile, enrollment_id=args.enrollment_id, shots=args.shots), EXIT_OK
    if command == "enroll":
        result = tools.enroll_device(_backend_of(args), profile=args.profile, confirm=args.confirm, shots=args.shots)
        code = {"enrolled": EXIT_OK, "plan": EXIT_OK, "submitted": EXIT_PENDING, "pending": EXIT_PENDING, "busy": EXIT_PENDING}.get(result.status, EXIT_NEGATIVE)
        return result, code
    if command == "enrollments":
        return tools.list_enrollments(backend=args.backend), EXIT_OK
    if command == "challenge":
        qasm = _read_text(args.payload_qasm3) if args.payload_qasm3 else None
        return (
            tools.create_challenge(
                args.enrollment_id, binding=args.binding, payload_qasm3=qasm, payload_qpy_path=args.payload_qpy, shots=args.shots
            ),
            EXIT_OK,
        )
    if command == "submit":
        if args.answer_with:
            return tools.answer_with_device(args.challenge_id, args.answer_with), EXIT_OK
        return tools.submit_challenge(args.challenge_id, confirm=args.confirm), EXIT_OK
    if command == "status":
        return tools.job_status(job_id=args.job_id, challenge_id=args.challenge_id), EXIT_OK
    if command == "verify":
        verified = tools.verify_result(
            args.challenge_id, job_id=args.job_id, counts_path=args.counts, calibrate=args.calibrate
        )
        if verified.status == "pending":
            return verified, EXIT_PENDING
        # An evaluation run (submit --answer-with) is never a success, whatever its verdict.
        accepted = verified.verdict == "ACCEPT" and verified.evaluation_answered_by is None
        return verified, EXIT_OK if accepted else EXIT_NEGATIVE
    if command == "cert":
        checked = tools.verify_certificate(
            path=args.path, transcript_path=args.transcript, trusted_pubkey=args.trusted_pubkey, fingerprint_path=args.fingerprint
        )
        if not checked.authentic:
            return checked, EXIT_NEGATIVE
        return checked, EXIT_OK if checked.accepted else EXIT_NOT_ACCEPTED
    raise ValueError(f"unknown command {command!r}")


def _backend_of(args: argparse.Namespace, required: bool = True) -> Any:
    """The backend of `enroll` / `cost`, given as the positional BACKEND or as --backend."""
    given = [b for b in (args.backend, args.backend_option) if b is not None]
    if len(given) > 1:
        raise ValueError("give the backend once: as BACKEND or as --backend BACKEND, not both")
    if not given:
        if required:
            raise ValueError(
                f"`qattest {args.command}` needs a backend: `qattest {args.command} BACKEND` or "
                f"`qattest {args.command} --backend BACKEND` (for example sim:fake_torino#0; see `qattest devices`)"
            )
        return None
    return given[0]


def public_key_report(home: Path) -> dict[str, Any]:
    """Public key of the verifier key stored in `home`. Reads only; raises if there is no key."""
    from .keys import KeyError_, key_path, load_keys

    try:
        keys = load_keys(home)
    except KeyError_ as exc:
        raise ValueError(
            f"{exc}. A home gets its key when a device is first enrolled there (`qattest enroll`); "
            "this command creates none."
        ) from exc
    return {
        "public_key": keys.public_hex,
        "key_id": keys.key_id,
        "key_file": str(key_path(home)),
        "message": "Ed25519 public key of this home's verifier. Give it to whoever checks your certificates "
        "elsewhere: `qattest cert verify FILE --trusted-pubkey HEX`.",
    }


def error_sentence(exc: BaseException) -> str:
    """The text of an error for stderr: the message of the exception without its Python class name.

    An exception without a message (rare; it comes from code outside qattest or from the Python
    file a scoring command was asked to run) is described in words.
    """
    if isinstance(exc, KeyError) and exc.args:
        text = str(exc.args[0])
    elif isinstance(exc, OSError) and exc.strerror:
        text = exc.strerror + (f": {exc.filename}" if exc.filename else "")
    else:
        text = str(exc)
    text = " ".join(text.split())
    if not text:
        text = "the command failed without giving a reason (an internal error)"
    return text


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point of `qattest`. Returns the exit code (see the module docstring)."""
    args = build_parser().parse_args(argv)
    try:
        result, code = _run(args)
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
    except Exception as exc:  # noqa: BLE001 - one plain sentence on stderr instead of a traceback
        print(f"qattest: error: {error_sentence(exc)}", file=sys.stderr)
        return EXIT_ERROR
    text = result.model_dump_json(indent=2) if isinstance(result, BaseModel) else json.dumps(_jsonable(result), indent=2)
    print(text)
    return code


if __name__ == "__main__":
    sys.exit(main())
