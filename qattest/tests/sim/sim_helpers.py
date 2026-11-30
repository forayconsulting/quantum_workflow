"""Shared helpers for the sim tests (plain module, imported explicitly)."""
from __future__ import annotations

import math

import numpy as np

from qattest.program import Op, PatchProgram, assemble


def neighbours_of(cal):
    nb = {q: [] for q in range(cal.num_qubits)}
    for a, b in cal.edges:
        nb[a].append(b)
        nb[b].append(a)
    return nb


def good(cal, q, max_err=0.05):
    v = cal.values
    return (
        f"t1:{q}" in v
        and f"t2:{q}" in v
        and v[f"t2:{q}"] > 40e-6
        and v[f"t1:{q}"] > 40e-6
        and v[f"e0:{q}"] < max_err
        and v[f"e1:{q}"] < max_err
    )


def disjoint_patches(cal, count):
    """Greedy list of (target, neighbours) patches that are disjoint and mutually uncoupled."""
    nb = neighbours_of(cal)
    used, blocked, out = set(), set(), []
    for t in range(cal.num_qubits):
        qs = [t] + nb[t]
        if any(q in used or q in blocked or not good(cal, q) for q in qs):
            continue
        out.append((t, list(nb[t])))
        used |= set(qs)
        for q in qs:
            blocked |= set(nb[q])
        if len(out) == count:
            break
    assert len(out) == count
    return out


def ramsey_program(target, neighbours, tau_dt, phi, excite=None):
    qs = (target, *neighbours)
    moments = []
    if excite is not None:
        moments.append((Op("x", (excite,)),))
    moments.append((Op("sx", (target,)),))
    moments.append(tuple(Op("delay", (q,), tau_dt) for q in qs))
    moments.append((Op("rz", (target,), phi),))
    moments.append((Op("sx", (target,)),))
    return PatchProgram(qs, tuple(moments))


def amplify_program(target, n):
    return PatchProgram((target,), tuple((Op("sx", (target,)),) for _ in range(2 * n + 1)))


def ten_patch_circuit(cal, tau_dt):
    patches = disjoint_patches(cal, 10)
    progs = [
        ramsey_program(t, ns, tau_dt + 8 * i, 2 * math.pi * i / 16, ns[0] if i % 2 else None)
        for i, (t, ns) in enumerate(patches)
    ]
    return assemble(progs, cal.num_qubits, cal.timing).circuit


def p_one(dist, qubit):
    """P(qubit reads 1) from an ExactDistribution."""
    return float(dist.qubit_marginal([qubit])[1])


def tv(p, q):
    return 0.5 * float(np.abs(np.asarray(p) - np.asarray(q)).sum())
