"""Snapshot loading, presets, lam scaling, drift statistics, recalibration, public calibration."""
import math

import numpy as np
import pytest

from qattest.sim import HiddenTruthDevice, load_snapshot
from qattest.sim import hidden as H
from qattest.timing import timing_from_target
from qattest.types import PublicCalibration, pkind, pname


def test_snapshot_matches_fake_backend():
    from qiskit_ibm_runtime.fake_provider import FakeTorino

    backend = FakeTorino()
    snap = load_snapshot("fake_torino")
    assert snap is load_snapshot("torino") is load_snapshot("FakeTorino")
    assert snap.num_qubits == 133 and snap.has_cz
    assert snap.timing == timing_from_target(backend.target)
    assert all(a < b for a, b in snap.edges) and len(set(snap.edges)) == len(snap.edges) == 150
    prop = backend.properties().qubit_property(5)
    assert snap.e0[5] == prop["prob_meas1_prep0"][0]
    assert snap.e1[5] == prop["prob_meas0_prep1"][0]
    assert snap.t1[5] == backend.target.qubit_properties[5].t1
    assert snap.gate_duration("sx", (5,)) == backend.target["sx"][(5,)].duration
    assert snap.gate_duration("rz", (5,)) == 0.0 and snap.gate_duration("h", (5,)) == 0.0
    assert "reset" in snap.non_gate_ops and "sx" not in snap.non_gate_ops


def test_unknown_backend_is_a_clear_error():
    with pytest.raises(ValueError, match="unknown fake backend"):
        load_snapshot("fake_atlantis")


def test_ecr_device_uses_the_larger_zz_preset():
    cz = np.median(HiddenTruthDevice("fake_torino", 0).params.zz)
    ecr = np.median(HiddenTruthDevice("fake_sherbrooke", 0).params.zz)
    assert 0.7 < cz / (2 * math.pi * 8e3) < 1.4
    assert 0.7 < ecr / (2 * math.pi * 50e3) < 1.4


def test_preset_statistics():
    """Pooled over 6 seeds (798 qubits, 900 edges): medians / sds within 10% of the presets."""
    zz, roc, delta, eps, r0 = [], [], [], [], []
    snap = load_snapshot("fake_torino")
    for seed in range(6):
        p = H.HiddenParameters(snap, seed)
        zz.append(p.zz), roc.append(p.roc), delta.append(p.delta), eps.append(p.eps)
        ok = snap.e0 > 0
        r0.append(np.log(p.e0[ok] / snap.e0[ok]))
    zz, roc, delta, eps, r0 = map(np.concatenate, (zz, roc, delta, eps, r0))
    assert np.median(zz) == pytest.approx(H.ZZ_MEDIAN_CZ, rel=0.10)
    assert np.std(np.log(zz)) == pytest.approx(H.ZZ_LOG_SIGMA, rel=0.10)
    assert np.median(roc) == pytest.approx(H.ROC_MEDIAN, rel=0.10)
    assert np.std(delta) == pytest.approx(H.DELTA_SIGMA, rel=0.10)
    assert abs(np.mean(delta)) < 0.15 * H.DELTA_SIGMA
    assert np.std(eps) == pytest.approx(H.EPS_SIGMA, rel=0.10)
    assert np.std(r0) == pytest.approx(H.READOUT_PERT_LOG_SIGMA, rel=0.10)


def test_seed_determinism_and_lam_scaling():
    a, b = HiddenTruthDevice("fake_torino", 7), HiddenTruthDevice("fake_torino", 7)
    c = HiddenTruthDevice("fake_torino", 8)
    assert a.truth() == b.truth()
    assert a.truth() != c.truth()
    half = HiddenTruthDevice("fake_torino", 7, lam=0.5).truth()
    zero = HiddenTruthDevice("fake_torino", 7, lam=0.0).truth()
    pub = a.public_calibration().values
    for name, value in a.truth().items():
        kind = pkind(name)
        if kind in ("zz", "delta", "eps", "roc"):
            assert half[name] == pytest.approx(0.5 * value, rel=1e-12)
            assert zero[name] == 0.0
        else:
            assert zero[name] == pub[name]  # lam = 0: truth equals the public snapshot


