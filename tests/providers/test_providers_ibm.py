"""IBMProvider end to end against a local fake backend, plus the confirm gate and job states."""
import inspect
import json
import time
from types import SimpleNamespace

import pytest
from providers_helpers import fake_backend
from qiskit import ClassicalRegister, QuantumCircuit
from qiskit.circuit import Clbit

import qattest.providers.ibm as ibm_module
from qattest.canonical import circuit_hash
from qattest.interfaces import DeviceProvider
from qattest.program import Op, PatchProgram, assemble
from qattest.providers import get_provider
from qattest.providers.base import (
    ConfirmationRequired,
    IsaError,
    JobFailed,
    NotReady,
    ReadoutError,
    ResultUnavailable,
)
from qattest.providers.ibm import SAMPLER_OPTIONS_SET, CostLimitExceeded, IBMProvider
from qattest.types import CostEstimate

SHOTS = 256


def _multi_register_circuit():
    """att (2 bits: q1, q2) then pay (1 bit: q4). Prepares q1=1, q2=0, q4=1."""
    qc = QuantumCircuit(133)
    qc.add_register(ClassicalRegister(2, "att"))
    qc.add_register(ClassicalRegister(1, "pay"))
    qc.x(1)
    qc.x(4)
    qc.delay(50, 2, unit="dt")
    qc.barrier([1, 2, 4])
    qc.measure([1, 2], [0, 1])
    qc.measure(4, 2)
    return qc


def _probe_circuit(timing):
    """Assembled patch program: sx sx (= x up to phase) on q10 with idle neighbour q11."""
    prog = PatchProgram(
        qubits=(10, 11),
        moments=((Op("sx", (10,)),), (Op("delay", (10,), 100), Op("delay", (11,), 100)), (Op("sx", (10,)),)),
    )
    return assemble([prog], 133, timing).circuit


def _provider(**kwargs):
    return IBMProvider(backend_factory=fake_backend, device_names=["fake_torino"], seed_simulator=11, **kwargs)


def _wait_done(provider, job_id, timeout=120.0):
    """Test-side polling; the provider itself never waits."""
    end = time.time() + timeout
    while time.time() < end:
        handle = provider.status(job_id)
        if handle.status in ("DONE", "ERROR", "CANCELLED"):
            return handle
        time.sleep(0.2)
    raise AssertionError("local job did not finish in time")


@pytest.fixture(scope="module")
def finished():
    provider = _provider()
    cal = provider.public_calibration("fake_torino")
    circuits = [_multi_register_circuit(), _probe_circuit(cal.timing)]
    handle = provider.submit("fake_torino", circuits, SHOTS, tags=["qattest", "test-run"], confirm=True)
    final = _wait_done(provider, handle.job_id)
    return SimpleNamespace(provider=provider, cal=cal, circuits=circuits, handle=handle, final=final)


# --- construction and credentials -----------------------------------------------------------------


def test_no_credential_parameters_or_account_writes():
    for func in (IBMProvider.__init__, IBMProvider.submit, get_provider):
        names = set(inspect.signature(func).parameters)
        assert not names & {"token", "api_key", "apikey", "key", "password", "channel", "instance"}
    source = inspect.getsource(ibm_module)
    assert "save_account" not in source
    assert "QiskitRuntimeService()" in source


def test_service_is_created_lazily_without_arguments(monkeypatch):
    calls = []

    class FakeService:
        def __init__(self, *args, **kwargs):
            calls.append((args, kwargs))

        def backend(self, name):
            return fake_backend(name)

    import qiskit_ibm_runtime

    monkeypatch.setattr(qiskit_ibm_runtime, "QiskitRuntimeService", FakeService)
    provider = IBMProvider()
    assert provider.provider_name == "ibm"
    assert calls == []  # nothing happens at construction
    cal = provider.public_calibration("fake_manila")
    assert calls == [((), {})]
    assert cal.num_qubits == 5
    provider.public_calibration("fake_manila")
    assert len(calls) == 1


def test_service_or_factory_not_both():
    with pytest.raises(ValueError):
        IBMProvider(service=object(), backend_factory=fake_backend)


