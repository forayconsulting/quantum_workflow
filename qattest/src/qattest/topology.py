"""Patches (target + coupled neighbours) and conflict-free grouping (docs/PROTOCOL.md section 4).

Exclusion rule: a qubit is unusable if its public readout error (e0 + e1) / 2 exceeds 0.08, if
any of t1, t2, e0, e1, sxerr is missing from the public calibration, NaN, or outside its range
(e0, e1, sxerr in [0, 1]; t1 > 0), or if T2 < 20 us. Unusable
qubits are never targets and are left out of neighbour lists: they are neither driven nor
measured, stay in |0>, and therefore add no ZZ phase to anything.

Conflict rule: two patches conflict if they share a qubit or if any qubit of one is coupled to
any qubit of the other. A conflict-free group can share one circuit.
"""
from __future__ import annotations

from collections.abc import Iterable, Sequence

from .drbg import Drbg
from .types import PUBLIC_KINDS, Patch, PublicCalibration, pname

READOUT_ERROR_MAX = 0.08
T2_MIN_S = 20e-6


def neighbour_map(cal: PublicCalibration) -> dict[int, set[int]]:
    """Qubit -> set of coupled qubits."""
    adj: dict[int, set[int]] = {q: set() for q in range(cal.num_qubits)}
    for a, b in cal.edges:
        adj[a].add(b)
        adj[b].add(a)
    return adj


def is_usable(cal: PublicCalibration, q: int) -> bool:
    v = cal.values
    if any(pname(k, q) not in v for k in PUBLIC_KINDS):
        return False
    # Comparisons are written so that NaN fails them.
    e0, e1, sxerr = v[pname("e0", q)], v[pname("e1", q)], v[pname("sxerr", q)]
    if not (0.0 <= e0 <= 1.0 and 0.0 <= e1 <= 1.0 and 0.5 * (e0 + e1) <= READOUT_ERROR_MAX):
        return False
    if not 0.0 <= sxerr <= 1.0:
        return False
    return v[pname("t1", q)] > 0 and v[pname("t2", q)] >= T2_MIN_S


def usable_qubits(cal: PublicCalibration) -> list[int]:
    return [q for q in range(cal.num_qubits) if is_usable(cal, q)]


def make_patches(cal: PublicCalibration) -> list[Patch]:
    """One patch per usable qubit (ascending target), with its usable neighbours (ascending)."""
    adj = neighbour_map(cal)
    ok = set(usable_qubits(cal))
    return [Patch(target=t, neighbours=sorted(adj[t] & ok)) for t in sorted(ok)]


def patch_qubits(patch: Patch) -> list[int]:
    return [patch.target, *patch.neighbours]


def patches_conflict(a: Patch, b: Patch, adj: dict[int, set[int]]) -> bool:
    qa, qb = set(patch_qubits(a)), set(patch_qubits(b))
    if qa & qb:
        return True
    return any(adj[q] & qb for q in qa)


def is_conflict_free(patches: Sequence[Patch], cal: PublicCalibration) -> bool:
    adj = neighbour_map(cal)
    return not any(patches_conflict(a, b, adj) for i, a in enumerate(patches) for b in patches[i + 1 :])


def _blocked(patch: Patch, adj: dict[int, set[int]]) -> set[int]:
    """Qubits that no other patch of the same circuit may contain."""
    qs = set(patch_qubits(patch))
    return qs.union(*(adj[q] for q in qs))


def greedy_select(patches: Iterable[Patch], cal: PublicCalibration, max_patches: int | None = None) -> list[Patch]:
    """First-fit: walk `patches` in order, keep each one that does not conflict with those kept."""
    adj = neighbour_map(cal)
    blocked: set[int] = set()
    out: list[Patch] = []
    for p in patches:
        if max_patches is not None and len(out) >= max_patches:
            break
        if blocked & set(patch_qubits(p)):
            continue
        out.append(p)
        blocked |= _blocked(p, adj)
    return out


def select_patches(patches: Sequence[Patch], cal: PublicCalibration, drbg: Drbg, max_patches: int) -> list[Patch]:
    """Nonce-driven choice: shuffle with `drbg`, then first-fit up to `max_patches`."""
    return greedy_select(drbg.shuffle(patches), cal, max_patches)


def colour_classes(patches: Sequence[Patch], cal: PublicCalibration, max_per_class: int | None = None) -> list[list[Patch]]:
    """Partition `patches` into conflict-free classes (greedy colouring, largest patches first).

    Every patch appears in exactly one class; each class can be run as one circuit. The number
    of classes is not guaranteed minimal.
    """
    adj = neighbour_map(cal)
    order = sorted(patches, key=lambda p: (-len(p.neighbours), p.target))
    classes: list[list[Patch]] = []
    blocked: list[set[int]] = []
    for p in order:
        qs = set(patch_qubits(p))
        for cls, blk in zip(classes, blocked):
            if not (blk & qs) and (max_per_class is None or len(cls) < max_per_class):
                cls.append(p)
                blk |= _blocked(p, adj)
                break
        else:
            classes.append([p])
            blocked.append(_blocked(p, adj))
    return [sorted(c, key=lambda p: p.target) for c in classes]


def conflict_free_groups(patches: Sequence[Patch], cal: PublicCalibration, max_per_group: int | None = None) -> list[list[Patch]]:
    """Alias of `colour_classes`: conflict-free groups covering every patch once."""
    return colour_classes(patches, cal, max_per_group)
