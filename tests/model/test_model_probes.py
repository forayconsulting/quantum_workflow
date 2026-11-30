"""Probe families: interface, circuits, reduce(), predict() properties, registry."""
from __future__ import annotations

import math

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from model_helpers import random_truth

from qattest import probes, topology
from qattest.drbg import Drbg
from qattest.interfaces import ProbeFamily, Statistic
from qattest.model.params import ideal_params, params_from_public
from qattest.probes.base import make_spec
from qattest.program import assemble, program_duration, validate_program
from qattest.types import HIDDEN_KINDS, Patch, pkind

FAMILIES = ("ramsey", "amplify", "readout")


def _patch(cal, min_neighbours=2):
    return next(p for p in topology.make_patches(cal) if len(p.neighbours) >= min_neighbours)


def test_registry_contents_and_protocol():
    assert [f.name for f in probes.all()] == ["amplify", "ramsey", "readout"]
    for name in FAMILIES:
        fam = probes.get(name)
        assert isinstance(fam, ProbeFamily) and fam.name == name
    with pytest.raises(KeyError):
        probes.get("nope")
    with pytest.raises(ValueError):
        probes.register(probes.RamseyProbe())  # a different object under a used name

    class Extra(probes.AmplifyProbe):
        name = "extra"

    try:
        probes.register(Extra())
        assert "extra" in [f.name for f in probes.all()]
    finally:
        probes.registry.unregister("extra")
    with pytest.raises(TypeError):
        probes.register(object())


@pytest.mark.parametrize("name", FAMILIES)
def test_sampled_specs_build_valid_programs(name, synth):
    fam = probes.get(name)
    for i, patch in enumerate(topology.make_patches(synth)):
        spec = fam.sample(patch, Drbg(b"probe-test", f"{name}/{i}"), synth)
        assert spec.qubits == [patch.target, *patch.neighbours]
        prog = fam.build(spec, synth.timing)
        validate_program(prog)
        assert prog.qubits == tuple(spec.qubits)
        strong, weak = fam.strong_params(spec), fam.weak_params(spec)
        assert len(strong) <= 2 and all(pkind(s) in HIDDEN_KINDS for s in strong)
        assert not set(strong) & set(weak) and len(set(weak)) == len(weak)
        # the listed names are sufficient for predict
        preds = fam.predict(spec, params_from_public(strong + weak, synth), synth.timing)
        assert len(preds) == len(fam.reduce(spec, {"0" * len(spec.qubits): 5}))
        assert all(0.0 <= float(p) <= 1.0 for p in preds)
        # sampling is deterministic
        assert spec == fam.sample(patch, Drbg(b"probe-test", f"{name}/{i}"), synth)


def test_ramsey_program_structure_and_ranges(synth):
    fam = probes.get("ramsey")
    patch = _patch(synth)
    t = synth.timing
    seen_excite = set()
    for i in range(200):
        spec = fam.sample(patch, Drbg(b"r", str(i)), synth)
        tau_s = spec.settings["tau_dt"] * t.dt
        assert 0.5e-6 <= tau_s <= 20e-6 and spec.settings["tau_dt"] % 16 == 0
        k = spec.settings["phi"] / (2 * math.pi / 16)
        assert abs(k - round(k)) < 1e-9 and 0 <= round(k) < 16
        seen_excite.add(spec.settings["excite"])
        prog = fam.build(spec, t)
        names = [[o.name for o in m] for m in prog.moments]
        expect = ([["x"]] if spec.settings["excite"] is not None else []) + [["sx"], ["delay"] * len(spec.qubits), ["rz"], ["sx"]]
        assert names == expect
        extra = t.x_dt if spec.settings["excite"] is not None else 0
        assert program_duration(prog, t) == extra + 2 * t.sx_dt + spec.settings["tau_dt"]
    assert seen_excite == {None, *patch.neighbours}
    with pytest.raises(ValueError):
        fam.build(make_spec("ramsey", patch, {"tau_dt": 160, "phi": 0.0, "excite": 999}), t)
    with pytest.raises(ValueError):
        fam.build(make_spec("amplify", patch, {"n": 2}), t)