def test_protocol_and_local_labels():
    provider = _provider()
    assert isinstance(provider, DeviceProvider)
    assert provider.provider_name == "simulated"  # fake backends are never labelled as hardware
    (info,) = provider.list_devices()
    assert (info.name, info.num_qubits, info.simulated, info.provider) == ("fake_torino", 133, True, "simulated")
    assert isinstance(get_provider("ibm", backend_factory=fake_backend), IBMProvider)


def test_injected_service_lists_and_fetches_jobs():
    job = SimpleNamespace(
        status=lambda: "RUNNING", backend=lambda: fake_backend("fake_manila"), job_id=lambda: "abc"
    )
    seen = []
    service = SimpleNamespace(
        backends=lambda: [fake_backend("fake_manila")],
        backend=fake_backend,
        job=lambda job_id: seen.append(job_id) or job,
    )
    provider = IBMProvider(service=service)
    assert [d.name for d in provider.list_devices()] == ["fake_manila"]
    handle = provider.status("abc")  # unknown to this object -> service.job
    assert (handle.status, handle.backend, handle.provider) == ("RUNNING", "fake_manila", "simulated")
    provider.status("abc")
    assert seen == ["abc"]
    with pytest.raises(KeyError):
        _provider().status("abc")  # local mode has no service to ask


# --- options ----------------------------------------------------------------------------------------


def test_sampler_options_exist_and_are_set():
    from qiskit_ibm_runtime import SamplerV2
    from qiskit_ibm_runtime.options_models.sampler import SamplerOptions

    assert type(SamplerV2(mode=fake_backend("fake_torino")).options) is SamplerOptions

    # every option path we set exists in the installed qiskit-ibm-runtime
    for path in SAMPLER_OPTIONS_SET + ("execution.rep_delay", "simulator.seed_simulator"):
        obj = SamplerOptions()
        for part in path.split("."):
            assert hasattr(obj, part), path
            obj = getattr(obj, part)

    sampler = _provider(rep_delay=200e-6)._make_sampler(fake_backend("fake_torino"), 300, ["a", "b"])
    opts = sampler.options
    assert opts.default_shots == 300
    assert opts.dynamical_decoupling.enable is False
    assert opts.twirling.enable_gates is False
    assert opts.twirling.enable_measure is False
    assert opts.environment.job_tags == ["a", "b"]
    assert opts.execution.rep_delay == 200e-6
    assert opts.simulator.seed_simulator == 11

    default = IBMProvider(backend_factory=fake_backend)._make_sampler(fake_backend("fake_torino"), 10, [])
    assert default.options.execution.rep_delay is None  # backend default applies
    assert default.options.simulator.seed_simulator is None


def test_sampler_passes_circuits_through_unchanged():
    """With our options the installed sampler's prepare step leaves each circuit as given."""
    from qiskit_ibm_runtime.executor_sampler.prepare import prepare

    sampler = _provider()._make_sampler(fake_backend("fake_torino"), 64, ["t"])
    circuits = [_multi_register_circuit(), _probe_circuit(_provider().public_calibration("fake_torino").timing)]
    program, executor_options = prepare(circuits, sampler.options, None, backend=fake_backend("fake_torino"))
    assert program.shots == 64
    assert [type(item).__name__ for item in program.items] == ["CircuitItem", "CircuitItem"]
    assert [circuit_hash(item.circuit) for item in program.items] == [circuit_hash(c) for c in circuits]
    assert executor_options.environment.job_tags == ["t"]


# --- confirm gate and validation ------------------------------------------------------------------


def test_submit_without_confirm_raises_estimate_and_runs_nothing():
    provider = _provider(overhead_s=1.5)
    qc = _multi_register_circuit()
    for kwargs in ({}, {"confirm": False}, {"confirm": 1}, {"confirm": "yes"}):
        with pytest.raises(ConfirmationRequired) as err:
            provider.submit("fake_torino", [qc, qc], 1000, tags=["t"], **kwargs)
    est = err.value.estimate
    assert isinstance(est, CostEstimate)
    assert (est.circuits, est.shots) == (2, 1000)
    # longest path: 50 dt delay (or 8 dt x) -> barrier -> 390 dt measure, rep_delay 250 us
    assert est.qpu_seconds == pytest.approx(2 * 1000 * ((50 + 390) * 4e-9 + 250e-6) + 1.5)
    assert est == provider.estimate("fake_torino", [qc, qc], 1000)
    assert err.value.backend == "fake_torino"
    assert provider._jobs == {}
    with pytest.raises(TypeError):
        provider.submit("fake_torino", [qc], 10, [], True)  # confirm is keyword-only


