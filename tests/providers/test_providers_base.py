"""providers.base: calibration reading, ISA validation, result conversion."""
import math
from types import SimpleNamespace

import numpy as np
import pytest
from providers_helpers import fake_backend
from qiskit import QuantumCircuit
from qiskit.circuit import Parameter
from qiskit.primitives import BitArray, DataBin, PrimitiveResult, SamplerPubResult

from qattest.providers.base import (
    IsaError,
    circuit_results_from_primitive,
    durations_from_target,
    public_calibration_from_backend,
    validate_isa,
)
from qattest.types import DeviceTiming, PublicCalibration


@pytest.fixture(scope="module")
def torino():
    return fake_backend("fake_torino")


@pytest.fixture(scope="module")
def torino_cal(torino):
    return public_calibration_from_backend(torino)


# --- public calibration -------------------------------------------------------------------------


def test_torino_calibration(torino, torino_cal):
    cal = torino_cal
    assert cal.backend == "fake_torino"
    assert cal.num_qubits == 133
    assert len(cal.edges) == 150  # 300 directed cz entries
    assert all(a < b for a, b in cal.edges)
    assert cal.edges == sorted(set(cal.edges))
    assert (0, 1) in cal.edges and (0, 15) in cal.edges
    t = cal.timing
    assert (t.dt, t.sx_dt, t.x_dt, t.cz_dt, t.meas_dt) == (4e-9, 8, 8, 17, 390)
    assert t.rep_delay == pytest.approx(250e-6)
    assert cal.stamp == "2025-02-26T20:26:08Z"  # properties().last_update_date in UTC
    # every qubit of this snapshot has all five values
    assert len(cal.values) == 5 * 133
    props = torino.properties().qubit_property(0)
    assert cal.values["t1:0"] == props["T1"][0]
    assert cal.values["t2:0"] == props["T2"][0]
    assert cal.values["e0:0"] == props["prob_meas1_prep0"][0] == 0.16845703125
    assert cal.values["e1:0"] == props["prob_meas0_prep1"][0] == 0.1650390625
    assert cal.values["sxerr:0"] == torino.target["sx"][(0,)].error
    assert all(math.isfinite(v) for v in cal.values.values())
    PublicCalibration.model_validate(cal.model_dump())


def test_ecr_backend_calibration():
    cal = public_calibration_from_backend(fake_backend("fake_sherbrooke"))
    assert cal.num_qubits == 127
    assert cal.timing.cz_dt == 0
    assert len(cal.edges) == 144
    assert all(a < b for a, b in cal.edges)
    assert "t1:5" in cal.values


class _Props:
    """Backend properties with edited qubit entries."""

    def __init__(self, inner, edits):
        self._inner = inner
        self._edits = edits
        self.last_update_date = inner.last_update_date

    def qubit_property(self, q):
        out = dict(self._inner.qubit_property(q))
        for key, value in self._edits.get(q, {}).items():
            if value is None:
                out.pop(key, None)
            else:
                out[key] = (value, None)
        return out

    def gate_error(self, gate, qubits):
        return self._inner.gate_error(gate, qubits)


def _wrapped(backend, edits=None, props=True, calibration_id=None):
    return SimpleNamespace(
        name=backend.name,
        target=backend.target,
        coupling_map=backend.coupling_map,
        properties=(lambda: _Props(backend.properties(), edits or {})) if props else (lambda: None),
        configuration=lambda: SimpleNamespace(),  # no default_rep_delay
        calibration_id=calibration_id,
    )


def test_missing_data_skips_whole_qubit_and_fallbacks():
    manila = fake_backend("fake_manila")
    edits = {
        1: {"T1": float("nan")},  # not finite -> qubit 1 dropped entirely
        2: {"prob_meas1_prep0": None, "prob_meas0_prep1": None},  # falls back to readout_error
        3: {"T2": None},  # absent in properties -> taken from target.qubit_properties
    }
    cal = public_calibration_from_backend(_wrapped(manila, edits))
    assert not any(k.endswith(":1") for k in cal.values)
    assert len(cal.values) == 5 * 4
    ro = manila.properties().qubit_property(2)["readout_error"][0]
    assert cal.values["e0:2"] == ro and cal.values["e1:2"] == ro
    assert cal.values["t2:3"] == manila.target.qubit_properties[3].t2
    assert cal.timing.rep_delay == DeviceTiming(dt=1, sx_dt=1, x_dt=1, meas_dt=1).rep_delay  # default kept


