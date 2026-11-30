"""Challenge derivation (docs/PROTOCOL.md section 6).

Every choice (patches per circuit, probe family per patch, probe settings, circuit order) is
drawn from `Drbg(nonce, ...)`, so a stored `Challenge` can be re-derived and its circuits rebuilt
bit for bit. `expected_db` needs the evidence module; pass `expected_db_fn(fingerprint, challenge)`
to fill it, otherwise it is 0.0 and `stale` is False.
"""
from __future__ import annotations

import hashlib
import math
import os
import struct
from collections.abc import Callable

from . import probes, topology
from .canonical import circuit_hash, object_hash
from .drbg import Drbg
from .interfaces import ProbeFamily
from .program import assemble, program_duration
from .types import (
    BindingLevel,
    Challenge,
    CircuitPlan,
    Fingerprint,
    Patch,
    ProbeSpec,
    PublicCalibration,
)

# Relative probability of each family per (patch, circuit). Unlisted registered families get 1.
FAMILY_WEIGHTS: dict[str, dict[str, int]] = {
    "default": {"ramsey": 2, "amplify": 1, "readout": 1},
    "paired": {"ramsey": 1, "amplify": 0, "readout": 0},
}
# The "paired" profile (see `_paired_set`). Measured on ibm_fez on 2026-11-29: after a calibration
# stamp change an honest device was accepted in 3 percent of default challenges and in 100 percent
# of paired ones (spe/failures.md F15, spe/prediction-log.md round r04).
PAIRED_PROFILE = "paired"
PAIRED_CIRCUITS = 4
PAIRED_TAU_MIN_S = 8e-6  # ZZ phase is zz * tau; shorter delays carry almost no ZZ information
SAMPLE_TRIES = 8  # attempts per family to find settings whose strong parameters are enrolled
ACCEPT_DB = 30.0
NONCE_BYTES = 32

ExpectedDbFn = Callable[[Fingerprint, Challenge], float]


def make_nonce(backend: str, enrollment_id: str, issued_at: float, external_entropy: bytes = b"") -> bytes:
    """32-byte nonce: SHA256(os.urandom(32) || external_entropy || backend || enrollment_id || issued_at).

    Fields are length-prefixed; `issued_at` (unix seconds) is encoded as a big-endian double.
    """
    h = hashlib.sha256()
    for part in (os.urandom(32), bytes(external_entropy), backend.encode(), enrollment_id.encode(), struct.pack(">d", float(issued_at))):
        h.update(len(part).to_bytes(4, "big"))
        h.update(part)
    return h.digest()


def nonce_bytes(nonce: bytes | str) -> bytes:
    """The nonce as bytes (hex strings are decoded); at least 16 bytes."""
    raw = bytes.fromhex(nonce) if isinstance(nonce, str) else bytes(nonce)
    if len(raw) < 16:
        raise ValueError("nonce must be at least 16 bytes")
    return raw


def challenge_id(raw: bytes, fingerprint: Fingerprint) -> str:
    """Id of the challenge with nonce `raw` for `fingerprint`: depends on the nonce, the
    enrollment id and the backend only."""
    return object_hash(["qattest.challenge_id/1", raw, fingerprint.enrollment_id, fingerprint.backend])[:32]


# Earlier private names, kept for callers that still use them.
_nonce_bytes = nonce_bytes


def family_weights(profile: str) -> list[tuple[ProbeFamily, int]]:
    """(family, weight) for every registered family, sorted by name. Unknown profiles raise ValueError."""
    if profile not in FAMILY_WEIGHTS:
        raise ValueError(f"unknown challenge profile {profile!r}; known: {sorted(FAMILY_WEIGHTS)}")
    w = FAMILY_WEIGHTS[profile]
    return [(f, int(w.get(f.name, 1))) for f in probes.all() if int(w.get(f.name, 1)) > 0]


def _family_order(drbg: Drbg, weighted: list[tuple[ProbeFamily, int]]) -> list[ProbeFamily]:
    """Weighted random order without replacement."""
    pool = list(weighted)
    out = []
    while pool:
        r = drbg.randbelow(sum(w for _, w in pool))
        for i, (f, w) in enumerate(pool):
            if r < w:
                out.append(f)
                del pool[i]
                break
            r -= w
    return out


def sample_spec(patch: Patch, drbg: Drbg, cal: PublicCalibration, enrolled: set[str], weighted) -> ProbeSpec | None:
    """First sampled spec whose strong parameters all have fingerprint estimates, else None."""
    for family in _family_order(drbg.child("family"), weighted):
        for k in range(SAMPLE_TRIES):
            spec = family.sample(patch, drbg.child(f"{family.name}/{k}"), cal)
            if set(family.strong_params(spec)) <= enrolled:
                return spec
    return None