def test_amplify_and_readout_programs(synth):
    patch = _patch(synth)
    t = synth.timing
    amp = probes.get("amplify")
    prog = amp.build(make_spec("amplify", patch, {"n": 4}), t)
    assert len(prog.moments) == 9 and all(m[0].name == "sx" and m[0].qubits == (patch.target,) for m in prog.moments)
    assert {amp.sample(patch, Drbg(b"a", str(i)), synth).settings["n"] for i in range(200)} == set(range(2, 11))
    ro = probes.get("readout")
    pattern = [1] + [0] * (len(patch.neighbours) - 1) + [1]
    prog = ro.build(make_spec("readout", patch, {"pattern": pattern, "pairs": patch.neighbours[:1]}), t)
    assert [o.qubits[0] for o in prog.moments[0]] == [patch.target, patch.neighbours[-1]]
    zero = ro.build(make_spec("readout", patch, {"pattern": [0] * len(pattern), "pairs": []}), t)
    assert zero.moments == ()
    qc = assemble([zero], synth.num_qubits, t).circuit
    assert qc.count_ops().get("measure") == len(pattern)
    with pytest.raises(ValueError):
        ro.build(make_spec("readout", patch, {"pattern": [0], "pairs": []}), t)


def test_enrollment_specs(synth):
    patch = _patch(synth, 2)
    d = len(patch.neighbours)
    r = probes.get("ramsey").enrollment_specs(patch, "standard", synth)
    assert len(r) == 8 * 2 * (1 + d)
    assert {s.settings["excite"] for s in r} == {None, *patch.neighbours}
    assert len({s.settings["tau_dt"] for s in r}) == 8 and len({s.settings["phi"] for s in r}) == 2
    a = probes.get("amplify").enrollment_specs(patch, "standard", synth)
    assert [s.settings["n"] for s in a] == [2, 3, 5, 7, 10]
    ro = probes.get("readout").enrollment_specs(patch, "quick", synth)
    assert len(ro) == 4
    covered = {j for s in ro for j in s.settings["pairs"]}
    assert covered == set(patch.neighbours)
    for s in r + a + ro:
        validate_program(probes.get(s.family).build(s, synth.timing))


# --- reduce -------------------------------------------------------------------------------------
def test_reduce_target_bit_statistics():
    patch = Patch(target=5, neighbours=[4, 6])
    # bitstring characters are (q6, q4, q5): bit 0 (rightmost) is the target
    counts = {"000": 10, "001": 7, "011": 3, "100": 2, "1 0 1": 1}
    for name, settings_ in (("ramsey", {"tau_dt": 160, "phi": 0.0, "excite": None}), ("amplify", {"n": 3})):
        stats = probes.get(name).reduce(make_spec(name, patch, settings_), counts)
        assert stats == [Statistic("t1", 11, 23)]


def test_reduce_readout_flips_and_double_flips():
    patch = Patch(target=5, neighbours=[4, 6])
    spec = make_spec("readout", patch, {"pattern": [1, 0, 1], "pairs": [4, 6]})
    # prepared: q5=1, q4=0, q6=1 -> ideal bitstring "101" (q6 q4 q5)
    counts = {
        "101": 100,  # no flips
        "100": 5,  # target flipped
        "111": 4,  # q4 flipped
        "001": 3,  # q6 flipped
        "110": 2,  # target + q4
        "000": 1,  # target + q6
        "010": 6,  # all three
    }
    stats = probes.get("readout").reduce(spec, counts)
    assert [s.label for s in stats] == ["flip:5", "flip:4", "flip:6", "dflip:4-5", "dflip:5-6"]
    # each statistic counts one flip pattern; the shots with all three flipped are not used
    assert [s.k for s in stats] == [5, 4, 3, 2, 1]
    assert all(s.n == 121 for s in stats)