def test_submit_validates_before_confirm_or_run():
    provider = _provider()
    bad = QuantumCircuit(133, 1)
    bad.h(0)
    bad.measure(0, 0)
    for confirm in (False, True):
        with pytest.raises(IsaError):
            provider.submit("fake_torino", [_multi_register_circuit(), bad], 10, confirm=confirm)
    with pytest.raises(ValueError):
        provider.submit("fake_torino", [], 10, confirm=True)
    with pytest.raises(ValueError):
        provider.submit("fake_torino", [_multi_register_circuit()], 0, confirm=True)
    assert provider._jobs == {}


def test_cost_limit_blocks_even_with_confirm():
    provider = _provider(max_qpu_seconds=1.0)
    with pytest.raises(CostLimitExceeded) as err:
        provider.submit("fake_torino", [_multi_register_circuit()], 100, confirm=True)
    assert err.value.estimate.qpu_seconds > 1.0
    assert provider._jobs == {}


def test_precheck_jobs_applies_the_cap_to_the_sum_and_checks_every_job():
    """Audit finding: `max_qpu_seconds` was checked per job, so a multi-job enrollment could exceed
    it or stop part-way after a first job was queued. `precheck_jobs` checks all jobs first."""
    probe = _provider()
    one = probe.estimate("fake_torino", [_multi_register_circuit()], 100).qpu_seconds
    provider = _provider(max_qpu_seconds=1.5 * one)  # each job passes alone, the two together do not
    assert provider.precheck_jobs("fake_torino", [[_multi_register_circuit()]], 100) == pytest.approx(one)
    with pytest.raises(CostLimitExceeded, match="all jobs of the submission together") as err:
        provider.precheck_jobs("fake_torino", [[_multi_register_circuit()], [_multi_register_circuit()]], 100)
    assert err.value.total == pytest.approx(2 * one)
    bad = QuantumCircuit(133)  # no classical register: fails the readout check in the second job
    bad.x(0)
    with pytest.raises(ReadoutError):
        _provider().precheck_jobs("fake_torino", [[_multi_register_circuit()], [bad]], 100)
    assert provider._jobs == {}


# --- end to end ---------------------------------------------------------------------------------------


def test_end_to_end_results(finished):
    f = finished
    assert f.handle.backend == "fake_torino" and f.handle.provider == "simulated"
    assert f.handle.status in ("QUEUED", "RUNNING", "DONE")
    assert f.final.status == "DONE" and f.final.job_id == f.handle.job_id

    results = f.provider.result(f.handle.job_id)
    assert [r.circuit_hash for r in results] == [circuit_hash(c) for c in f.circuits]
    multi, probe = results
    assert multi.shots == SHOTS and probe.shots == SHOTS

    assert set(multi.registers) == {"att", "pay"}
    assert sum(multi.registers["att"].values()) == SHOTS
    assert sum(multi.registers["pay"].values()) == SHOTS
    assert sum(multi.joint.values()) == SHOTS
    # q1=1 (att bit 0), q2=0 (att bit 1), q4=1 (pay bit 0); joint = pay + att
    assert max(multi.registers["att"], key=multi.registers["att"].get) == "01"
    assert max(multi.registers["pay"], key=multi.registers["pay"].get) == "1"
    assert max(multi.joint, key=multi.joint.get) == "101"
    assert multi.registers["att"]["01"] > 0.85 * SHOTS
    # the joint counts marginalise to the register counts
    att, pay = {}, {}
    for bits, n in multi.joint.items():
        assert len(bits) == 3
        att[bits[1:]] = att.get(bits[1:], 0) + n
        pay[bits[0]] = pay.get(bits[0], 0) + n
    assert att == multi.registers["att"] and pay == multi.registers["pay"]

    # probe: sx.sx flips q10 (bit 0 of att), q11 stays 0
    assert set(probe.registers) == {"att"}
    assert probe.joint == probe.registers["att"]
    assert probe.registers["att"].get("01", 0) > 0.85 * SHOTS


def test_same_seed_reproduces_counts(finished):
    provider = _provider()
    handle = provider.submit("fake_torino", [finished.circuits[0]], SHOTS, confirm=True)
    _wait_done(provider, handle.job_id)
    assert provider.result(handle.job_id)[0] == finished.provider.result(finished.handle.job_id)[0]


