"""Patch construction, exclusion rules and conflict-free grouping."""
from __future__ import annotations

from qattest import topology
from qattest.drbg import Drbg
from qattest.types import Patch, pname


def test_exclusion_rules(synth):
    cal = synth.model_copy(deep=True)
    cal.values[pname("t2", 3)] = 15e-6  # too short
    del cal.values[pname("t1", 7)]  # missing
    cal.values[pname("e0", 9)] = 0.10
    cal.values[pname("e1", 9)] = 0.07  # mean 0.085 > 0.08
    cal.values[pname("e0", 11)] = 0.10
    cal.values[pname("e1", 11)] = 0.05  # mean 0.075: allowed
    bad = {0, 3, 7, 9}
    assert set(range(cal.num_qubits)) - set(topology.usable_qubits(cal)) == bad
    patches = topology.make_patches(cal)
    assert [p.target for p in patches] == sorted(set(range(cal.num_qubits)) - bad)
    adj = topology.neighbour_map(cal)
    for p in patches:
        assert p.neighbours == sorted(adj[p.target] - bad)


def test_conflict_definition(synth):
    adj = topology.neighbour_map(synth)
    a = Patch(target=6, neighbours=[5, 7])
    assert topology.patches_conflict(a, Patch(target=7, neighbours=[8]), adj)  # shared qubit
    assert topology.patches_conflict(a, Patch(target=9, neighbours=[8]), adj)  # 7-8 coupled
    assert not topology.patches_conflict(a, Patch(target=14, neighbours=[13]), adj)
    assert topology.is_conflict_free([a, Patch(target=14, neighbours=[13])], synth)
    assert not topology.is_conflict_free([a, Patch(target=9, neighbours=[8])], synth)


def _check_groups(groups, patches, cal):
    seen = [p.target for g in groups for p in g]
    assert sorted(seen) == sorted(p.target for p in patches)  # a partition
    for g in groups:
        assert topology.is_conflict_free(g, cal)
        qubits = [q for p in g for q in topology.patch_qubits(p)]
        assert len(qubits) == len(set(qubits))


def test_colour_classes_cover_all_patches(torino, synth):
    for cal in (torino, synth):
        patches = topology.make_patches(cal)
        groups = topology.colour_classes(patches, cal)
        _check_groups(groups, patches, cal)
        capped = topology.conflict_free_groups(patches, cal, 5)
        _check_groups(capped, patches, cal)
        assert max(len(g) for g in capped) <= 5
    sizes = [len(g) for g in topology.colour_classes(topology.make_patches(torino), torino)]
    print(f"\n[topology] fake_torino: {sum(sizes)} patches in {len(sizes)} colour classes {sizes}")
    assert len(sizes) <= 8


def test_torino_exclusions(torino):
    usable = set(topology.usable_qubits(torino))
    assert 0 not in usable  # readout error 0.167
    assert len(usable) > 90


def test_select_patches_is_deterministic_and_conflict_free(torino):
    patches = topology.make_patches(torino)
    a = topology.select_patches(patches, torino, Drbg(b"n1", "sel"), 10)
    b = topology.select_patches(patches, torino, Drbg(b"n1", "sel"), 10)
    c = topology.select_patches(patches, torino, Drbg(b"n2", "sel"), 10)
    assert a == b and len(a) == 10 and topology.is_conflict_free(a, torino)
    assert [p.target for p in a] != [p.target for p in c]


def test_nan_and_out_of_range_public_values_are_excluded(synth):
    """NaN compares False with everything, so the exclusion rule must not pass on a failed '>'."""
    import math

    cases = {("e0", math.nan), ("e1", math.nan), ("sxerr", math.nan), ("sxerr", -0.1), ("e0", -0.5), ("e1", 1.5), ("sxerr", 2.0), ("t1", math.nan), ("t2", math.nan), ("t1", -1e-4), ("e0", math.inf)}
    q = topology.usable_qubits(synth)[0]
    for kind, value in sorted(cases, key=repr):
        cal = synth.model_copy(deep=True)
        cal.values[pname(kind, q)] = value
        assert not topology.is_usable(cal, q), (kind, value)
        patches = topology.make_patches(cal)
        assert all(q not in topology.patch_qubits(p) for p in patches)
    for kind, value in (("sxerr", 0.0), ("e0", 0.0), ("t1", math.inf)):
        cal = synth.model_copy(deep=True)
        cal.values[pname(kind, q)] = value
        assert topology.is_usable(cal, q), (kind, value)