def test_public_calibration_structure():
    dev = HiddenTruthDevice("fake_torino", 1)
    cal = dev.public_calibration()
    assert isinstance(cal, PublicCalibration)
    assert cal.backend == "fake_torino" and cal.num_qubits == 133
    assert all(a < b for a, b in cal.edges) and len(set(cal.edges)) == len(cal.edges)
    snap = dev.snapshot
    for q in range(133):
        assert cal.values[pname("t1", q)] == snap.t1[q]
        assert cal.values[pname("e0", q)] == snap.e0[q]
        assert cal.values[pname("e1", q)] == snap.e1[q]
        assert cal.values[pname("sxerr", q)] == snap.gates["sx"][(q,)][1]
    assert {pkind(k) for k in cal.values} == {"t1", "t2", "e0", "e1", "sxerr"}
    assert not any(pkind(k) in ("zz", "delta", "eps", "roc") for k in cal.values)
    assert cal.timing.sx_dt == 8 and cal.timing.cz_dt == 17 and cal.timing.dt == 4e-9
    # the true readout errors differ from the public ones at lam = 1
    assert dev.truth()["e0:5"] != cal.values["e0:5"]


def _pooled_change(kind, seconds, seeds=8):
    snap = load_snapshot("fake_torino")
    out = []
    for seed in range(seeds):
        p = H.HiddenParameters(snap, seed)
        before = getattr(p, kind).copy()
        p.advance(seconds)
        after = getattr(p, kind)
        out.append(np.log(after / before) if kind in ("t1", "t2") else after - before)
    return np.concatenate(out)


def test_drift_statistics():
    """Var[theta(t) - theta(0)] against the OU prediction, pooled over 8 seeds (>= 1064 samples).

    Hidden kinds start from a stationary draw: Var = 2 s^2 (1 - exp(-t/tau)), s = rel * population sd.
    T1 starts at the snapshot: Var[log ratio] = s^2 (1 - exp(-2 t/tau)).
    """
    rel, tau = H.DRIFT_CALIBRATION
    d = _pooled_change("delta", tau)
    assert np.std(d) == pytest.approx(rel * H.DELTA_SIGMA * math.sqrt(2 * (1 - math.exp(-1))), rel=0.10)
    d = _pooled_change("eps", tau / 4)
    assert np.std(d) == pytest.approx(rel * H.EPS_SIGMA * math.sqrt(2 * (1 - math.exp(-0.25))), rel=0.10)

    rel, tau = H.DRIFT_INTRINSIC
    pop = H._lognormal_sd(H.ZZ_MEDIAN_CZ, H.ZZ_LOG_SIGMA)
    d = _pooled_change("zz", tau)
    assert np.std(d) == pytest.approx(rel * pop * math.sqrt(2 * (1 - math.exp(-1))), rel=0.10)
    # intrinsic parameters barely move in an hour, calibration-epoch ones move far more (relative)
    hour_zz = np.std(_pooled_change("zz", 3600.0)) / pop
    hour_delta = np.std(_pooled_change("delta", 3600.0)) / H.DELTA_SIGMA
    assert hour_zz < 0.002 and hour_delta > 20 * hour_zz

    rel, tau = H.DRIFT_T1T2
    d = _pooled_change("t1", tau)
    assert np.std(d) == pytest.approx(rel * math.sqrt(1 - math.exp(-2)), rel=0.10)
    d = _pooled_change("t1", 20 * tau)  # stationary
    assert np.std(d) == pytest.approx(rel, rel=0.10)


def test_drift_does_not_touch_a_lam0_device_hidden_part():
    dev = HiddenTruthDevice("fake_torino", 3, lam=0.0)
    dev.advance(86400.0, recalibrate=True)
    t = dev.truth()
    assert all(v == 0.0 for k, v in t.items() if pkind(k) in ("zz", "delta", "eps", "roc"))