def test_hashes_recomputed_from_job_inputs(finished):
    record = finished.provider._jobs[finished.handle.job_id]
    assert IBMProvider._hashes_from_inputs(record.job) == [circuit_hash(c) for c in finished.circuits]


def _service_inputs(job):
    """What `RuntimeJobV2.inputs` returns for a service job in 0.52.1: the executor params as
    `Executor.run` sends them (`model_dump(mode="json")`), parsed back from the response JSON
    with `RuntimeDecoder`. The "quantum_program" entry stays a plain dict."""
    from qiskit_ibm_runtime.json import RuntimeDecoder
    from qiskit_ibm_runtime.options_models import ExecutorOptions
    from qiskit_ibm_runtime.quantum_program.params_converters import (
        QUANTUM_PROGRAM_PARAMS_CONVERTERS,
    )

    wire = QUANTUM_PROGRAM_PARAMS_CONVERTERS["v2.0"].encoder(job.inputs, ExecutorOptions()).model_dump(mode="json")
    return json.loads(json.dumps({"params": wire}), cls=RuntimeDecoder)["params"]


def test_hashes_survive_the_service_wire_format(finished):
    job = finished.provider._jobs[finished.handle.job_id].job
    inputs = _service_inputs(job)
    assert type(inputs["quantum_program"]) is dict and inputs["schema_version"] == "v2.0"
    hashes = [circuit_hash(c) for c in finished.circuits]
    assert IBMProvider._hashes_from_inputs(SimpleNamespace(inputs=inputs)) == hashes
    # a dict that already holds the decoded program is accepted too
    assert IBMProvider._hashes_from_inputs(SimpleNamespace(inputs={"quantum_program": job.inputs})) == hashes
    with pytest.raises(RuntimeError):
        IBMProvider._hashes_from_inputs(SimpleNamespace(inputs={}))
    with pytest.raises(RuntimeError, match="schema version"):
        IBMProvider._hashes_from_inputs(SimpleNamespace(inputs={**inputs, "schema_version": "v99.0"}))


def test_result_for_service_job_from_another_process(finished):
    """Regression: `result(job_id)` on a fresh provider, with the inputs in the shape the service
    returns, used to raise RuntimeError."""
    job = finished.provider._jobs[finished.handle.job_id].job
    calls = []

    class Remote:
        status, result = job.status, job.result
        _backend = fake_backend("fake_torino")  # a record is only kept once the backend is known

        @property
        def inputs(self):
            calls.append(1)
            return _service_inputs(job)

    remote = Remote()
    provider = IBMProvider(service=SimpleNamespace(job=lambda job_id: remote, backend=fake_backend))
    expected = finished.provider.result(finished.handle.job_id)
    assert provider.result("x") == expected
    assert provider.result("x") == expected
    assert provider.status("x").status == "DONE"
    assert len(calls) == 1  # the params are downloaded once per provider object


def test_unreadable_job_inputs_are_reported_as_result_unavailable(finished):
    job = finished.provider._jobs[finished.handle.job_id].job
    expected = finished.provider.result(finished.handle.job_id)

    class Remote:
        status, result = job.status, job.result
        broken = True

        @property
        def inputs(self):
            if self.broken:
                raise ConnectionError("network down")
            return job.inputs

    remote = Remote()
    provider = IBMProvider(service=SimpleNamespace(job=lambda job_id: remote, backend=fake_backend))
    with pytest.raises(ResultUnavailable, match="ConnectionError") as err:
        provider.result("x")
    assert isinstance(err.value.__cause__, ConnectionError)
    # given hashes are used for that call only and are not kept
    assert [r.circuit_hash for r in provider.result("x", circuit_hashes=["a", "b"])] == ["a", "b"]
    remote.broken = False
    assert provider.result("x") == expected

    garbled = SimpleNamespace(status=job.status, result=job.result, inputs={"pubs": [None]})
    provider = IBMProvider(service=SimpleNamespace(job=lambda job_id: garbled, backend=fake_backend))
    with pytest.raises(ResultUnavailable, match="job inputs"):
        provider.result("x")


