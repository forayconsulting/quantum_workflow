"""SimProvider: naming, registry, jobs, calibration, drift control."""
import numpy as np
import pytest
from qiskit import QuantumCircuit
from sim_helpers import ten_patch_circuit

from qattest.interfaces import DeviceProvider
from qattest.providers import get_provider
from qattest.providers.sim import SimProvider, parse_device_name
from qattest.types import CircuitResult, DeviceInfo, JobHandle, PublicCalibration


def test_name_parsing():
    n = parse_device_name("sim:fake_torino#3")
    assert (n.kind, n.backend, n.seed, n.lam, n.misspec) == ("sim", "fake_torino", 3, 1.0, False)
    n = parse_device_name("sim:fake_fez#12?lam=0.25&misspec=1")
    assert (n.backend, n.seed, n.lam, n.misspec) == ("fake_fez", 12, 0.25, True)
    assert n.canonical == "sim:fake_fez#12?lam=0.25&misspec=1"
    assert parse_device_name("sim:fake_fez#12?misspec=1&lam=0.25").canonical == n.canonical
    assert parse_device_name("sim:torino").canonical == "sim:fake_torino#0"
    assert parse_device_name("sim:fake_torino#4?lam=1&misspec=0").canonical == "sim:fake_torino#4"
    assert parse_device_name("stock:fake_sherbrooke").canonical == "stock:fake_sherbrooke"
    assert parse_device_name("ideal:FakeTorino").canonical == "ideal:fake_torino"
    for bad in ("fake_torino", "sim:fake_nowhere#1", "sim:fake_torino#x", "sim:fake_torino#1?lam=-1",
                "sim:fake_torino#1?foo=1", "stock:fake_torino#1", "ideal:fake_torino?lam=0", "hw:ibm_torino",
                "sim:fake_torino#1?misspec=maybe"):
        with pytest.raises(ValueError):
            parse_device_name(bad)


def test_implements_device_provider_and_lists_defaults():
    p = SimProvider()
    assert isinstance(p, DeviceProvider) and p.provider_name == "simulated"
    assert isinstance(get_provider("simulated", seed=3), SimProvider)
    devices = p.list_devices()
    assert all(isinstance(d, DeviceInfo) and d.simulated and d.provider == "simulated" for d in devices)
    names = [d.name for d in devices]
    assert {"sim:fake_torino#0", "stock:fake_torino", "ideal:fake_torino", "sim:fake_fez#0", "sim:fake_sherbrooke#0"} <= set(names)
    assert {d.name: d.num_qubits for d in devices}["sim:fake_fez#0"] == 156
    p.device("sim:fake_torino#77?lam=0.5")
    assert "sim:fake_torino#77?lam=0.5" in [d.name for d in p.list_devices()]


def test_registry_returns_the_same_drifting_device():
    p = SimProvider()
    a = p.device("sim:fake_torino#3")
    assert p.device("sim:torino#3") is a and p.device("sim:fake_torino#3?lam=1") is a
    assert p.device("sim:fake_torino#4") is not a
    assert p.device("sim:fake_torino#3?lam=0.5") is not a
    stock, ideal = p.device("stock:fake_torino"), p.device("ideal:fake_torino")
    assert stock.lam == 0.0 and not stock.ideal and ideal.ideal

    cal0 = p.public_calibration("sim:fake_torino#3")
    assert isinstance(cal0, PublicCalibration) and cal0.backend == "sim:fake_torino#3"
    state0 = a.state_id
    p.advance("sim:fake_torino#3", 7200.0)
    assert p.device("sim:fake_torino#3") is a and a.state_id != state0
    cal1 = p.public_calibration("sim:fake_torino#3")
    assert cal1.stamp == cal0.stamp and cal1.values != cal0.values
    p.advance("sim:fake_torino#3", 0.0, recalibrate=True)
    assert p.public_calibration("sim:fake_torino#3").stamp != cal0.stamp

    other_state = p.device("sim:fake_torino#4").state_id
    p.advance_all(60.0)
    assert p.device("sim:fake_torino#4").state_id != other_state
    assert stock.state_id == p.device("stock:fake_torino").state_id == "fake_torino#0:lam0:v0"
    with pytest.raises(ValueError, match="static"):
        p.advance("stock:fake_torino", 10.0)
    # stock/ideal report the snapshot
    assert p.public_calibration("stock:fake_torino").values == p.public_calibration("ideal:fake_torino").values


def test_submit_status_result():
    p = SimProvider(seed=1)
    cal = p.public_calibration("sim:fake_torino#2")
    circuits = [ten_patch_circuit(cal, 250), ten_patch_circuit(cal, 500)]
    job = p.submit("sim:torino#2", circuits, 300, tags=["qattest", "t1"])
    assert isinstance(job, JobHandle) and job.status == "DONE"
    assert job.backend == "sim:fake_torino#2" and job.provider == "simulated"
    assert p.status(job.job_id) == job
    res = p.result(job.job_id)
    assert len(res) == 2 and all(isinstance(r, CircuitResult) and r.shots == 300 for r in res)
    assert all(sum(r.registers["att"].values()) == 300 and sum(r.joint.values()) == 300 for r in res)
    assert p.result(job.job_id) == res  # results are stored, not re-sampled
    assert p.job_metadata(job.job_id)["tags"] == ["qattest", "t1"]
    job2 = p.submit("sim:fake_torino#2", circuits, 300)
    assert job2.job_id != job.job_id and p.result(job2.job_id) != res  # fresh shots
    with pytest.raises(KeyError, match="unknown job"):
        p.result("nope")
    with pytest.raises(KeyError):
        p.status("nope")

    # reproducible for a given provider seed and call sequence; different for another seed
    q = SimProvider(seed=1)
    assert q.result(q.submit("sim:fake_torino#2", circuits, 300).job_id) == res
    r = SimProvider(seed=2)
    assert r.result(r.submit("sim:fake_torino#2", circuits, 300).job_id) != res