def test_advance_changes_state_and_public_values_but_not_stamp():
    dev = HiddenTruthDevice("fake_torino", 2)
    cal0, state0, truth0 = dev.public_calibration(), dev.state_id, dev.truth()
    dev.advance(3 * 3600.0)
    cal1 = dev.public_calibration()
    assert dev.state_id != state0
    assert cal1.stamp == cal0.stamp
    assert cal1.values["t1:5"] != cal0.values["t1:5"]
    # reported T1 tracks the drifted true T1 to within reporting noise (3% log-sd)
    truth1 = dev.truth()
    ratio = np.array([cal1.values[f"t1:{q}"] / truth1[f"t1:{q}"] for q in range(133)])
    assert np.std(np.log(ratio)) == pytest.approx(H.REPORT_T_LOG_SIGMA, rel=0.25)
    # reported e0 tracks the drifted base value, not the hidden per-device perturbation
    moved = np.array([abs(truth1[f"delta:{q}"] - truth0[f"delta:{q}"]) for q in range(133)])
    assert moved.max() > 0
    assert truth1["zz:0-1"] == pytest.approx(truth0["zz:0-1"], rel=0.02)


def test_recalibration_changes_stamp_and_redraws_calibration_epoch_parameters():
    dev = HiddenTruthDevice("fake_torino", 2)
    cal0, truth0 = dev.public_calibration(), dev.truth()
    dev.advance(60.0, recalibrate=True)
    cal1, truth1 = dev.public_calibration(), dev.truth()
    assert cal1.stamp != cal0.stamp
    d0 = np.array([truth0[f"delta:{q}"] for q in range(133)])
    d1 = np.array([truth1[f"delta:{q}"] for q in range(133)])
    e0 = np.array([truth0[f"eps:{q}"] for q in range(133)])
    e1 = np.array([truth1[f"eps:{q}"] for q in range(133)])
    assert abs(np.corrcoef(d0, d1)[0, 1]) < 0.3 and abs(np.corrcoef(e0, e1)[0, 1]) < 0.3
    assert np.std(d1) == pytest.approx(H.DELTA_SIGMA, rel=0.25)
    z0 = np.array([truth0[pname("zz", a, b)] for a, b in cal0.edges])
    z1 = np.array([truth1[pname("zz", a, b)] for a, b in cal0.edges])
    assert np.corrcoef(z0, z1)[0, 1] > 0.999  # intrinsic parameters survive recalibration
    dev.advance(0.0, recalibrate=True)
    assert dev.public_calibration().stamp not in (cal0.stamp, cal1.stamp)


def test_drift_is_deterministic():
    a, b = HiddenTruthDevice("fake_torino", 4), HiddenTruthDevice("fake_torino", 4)
    for dev in (a, b):
        dev.advance(1000.0)
        dev.advance(5000.0, recalibrate=True)
    assert a.truth() == b.truth()
    assert a.public_calibration() == b.public_calibration()


def test_advance_zero_without_recalibration_changes_nothing():
    """Regression: advance(0) redrew the reporting noise, moving public values with no elapsed time."""
    dev = HiddenTruthDevice("fake_torino", 4)
    dev.advance(3600.0)
    cal, state, truth = dev.public_calibration(), dev.state_id, dev.truth()
    dev.advance(0.0)
    dev.advance(0)
    assert dev.public_calibration() == cal and dev.state_id == state and dev.truth() == truth
    # a fresh device still reports the snapshot verbatim after advance(0)
    fresh = HiddenTruthDevice("fake_torino", 4)
    snap_values = fresh.public_calibration().values
    fresh.advance(0.0)
    assert fresh.public_calibration().values == snap_values and fresh.state_id.endswith(":v0")
    # drift after the no-op is the same as without it
    other = HiddenTruthDevice("fake_torino", 4)
    other.advance(3600.0)
    dev.advance(600.0), other.advance(600.0)
    assert dev.truth() == other.truth() and dev.public_calibration().values == other.public_calibration().values


def test_non_finite_lam_and_time_are_rejected():
    for lam in (float("inf"), float("nan"), -0.5):
        with pytest.raises(ValueError, match="lam"):
            HiddenTruthDevice("fake_torino", 0, lam=lam)
    dev = HiddenTruthDevice("fake_torino", 0)
    for seconds in (float("inf"), float("nan"), -1.0):
        with pytest.raises(ValueError, match="seconds"):
            dev.advance(seconds)
    assert dev.state_id.endswith(":v0")