def _permuted_register_circuit(b_order=(0, 1)):
    """Registers a=[clbit 2], b=[clbits b_order]: not in clbit order. q5 is 1 -> clbit 0."""
    bits = [Clbit() for _ in range(3)]
    qc = QuantumCircuit(133)
    qc.add_bits(bits)
    qc.add_register(ClassicalRegister(bits=[bits[2]], name="a"))
    qc.add_register(ClassicalRegister(bits=[bits[i] for i in b_order], name="b"))
    qc.x(5)
    qc.measure([5, 6, 7], bits)
    return qc


@pytest.mark.parametrize("b_order", [(0, 1), (1, 0)])
def test_submit_rejects_registers_not_in_clbit_order(b_order, monkeypatch):
    """Regression: such a circuit was accepted and came back with a joint of '010' or '000'
    where the bitstring over its clbits is '001'."""
    provider = _provider()
    monkeypatch.setattr(provider, "_make_sampler", lambda *a, **k: pytest.fail("must not reach the sampler"))
    with pytest.raises(ReadoutError, match="clbit order"):
        provider.submit("fake_torino", [_permuted_register_circuit(b_order)], 50, confirm=True)
    with pytest.raises(ReadoutError, match="clbit order"):
        provider.estimate("fake_torino", [_permuted_register_circuit(b_order)], 50)


def test_result_refuses_foreign_job_with_registers_not_in_clbit_order(finished):
    """A job submitted elsewhere with such a circuit gets no CircuitResult (its joint would be wrong)."""
    job = finished.provider._jobs[finished.handle.job_id].job
    program = SimpleNamespace(items=[SimpleNamespace(circuit=_permuted_register_circuit())])
    foreign = SimpleNamespace(status=job.status, result=job.result, inputs={"quantum_program": program})
    provider = IBMProvider(service=SimpleNamespace(job=lambda job_id: foreign, backend=fake_backend))
    with pytest.raises(ResultUnavailable, match="clbit order"):
        provider.result("x", circuit_hashes=["a", "b"])


@pytest.mark.parametrize("shots", [2.5, 100.0, "100", True, None])
def test_shots_must_be_an_integer(shots):
    provider = _provider()
    with pytest.raises(TypeError, match="shots must be an integer"):
        provider.submit("fake_torino", [_multi_register_circuit()], shots, confirm=True)
    with pytest.raises(TypeError, match="shots must be an integer"):
        provider.estimate("fake_torino", [_multi_register_circuit()], shots)
    assert provider._jobs == {}


def test_a_string_is_one_tag():
    provider = _provider()
    b = provider._backend("fake_torino")
    assert provider._make_sampler(b, 10, "qattest").options.environment.job_tags == ["qattest"]
    assert provider._make_sampler(b, 10, ("a", 1)).options.environment.job_tags == ["a", "1"]


def test_result_for_job_from_another_process(finished):
    """A job fetched through the service has no stored hashes: recompute them, or take them as given."""
    job = finished.provider._jobs[finished.handle.job_id].job
    expected = finished.provider.result(finished.handle.job_id)
    service = SimpleNamespace(job=lambda job_id: job, backend=fake_backend)
    assert IBMProvider(service=service).result("x") == expected
    hashes = [circuit_hash(c) for c in finished.circuits]
    assert IBMProvider(service=service).result("x", circuit_hashes=hashes) == expected
    # given hashes are an expectation: they never replace what the job inputs say
    with pytest.raises(ValueError, match="differ"):
        IBMProvider(service=service).result("x", circuit_hashes=["a", "b"])
    with pytest.raises(ValueError, match="differ"):
        finished.provider.result(finished.handle.job_id, circuit_hashes=list(reversed(hashes)))
    # fallback only when the inputs cannot be read
    opaque = SimpleNamespace(status=job.status, result=job.result, inputs={})
    blind = IBMProvider(service=SimpleNamespace(job=lambda job_id: opaque, backend=fake_backend))
    with pytest.raises(ResultUnavailable, match="pass circuit_hashes"):
        blind.result("x")
    given = blind.result("x", circuit_hashes=["a", "b"])
    assert [r.circuit_hash for r in given] == ["a", "b"]
    assert [r.registers for r in given] == [r.registers for r in expected]