def test_reduce_matches_sampled_bits():
    """reduce() against a direct per-shot computation on random shots."""
    rng = np.random.default_rng(5)
    patch = Patch(target=9, neighbours=[2, 11, 30])
    pattern = [0, 1, 1, 0]
    spec = make_spec("readout", patch, {"pattern": pattern, "pairs": [11, 30]})
    shots = rng.integers(0, 2, size=(400, 4))  # column i = bit i = spec.qubits[i]
    counts: dict[str, int] = {}
    for row in shots:
        key = "".join(str(b) for b in row[::-1])
        counts[key] = counts.get(key, 0) + 1
    stats = probes.get("readout").reduce(spec, counts)
    flips = shots != np.array(pattern)
    nflip = flips.sum(axis=1)
    assert [s.k for s in stats[:4]] == [int((flips[:, i] & (nflip == 1)).sum()) for i in range(4)]
    assert stats[4].k == int((flips[:, 0] & flips[:, 2] & (nflip == 2)).sum())
    assert stats[5].k == int((flips[:, 0] & flips[:, 3] & (nflip == 2)).sum())
    assert probes.get("ramsey").reduce(make_spec("ramsey", patch, {"tau_dt": 160, "phi": 0.0, "excite": 2}), counts)[0].k == int(shots[:, 0].sum())


# --- predict ------------------------------------------------------------------------------------
@pytest.mark.parametrize("name", FAMILIES)
def test_ideal_device_predictions(name, synth):
    fam = probes.get(name)
    patch = _patch(synth)
    for i in range(20):
        spec = fam.sample(patch, Drbg(b"ideal", f"{name}/{i}"), synth)
        preds = fam.predict(spec, ideal_params(fam.strong_params(spec) + fam.weak_params(spec)), synth.timing)
        if name == "ramsey":
            assert float(preds[0]) == pytest.approx(0.5 * (1 + math.cos(spec.settings["phi"])), abs=1e-12)
        elif name == "amplify":
            assert float(preds[0]) == pytest.approx(0.5, abs=1e-12)
        else:
            assert all(abs(float(p)) < 1e-12 for p in preds)  # no flips at all


def test_readout_prediction_values(synth):
    """Hand-computed double-flip probability for the all-zero pattern."""
    patch = _patch(synth)
    t, j = patch.target, patch.neighbours[0]
    fam = probes.get("readout")
    spec = make_spec("readout", patch, {"pattern": [0] * (1 + len(patch.neighbours)), "pairs": [j]})
    names = fam.strong_params(spec) + fam.weak_params(spec)
    params = params_from_public(names, synth)
    roc = f"roc:{min(t, j)}-{max(t, j)}"
    assert fam.strong_params(spec) == (roc,)
    params[roc] = 0.006
    preds = fam.predict(spec, params, synth.timing)
    a, b = synth.values[f"e0:{t}"], synth.values[f"e0:{j}"]
    rest = math.prod(1 - synth.values[f"e0:{k}"] for k in patch.neighbours[1:])  # the others do not flip
    assert len(patch.neighbours) >= 2 and rest < 1
    assert float(preds[-1]) == pytest.approx((0.994 * a * b + 0.006 * (1 - a) * (1 - b)) * rest, abs=1e-12)
    assert float(preds[0]) == pytest.approx((0.994 * a * (1 - b) + 0.006 * (1 - a) * b) * rest, abs=1e-12)


