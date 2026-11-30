"""The "paired" challenge profile: four Ramsey probes per patch that measure ZZ without the detuning."""
from __future__ import annotations

import math

import pytest

from qattest import challenge as ch
from qattest import topology
from qattest.probes import ramsey
from qattest.types import pname

NONCE = bytes(range(32))


def _derive(fp, **kw):
    kw = {"nonce": NONCE, "issued_at": 1000.0, "ttl": 60.0, "shots": 512, "profile": "paired", **kw}
    return ch.derive_challenge(fp, **kw)


def test_paired_shape(torino_fp):
    c, circuits = _derive(torino_fp)
    assert len(c.circuits) == len(circuits) == 4
    by_target: dict[int, list] = {}
    for plan in c.circuits:
        targets = [s.target for s in plan.specs]
        assert len(targets) == len(set(targets))  # one probe per patch per circuit
        for s in plan.specs:
            by_target.setdefault(s.target, []).append(s)
    assert len(by_target) > 10  # not limited by max_patches
    t = torino_fp.public.timing
    for specs in by_target.values():
        assert len(specs) == 4 and {s.family for s in specs} == {"ramsey"}
        assert len({s.settings["tau_dt"] for s in specs}) == 1
        assert specs[0].settings["tau_dt"] * t.dt >= ch.PAIRED_TAU_MIN_S - ramsey.TAU_GRID_DT * t.dt
        excited = {s.settings["excite"] for s in specs}
        assert None in excited and len(excited) == 2
        (j,) = excited - {None}
        assert j in specs[0].neighbours
        for e in excited:
            phis = sorted(s.settings["phi"] for s in specs if s.settings["excite"] == e)
            gap = (phis[1] - phis[0]) % (2 * math.pi)
            assert math.isclose(min(gap, 2 * math.pi - gap), math.pi / 2, abs_tol=1e-9)
    # The chosen patches are mutually conflict-free.
    chosen = [p for p in torino_fp.patches if p.target in by_target]
    assert topology.is_conflict_free(chosen, torino_fp.public)


def test_paired_is_deterministic_and_rebuildable(torino_fp):
    a, _ = _derive(torino_fp)
    b, _ = _derive(torino_fp)
    assert a == b
    other, _ = _derive(torino_fp, nonce=bytes(range(1, 33)))
    assert [p.circuit_hash for p in other.circuits] != [p.circuit_hash for p in a.circuits]
    rebuilt = ch.rebuild_circuits(a, torino_fp.public)
    assert len(rebuilt) == 4


def test_paired_ignores_max_patches_and_checks_n_circuits(torino_fp):
    a, _ = _derive(torino_fp, max_patches=1)
    assert max(len(p.specs) for p in a.circuits) > 1
    with pytest.raises(ValueError, match="multiple of 4"):
        _derive(torino_fp, n_circuits=6)
    eight, _ = _derive(torino_fp, n_circuits=8)
    assert len(eight.circuits) == 8


def test_paired_skips_patches_without_enrolled_zz(synth):
    from model_helpers import make_fingerprint

    patches = topology.make_patches(synth)
    with_nbr = next(p for p in patches if p.neighbours)
    drop = tuple(pname("zz", with_nbr.target, j) for j in with_nbr.neighbours)
    fp = make_fingerprint(synth, drop=drop)
    c, _ = _derive(fp)
    targets = {s.target for plan in c.circuits for s in plan.specs}
    assert with_nbr.target not in targets
    for plan in c.circuits:
        for s in plan.specs:
            assert set(ramsey.RamseyProbe().strong_params(s)) <= {p.name for p in fp.params}


def test_default_profile_is_unchanged(synth_fp):
    # The golden hash test covers this too; here the default never emits a paired structure flag.
    c, _ = ch.derive_challenge(synth_fp, nonce=NONCE, issued_at=1000.0, ttl=60.0, shots=512)
    assert c.profile == "default"