def test_job_metadata(finished):
    meta = finished.provider.job_metadata(finished.handle.job_id)
    json.dumps(meta)
    assert meta["tags"] == ["qattest", "test-run"]
    assert meta["shots"] == SHOTS and meta["circuits"] == 2
    assert meta["status"] == "DONE" and meta["provider"] == "simulated"
    assert meta["sampler_options"] == {
        "default_shots": SHOTS,
        "dynamical_decoupling.enable": False,
        "twirling.enable_gates": False,
        "twirling.enable_measure": False,
        "environment.job_tags": ["qattest", "test-run"],
    }
    assert set(meta["sampler_options"]) == set(SAMPLER_OPTIONS_SET)
    # local jobs report the same metric structure as service jobs, with zero usage
    assert set(meta["metrics"]["timestamps"]) == {"created", "running", "finished"}
    assert meta["metrics"]["usage"] == {"qpu_charge_time_seconds": 0, "status": "complete"}
    assert meta["usage_seconds"] == 0
    assert meta["estimate_qpu_seconds"] > 0


# --- job states (stub jobs; the mapping is ours, the states are the runtime's) ------------------------


class _StubJob:
    def __init__(self, status, message=""):
        self._status = status
        self._message = message
        self.result_called = False

    def status(self):
        return self._status

    def error_message(self):
        return self._message

    def result(self):
        self.result_called = True
        raise AssertionError("result() must not be called on an unfinished job")


@pytest.mark.parametrize(
    "raw, mapped",
    [("INITIALIZING", "QUEUED"), ("QUEUED", "QUEUED"), ("RUNNING", "RUNNING"), ("running", "RUNNING")],
)
def test_result_never_waits(raw, mapped):
    provider = _provider()
    job = _StubJob(raw)
    provider._jobs["j1"] = ibm_module._JobRecord(job=job, backend="fake_torino", provider="simulated")
    assert provider.status("j1").status == mapped
    with pytest.raises(NotReady) as err:
        provider.result("j1")
    assert err.value.status == mapped and err.value.job_id == "j1"
    assert job.result_called is False


@pytest.mark.parametrize("raw", ["ERROR", "CANCELLED"])
def test_failed_jobs_raise(raw):
    provider = _provider()
    provider._jobs["j2"] = ibm_module._JobRecord(job=_StubJob(raw, "boom"), backend="b", provider="simulated")
    assert provider.status("j2").status == raw
    with pytest.raises(JobFailed, match="boom") as err:
        provider.result("j2")
    assert err.value.status == raw


@pytest.mark.parametrize("payload", [None, [SimpleNamespace(no_data=1)]])
def test_done_job_with_a_payload_that_is_not_a_sampler_result_raises_result_unavailable(payload):
    """Audit finding: a payload that decoded to something other than a PrimitiveResult escaped
    as AttributeError or TypeError instead of ResultUnavailable."""

    class Done(_StubJob):
        def result(self):
            return payload

    provider = _provider()
    provider._jobs["j3"] = ibm_module._JobRecord(
        job=Done("DONE"), backend="fake_torino", provider="simulated", circuit_hashes=["h"], register_names=[["att"]]
    )
    with pytest.raises(ResultUnavailable):
        provider.result("j3")


def test_runtime_status_values_are_all_mapped():
    from typing import get_args

    from qiskit_ibm_runtime.runtime_job_v2 import JobStatus

    assert set(get_args(JobStatus)) <= set(ibm_module._STATUS_MAP)
    assert set(ibm_module._STATUS_MAP.values()) == {"QUEUED", "RUNNING", "DONE", "ERROR", "CANCELLED"}


# --- regression: circuits that return no data must never be submitted ------------------------------


def _measured():
    qc = QuantumCircuit(133, 1)
    qc.x(7)
    qc.measure(7, 0)
    return qc


def _no_creg():
    qc = QuantumCircuit(133)
    qc.x(7)
    return qc


def _loose_clbit():
    qc = QuantumCircuit(133)
    qc.add_bits([Clbit()])
    qc.x(7)
    qc.measure(7, 0)
    return qc


def _unmeasured_register():
    qc = QuantumCircuit(133)
    qc.add_register(ClassicalRegister(1, "att"))
    qc.add_register(ClassicalRegister(1, "pay"))
    qc.x(7)
    qc.measure(7, 0)
    return qc