@pytest.mark.parametrize("name", FAMILIES)
def test_predict_broadcasts_over_any_parameter(name, synth):
    fam = probes.get(name)
    rng = np.random.default_rng(11)
    patch = _patch(synth)
    for i in range(4):
        spec = fam.sample(patch, Drbg(b"bc", f"{name}/{i}"), synth)
        names = fam.strong_params(spec) + fam.weak_params(spec)
        base = random_truth(rng, patch, synth.edges)
        base = {k: base[k] for k in names}
        scalar = fam.predict(spec, base, synth.timing)
        for k in names:  # an array for each single parameter
            grid = base[k] * np.array([0.5, 1.0, 1.7])
            out = fam.predict(spec, {**base, k: grid}, synth.timing)
            assert all(np.shape(o) == (3,) for o in out)
            assert all(float(o[1]) == pytest.approx(float(s), abs=1e-13) for o, s in zip(out, scalar))
            raw = fam.predict_unclipped(spec, {**base, k: grid}, synth.timing)  # predict() clips
            assert all(np.all((o >= -1e-12) & (o <= 1 + 1e-12)) for o in raw)
        # two different parameters on orthogonal axes
        if len(names) >= 2:
            k0, k1 = names[0], names[-1]
            g0 = base[k0] * np.linspace(0.5, 1.5, 4).reshape(4, 1)
            g1 = base[k1] * np.linspace(0.5, 1.5, 5).reshape(1, 5)
            out = fam.predict(spec, {**base, k0: g0, k1: g1}, synth.timing)
            assert all(np.shape(o) == (4, 5) for o in out)
            one = fam.predict(spec, {**base, k0: g0[2, 0], k1: g1[0, 3]}, synth.timing)
            assert all(float(o[2, 3]) == pytest.approx(float(s), abs=1e-13) for o, s in zip(out, one))


@pytest.mark.parametrize("name", FAMILIES)
def test_strong_parameters_move_the_prediction(name, synth):
    fam = probes.get(name)
    rng = np.random.default_rng(2)
    patch = _patch(synth)
    moved: set[str] = set()
    for i in range(30):
        spec = fam.sample(patch, Drbg(b"sens", f"{name}/{i}"), synth)
        names = fam.strong_params(spec) + fam.weak_params(spec)
        truth = random_truth(rng, patch, synth.edges)
        base = {k: truth[k] for k in names}
        p0 = fam.predict(spec, base, synth.timing)
        for k in fam.strong_params(spec):
            p1 = fam.predict(spec, {**base, k: base[k] * 1.5 + 1e-3}, synth.timing)
            if max(abs(float(a) - float(b)) for a, b in zip(p0, p1)) > 1e-5:
                moved.add(pkind(k))
    assert moved == {"ramsey": {"delta", "zz"}, "amplify": {"eps"}, "readout": {"roc"}}[name]


@settings(max_examples=60, deadline=None)
@given(seed=st.integers(0, 2**32 - 1), which=st.sampled_from(FAMILIES))
def test_predictions_are_probabilities(seed, which):
    from model_helpers import synthetic_public

    cal = synthetic_public()
    fam = probes.get(which)
    rng = np.random.default_rng(seed)
    patches = topology.make_patches(cal)
    patch = patches[int(rng.integers(len(patches)))]
    spec = fam.sample(patch, Drbg(seed.to_bytes(4, "big"), which), cal)
    truth = random_truth(rng, patch, cal.edges, zz_median_hz=float(rng.choice([8e3, 50e3])))
    params = {k: truth[k] for k in fam.strong_params(spec) + fam.weak_params(spec)}
    # predict() clips to [0, 1], so the range is checked on the unclipped model output.
    raw = fam.predict_unclipped(spec, params, cal.timing)
    assert all(-1e-12 <= float(p) <= 1.0 + 1e-12 for p in raw)
    assert all(float(p) == float(np.clip(r, 0.0, 1.0)) for p, r in zip(fam.predict(spec, params, cal.timing), raw))


# --- regression tests for review findings -------------------------------------------------------
@pytest.mark.parametrize("name", FAMILIES)
def test_reduce_rejects_wrong_width_or_characters(name, synth):
    """Unsplit register counts must raise instead of being read from their low bits."""
    fam = probes.get(name)
    patch = _patch(synth)
    spec = fam.sample(patch, Drbg(b"width", name), synth)
    m = len(spec.qubits)
    assert fam.reduce(spec, {"0" * m: 3, " ".join("0" * m): 2})[0].n == 5
    for bad in ("0" * (m + 1), "0" * (m - 1), "0" * (m - 1) + "x", ""):
        with pytest.raises(ValueError, match="bitstring"):
            fam.reduce(spec, {"0" * m: 3, bad: 1})