def test_stamp_fallbacks():
    manila = fake_backend("fake_manila")
    no_props = public_calibration_from_backend(_wrapped(manila, props=False, calibration_id="cal-123"))
    assert no_props.stamp == "cal-123"
    # without properties the values come from the target (symmetric readout error)
    assert no_props.values["e0:0"] == no_props.values["e1:0"] == manila.target["measure"][(0,)].error
    assert public_calibration_from_backend(_wrapped(manila, props=False)).stamp == "unknown"


def test_durations_from_target(torino):
    d = durations_from_target(torino.target)
    assert d["sx"] == 8 and d["x"] == 8 and d["cz"] == 17 and d["measure"] == 390 and d["rz"] == 0
    assert "delay" not in d and "if_else" not in d
    assert durations_from_target(fake_backend("fake_sherbrooke").target)["ecr"] > 0


# --- ISA validation -----------------------------------------------------------------------------


def _good(n=133):
    qc = QuantumCircuit(n, 2)
    qc.x(1)
    qc.sx(2)
    qc.rz(0.3, 2)
    qc.delay(100, 2, unit="dt")
    qc.barrier([1, 2])
    qc.cz(2, 1)  # either direction of a coupled pair
    qc.measure([1, 2], [0, 1])
    return qc


def test_isa_accepts_native_circuit(torino, torino_cal):
    validate_isa(_good(), cal=torino_cal)
    validate_isa([_good(), _good()], target=torino.target)
    validate_isa([_good()], cal=torino_cal, target=torino.target)
    with pytest.raises(ValueError):
        validate_isa([_good()])


def _mutations():
    def h(qc):
        qc.h(0)

    def uncoupled(qc):
        qc.cz(0, 50)

    def delay_seconds(qc):
        qc.delay(1.0, 0, unit="us")

    def param(qc):
        qc.rz(Parameter("a"), 0)

    def three(qc):
        qc.ccx(0, 1, 2)

    def control_flow(qc):
        with qc.if_test((qc.clbits[0], 1)):
            qc.x(0)

    return [h, uncoupled, delay_seconds, param, three, control_flow]


@pytest.mark.parametrize("mutate", _mutations(), ids=lambda f: f.__name__)
@pytest.mark.parametrize("mode", ["cal", "target", "both"])
def test_isa_rejects(torino, torino_cal, mutate, mode):
    qc = _good()
    mutate(qc)
    kwargs = {"cal": {"cal": torino_cal}, "target": {"target": torino.target}}
    kwargs["both"] = {**kwargs["cal"], **kwargs["target"]}
    with pytest.raises(IsaError):
        validate_isa([_good(), qc], **kwargs[mode])


def test_isa_rejects_wrong_width(torino, torino_cal):
    with pytest.raises(IsaError, match="physical"):
        validate_isa(_good(5), cal=torino_cal)
    with pytest.raises(IsaError, match="physical"):
        validate_isa(_good(5), target=torino.target)


def test_isa_ecr_direction_and_calibration_only_ops():
    sher = fake_backend("fake_sherbrooke")
    cal = public_calibration_from_backend(sher)
    a, b = next(iter(sher.target["ecr"].keys()))
    assert (b, a) not in sher.target["ecr"]
    ok = QuantumCircuit(127)
    ok.ecr(a, b)
    validate_isa(ok, cal=cal, target=sher.target)
    flipped = QuantumCircuit(127)
    flipped.ecr(b, a)
    with pytest.raises(IsaError, match="does not support"):
        validate_isa(flipped, cal=cal, target=sher.target)
    with pytest.raises(IsaError, match="native"):  # calibration alone cannot vouch for ecr
        validate_isa(ok, cal=cal)
    cz = QuantumCircuit(127)
    cz.cz(a, b)
    with pytest.raises(IsaError):
        validate_isa(cz, cal=cal)  # cz_dt == 0 on an ecr device