def _plan_circuit(specs: list[ProbeSpec], cal: PublicCalibration):
    programs = [probes.get(s.family).build(s, cal.timing) for s in specs]
    asm = assemble(programs, cal.num_qubits, cal.timing)
    plan = CircuitPlan(
        circuit_hash=circuit_hash(asm.circuit),
        kind="probe",
        specs=specs,
        att_bits=list(asm.att_bits),
        spec_slices=[(int(a), int(b)) for a, b in asm.slices],
    )
    duration_dt = max((program_duration(p, cal.timing) for p in programs), default=0)
    return plan, asm.circuit, duration_dt


def _paired_specs(patch: Patch, drbg: Drbg, cal: PublicCalibration, enrolled: set[str]) -> list[ProbeSpec] | None:
    """Four Ramsey specs of one patch that measure ZZ without knowing the detuning.

    One delay (at least `PAIRED_TAU_MIN_S`), one neighbour j, one base phase: the two quadratures
    phi and phi + pi/2 without a neighbour excited, and the same two with j excited. The phase
    difference between the two pairs is zz * tau whatever the detuning is. A single Ramsey point
    with j excited measures detuning + ZZ, which says nothing once a recalibration has reset the
    detuning. The list is returned in a nonce-derived order: entry c goes into circuit c.
    None if the patch has no enrolled detuning or no neighbour with an enrolled ZZ.
    """
    from .probes import base as _base
    from .probes import ramsey as _ramsey
    from .types import pname

    t = patch.target
    nbrs = [j for j in patch.neighbours if pname("zz", t, j) in enrolled]
    if pname("delta", t) not in enrolled or not nbrs:
        return None
    lo, hi = _ramsey.tau_grid(cal.timing)
    lo = min(hi, max(lo, math.ceil(PAIRED_TAU_MIN_S / (_ramsey.TAU_GRID_DT * cal.timing.dt) - 1e-9)))
    tau_dt = _ramsey.TAU_GRID_DT * (lo + drbg.randbelow(hi - lo + 1))
    k = drbg.randbelow(_ramsey.PHI_STEPS)
    j = drbg.choice(nbrs)
    quarter = _ramsey.PHI_STEPS // 4
    specs = [
        _base.make_spec("ramsey", patch, {"tau_dt": tau_dt, "phi": 2.0 * math.pi * ((k + q * quarter) % _ramsey.PHI_STEPS) / _ramsey.PHI_STEPS, "excite": e})
        for e in (None, j)
        for q in (0, 1)
    ]
    return drbg.child("order").shuffle(specs)


def _paired_set(patches: list[Patch], d: Drbg, cal: PublicCalibration, enrolled: set[str], adj) -> list:
    """Four circuits that carry the paired specs of every eligible conflict-free patch."""
    per_circuit: list[list[ProbeSpec]] = [[] for _ in range(PAIRED_CIRCUITS)]
    blocked: set[int] = set()
    for patch in d.child("patches").shuffle(patches):
        qs = set(topology.patch_qubits(patch))
        if blocked & qs:
            continue
        specs = _paired_specs(patch, d.child(f"patch/{patch.target}"), cal, enrolled)
        if specs is None:
            continue
        for c, spec in enumerate(specs):
            per_circuit[c].append(spec)
        blocked |= qs.union(*(adj[q] for q in qs))
    return [_plan_circuit(specs, cal) for specs in per_circuit if specs]