def test_readout_statistics_count_disjoint_shots():
    """No bitstring is counted in two readout statistics (they are cells of one multinomial)."""
    patch = Patch(target=5, neighbours=[4, 6, 7])
    fam = probes.get("readout")
    for pattern, pairs in (([0, 0, 0, 0], [4, 6]), ([1, 0, 1, 1], [7]), ([1, 1, 0, 0], [])):
        spec = make_spec("readout", patch, {"pattern": pattern, "pairs": pairs})
        used = 0
        for s in range(16):
            ks = [st.k for st in fam.reduce(spec, {format(s, "04b"): 1})]
            assert sum(ks) <= 1
            used += sum(ks)
        assert used == 4 + len(pairs)


def test_readout_bayes_factor_is_calibrated_under_roc_zero():
    """E[BF(roc vs 0)] under roc = 0 is 1 when the statistics are taken as independent binomials.

    Exact enumeration for one pair, all-zero pattern. With marginal flip counts (every double
    flip also counted in both flip statistics) the same sum was 5.9e3.
    """
    from scipy.special import gammaln

    n, e, roc = 512, 0.01, 0.008
    fam = probes.get("readout")
    spec = make_spec("readout", Patch(target=0, neighbours=[1]), {"pattern": [0, 0], "pairs": [1]})

    def cells(r):
        base = {"t1:0": math.inf, "t2:0": math.inf, "t1:1": math.inf, "t2:1": math.inf, "sxerr:0": 0.0, "sxerr:1": 0.0}
        params = {**base, "e0:0": e, "e1:0": e, "e0:1": e, "e1:1": e, "roc:0-1": r}
        from qattest.types import DeviceTiming

        timing = DeviceTiming(dt=4e-9, sx_dt=8, x_dt=8, meas_dt=390, rep_delay=250e-6)
        return [float(p) for p in fam.predict(spec, params, timing)]

    def lbinom(k, p):
        return gammaln(n + 1) - gammaln(k + 1) - gammaln(n - k + 1) + k * np.log(p) + (n - k) * np.log1p(-p)

    a = np.arange(80)[:, None, None]
    b = np.arange(80)[None, :, None]
    c = np.arange(40)[None, None, :]
    p0, p1 = cells(0.0), cells(roc)
    assert p0[2] == pytest.approx(e * e) and p1[2] == pytest.approx((1 - roc) * e * e + roc * (1 - e) ** 2)
    rest = 1.0 - sum(p0)
    log_alt = (
        gammaln(n + 1) - gammaln(a + 1) - gammaln(b + 1) - gammaln(c + 1) - gammaln(n - a - b - c + 1)
        + a * np.log(p0[0]) + b * np.log(p0[1]) + c * np.log(p0[2]) + (n - a - b - c) * np.log(rest)
    )
    log_bf = sum(lbinom(k, q1) - lbinom(k, q0) for k, q0, q1 in zip((a, b, c), p0, p1))
    assert float(np.exp(log_alt).sum()) == pytest.approx(1.0, abs=1e-6)
    assert float(np.exp(log_alt + log_bf).sum()) == pytest.approx(1.0, abs=0.02)


def test_readout_settings_count_is_the_number_of_circuits(synth):
    fam = probes.get("readout")
    patch = _patch(synth)
    seen = set()
    for i in range(400):
        spec = fam.sample(patch, Drbg(b"cnt", str(i)), synth)
        seen.add(str(fam.build(spec, synth.timing)))
    assert len(seen) == fam.settings_count(patch, synth) == 2 ** (len(patch.neighbours) + 1)