# --- result conversion --------------------------------------------------------------------------


def test_results_registers_and_joint_bit_order():
    # att (2 bits) was added first, pay (1 bit) second. Shots: att=0b01 & pay=1 (x3), att=0b10 & pay=0 (x1)
    att = BitArray.from_samples([1, 1, 1, 2], num_bits=2)
    pay = BitArray.from_samples([1, 1, 1, 0], num_bits=1)
    single = BitArray.from_samples([0, 3], num_bits=2)
    result = PrimitiveResult(
        [
            SamplerPubResult(DataBin(att=att, pay=pay, shape=())),
            SamplerPubResult(DataBin(c=single, shape=())),
        ]
    )
    out = circuit_results_from_primitive(result, ["h0", "h1"])
    assert [r.circuit_hash for r in out] == ["h0", "h1"]
    assert out[0].shots == 4
    assert out[0].registers == {"att": {"01": 3, "10": 1}, "pay": {"1": 3, "0": 1}}
    # first register rightmost: joint = pay + att
    assert out[0].joint == {"101": 3, "010": 1}
    assert out[1].registers == {"c": {"00": 1, "11": 1}} and out[1].joint == {"00": 1, "11": 1}
    assert out[1].shots == 2
    with pytest.raises(ValueError):
        circuit_results_from_primitive(result, ["only-one"])


def test_results_reject_non_bitarray():
    result = PrimitiveResult([SamplerPubResult(DataBin(iq=np.zeros((4, 2)), shape=()))])
    with pytest.raises(TypeError):
        circuit_results_from_primitive(result, ["h"])


def test_results_joint_uses_given_register_order():
    att = BitArray.from_samples([1, 1, 1, 2], num_bits=2)
    pay = BitArray.from_samples([1, 1, 1, 0], num_bits=1)
    # payload lists pay first although the circuit added att first
    result = PrimitiveResult([SamplerPubResult(DataBin(pay=pay, att=att, shape=()))])
    assert circuit_results_from_primitive(result, ["h"])[0].joint == {"011": 3, "100": 1}
    out = circuit_results_from_primitive(result, ["h"], [["att", "pay"]])
    assert out[0].joint == {"101": 3, "010": 1}
    with pytest.raises(ValueError, match="registers"):
        circuit_results_from_primitive(result, ["h"], [["att"]])
    with pytest.raises(ValueError, match="registers"):
        circuit_results_from_primitive(result, ["h"], [["att", "pay", "x"]])
    with pytest.raises(ValueError):
        circuit_results_from_primitive(result, ["h"], [["att", "pay"], ["c"]])


# --- readout validation ---------------------------------------------------------------------------


def test_validate_readout():
    from qiskit import ClassicalRegister
    from qiskit.circuit import Clbit

    from qattest.providers.base import IsaError, ReadoutError, register_names, validate_readout

    good = _good()
    validate_readout(good)
    validate_readout([good, good])
    assert register_names(good) == ["c"]

    no_creg = QuantumCircuit(133)
    no_creg.x(7)
    with pytest.raises(ReadoutError, match="circuit 1: has no classical register"):
        validate_readout([good, no_creg])

    measure_all_ok = QuantumCircuit(133)
    measure_all_ok.add_register(ClassicalRegister(2, "att"))
    measure_all_ok.measure(3, 1)  # one bit of the register is enough
    validate_readout(measure_all_ok)

    unmeasured = QuantumCircuit(133, 1)
    unmeasured.x(7)
    with pytest.raises(ReadoutError, match="no measurement"):
        validate_readout(unmeasured)

    one_empty = QuantumCircuit(133)
    one_empty.add_register(ClassicalRegister(1, "att"))
    one_empty.add_register(ClassicalRegister(1, "pay"))
    one_empty.measure(7, 0)
    with pytest.raises(ReadoutError, match="pay"):
        validate_readout(one_empty)

    loose = QuantumCircuit(133)
    loose.add_register(ClassicalRegister(1, "att"))
    loose.add_bits([Clbit()])
    loose.measure(7, 0)
    loose.measure(8, 1)
    with pytest.raises(ReadoutError, match="belongs to no classical register"):
        validate_readout(loose)

    overlap = QuantumCircuit(133)
    reg = ClassicalRegister(2, "att")
    overlap.add_register(reg)
    overlap.add_register(ClassicalRegister(name="ov", bits=[reg[0]]))
    overlap.measure(7, 0)
    with pytest.raises(ReadoutError, match="several registers"):
        validate_readout(overlap)
    assert issubclass(ReadoutError, IsaError)