def derive_challenge(
    fingerprint: Fingerprint,
    *,
    nonce: bytes | str,
    issued_at: float,
    ttl: float,
    shots: int,
    profile: str = "default",
    n_circuits: int = 4,
    max_patches: int = 10,
    expected_db_fn: ExpectedDbFn | None = None,
    accept_db: float = ACCEPT_DB,
):
    """Derive (Challenge, circuits) from a nonce. `issued_at` unix seconds, `ttl` seconds.

    Per circuit: shuffle the fingerprint's patches, keep up to `max_patches` conflict-free ones,
    and give each a probe whose strong parameters are all enrolled (patches with none are
    skipped). Circuits are then put in a nonce-derived order. The same arguments always give the
    same challenge. Raises ValueError if no probe can be built at all.

    Profile "paired": `n_circuits` must be a multiple of 4. Each set of 4 circuits carries, for
    every eligible conflict-free patch, the four specs of `_paired_specs`. `max_patches` is
    ignored: every such patch fits in the same 4 circuits, so using all of them costs no extra
    QPU time. Use this profile whenever the calibration stamp may have changed since enrollment.
    """
    raw = nonce_bytes(nonce)
    if shots <= 0 or n_circuits <= 0 or max_patches <= 0:
        raise ValueError("shots, n_circuits and max_patches must be positive")
    cal = fingerprint.public
    enrolled = {p.name for p in fingerprint.params}
    weighted = family_weights(profile)
    patches = sorted(fingerprint.patches, key=lambda p: p.target)
    context = f"{fingerprint.enrollment_id}|{fingerprint.backend}|{profile}|{n_circuits}|{max_patches}"
    root = Drbg(raw, "challenge|" + context)
    adj = topology.neighbour_map(cal)

    if profile == PAIRED_PROFILE and n_circuits % PAIRED_CIRCUITS:
        raise ValueError(f"profile 'paired' needs n_circuits to be a multiple of {PAIRED_CIRCUITS}")
    built = []
    for s in range(n_circuits // PAIRED_CIRCUITS if profile == PAIRED_PROFILE else 0):
        built += _paired_set(patches, root.child(f"paired/{s}"), cal, enrolled, adj)
    for c in range(0 if profile == PAIRED_PROFILE else n_circuits):
        d = root.child(f"circuit/{c}")
        specs: list[ProbeSpec] = []
        blocked: set[int] = set()  # qubits of chosen patches and everything coupled to them
        # Walk the whole shuffled list so that patches without an eligible probe are replaced.
        for patch in d.child("patches").shuffle(patches):
            if len(specs) >= max_patches:
                break
            qs = set(topology.patch_qubits(patch))
            if blocked & qs:
                continue
            spec = sample_spec(patch, d.child(f"patch/{patch.target}"), cal, enrolled, weighted)
            if spec is not None:
                specs.append(spec)
                blocked |= qs.union(*(adj[q] for q in qs))
        if specs:
            built.append(_plan_circuit(specs, cal))
    if not built:
        raise ValueError("no probe circuit could be derived: the fingerprint has no usable enrolled parameters")
    built = root.child("order").shuffle(built)

    t = cal.timing
    per_shot = [dur * t.dt + t.meas_dt * t.dt + t.rep_delay for _, _, dur in built]
    challenge = Challenge(
        challenge_id=challenge_id(raw, fingerprint),
        nonce=raw.hex(),
        enrollment_id=fingerprint.enrollment_id,
        backend=fingerprint.backend,
        issued_at=float(issued_at),
        expires_at=float(issued_at) + float(ttl),
        binding=BindingLevel.NONE,
        profile=profile,
        shots=int(shots),
        circuits=[plan for plan, _, _ in built],
        est_qpu_seconds=float(shots * sum(per_shot)),
        expected_db=0.0,
        stale=False,
    )
    if expected_db_fn is not None:
        db = float(expected_db_fn(fingerprint, challenge))
        challenge = challenge.model_copy(update={"expected_db": db, "stale": bool(db < accept_db)})
    return challenge, [qc for _, qc, _ in built]


def rebuild_circuits(challenge: Challenge, public: PublicCalibration) -> list:
    """Rebuild the probe circuits of a stored challenge from its specs and check their hashes.

    Only plans of kind "probe" can be rebuilt (payload and bound circuits need the user's
    payload); any other kind, or a hash / bit-layout mismatch, raises ValueError.
    """
    out = []
    for i, plan in enumerate(challenge.circuits):
        if plan.kind != "probe":
            raise ValueError(f"circuit {i} has kind {plan.kind!r}; only probe circuits can be rebuilt")
        new, qc, _ = _plan_circuit(list(plan.specs), public)
        if new.circuit_hash != plan.circuit_hash:
            raise ValueError(f"circuit {i}: rebuilt hash {new.circuit_hash} != stored {plan.circuit_hash}")
        if new.att_bits != list(plan.att_bits) or new.spec_slices != [tuple(s) for s in plan.spec_slices]:
            raise ValueError(f"circuit {i}: rebuilt bit layout differs from the stored plan")
        out.append(qc)
    return out


def challenge_entropy_bits(
    fingerprint: Fingerprint, *, profile: str = "default", n_circuits: int = 4, max_patches: int = 10
) -> dict[str, float]:
    """Rough size of the challenge space, in bits.

    * `per_probe_bits`: Shannon entropy of (family, circuit settings) for one patch in one
      circuit, averaged over the fingerprint's patches, assuming every sampled setting is
      eligible (rejections for un-enrolled parameters lower it). `settings_count` of a family
      counts distinct circuits, not choices that only select reported statistics. Families
      without `settings_count` contribute only their family-choice entropy.
    * `probes`: n_circuits * (number of patches a first-fit selection reaches, capped).
    * `settings_bits`: per_probe_bits * probes. The choice of patches adds more and is ignored.
    * `challenge_bits`: min(settings_bits, 8 * nonce length): a challenge cannot carry more
      entropy than its nonce.
    """
    cal = fingerprint.public
    weighted = family_weights(profile)
    total = sum(w for _, w in weighted)
    if not fingerprint.patches or total == 0:
        return {"per_probe_bits": 0.0, "probes": 0.0, "settings_bits": 0.0, "challenge_bits": 0.0}
    acc = 0.0
    for patch in fingerprint.patches:
        for fam, w in weighted:
            p = w / total
            count = fam.settings_count(patch, cal) if hasattr(fam, "settings_count") else 1
            acc += p * (-math.log2(p) + math.log2(max(1, count)))
    per_probe = acc / len(fingerprint.patches)
    k = len(topology.greedy_select(sorted(fingerprint.patches, key=lambda p: p.target), cal, max_patches))
    n_probes = float(n_circuits * k)
    settings_bits = per_probe * n_probes
    return {
        "per_probe_bits": per_probe,
        "probes": n_probes,
        "settings_bits": settings_bits,
        "challenge_bits": min(settings_bits, 8.0 * NONCE_BYTES),
    }