def test_stock_ideal_and_sim_give_distinguishable_answers():
    p = SimProvider()
    cal = p.public_calibration("sim:fake_torino#1")
    c = ten_patch_circuit(cal, 2500)
    names = ("sim:fake_torino#1", "stock:fake_torino", "ideal:fake_torino", "sim:fake_torino#1?lam=0")
    dists = {n: p.device(n).exact(c) for n in names}

    # The hidden-truth device keeps each patch in one part; devices without correlations split
    # the same qubits into smaller parts, so distributions are compared per patch.
    patches = [part.qubits for part in dists["sim:fake_torino#1"].parts]
    assert len(patches) == 10

    def worst_tv(a, b):  # largest total-variation distance over the ten independent patches
        return max(0.5 * np.abs(dists[a].qubit_marginal(qs) - dists[b].qubit_marginal(qs)).sum() for qs in patches)

    assert worst_tv("sim:fake_torino#1", "stock:fake_torino") > 0.2
    assert worst_tv("stock:fake_torino", "ideal:fake_torino") > 0.02
    assert worst_tv("stock:fake_torino", "sim:fake_torino#1?lam=0") < 1e-12


def test_ecr_device_runs():
    p = SimProvider()
    cal = p.public_calibration("sim:fake_sherbrooke#0")
    assert cal.timing.cz_dt == 0 and cal.num_qubits == 127
    dev = p.device("sim:fake_sherbrooke#0")
    a, b = next(iter(dev.snapshot.gates["ecr"]))
    qc = QuantumCircuit(127, 2)
    qc.sx(a), qc.ecr(a, b), qc.delay(2000, a, unit="dt"), qc.delay(2000, b, unit="dt"), qc.sx(a)
    qc.measure(a, 0), qc.measure(b, 1)
    res = p.result(p.submit("sim:fake_sherbrooke#0", [qc], 200).job_id)[0]
    assert sum(res.registers["c"].values()) == 200


def test_firewall_no_verifier_imports():
    """The truth side does not import verifier-side modules."""
    import subprocess
    import sys

    code = (
        "import sys, qattest.providers, qattest.providers.sim, qattest.sim;"
        "bad=[m for m in sys.modules if m.startswith(('qattest.model','qattest.probes','qattest.evidence'))];"
        "print(bad); sys.exit(1 if bad else 0)"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert out.returncode == 0, out.stdout + out.stderr
    code = "import sys, qattest.providers; sys.exit(1 if 'qattest.sim' in sys.modules else 0)"
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0


def test_submit_accepts_and_ignores_confirm():
    """Callers may pass `confirm` to any provider; the simulated one runs either way."""
    provider = SimProvider(seed=1)
    cal = provider.public_calibration("ideal:fake_torino")
    qc = QuantumCircuit(cal.num_qubits, 1)
    qc.x(5)
    qc.measure(5, 0)
    for confirm in (False, True):
        handle = provider.submit("ideal:fake_torino", [qc], 16, confirm=confirm)
        assert handle.status == "DONE" and provider.result(handle.job_id)[0].registers["c"] == {"1": 16}


def test_lam_is_not_rounded_in_the_registry_key():
    """Regression: lam was formatted with 6 significant digits, so close values shared a device."""
    a, b = parse_device_name("sim:fake_torino#1?lam=1.0000001"), parse_device_name("sim:fake_torino#1?lam=1")
    assert a.canonical != b.canonical and b.canonical == "sim:fake_torino#1"
    assert parse_device_name(a.canonical) == a
    c, d = parse_device_name("sim:fake_torino#1?lam=0.12345671"), parse_device_name("sim:fake_torino#1?lam=0.123457")
    assert c.canonical != d.canonical
    assert parse_device_name("sim:fake_torino#1?lam=2.0").canonical == "sim:fake_torino#1?lam=2"
    assert parse_device_name("sim:fake_torino#1?lam=5e-1").canonical == "sim:fake_torino#1?lam=0.5"
    p = SimProvider()
    assert p.device(a.canonical) is not p.device(b.canonical)
    assert p.device("sim:fake_torino#1?lam=1.0000001").lam == 1.0000001
    for bad in ("inf", "-inf", "nan", "1e999", "abc", ""):
        with pytest.raises(ValueError, match="lam must be a finite number"):
            parse_device_name(f"sim:fake_torino#1?lam={bad}")


def test_job_ids_are_reproducible_per_provider():
    """Enrollment ids are derived from job ids, so the ids must not depend on other providers."""
    qc = QuantumCircuit(133, 1)
    qc.x(0), qc.measure(0, 0)
    p, q = SimProvider(), SimProvider()
    ids = [x.submit("ideal:fake_torino", [qc], 5).job_id for x in (p, q, p, q)]
    assert ids == ["sim-000001", "sim-000001", "sim-000002", "sim-000002"]


def test_advance_all_skips_static_devices_and_zero_time_is_a_no_op():
    p = SimProvider()
    sim, stock = p.device("sim:fake_torino#5"), p.device("stock:fake_torino")
    cal0, state0 = p.public_calibration("sim:fake_torino#5"), sim.state_id
    p.advance("sim:fake_torino#5", 0.0)
    p.advance_all(0.0)
    assert sim.state_id == state0 and p.public_calibration("sim:fake_torino#5") == cal0
    p.advance_all(30.0)
    assert sim.state_id != state0 and stock.state_id.endswith(":v0")