@pytest.mark.parametrize("b_order, a_first", [((0, 1), True), ((1, 0), True), ((1, 0), False)])
def test_validate_readout_rejects_registers_not_in_clbit_order(b_order, a_first):
    """joint is the registers concatenated in circuit order; it is the bitstring over all clbits
    only if that concatenation is the clbits in order."""
    from qiskit import ClassicalRegister
    from qiskit.circuit import Clbit

    from qattest.providers.base import ReadoutError, validate_readout

    def build(b_order, a_first):
        bits = [Clbit() for _ in range(3)]
        qc = QuantumCircuit(133)
        qc.add_bits(bits)
        ra = ClassicalRegister(bits=[bits[2]], name="a")
        rb = ClassicalRegister(bits=[bits[i] for i in b_order], name="b")
        for reg in (ra, rb) if a_first else (rb, ra):
            qc.add_register(reg)
        qc.measure([5, 6, 7], bits)
        return qc

    with pytest.raises(ReadoutError, match="clbit order"):
        validate_readout(build(b_order, a_first))
    validate_readout(build((0, 1), False))  # b=[0,1] then a=[2] is clbit order


@pytest.mark.parametrize("mode", ["cal", "target", "both"])
@pytest.mark.parametrize("name,nq,params", [("sx", 1, []), ("rz", 1, []), ("cz", 2, []), ("measure", 1, [])])
def test_isa_rejects_custom_gates_with_native_names(torino, torino_cal, mode, name, nq, params):
    from qiskit.circuit import Gate

    from qattest.providers.base import IsaError

    qc = _good()
    qc.append(Gate(name, nq, params), [1, 2][:nq])
    kwargs = {"cal": torino_cal} if mode != "target" else {}
    if mode != "cal":
        kwargs["target"] = torino.target
    with pytest.raises(IsaError):
        validate_isa(qc, **kwargs)


def _fake_barrier_circuit():
    """Reviewer repro: a custom gate named "barrier" with a non-native definition on uncoupled qubits."""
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
    return qc


@pytest.mark.parametrize("mode", ["cal", "target", "both"])
def test_isa_rejects_custom_gate_named_barrier(torino, torino_cal, mode):
    """The barrier exemption is for qiskit's Barrier class, not for the name."""
    from qiskit.circuit import Gate, Instruction

    from qattest.providers.base import IsaError

    kwargs = {"cal": torino_cal} if mode != "target" else {}
    if mode != "cal":
        kwargs["target"] = torino.target
    with pytest.raises(IsaError, match="not the native Barrier"):
        validate_isa(_fake_barrier_circuit(), **kwargs)
    for op, qubits in [(Gate("barrier", 1, []), [1]), (Instruction("barrier", 2, 0, []), [0, 50])]:
        qc = QuantumCircuit(133, 1)
        qc.append(op, qubits)
        qc.measure(1, 0)
        with pytest.raises(IsaError, match="not the native Barrier"):
            validate_isa(qc, **kwargs)
    # the real directive is still accepted, on any number of qubits, coupled or not
    real = QuantumCircuit(133, 3)
    real.barrier(0, 50, 100)
    real.barrier()
    real.measure([0, 50, 100], [0, 1, 2])
    validate_isa(real, **kwargs)