@pytest.mark.parametrize("bad", [_no_creg, _loose_clbit, _unmeasured_register])
def test_submit_rejects_circuits_without_readout(bad, monkeypatch):
    """Reviewer repro: [measured, no-creg] used to pass the confirm gate, run, and then lose the
    whole job's result to a StopIteration in the runtime's decoder."""
    provider = _provider()
    monkeypatch.setattr(provider, "_make_sampler", lambda *a, **k: pytest.fail("sampler must not be built"))
    for confirm in (False, True):
        with pytest.raises(ReadoutError, match="circuit 1"):
            provider.submit("fake_torino", [_measured(), bad()], 50, confirm=confirm)
    with pytest.raises(ReadoutError):
        provider.estimate("fake_torino", [bad()], 50)
    assert provider._jobs == {}
    assert issubclass(ReadoutError, IsaError)


def test_undecodable_result_is_reported_not_leaked():
    """Second line of defence: if the runtime decoder fails on a DONE job (here the original
    failure, forced by bypassing the readout check), `result` raises ResultUnavailable."""
    provider = _provider()
    b = provider._backend("fake_torino")
    job = provider._make_sampler(b, 20, []).run([_measured(), _no_creg()])
    provider._jobs["raw"] = ibm_module._JobRecord(job=job, backend="fake_torino", provider="simulated")
    assert _wait_done(provider, "raw").status == "DONE"
    with pytest.raises(ResultUnavailable) as err:
        provider.result("raw")
    assert isinstance(err.value.__cause__, StopIteration) and "StopIteration" in err.value.reason


def test_joint_follows_circuit_register_order_not_name_order():
    """Registers pay(1), att(2), aaa(1) added in that order: joint = aaa + att + pay."""
    qc = QuantumCircuit(133)
    for size, name in ((1, "pay"), (2, "att"), (1, "aaa")):
        qc.add_register(ClassicalRegister(size, name))
    qc.x(1)  # pay[0] = 1
    qc.x(3)  # att[1] = 1
    qc.measure([1, 2, 3, 4], [0, 1, 2, 3])
    provider = _provider()
    handle = provider.submit("fake_torino", [qc], 200, confirm=True)
    assert provider._jobs[handle.job_id].register_names == [["pay", "att", "aaa"]]
    _wait_done(provider, handle.job_id)
    (res,) = provider.result(handle.job_id)
    assert max(res.joint, key=res.joint.get) == "0101"
    assert res.joint["0101"] > 0.8 * 200


def test_submit_checks_backend_limits_before_confirm():
    provider = _provider()
    with pytest.raises(ValueError, match="shots"):
        provider.submit("fake_torino", [_measured()], 100_001)
    with pytest.raises(ValueError, match="circuits"):
        provider.submit("fake_torino", [_measured()] * 301, 10)
    with pytest.raises(ValueError, match="rep_delay"):
        _provider(rep_delay=1.0).submit("fake_torino", [_measured()], 10)
    assert provider._jobs == {}


# --- regression: custom gate named "barrier" must not reach the sampler ---------------------------


def test_submit_rejects_custom_gate_named_barrier(monkeypatch):
    """Reviewer repro: this circuit used to pass validation and run to DONE with the gate dropped."""
    from qiskit.circuit import Gate

    inner = QuantumCircuit(3)
    inner.h(0)
    inner.cx(0, 1)
    inner.ccx(0, 1, 2)
    gate = Gate("barrier", 3, [])
    gate.definition = inner
    qc = QuantumCircuit(133, 3)
    qc.append(gate, [0, 50, 100])
    qc.measure([0, 50, 100], [0, 1, 2])
    provider = _provider()
    monkeypatch.setattr(provider, "_make_sampler", lambda *a, **k: pytest.fail("sampler must not be built"))
    for confirm in (False, True):
        with pytest.raises(IsaError, match="not the native Barrier"):
            provider.submit("fake_torino", [_measured(), qc], 50, confirm=confirm)
    with pytest.raises(IsaError):
        provider.estimate("fake_torino", [qc], 50)
    assert provider._jobs == {}


# --- regression: only real hardware is labelled "ibm" ------------------------------------------------


def _ibm_backend(is_mock=False, simulator=False, name="ibm_stub", config=True):
    """An `IBMBackend` instance built without a service, holding only what the label check reads."""
    from qiskit_ibm_runtime import IBMBackend

    class _Stub(IBMBackend):
        num_qubits = 5

        @property
        def name(self):
            return self._stub_name

    b = object.__new__(_Stub)
    b.__dict__["_stub_name"] = name
    if is_mock is not None:
        b.__dict__["_is_mock"] = is_mock
    if config:
        b.__dict__["_configuration"] = SimpleNamespace(simulator=simulator)
    return b


