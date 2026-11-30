"""End-to-end attestation protocol: enroll, challenge, submit, verify (docs/PROTOCOL.md).

`Verifier` owns one qattest home (Ed25519 key, registry of fingerprints and challenges, exposure
counters, attempt log) and only ever talks to a device through a `DeviceProvider`.

    v = Verifier(home)
    fp = v.enroll(provider, backend, profile="quick")
    challenge, circuits = v.create_challenge(fp.enrollment_id, binding="none")
    job = v.submit(provider, challenge, circuits, confirm=True)
    cert = v.verify(challenge.challenge_id, provider=provider, job_id=job.job_id)

Conventions: times are unix seconds, evidence is in decibans, qubit indices are physical.

What a certificate from here says: the responses to the nonce-derived probe circuits are
`min_db` decibans more probable under the enrolled fingerprint than under the best of the listed
alternatives (ideal, public-calibration noise model, population, other enrolled devices of the
same topology). It does not say more; `CertificateBody.limitations` spells out what is not
covered for the binding level and provider at hand.

The public calibration a transcript carries ("claimed_public") comes from the party under test.
It is therefore never allowed to replace anything: the enrolled hypothesis and one full set of
alternatives are always built from the snapshot signed into the fingerprint, and a claim that
differs from the snapshot only ADDS a second set of alternatives (see `attestation_hypotheses`).
The one thing a claim decides is whether the calibration stamp counts as changed.

State changes of `verify`, in order: the challenge is marked used (so every challenge is judged
at most once, whatever the outcome), evidence is computed, exposure counters are raised, the
certificate is signed, and one entry is appended to the attempt log. Refused attempts (unknown,
reused or expired challenge, transcript that does not fit) are logged too and raise.

This module must not import `qattest.sim` or `qattest.providers.sim`.
"""
from __future__ import annotations

import dataclasses
import inspect
import json
import math
import time
import warnings
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Any

import numpy as np

from . import binding as _binding
from . import challenge as _challenge
from . import drift as _drift
from . import enroll as _enroll
from . import evidence as _evidence
from . import probes
from .canonical import canonical_bytes, circuit_hash
from .certificate import (
    DEFAULT_ACCEPT_DB,
    DEFAULT_REJECT_DB,
    VerificationResult,
    build_certificate,
    fingerprint_hash,
    sign_fingerprint,
    transcript_hash,
    verify_certificate,
)
from .interfaces import DeviceProvider, ProbeFamily
from .keys import KeyPair, PathLike, load_or_create_keys
from .model.params import stability
from .registry import ChallengeError, IntegrityError, NotFoundError, Registry
from .types import (
    HIDDEN_KINDS,
    BindingLevel,
    Certificate,
    CertificateBody,
    Challenge,
    Evidence,
    Fingerprint,
    JobHandle,
    PublicCalibration,
    Transcript,
    Verdict,
    pkind,
)

DEFAULT_SHOTS = 512  # PROTOCOL.md section 6
DEFAULT_TTL_S = 24 * 3600.0
DEFAULT_EXPECTED_DB_SIMS = 4
DEFAULT_MAX_OTHERS = 8
BINDING_SUPPORT_DB = 10.0  # below this the L2 limitation text says the binding is not supported
CLAIMED_PUBLIC_KEY = "claimed_public"  # Transcript.job_metadata key holding the provider's calibration
PROVIDER_KEY = "provider"  # Transcript.job_metadata key: "simulated" | "ibm"
PROVIDERS = ("simulated", "ibm")
CLAIMED_SUFFIX = "@claimed"  # internal name suffix of alternatives built from the claimed calibration


class ProtocolError(Exception):
    """The protocol step cannot be carried out as asked."""


class TranscriptError(ProtocolError):
    """A transcript does not fit its challenge (ids, circuit hashes, counts, provider)."""


class SubmittedNotLogged(ProtocolError):
    """The provider accepted the job but the attempt log could not be written.

    `handle` is the job that exists at the provider. The caller must record it and must not
    submit the challenge again (a second submission would run, and on hardware bill, twice).
    """

    def __init__(self, handle: JobHandle, cause: BaseException):
        self.handle = handle
        super().__init__(
            f"job {handle.job_id} was submitted, but the attempt log could not be written "
            f"({type(cause).__name__}: {cause}); do not submit this challenge again"
        )


class JobNotDone(ProtocolError):
    """The job has not finished; the challenge is not consumed. Call `verify` again later."""

    def __init__(self, job_id: str, status: str):
        self.job_id = job_id
        self.status = status
        super().__init__(f"job {job_id} is not done (status {status})")


@dataclass(frozen=True)
class Assessment:
    """Evidence and verdict of one transcript, before anything is signed or recorded."""

    evidence: Evidence
    verdict: Verdict
    binding: _binding.BindingEvidence | None
    stamp_changed: bool
    n_others: int
    claim_used: bool = False  # the transcript's calibration differed from the snapshot and added alternatives
    claim_replaced: int = 0  # claimed public values that were missing or unusable; snapshot values were used
    recalibration_inferred: bool = False  # the data fit "every patch was recalibrated" better than "kept"
    groups: int = 0  # groups of probes that share no hidden parameter
    groups_reset: int = 0  # groups whose detuning and over-rotation were treated as reset
    groups_junk: int = 0  # groups that follow no model and were set aside
    # QuadratureWarnings of this evaluation (`evidence.EvidenceModel.quadrature_issues` without
    # coarse grids, which are refused). Reported in the certificate; they do not change the verdict.
    quadrature_issues: tuple[str, ...] = ()


def default_families() -> dict[str, ProbeFamily]:
    """The registered probe families by name."""
    return {f.name: f for f in probes.all()}


def same_topology(a: PublicCalibration, b: PublicCalibration) -> bool:
    return a.num_qubits == b.num_qubits and sorted(map(tuple, a.edges)) == sorted(map(tuple, b.edges))


def claimed_public(transcript: Transcript, fingerprint: Fingerprint) -> PublicCalibration | None:
    """The public calibration recorded in a transcript, or None if it has none.

    Raises TranscriptError if it is malformed or describes a different device layout or timing
    than the fingerprint (probe circuits are built from the fingerprint's layout and timing).
    """
    raw = transcript.job_metadata.get(CLAIMED_PUBLIC_KEY)
    if raw is None:
        return None
    try:
        cal = PublicCalibration.model_validate(raw)
    except Exception as exc:
        raise TranscriptError(f"transcript carries a malformed public calibration: {exc}") from exc
    if not same_topology(cal, fingerprint.public) or cal.timing != fingerprint.public.timing:
        raise TranscriptError("the public calibration in the transcript has a different layout or timing than the fingerprint")
    return cal


# Range a claimed public value must lie in to be used, by kind: readout and gate errors are
# probabilities in [0, 0.5], T1 and T2 are seconds between the evidence model's lower bound and
# the "infinite" coherence time of the ideal hypothesis.
CLAIM_BOUNDS: dict[str, tuple[float, float]] = {
    kind: (lo, hi if math.isfinite(hi) else _evidence.IDEAL_T_S)
    for kind, (lo, hi) in _evidence.KIND_BOUNDS.items()
    if kind in ("t1", "t2", "e0", "e1", "sxerr")
}


def _claim_value_usable(name: str, value: Any) -> bool:
    bounds = CLAIM_BOUNDS.get(pkind(name))
    if bounds is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value) and bounds[0] <= value <= bounds[1]