def test_hardware_label_excludes_mock_devices_and_simulators():
    provider = IBMProvider(backend_factory=lambda name: None)
    real = _ibm_backend()
    assert ibm_module._is_hardware(real) and provider._provider_label(real) == "ibm"
    not_hardware = {
        "mock": _ibm_backend(is_mock=True),
        "simulator": _ibm_backend(simulator=True),
        "mock simulator": _ibm_backend(is_mock=True, simulator=True),
        "is_mock unknown": _ibm_backend(is_mock=None),  # reading is_mock raises AttributeError
        "simulator unknown": _ibm_backend(simulator=None),
        "no configuration": _ibm_backend(config=False),
        "fake backend": fake_backend("fake_manila"),
    }
    for case, backend in not_hardware.items():
        assert not ibm_module._is_hardware(backend), case
        assert provider._provider_label(backend) == "simulated", case
    # the reviewer's exact repro object
    from qiskit_ibm_runtime import IBMBackend

    mock = object.__new__(IBMBackend)
    mock.__dict__["_is_mock"] = True
    assert mock.is_mock is True and provider._provider_label(mock) == "simulated"


def test_list_devices_and_fetched_jobs_do_not_label_mocks_as_hardware():
    real, mock, sim = _ibm_backend(name="ibm_real"), _ibm_backend(True, name="mock_dev"), _ibm_backend(False, True, name="sim")
    jobs = {
        "on_real": SimpleNamespace(status=lambda: "QUEUED", _backend=real),
        "on_mock": SimpleNamespace(status=lambda: "QUEUED", _backend=mock),
        "on_sim": SimpleNamespace(status=lambda: "DONE", _backend=sim),
    }
    service = SimpleNamespace(backends=lambda: [real, mock, sim], backend=None, job=jobs.__getitem__)
    provider = IBMProvider(service=service)
    devices = {d.name: (d.provider, d.simulated) for d in provider.list_devices()}
    assert devices == {"ibm_real": ("ibm", False), "mock_dev": ("simulated", True), "sim": ("simulated", True)}
    assert "not hardware" in provider.list_devices()[1].description
    handles = {k: provider.status(k) for k in jobs}
    assert {k: (h.backend, h.provider) for k, h in handles.items()} == {
        "on_real": ("ibm_real", "ibm"),
        "on_mock": ("mock_dev", "simulated"),
        "on_sim": ("sim", "simulated"),
    }
    assert provider.job_metadata("on_mock")["provider"] == "simulated"


def test_fetched_job_without_backend_never_waits_and_is_not_labelled_hardware():
    """RuntimeJobV2.backend() waits for a final state when the job holds no backend; it must not be called."""
    real = _ibm_backend(name="ibm_real")
    job = SimpleNamespace(status=lambda: "QUEUED", _backend=None, backend=lambda: pytest.fail("would block"))
    provider = IBMProvider(service=SimpleNamespace(job=lambda job_id: job))
    handle = provider.status("j")
    assert (handle.status, handle.backend, handle.provider) == ("QUEUED", "", "simulated")
    assert "j" not in provider._jobs  # not cached, so the backend is picked up once known
    job._backend = real
    handle = provider.status("j")
    assert (handle.backend, handle.provider) == ("ibm_real", "ibm")


def test_seed_simulator_is_set_for_everything_but_hardware(monkeypatch):
    import qiskit_ibm_runtime
    from qiskit_ibm_runtime.options import SamplerOptions

    class _Sampler:  # stands in for SamplerV2, which needs a service for IBMBackend modes
        def __init__(self, mode):
            self.options = SamplerOptions()

    monkeypatch.setattr(qiskit_ibm_runtime, "SamplerV2", _Sampler)
    provider = IBMProvider(backend_factory=lambda name: None, seed_simulator=7)
    seed = lambda b: provider._make_sampler(b, 10, []).options.simulator.seed_simulator
    assert seed(_ibm_backend(is_mock=True)) == 7
    assert seed(_ibm_backend(simulator=True)) == 7
    assert seed(fake_backend("fake_manila")) == 7
    assert seed(_ibm_backend()) != 7  # hardware: left unset