def complete_claim(claim: PublicCalibration, snapshot: PublicCalibration) -> tuple[PublicCalibration, list[str]]:
    """`claim` made usable as the public values of a set of alternatives; returns (claim, replaced).

    A provider's current calibration can lack a qubit that the snapshot has (the provider reader
    lists a qubit with all five values or not at all, so one missing property removes it), and a
    claim from the party under test can hold anything. The alternatives built from a claim need
    one usable value per public parameter of every probed qubit. So:

    * a claimed value that is not a number within `CLAIM_BOUNDS` of its kind (non-finite,
      negative, T2 = 1e300 s, unknown kind) is dropped;
    * every parameter of the snapshot that the claim then lacks gets the snapshot value.

    `replaced` lists, sorted, the names dropped or filled in, except those for which the claim
    held exactly the snapshot's value: a snapshot can itself hold a value outside `CLAIM_BOUNDS`
    (fake_torino: e1:86 = 0.916), and a claim that repeats it has had nothing replaced. Stamp,
    layout and timing are the claim's. This cannot help a responder: the claim only adds
    alternatives (see `attestation_hypotheses`), and a claim reduced to the snapshot adds none.
    """
    values = {name: float(v) for name, v in claim.values.items() if _claim_value_usable(name, v)}
    replaced = set(claim.values) - set(values)
    for name, v in snapshot.values.items():
        if name not in values:
            values[name] = float(v)
            replaced.add(name)
    unchanged = {n for n in replaced if n in claim.values and n in snapshot.values and claim.values[n] == snapshot.values[n]}
    return claim.model_copy(update={"values": values}), sorted(replaced - unchanged)


def attestation_hypotheses(
    fingerprint: Fingerprint,
    claim: PublicCalibration | None,
    age_s: float,
    others: Sequence[Fingerprint] = (),
    *,
    now: float | None = None,
    drift_model: _drift.DriftModel | None = None,
    stamp_changed: bool | None = None,
) -> tuple[list[_evidence.Hypothesis], bool]:
    """Hypotheses for one attestation, "enrolled" first; returns (hypotheses, claim_used).

    `stamp_changed` overrides what the claim's stamp says (used by `reset_mixture_evidence`,
    which evaluates both cases).

    `claim` is the public calibration supplied with the answer (None: there is none). It comes
    from the party under test, so no hypothesis may get more favourable for the responder
    through it:

    * "enrolled", "public", "ideal", "population" and "other:<id>" are built from the
      fingerprint's own public snapshot (`evidence.build_hypotheses` with `public=None`). Public
      parameters that were not measured at enrollment therefore have the snapshot value plus
      staleness variance in every one of them, whatever the claim says.
    * If the claim differs from the snapshot (values or stamp), "public", "population" and every
      "other:<id>" are built a second time from the claim and added under the same name plus
      `CLAIMED_SUFFIX`. `assess` reports the smaller evidence of each pair, so a claim can lower
      the evidence against an alternative but cannot raise it.
    * The claim's stamp decides `stamp_changed`: with a changed stamp the calibration-epoch
      parameters of "enrolled" are reset to the population prior. This is a two-way choice of
      the responder (a broader or a sharper enrolled hypothesis), made after the responder has
      its own data, which costs at most a factor 2 on the false-accept bound (the bound is then
      2 x 10^(-accept_db/10); PROTOCOL.md section 7). Measured: best-of-two mean Bayes factor
      1.20 against public and 1.27 against population (audit, 3,600 draws each).

    `claim_used` is True when the second set was added. `claim` must hold a usable value for
    every public parameter the probes touch (pass it through `complete_claim`).
    """
    if stamp_changed is None:
        stamp_changed = claim is not None and claim.stamp != fingerprint.calibration_stamp
    hyps = _evidence.build_hypotheses(fingerprint, None, age_s, others, stamp_changed, now=now, drift_model=drift_model)
    snapshot = fingerprint.public
    if claim is None or (claim.stamp == snapshot.stamp and dict(claim.values) == dict(snapshot.values)):
        return hyps, False
    for h in _evidence.build_hypotheses(fingerprint, claim, age_s, others, stamp_changed, now=now, drift_model=drift_model):
        if h.name in ("public", "population") or h.name.startswith("other:"):
            hyps.append(dataclasses.replace(h, name=h.name + CLAIMED_SUFFIX))
    return hyps, True


# --- reset mixture ----------------------------------------------------------------------------
#
# Measured on IBM Heron backends on 2026-11-29 (spe/failures.md F1, F28, F29):
# * The calibration stamp is published minutes late. ibm_marrakesh was recalibrated between its
#   enrollment and its first attestation while the stamp still read as unchanged; trusting the
#   enrolled detuning gave minus 4400 to minus 5700 decibans for the honest device.
# * A single qubit can jump in frequency within minutes. On ibm_fez one patch of 24 cost minus
#   1100 to minus 1900 decibans while the other 23 gave plus 400 together.
# * At least one stamp change did not move detuning at all.
# So the stamp cannot decide alone. The enrolled hypothesis is a mixture that was fixed before the
# data: with probability `reset_prior` the device was recalibrated and every patch's
# calibration-epoch parameters follow the population prior; otherwise each patch independently
# keeps its enrolled values, or has jumped with probability PATCH_JUMP_PRIOR. A mixture of priors
# is a prior, so the false-accept bound is unchanged.
SELF_ATTESTATION_MAX_AGE_S = 1800.0
RESET_PRIOR_SAME_STAMP = 0.5
RESET_PRIOR_NEW_STAMP = 0.9
PATCH_JUMP_PRIOR = 0.1
# A group of probes can also stop following the model altogether (3 or 4 of 23 patches on
# ibm_marrakesh minutes after enrollment, with p-values down to 1e-24 even with detuning reset).
# Every hypothesis, the alternatives included, gives each group this prior probability of a flat
# distribution over the counts. Such a group then adds about 0 decibans either way. It is left
# out of the goodness-of-fit test, and more than MAX_JUNK_SHARE of the groups fails that test.
PATCH_JUNK_PRIOR = 0.05
MAX_JUNK_SHARE = 0.2
# An answer made of counts that follow no model at all (all zeros, uniform noise) would otherwise
# add about 0 decibans against every alternative and end INCONCLUSIVE instead of REJECT. The
# alternative "unmodelled" says every group is flat. Against it the enrolled mixture loses
# 10*log10(PATCH_JUNK_PRIOR) = minus 13 decibans for every group it has to call junk, and wins by
# a wide margin on every group that follows the fingerprint.
UNMODELLED = "unmodelled"
_RESET_NAME = "enrolled@reset"


def _components(obs: Sequence[Any], families: Mapping[str, ProbeFamily]) -> list[list[int]]:
    """Indices of observations grouped so that no hidden parameter is shared between groups."""
    parent = list(range(len(obs)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    owner: dict[str, int] = {}
    for i, o in enumerate(obs):
        fam = families[o.spec.family]
        for name in (*fam.strong_params(o.spec), *fam.weak_params(o.spec)):
            if name.split(":", 1)[0] not in HIDDEN_KINDS:
                continue
            if name in owner:
                parent[find(i)] = find(owner[name])
            else:
                owner[name] = i
    groups: dict[int, list[int]] = {}
    for i in range(len(obs)):
        groups.setdefault(find(i), []).append(i)
    return list(groups.values())


def reset_mixture_evidence(
    obs: Sequence[Any],
    fingerprint: Fingerprint,
    claim: PublicCalibration | None,
    age_s: float,
    others: Sequence[Fingerprint],
    families: Mapping[str, ProbeFamily],
    *,
    now: float | None = None,
    drift_model: _drift.DriftModel | None = None,
    quad: _evidence.QuadConfig | None = None,
) -> tuple[Evidence, _evidence.Hypothesis, bool, dict[str, Any]]:
    """Evidence with the enrolled hypothesis as the mixture described above.

    Returns (evidence, composite enrolled hypothesis, claim_used, info). The composite hypothesis
    takes, for every group of probes, the more probable of "kept" and "reset"; goodness of fit and
    the binding evidence are computed under it, over the groups that are not junk. `info` has
    `reset_prior`, `recalibration_inferred` (the all-reset branch is the more probable one),
    `groups`, `groups_reset` and `groups_junk`.
    """
    stamp_changed = claim is not None and claim.stamp != fingerprint.calibration_stamp
    pi = RESET_PRIOR_NEW_STAMP if stamp_changed else RESET_PRIOR_SAME_STAMP
    q, jk = PATCH_JUMP_PRIOR, PATCH_JUNK_PRIOR
    keep, claim_used = attestation_hypotheses(fingerprint, claim, age_s, others, now=now, drift_model=drift_model, stamp_changed=False)
    reset, _ = attestation_hypotheses(fingerprint, claim, age_s, others, now=now, drift_model=drift_model, stamp_changed=True)
    timing, disc = fingerprint.public.timing, fingerprint.discrepancy
    alts = [h.name for h in keep[1:]]
    hyps = [keep[0], dataclasses.replace(reset[0], name=_RESET_NAME), *keep[1:]]
    groups = _components(obs, families)
    e_patch = e_reset = 0.0
    a_sum = {a: 0.0 for a in alts}
    per: list[tuple[float, float, float]] = []  # (kept, reset, junk) log-likelihood of every group
    for idx in groups:
        specs = [obs[i].spec for i in idx]
        stats = [list(obs[i].stats) for i in idx]
        shots = [max((st.n for st in ss), default=1) for ss in stats]
        lm = _evidence.EvidenceModel(specs, shots, hyps, families, timing, disc, quad=quad).log_marginals(stats)
        lj = -sum(math.log(st.n + 1.0) for ss in stats for st in ss if st.n > 0)
        lk, lr = lm["enrolled"], lm[_RESET_NAME]
        per.append((lk, lr, lj))
        e_patch += float(np.logaddexp(np.logaddexp(math.log(1 - q - jk) + lk, math.log(q) + lr), math.log(jk) + lj))
        e_reset += float(np.logaddexp(math.log(1 - jk) + lr, math.log(jk) + lj))
        for a in alts:
            a_sum[a] += float(np.logaddexp(math.log(1 - jk) + lm[a], math.log(jk) + lj))
    inferred = math.log(pi) + e_reset > math.log(1 - pi) + e_patch
    log_enrolled = float(np.logaddexp(math.log(1 - pi) + e_patch, math.log(pi) + e_reset))
    identity = {a: _evidence.DB_PER_NAT * (log_enrolled - a_sum[a]) for a in alts}
    identity[UNMODELLED] = _evidence.DB_PER_NAT * (log_enrolled - sum(lj for _, _, lj in per))

    # The more probable account of every group, for goodness of fit and binding.
    # After an inferred recalibration every calibration-epoch parameter starts from its reset
    # prior, the ones no probe group measures included (the binding evidence uses those).
    base = reset[0] if inferred else keep[0]
    mean, var = dict(base.mean), dict(base.var)
    n_reset = n_junk = 0
    kept_obs: list[Any] = []
    for idx, (lk, lr, lj) in zip(groups, per):
        if inferred:
            scores = {"reset": math.log(1 - jk) + lr, "junk": math.log(jk) + lj}
        else:
            scores = {"keep": math.log(1 - q - jk) + lk, "reset": math.log(q) + lr, "junk": math.log(jk) + lj}
        state = max(scores, key=scores.get)  # type: ignore[arg-type]
        if state == "junk":
            n_junk += 1
            continue
        kept_obs += [obs[i] for i in idx]
        if state == "reset":
            n_reset += 1
            for i in idx:
                fam = families[obs[i].spec.family]
                for name in (*fam.strong_params(obs[i].spec), *fam.weak_params(obs[i].spec)):
                    if name in reset[0].mean and _drift.resets_on_stamp_change(stability(name)):
                        mean[name], var[name] = reset[0].mean[name], reset[0].var[name]
    composite = dataclasses.replace(keep[0], mean=mean, var=var)
    full = _evidence.compute_evidence(kept_obs or list(obs), [composite, *keep[1:]], families, timing, disc, quad=quad)
    worst = min(identity, key=lambda a: (identity[a], a))
    update: dict[str, Any] = {
        "identity_db": identity,
        "min_db": float(identity[worst]),
        "n_statistics": sum(1 for o in obs for st in o.stats if st.n > 0),
    }
    if not kept_obs or n_junk > max(1.0, MAX_JUNK_SHARE * len(groups)):
        update["gof_pvalue"] = 0.0  # too much of the answer does not follow any model
    ev = full.model_copy(update=update)
    info = {"reset_prior": pi, "recalibration_inferred": bool(inferred), "groups": len(groups), "groups_reset": n_reset, "groups_junk": n_junk}
    return ev, composite, claim_used, info


def _merge_claimed(ev: Evidence) -> Evidence:
    """Fold "<alt>@claimed" into "<alt>": the reported evidence is the smaller of the two."""
    merged: dict[str, float] = {}
    for name, db in ev.identity_db.items():
        base = name.removesuffix(CLAIMED_SUFFIX)
        merged[base] = db if base not in merged else min(merged[base], db)
    return ev.model_copy(update={"identity_db": merged})


def assess(
    challenge: Challenge,
    transcript: Transcript,
    fingerprint: Fingerprint,
    *,
    now: float,
    others: Sequence[Fingerprint] = (),
    families: Mapping[str, ProbeFamily] | None = None,
    drift_model: _drift.DriftModel | None = None,
    quad: _evidence.QuadConfig | None = None,
    accept_db: float = DEFAULT_ACCEPT_DB,
    reject_db: float = DEFAULT_REJECT_DB,
    robust: bool | None = None,
) -> Assessment:
    """Evidence and verdict of `transcript` for `challenge`. Pure: reads and writes no state.

    `robust` selects the enrolled hypothesis: True uses the mixture of `reset_mixture_evidence`
    (recalibrated or not, a qubit jumped or not, a probe group is junk or not); False uses the
    single hypothesis that the calibration stamp selects. None means True for every fingerprint
    whose provider is not "simulated". Real devices need the mixture: without it honest ibm_fez
    and ibm_marrakesh were rejected at minus 1000 to minus 6000 decibans minutes after
    enrollment. The simulated device has no late stamps and no jumping qubits, so its exact
    single hypothesis is kept there.

    * Enrollment age is `now - fingerprint.created_at` (not the transcript's own `received_at`,
      which whoever supplies the transcript controls).
    * The enrolled hypothesis and the alternatives are built from the public snapshot in the
      fingerprint. `transcript.job_metadata["claimed_public"]`, when present and different,
      adds the "public", "population" and "other" alternatives a second time under the claimed
      values; `identity_db` holds the smaller evidence of each pair (`attestation_hypotheses`).
      A claimed calibration stamp that differs from the fingerprint's resets calibration-epoch
      parameters of the enrolled hypothesis to the population prior. Claimed values that are
      missing or outside `CLAIM_BOUNDS` are replaced by the snapshot's (`complete_claim`), so
      an incomplete calibration from the provider does not make the transcript unusable.
    * `others`: other enrolled fingerprints; each becomes an "other:<id>" alternative.
    * For a challenge with L2 pairs, `binding` holds the binding evidence and its `db` is stored
      in `evidence.binding_db`. The verdict depends on the identity evidence only.
    * Every result must consist of well-formed counts whose `joint` agrees with its `registers`
      (`binding.check_result_counts`).
    * A grid coarser than `evidence.SAFE_STEP_SIGMAS` makes the transcript unusable
      (`evidence.QuadratureError`). The other quadrature issues (a joint integral without a
      proper mode, shared weak parameters treated per statistic) are listed in
      `Assessment.quadrature_issues` and in the certificate's limitations; they do not change
      the verdict (they occur in honest attestations, see "Reliability flags" in `evidence.py`).

    Raises TranscriptError when the transcript does not fit the challenge or its evidence
    cannot be computed (a missing prior or a numeric failure anywhere in the evaluation).
    """
    families = dict(families) if families is not None else default_families()
    if challenge.enrollment_id != fingerprint.enrollment_id:
        raise ProtocolError("challenge was issued for a different enrollment")
    if not math.isfinite(now):
        raise ValueError("now must be finite")
    age_s = max(0.0, float(now) - fingerprint.created_at)
    claim = claimed_public(transcript, fingerprint)
    replaced: list[str] = []
    if claim is not None:
        claim, replaced = complete_claim(claim, fingerprint.public)
    stamp_changed = claim is not None and claim.stamp != fingerprint.calibration_stamp
    # Everything below evaluates data from outside (counts, claimed calibration) against the
    # model. Whatever it cannot evaluate is a property of the transcript, not a crash: a missing
    # prior (KeyError), a value outside a model's domain (ValueError) or a numeric failure
    # (ArithmeticError: overflow, division by zero, numpy's FloatingPointError).
    try:
        obs = _evidence.observations(challenge, transcript, families)
        if not obs:
            raise TranscriptError("the challenge carries no probe statistics")
        for plan, res in zip(challenge.circuits, transcript.results):
            _binding.check_result_counts(plan, res, challenge.shots)
        if robust is None:
            robust = fingerprint.provider != "simulated"
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            if robust:
                ev, enrolled, claim_used, info = reset_mixture_evidence(
                    obs, fingerprint, claim, age_s, others, families, now=float(now), drift_model=drift_model, quad=quad
                )
            else:
                hyps, claim_used = attestation_hypotheses(fingerprint, claim, age_s, others, now=float(now), drift_model=drift_model)
                enrolled = hyps[0]
                ev = _evidence.compute_evidence(obs, hyps, families, fingerprint.public.timing, fingerprint.discrepancy, quad=quad)
                info = {"recalibration_inferred": False, "groups": 0, "groups_reset": 0, "groups_junk": 0}
        # The mixture evaluates every group several times, so the same issue can repeat.
        issues = list(dict.fromkeys(str(w.message) for w in caught if issubclass(w.category, _evidence.QuadratureWarning)))
        for w in caught:  # anything else is passed on to the caller's warning filters
            if not issubclass(w.category, _evidence.QuadratureWarning):
                warnings.warn_explicit(w.message, w.category, w.filename, w.lineno)
        bind = _binding.binding_evidence(challenge, transcript, fingerprint, enrolled)
        if bind is not None:
            ev = ev.model_copy(update={"binding_db": bind.db})
        ev = _merge_claimed(ev)
        ev = ev.model_copy(update={"min_db": float(min(ev.identity_db.values()))})
    except (ValueError, KeyError, ArithmeticError) as exc:
        raise TranscriptError(f"transcript cannot be evaluated: {type(exc).__name__}: {exc}") from exc
    verdict = _evidence.decide(ev, challenge, accept_db, reject_db)
    return Assessment(
        evidence=ev,
        verdict=verdict,
        binding=bind,
        stamp_changed=stamp_changed,
        n_others=sum(1 for name in ev.identity_db if name.startswith("other:")),
        claim_used=claim_used,
        claim_replaced=len(replaced),
        recalibration_inferred=info["recalibration_inferred"],
        groups=info["groups"],
        groups_reset=info["groups_reset"],
        groups_junk=info["groups_junk"],
        quadrature_issues=tuple(issues),
    )


def limitations_for(
    challenge: Challenge,
    fingerprint: Fingerprint,
    result: Assessment,
    *,
    provider: str,
    fetched_by_verifier: bool,
    age_s: float,
    accept_db: float = DEFAULT_ACCEPT_DB,
    max_exposure: int = 0,
    drift_is_default: bool = True,
) -> list[str]:
    """The limitation lines of a certificate, from binding level, provider and circumstances."""
    ev = result.evidence
    out = [
        (
            "Identity evidence is a Bayes factor against the listed alternatives only (ideal, public-calibration "
            "noise model, population, other enrolled devices). A responder who knows the hidden parameters, for "
            "example from its own access to the device or from earlier attestations, is not excluded."
        ),
        (
            f"The false-accept bound 10^(-{accept_db:g}/10) holds for data distributed as one of the modelled "
            "alternatives and relies on the approximations documented in qattest.evidence."
        ),
        (
            "Only the margins over 'population' and 'other:<id>' separate one device from another. The margins "
            "over 'public' and 'ideal' show that the responder is not a simulator built from the published calibration."
        ),
    ]
    if provider == "simulated":
        out.append(
            "Provider is simulated: the enrolled 'device' is a software model with synthetic hidden parameters. "
            "This certificate is not evidence about any physical hardware."
        )
    else:
        out.append(
            "The forward model, its discrepancy calibration and the hidden-parameter statistics were developed "
            "on a simulated device; their accuracy on this hardware is only as good as the enrollment's "
            "held-out check. The held-out check uses the same job as the fit. On ibm_fez the spread measured "
            "against a second job was about 5 times larger (0.041 against 0.008)."
        )
    if drift_is_default:
        out.append("Drift rates are protocol defaults, not measurements of this device.")
    level = challenge.binding
    if level == BindingLevel.NONE:
        out.append("No payload binding: this certificate concerns the probe circuits of one job and no other job or circuit.")
    elif level == BindingLevel.JOB:
        out.append(
            "L0 (job) binding: payload and probe circuits were submitted as one job in a nonce-derived order. "
            "Nothing in the results links a payload circuit to the device; a provider that routes circuits "
            "individually can answer the probes on the enrolled device and the payload elsewhere."
        )
    elif level == BindingLevel.CIRCUIT:
        out.append(
            "L1 (circuit) binding: probes ran on spectator qubits inside the payload circuits, on qubits not "
            "coupled to the payload. The payload results are not statistically linked to the spectators; a "
            "provider that splits a circuit by qubit can execute spectators and payload on different devices."
        )
    else:
        out.append(
            "L2 (correlated) binding: binding_db is the evidence that spectator bits depend on the measured bit "
            "of the coupled payload qubit through the enrolled ZZ shift. It covers only those payload qubits, "
            "and a responder who resamples the spectator conditional on forged payload bits passes."
        )
        if result.binding is not None and result.binding.db < BINDING_SUPPORT_DB:
            out.append(
                f"binding_db is {result.binding.db:.1f} dB: the L2 correlation is not established by this data "
                "(weak ZZ, short window, few shots, or spectator and payload bits from different executions)."
            )
        out.append(
            "binding_db does not enter the verdict. The L2 window alters the payload results: payload qubits "
            "relax while they idle over the window (about window / T1 per excited qubit), and the measured bit "
            "of each paired payload qubit flips together with its spectator's at the pair's correlated-readout rate."
        )
    if level in (BindingLevel.CIRCUIT, BindingLevel.CORRELATED) and any(c.kind == "probe" for c in challenge.circuits):
        out.append("Part of the identity evidence comes from standalone probe circuits, not from spectators inside payload circuits.")
    if not fetched_by_verifier:
        out.append("The results were supplied by the caller; the verifier did not fetch them from the provider.")
    if result.claim_used:
        out.append(
            "The public-calibration, population and other-device alternatives were evaluated twice, with the "
            "public calibration stored at enrollment and with the calibration supplied with the results; the "
            "smaller evidence is reported. The supplied calibration comes from the party under test."
        )
    else:
        out.append(
            "The alternatives use the public calibration stored at enrollment (no different current calibration "
            "came with the results); an imitation built from a newer public calibration is covered only through "
            "the staleness variance of the public parameters."
        )
    if result.claim_replaced:
        out.append(
            f"The calibration supplied with the results lacked a usable value for {result.claim_replaced} public "
            "parameter(s) (missing or out of range); the values stored at enrollment were used for them."
        )
    if result.groups_reset:
        out.append(
            f"For {result.groups_reset} of {result.groups} probe groups the data fit a reset detuning better than the "
            "enrolled one"
            + (" (the device as a whole looks recalibrated since enrollment)" if result.recalibration_inferred else "")
            + ". Those groups count through ZZ only. The enrolled hypothesis allows this before seeing the data: a "
            "whole-device recalibration with a fixed prior probability, and otherwise a 1 in 10 chance per group "
            "that a qubit jumped in frequency."
        )
    if result.groups_junk:
        out.append(
            f"{result.groups_junk} of {result.groups} probe groups followed no model (not the enrolled fingerprint and not "
            "an alternative) and were set aside. They add no evidence against the device alternatives and count "
            f"against the enrolled device under '{UNMODELLED}'. More than {MAX_JUNK_SHARE:.0%} of such groups "
            "(and at least 2) fails the goodness-of-fit test."
        )
    if result.stamp_changed:
        out.append(
            "The provider's calibration stamp differs from the enrollment's."
            + (
                " The enrolled hypothesis then gives a recalibration of the whole device a prior probability of "
                f"{RESET_PRIOR_NEW_STAMP:g}. Probe groups whose data fit a reset count through ZZ only; the "
                "counts are stated above."
                if result.groups
                else " Calibration-epoch parameters (delta, eps) were reset to the population prior and are not "
                "used as identity evidence. The identity evidence of this result comes from ZZ alone."
            )
            + " Only the 'paired' challenge profile measures ZZ without knowing the detuning."
        )
    if challenge.stale:
        out.append(
            f"The challenge was flagged stale at issue (expected evidence {challenge.expected_db:.1f} dB, below "
            "the accept threshold): the enrollment is too old or the shots are too few. Use more shots or re-enroll."
        )
    if result.quadrature_issues:
        out.append(
            f"The evidence integrals reported {len(result.quadrature_issues)} reliability issue(s) (first: "
            f"{result.quadrature_issues[0]}). They are stated here and did not change the verdict."
        )
    if ev.gof_pvalue < _evidence.GOF_MIN_PVALUE:
        out.append(f"Goodness of fit under the enrolled fingerprint failed (p = {ev.gof_pvalue:.2g}).")
    if result.n_others == 0:
        out.append("No other enrolled device of the same layout was available as an alternative.")
    if max_exposure > 0:
        out.append(
            f"Some probed parameters have been exposed in {max_exposure} earlier attestation probes since "
            "enrollment; an eavesdropper of those jobs learns about them."
        )
    out.append(f"Enrollment age at verification: {age_s:.0f} s.")
    return out


def _plain(value: Any) -> Any:
    """JSON stand-in for a value `json` cannot encode: the Python number of a numpy scalar, else `str`."""
    item = getattr(value, "item", None)
    if callable(item):
        try:
            number = item()
        except Exception:  # noqa: BLE001 - not a scalar after all
            return str(value)
        if isinstance(number, (bool, int, float, str)):
            return number
    return str(value)


def _accepts_keyword(fn: Callable, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


class Verifier:
    """Registry, keys and probe families of one qattest home, and the protocol steps on top.

    Args:
        home: qattest home directory (default: `QATTEST_HOME` or `~/.qattest`).
        keys: signing key; default: the key stored in `home`, created on first use.
        families: probe families by name (default: all registered families).
        drift_model: drift constants (default: PROTOCOL.md defaults).
        accept_db, reject_db: decision thresholds in decibans.
        quad: quadrature settings of the evidence computation.
        expected_db_sims: simulated honest attestations used to fill `Challenge.expected_db`.
            With the default of 4, `create_challenge` took 6 to 15 s per default challenge on a
            quick fake_torino enrollment (0.02 s with 0). 0 skips the estimate: `expected_db` is
            then 0.0 and the challenge is never flagged stale. The estimate is too high after a
            recalibration (measured 34 to 45 dB expected against 21 to 22 dB obtained), so a
            challenge issued then is not flagged stale although it ends INCONCLUSIVE.
        max_others: at most this many other enrolled fingerprints (most recent first) are used as
            "other:<id>" alternatives.
        clock: source of unix time when a method is called without `now`.
    """

    def __init__(
        self,
        home: PathLike | None = None,
        *,
        keys: KeyPair | None = None,
        families: Mapping[str, ProbeFamily] | None = None,
        drift_model: _drift.DriftModel | None = None,
        accept_db: float = DEFAULT_ACCEPT_DB,
        reject_db: float = DEFAULT_REJECT_DB,
        quad: _evidence.QuadConfig | None = None,
        expected_db_sims: int = DEFAULT_EXPECTED_DB_SIMS,
        max_others: int = DEFAULT_MAX_OTHERS,
        clock: Callable[[], float] = time.time,
    ):
        if not reject_db < accept_db:
            raise ValueError("reject_db must be below accept_db")
        self.registry = Registry(home)
        self.keys = keys if keys is not None else load_or_create_keys(self.registry.home)
        self.families = dict(families) if families is not None else default_families()
        self.drift_model = drift_model
        self.accept_db = float(accept_db)
        self.reject_db = float(reject_db)
        self.quad = quad
        self.expected_db_sims = int(expected_db_sims)
        self.max_others = int(max_others)
        self.clock = clock

    # ------------------------------------------------------------------ helpers

    @property
    def public_key(self) -> str:
        return self.keys.public_hex

    def _now(self, now: float | None) -> float:
        t = float(self.clock() if now is None else now)
        if not math.isfinite(t):
            raise ValueError("now must be finite")
        return t

    def fingerprint(self, enrollment_id: str) -> Fingerprint:
        """Stored fingerprint, signature checked against this verifier's key."""
        return self.registry.load_fingerprint(enrollment_id, trusted_pubkey=self.keys.public_hex)

    def enrollments(self, backend: str | None = None) -> list[str]:
        return self.registry.list_fingerprints(backend)

    def others_for(self, fingerprint: Fingerprint) -> list[Fingerprint]:
        """Other enrolled devices usable as alternatives: fingerprints signed by this verifier
        with the same layout and a different backend name (another enrollment of the same
        backend is the same device, not an alternative). Most recent first, at most `max_others`."""
        out = []
        for eid in self.registry.list_fingerprints():
            if eid == fingerprint.enrollment_id:
                continue
            try:
                fp = self.fingerprint(eid)
            except IntegrityError:
                continue
            if fp.backend != fingerprint.backend and same_topology(fp.public, fingerprint.public):
                out.append(fp)
        out.sort(key=lambda f: (-f.created_at, f.enrollment_id))
        return out[: self.max_others]

    def _log(self, event: str, now: float, **fields: Any) -> dict:
        return self.registry.append_attempt({"event": event, **fields}, now=now)

    # ------------------------------------------------------------------ enrollment

    def enroll(
        self,
        provider: DeviceProvider,
        backend: str,
        profile: str = "standard",
        *,
        now: float | None = None,
        **kwargs: Any,
    ) -> Fingerprint:
        """Enroll `backend`, sign the fingerprint with this verifier's key and store it.

        `kwargs` go to `enroll.enroll` (shots, attestability_sims, ..., and e.g. `confirm=True`
        for a provider that spends QPU time). `Fingerprint.provider` is the provider's
        `provider_name` ("simulated" or "ibm").
        """
        if provider.provider_name not in PROVIDERS:
            raise ProtocolError(f"provider_name must be one of {PROVIDERS}, got {provider.provider_name!r}")
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", _evidence.QuadratureWarning)  # attestability estimate only
            fp = _enroll.enroll(provider, backend, profile=profile, now=now, **kwargs)
        fp = sign_fingerprint(fp, self.keys)
        # Pinned to the signing key, as `fingerprint()` does when loading: a Verifier constructed
        # with `keys=` other than the key stored in its home must be able to store what it signed.
        self.registry.save_fingerprint(fp, trusted_pubkey=self.keys.public_hex)
        self._log(
            "enroll",
            self._now(now),
            enrollment_id=fp.enrollment_id,
            backend=fp.backend,
            provider=fp.provider,
            profile=profile,
            fingerprint_sha256=fingerprint_hash(fp),
            patches=len(fp.patches),
            shots_total=fp.shots_total,
        )
        return fp

    # ------------------------------------------------------------------ challenge

    def create_challenge(
        self,
        enrollment_id: str,
        *,
        binding: BindingLevel | str = BindingLevel.NONE,
        payload: Sequence[Any] | None = None,
        shots: int = DEFAULT_SHOTS,
        profile: str = "default",
        external_entropy: bytes = b"",
        ttl: float = DEFAULT_TTL_S,
        now: float | None = None,
        public: PublicCalibration | None = None,
        **options: Any,
    ) -> tuple[Challenge, list]:
        """Issue a single-use challenge for an enrollment; returns (Challenge, circuits).

        Args:
            binding: "none", "job", "circuit" or "correlated" (the last three need `payload`).
            payload: user circuits, physical and native, measured at the end.
            shots: shots per circuit.
            profile: family-weight profile, a key of `challenge.FAMILY_WEIGHTS`.
            external_entropy: mixed into the nonce together with 32 bytes of OS randomness.
            ttl: seconds until the challenge expires (results must be verified before that);
                finite and > 0.
            public: the provider's current public calibration, if known; a changed stamp is
                taken into account in `expected_db`.
            options: `n_circuits`, `max_patches`, `n_probe_circuits`, `tau_b_s`, `max_pairs`
                (see `binding.build_challenge`).

        The circuits are returned in submission order and are not stored; the stored challenge
        holds their hashes. `expected_db` is estimated with `expected_db_sims` simulations.
        """
        ttl = float(ttl)
        if not (math.isfinite(ttl) and ttl > 0.0):
            raise ValueError(f"ttl must be a finite number of seconds > 0, got {ttl!r}")
        if profile not in _challenge.FAMILY_WEIGHTS:
            raise ValueError(f"unknown profile {profile!r}; known: {sorted(_challenge.FAMILY_WEIGHTS)}")
        fp = self.fingerprint(enrollment_id)
        t = self._now(now)
        nonce = _challenge.make_nonce(fp.backend, fp.enrollment_id, t, external_entropy)
        fn = None
        if self.expected_db_sims > 0:
            fn = partial(
                _evidence.expected_db_for_challenge,
                families=self.families,
                public=public,
                others=self.others_for(fp),
                drift_model=self.drift_model,
                n_sim=self.expected_db_sims,
                quad=self.quad,
            )
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", _evidence.QuadratureWarning)
            challenge, circuits = _binding.build_challenge(
                fp,
                nonce=nonce,
                issued_at=t,
                ttl=ttl,
                shots=shots,
                binding=binding,
                payload=payload,
                profile=profile,
                expected_db_fn=fn,
                accept_db=self.accept_db,
                **options,
            )
        self.registry.save_challenge(challenge)
        self._log(
            "challenge",
            t,
            challenge_id=challenge.challenge_id,
            enrollment_id=enrollment_id,
            binding=challenge.binding.value,
            circuits=len(challenge.circuits),
            shots=challenge.shots,
            expected_db=challenge.expected_db,
            stale=challenge.stale,
        )
        return challenge, circuits

    def _stored(self, challenge: Challenge | str) -> Challenge:
        cid = challenge if isinstance(challenge, str) else challenge.challenge_id
        stored = self.registry.load_challenge(cid)
        if not isinstance(challenge, str) and stored != challenge:
            raise ProtocolError("the challenge differs from the one stored under its id")
        return stored

    def submit(
        self,
        provider: DeviceProvider,
        challenge: Challenge,
        circuits: Sequence[Any],
        confirm: bool = False,
        *,
        now: float | None = None,
    ) -> JobHandle:
        """Send the circuits of an issued challenge to `challenge.backend` as one job.

        The circuits must be exactly those of the challenge (hashes, order). `confirm` is passed
        to providers whose `submit` takes it (those that spend QPU time refuse without it).
        Refuses a challenge that is unknown here, already verified, or expired. A challenge that
        is still unused can be submitted more than once; callers that must not repeat a
        submission keep their own record (the MCP server does, per challenge).

        Raises SubmittedNotLogged (carrying the job handle) if the provider accepted the job and
        the attempt log could not be written afterwards.
        """
        stored = self._stored(challenge)
        t = self._now(now)
        if self.registry.is_used(stored.challenge_id):
            raise ChallengeError(f"challenge {stored.challenge_id!r} was already used")
        if t > stored.expires_at:
            raise ChallengeError(f"challenge {stored.challenge_id!r} has expired")
        circuits = list(circuits)
        hashes = [circuit_hash(c) for c in circuits]
        if hashes != [c.circuit_hash for c in stored.circuits]:
            raise ProtocolError("the circuits are not the circuits of this challenge (hashes or order differ)")
        kwargs: dict[str, Any] = {"tags": ("qattest", "attest", stored.challenge_id[:16])}
        if _accepts_keyword(provider.submit, "confirm"):
            kwargs["confirm"] = bool(confirm)
        handle = provider.submit(stored.backend, circuits, stored.shots, **kwargs)
        try:
            self._log(
                "submit",
                t,
                challenge_id=stored.challenge_id,
                job_id=handle.job_id,
                backend=handle.backend,
                provider=handle.provider,
            )
        except Exception as exc:
            raise SubmittedNotLogged(handle, exc) from exc
        return handle

    # ------------------------------------------------------------------ verification

    def fetch_transcript(
        self, provider: DeviceProvider, challenge: Challenge | str, job_id: str, *, now: float | None = None
    ) -> Transcript:
        """Build the transcript of a finished job. Raises JobNotDone while it is queued or running.

        `job_metadata` records the provider label of the job ("simulated" or "ibm"), the
        provider's current public calibration (key "claimed_public"; treated as a claim of the
        party under test, see `attestation_hypotheses`) and, if the provider has
        `job_metadata(job_id)`, what it reports about the job (key "job"), reduced to plain JSON
        data (numpy scalars become numbers, anything else that is not a JSON type its `str`).

        Raises ProtocolError if the provider reports the job as DONE but cannot deliver its
        result (`providers.base.ResultUnavailable` and similar); nothing is consumed then.
        """
        stored = self._stored(challenge)
        handle = provider.status(job_id)
        if handle.status != "DONE":
            if handle.status in ("ERROR", "CANCELLED"):
                raise ProtocolError(f"job {job_id} ended with status {handle.status}")
            raise JobNotDone(job_id, handle.status)
        try:
            results = list(provider.result(job_id))
        except ProtocolError:
            raise
        except Exception as exc:
            raise ProtocolError(f"the result of job {job_id} could not be read: {type(exc).__name__}: {exc}") from exc
        meta: dict[str, Any] = {PROVIDER_KEY: handle.provider}
        meta[CLAIMED_PUBLIC_KEY] = provider.public_calibration(stored.backend).model_dump(mode="json")
        if hasattr(provider, "job_metadata"):
            try:
                # Plain JSON data only: a datetime could not be hashed and a numpy scalar could not
                # be serialised with the transcript. allow_nan=False: NaN cannot be hashed either.
                job_meta = json.loads(json.dumps(provider.job_metadata(job_id), default=_plain, allow_nan=False))
                canonical_bytes(job_meta)  # must be hashable with the transcript
                meta["job"] = job_meta
            except Exception:  # noqa: BLE001, S110
                pass
        return Transcript(
            challenge_id=stored.challenge_id,
            job_id=job_id,
            backend_reported=handle.backend,
            received_at=self._now(now),
            results=results,
            job_metadata=meta,
        )

    def _provider_label(self, transcript: Transcript, fp: Fingerprint) -> str:
        """Provider recorded in the certificate. A job labelled "simulated" (or unlabelled) can
        only be certified against a simulated enrollment."""
        label = transcript.job_metadata.get(PROVIDER_KEY)
        if label is None:
            label = "simulated" if fp.provider == "simulated" else None
        if label not in PROVIDERS:
            raise TranscriptError(
                "the transcript does not say which provider ran the job; it cannot be certified "
                f"against a {fp.provider!r} enrollment"
            )
        if label != fp.provider:
            raise TranscriptError(f"the job ran on a {label!r} provider but the enrollment is {fp.provider!r}")
        return label

    def _check_transcript(self, challenge: Challenge, transcript: Transcript) -> None:
        if transcript.challenge_id != challenge.challenge_id:
            raise TranscriptError("transcript belongs to a different challenge")
        planned = [c.circuit_hash for c in challenge.circuits]
        if [r.circuit_hash for r in transcript.results] != planned:
            raise TranscriptError("transcript results do not match the challenge circuits (hashes or order)")
        if any(r.shots != challenge.shots for r in transcript.results):
            raise TranscriptError(f"every result must have {challenge.shots} shots")
        if transcript.backend_reported != challenge.backend:
            raise TranscriptError(
                f"the job is reported to have run on {transcript.backend_reported!r}; "
                f"the challenge was issued for {challenge.backend!r}"
            )

    def apply_self_attestation(
        self, challenge: Challenge | str, transcript: Transcript, *, now: float | None = None
    ) -> Fingerprint:
        """Recalibrate an enrollment's `discrepancy` from one honest answer and store the result.

        Run one challenge (the "paired" profile is enough, about 3 QPU seconds on IBM hardware)
        right after enrollment, on the device that was just enrolled, and pass its transcript
        here before using the enrollment. The discrepancy from held-out circuits inside the
        enrollment job is too small on hardware: honest ibm_fez answers with plus 290 to plus 360
        decibans of evidence failed the goodness-of-fit test until this step was applied, after
        which 6 of 6 honest answers on 3 devices were accepted. Only the probe families the
        challenge carries are calibrated (Ramsey for "paired"). The step is allowed once per
        enrollment, on an unused and unexpired challenge, within 30 minutes of enrollment, before
        any certificate exists for the enrollment, and not after a calibration stamp change;
        otherwise ProtocolError. The values only grow. The
        fingerprint keeps its enrollment id and is signed and stored again. The challenge is not
        consumed. Only call this for an answer you know came from the enrolled device.
        """
        stored = self._stored(challenge)
        fp = self.fingerprint(stored.enrollment_id)
        t = self._now(now)
        records = [e.get("record") or {} for e in self.registry.read_log()]
        if any(r.get("event") == "self_attestation" and r.get("enrollment_id") == fp.enrollment_id for r in records):
            raise ProtocolError("this enrollment already had its calibrating run; a second one is refused")
        if any(r.get("event") == "verify" and r.get("enrollment_id") == fp.enrollment_id for r in records):
            raise ProtocolError(
                "a certificate was already issued for this enrollment; calibrating now would change the "
                "fingerprint those certificates name. Enroll again instead"
            )
        if self.registry.is_used(stored.challenge_id):
            raise ProtocolError("the challenge was already verified; a calibrating run needs an unused challenge")
        if t > stored.expires_at:
            raise ProtocolError("the challenge has expired")
        if t - fp.created_at > SELF_ATTESTATION_MAX_AGE_S:
            raise ProtocolError(
                f"the enrollment is older than {SELF_ATTESTATION_MAX_AGE_S / 60:.0f} minutes; drift since then "
                "would be absorbed into the noise allowance. Enroll again instead"
            )
        self._check_transcript(stored, transcript)
        claim = (transcript.job_metadata.get(CLAIMED_PUBLIC_KEY) or {}).get("stamp")
        if claim is not None and claim != fp.calibration_stamp:
            raise ProtocolError("the backend was recalibrated since enrollment; enroll again instead of calibrating")
        obs = [(o.spec, o.stats) for o in _evidence.observations(stored, transcript, self.families)]
        disc = _enroll.discrepancy_from_self_attestation(fp, obs, self.families)
        new = sign_fingerprint(fp.model_copy(update={"discrepancy": disc, "signature": None, "signer_pubkey": None}), self.keys)
        self.registry.save_fingerprint(new, overwrite=True, trusted_pubkey=self.keys.public_hex)
        self._log(
            "self_attestation",
            t,
            families=sorted({spec.family for spec, _ in obs}),
            enrollment_id=new.enrollment_id,
            challenge_id=stored.challenge_id,
            discrepancy_before=dict(fp.discrepancy),
            discrepancy_after=dict(disc),
        )
        return new

    def self_calibrated(self, enrollment_id: str) -> bool:
        """Whether `apply_self_attestation` has been applied to this enrollment (read from the log).

        A hardware enrollment that has not had this step carries the discrepancy of the enrollment
        job alone, which was up to 15 times too small on IBM Heron devices.
        """
        records = (e.get("record") or {} for e in self.registry.read_log())
        return any(r.get("event") == "self_attestation" and r.get("enrollment_id") == enrollment_id for r in records)

    def assess(self, challenge: Challenge | str, transcript: Transcript, *, now: float | None = None) -> Assessment:
        """Evidence and verdict of a transcript without consuming the challenge or recording
        anything (module-level `assess` with this verifier's settings and registry)."""
        stored = self._stored(challenge)
        fp = self.fingerprint(stored.enrollment_id)
        self._check_transcript(stored, transcript)
        return self._assess(stored, transcript, fp, self._now(now), self.others_for(fp))

    def _assess(self, challenge, transcript, fp, now, others) -> Assessment:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", _evidence.QuadratureWarning)
            return assess(
                challenge,
                transcript,
                fp,
                now=now,
                others=others,
                families=self.families,
                drift_model=self.drift_model,
                quad=self.quad,
                accept_db=self.accept_db,
                reject_db=self.reject_db,
            )

    def verify(
        self,
        challenge_id: str,
        transcript: Transcript | None = None,
        *,
        provider: DeviceProvider | None = None,
        job_id: str | None = None,
        now: float | None = None,
    ) -> Certificate:
        """Judge the answer to a challenge and return a signed certificate.

        Pass either `transcript`, or `provider` and `job_id` (the results are then fetched here).
        The certificate is issued for every verdict (ACCEPT, REJECT, INCONCLUSIVE, STALE).

        Raises:
            registry.NotFoundError: the challenge was not issued by this verifier.
            JobNotDone: the job is still queued or running (nothing is consumed).
            registry.ChallengeReplayError / ChallengeExpiredError: the challenge was already
                verified once, or `now` is past its expiry.
            TranscriptError: the transcript does not fit the challenge or the enrollment's
                provider, or its evidence cannot be computed. The challenge is consumed.
            ProtocolError: any other failure while judging the transcript (reported as
                "internal error", with the cause chained). The challenge is consumed.

        Once the challenge is marked used, every way out of this method other than a returned
        certificate appends one "refused" entry to the attempt log. The exception is a failure
        of the attempt log itself: then the log's exception is raised and no certificate is
        returned.
        """
        if (transcript is None) == (provider is None or job_id is None):
            raise ValueError("pass either a transcript, or a provider and a job_id")
        t = self._now(now)
        challenge = self.registry.load_challenge(challenge_id)
        fetched = transcript is None
        if transcript is None:
            assert provider is not None and job_id is not None  # checked above
            transcript = self.fetch_transcript(provider, challenge, job_id, now=t)
        try:
            self.registry.mark_used(challenge_id, now=t)
        except ChallengeError as exc:
            self._log("refused", t, challenge_id=challenge_id, job_id=transcript.job_id, reason=str(exc))
            raise
        try:
            fp = self.fingerprint(challenge.enrollment_id)
            self._check_transcript(challenge, transcript)
            label = self._provider_label(transcript, fp)
            others = self.others_for(fp)
            result = self._assess(challenge, transcript, fp, t, others)
            ev = result.evidence
            if not all(math.isfinite(v) for v in (ev.min_db, ev.gof_pvalue, *ev.identity_db.values())):
                raise TranscriptError("the evidence is not a finite number; no certificate can be issued")
        except (ProtocolError, NotFoundError, IntegrityError) as exc:
            self._log("refused", t, challenge_id=challenge_id, job_id=transcript.job_id, reason=str(exc))
            raise
        except Exception as exc:
            reason = f"internal error: {type(exc).__name__}: {exc}"
            self._log("refused", t, challenge_id=challenge_id, job_id=transcript.job_id, reason=reason)
            raise ProtocolError(f"the transcript could not be evaluated ({reason})") from exc

        # The probes have run, so the exposure counters are raised before anything else; a failure
        # from here on is still logged as a refusal.
        try:
            probed = [
                name
                for plan in challenge.circuits
                for spec in plan.specs
                for name in self.families[spec.family].strong_params(spec)
            ] + _binding.binding_parameters(challenge)
            before = self.registry.exposure(fp.enrollment_id)
            max_exposure = max((before.get(name, 0) for name in probed), default=0)
            self.registry.add_exposure(fp.enrollment_id, probed)
            limitations = limitations_for(
                challenge,
                fp,
                result,
                provider=label,
                fetched_by_verifier=fetched,
                age_s=max(0.0, t - fp.created_at),
                accept_db=self.accept_db,
                max_exposure=max_exposure,
                drift_is_default=self.drift_model is None,
            )
            try:
                cert = build_certificate(
                    challenge,
                    transcript,
                    fp,
                    ev,
                    result.verdict,
                    self.keys,
                    provider=label,
                    limitations=limitations,
                    now=t,
                    accept_db=self.accept_db,
                    reject_db=self.reject_db,
                )
            except ValueError as exc:  # e.g. transcript metadata that cannot be hashed
                raise TranscriptError(f"no certificate can be issued: {exc}") from exc
        except TranscriptError as exc:
            self._log("refused", t, challenge_id=challenge_id, job_id=transcript.job_id, reason=str(exc))
            raise
        except Exception as exc:
            reason = f"internal error: {type(exc).__name__}: {exc}"
            self._log("refused", t, challenge_id=challenge_id, job_id=transcript.job_id, reason=reason)
            raise ProtocolError(f"no certificate was issued ({reason})") from exc
        self._log(
            "verify",
            t,
            challenge_id=challenge_id,
            enrollment_id=fp.enrollment_id,
            job_id=transcript.job_id,
            provider=label,
            binding=challenge.binding.value,
            verdict=cert.body.verdict.value,
            min_db=ev.min_db,
            identity_db=dict(ev.identity_db),
            gof_pvalue=ev.gof_pvalue,
            binding_evidence=None if result.binding is None else result.binding.to_dict(),
            transcript_sha256=cert.body.transcript_sha256,
            certificate_signature=cert.signature,
            fetched_by_verifier=fetched,
        )
        return cert

    # ------------------------------------------------------------------ re-verification

    def recompute(self, body: CertificateBody, transcript: Transcript, fingerprint: Fingerprint) -> Evidence:
        """Evidence recomputed from stored state, usable as `verify_certificate(recompute=...)`.

        Uses the stored challenge `body.challenge_id`, the time `body.issued_at`, and as
        alternatives exactly the stored fingerprints named in `body.evidence.identity_db`.
        """
        challenge = self.registry.load_challenge(body.challenge_id)
        others = [
            self.fingerprint(key.split(":", 1)[1]) for key in sorted(body.evidence.identity_db) if key.startswith("other:")
        ]
        result = self._assess(challenge, transcript, fingerprint, body.issued_at, others)
        return result.evidence

    def check_certificate(
        self, cert: Certificate, transcript: Transcript | None = None, *, recompute: bool = True
    ) -> VerificationResult:
        """`certificate.verify_certificate` pinned to this verifier's key, with the stored
        fingerprint and, when a transcript is given and `recompute` is true, recomputed evidence."""
        try:
            fp: Fingerprint | None = self.fingerprint(cert.body.enrollment_id)
        except (NotFoundError, IntegrityError, ValueError):
            fp = None
        fn = self.recompute if (recompute and transcript is not None and fp is not None) else None
        return verify_certificate(
            cert, trusted_pubkey=self.keys.public_hex, transcript=transcript, fingerprint=fp, recompute=fn
        )


__all__ = [
    "Assessment",
    "JobNotDone",
    "ProtocolError",
    "SubmittedNotLogged",
    "TranscriptError",
    "Verifier",
    "assess",
    "attestation_hypotheses",
    "claimed_public",
    "complete_claim",
    "default_families",
    "limitations_for",
    "same_topology",
    "transcript_hash",
]
