"""Binding levels L0 / L1 / L2 (docs/PROTOCOL.md section 8) on the simulated device."""
from __future__ import annotations

import math

import numpy as np
import pytest
from protocol_helpers import (
    HONEST,
    NOW,
    answer,
    chain,
    decorrelate,
    ghz_payload,
    l2_site,
    tv_distance,
)
from qiskit import ClassicalRegister, QuantumCircuit
from scipy.stats import chi2_contingency

from qattest import binding, cost, evidence, topology
from qattest.canonical import circuit_hash
from qattest.model import forward
from qattest.types import BindingLevel, Verdict, pname


@pytest.fixture(scope="module")
def payload(world):
    cal = world.fp.public
    qubits = chain(cal, 3)
    return qubits, [ghz_payload(cal, qubits), ghz_payload(cal, qubits, extra_layers=30)]


def schedule(circuit, timing) -> dict[int, int]:
    """Independent ASAP schedule: qubit -> time (dt) at which its measurement starts."""
    index = {q: i for i, q in enumerate(circuit.qubits)}
    clock = [0] * circuit.num_qubits
    start = {}
    for inst in circuit.data:
        qs = [index[q] for q in inst.qubits]
        name = inst.operation.name
        if name == "barrier":
            t = max(clock[q] for q in qs)
            for q in qs:
                clock[q] = t
        elif name == "measure":
            start[qs[0]] = clock[qs[0]]
        else:
            dur = {"sx": timing.sx_dt, "x": timing.x_dt, "cz": timing.cz_dt, "rz": 0}.get(name)
            if name == "delay":
                dur = int(inst.operation.params[0])
            t = max(clock[q] for q in qs)
            for q in qs:
                clock[q] = t + dur
    return start


def last_gate_end(circuit, timing, qubits) -> int:
    """Time (dt) at which the last sx / x / cz / rz on any of `qubits` ends."""
    index = {q: i for i, q in enumerate(circuit.qubits)}
    clock = [0] * circuit.num_qubits
    end = 0
    for inst in circuit.data:
        qs = [index[q] for q in inst.qubits]
        name = inst.operation.name
        if name == "barrier":
            t = max(clock[q] for q in qs)
            for q in qs:
                clock[q] = t
        elif name != "measure":
            dur = {"sx": timing.sx_dt, "x": timing.x_dt, "cz": timing.cz_dt, "rz": 0}.get(name)
            if name == "delay":
                dur = int(inst.operation.params[0])
            t = max(clock[q] for q in qs)
            for q in qs:
                clock[q] = t + dur
            if name != "delay" and set(qs) & set(qubits):
                end = max(end, t + dur)
    return end


# --- payload validation ----------------------------------------------------------------------------


def test_payload_validation(world):
    cal = world.fp.public
    q = chain(cal, 2)
    good = ghz_payload(cal, q)
    info = binding.analyse_payload(good, cal)
    assert info.qubits == tuple(sorted(q)) and set(info.measured) == set(q)
    assert info.body_dt == cost.circuit_duration_dt(good, cal.timing) - cal.timing.meas_dt

    def circuit(n=cal.num_qubits, reg="c"):
        qc = QuantumCircuit(n)
        qc.add_register(ClassicalRegister(1, reg))
        return qc

    small = circuit(n=3)
    small.sx(0)
    small.measure(0, 0)
    non_native = circuit()
    non_native.h(q[0])
    non_native.measure(q[0], 0)
    mid = circuit()
    mid.sx(q[0])
    mid.measure(q[0], 0)
    mid.x(q[0])
    unmeasured = circuit()
    unmeasured.sx(q[0])
    att = circuit(reg="att")
    att.sx(q[0])
    att.measure(q[0], 0)
    far = next(b for b in range(cal.num_qubits) if b != q[0] and (min(q[0], b), max(q[0], b)) not in set(map(tuple, cal.edges)))
    uncoupled = circuit()
    uncoupled.cz(q[0], far)
    uncoupled.measure(q[0], 0)
    twice = circuit()
    twice.measure(q[0], 0)
    twice.measure(q[1], 0)
    for name, bad in [("small", small), ("non_native", non_native), ("mid", mid), ("unmeasured", unmeasured), ("att", att), ("uncoupled", uncoupled), ("twice", twice)]:
        with pytest.raises(binding.PayloadError):
            binding.analyse_payload(bad, cal)
    with pytest.raises(binding.PayloadError, match="payload circuit 1"):
        binding.validate_payload([good, mid], cal)
    with pytest.raises(ValueError):
        binding.build_challenge(world.fp, nonce=b"n" * 32, issued_at=NOW, ttl=1, shots=16, binding="job")
    with pytest.raises(ValueError):
        binding.build_challenge(world.fp, nonce=b"n" * 32, issued_at=NOW, ttl=1, shots=16, payload=[good])
    # no enrolled spectator patch left: PayloadError, not a challenge without spectators
    bare = world.fp.model_copy(update={"patches": []})
    with pytest.raises(binding.PayloadError, match="no enrolled spectator patch"):
        binding.build_challenge(bare, nonce=b"n" * 32, issued_at=NOW, ttl=1, shots=16, binding="circuit", payload=[good], n_probe_circuits=0)


def test_challenges_are_deterministic_in_the_nonce(world, payload):
    _, circuits = payload
    kw = {"issued_at": NOW, "ttl": 10, "shots": 64, "payload": circuits}
    for level in ("job", "circuit", "correlated"):
        if level == "correlated":
            _, q = l2_site(world.fp)
            kw["payload"] = [ghz_payload(world.fp.public, q)]
        a, ca = binding.build_challenge(world.fp, nonce=b"a" * 32, binding=level, **kw)
        b, cb = binding.build_challenge(world.fp, nonce=b"a" * 32, binding=level, **kw)
        c, _ = binding.build_challenge(world.fp, nonce=b"b" * 32, binding=level, **kw)
        assert a == b and [circuit_hash(x) for x in ca] == [circuit_hash(x) for x in cb]
        assert [p.circuit_hash for p in a.circuits] == [circuit_hash(x) for x in ca]
        assert a.challenge_id != c.challenge_id and [p.circuit_hash for p in a.circuits] != [p.circuit_hash for p in c.circuits]


# --- L0 --------------------------------------------------------------------------------------------


def test_l0_interleaves_untouched_payload_circuits(world, payload):
    v, sim = world.verifier, world.sim
    _, circuits = payload
    t = world.tick()
    challenge, job_circuits = v.create_challenge(world.fp.enrollment_id, binding="job", payload=circuits, now=t)
    kinds = [p.kind for p in challenge.circuits]
    assert sorted(kinds) == ["payload"] * 2 + ["probe"] * 4
    for plan, qc in zip(challenge.circuits, job_circuits):
        if plan.kind == "payload":
            assert qc is circuits[plan.payload_index] and not plan.specs
            assert plan.circuit_hash == circuit_hash(circuits[plan.payload_index])
    job = v.submit(sim, challenge, job_circuits, now=t)
    transcript = v.fetch_transcript(sim, challenge, job.job_id, now=t)
    cert = v.verify(challenge.challenge_id, provider=sim, job_id=job.job_id, now=t)
    assert cert.body.verdict == Verdict.ACCEPT and cert.body.binding_level == BindingLevel.JOB
    assert cert.body.evidence.binding_db is None
    assert any("L0 (job) binding" in line and "Nothing in the results links" in line for line in cert.body.limitations)
    out = binding.payload_results(challenge, transcript)
    assert sorted(out) == [0, 1] and all(sum(r["c"].values()) == challenge.shots for r in out.values())


# --- L1 --------------------------------------------------------------------------------------------


def test_l1_bound_circuits(world, payload):
    """Structure of L1 circuits, exact payload distribution, and the full flow."""
    v, sim = world.verifier, world.sim
    cal = world.fp.public
    adj = topology.neighbour_map(cal)
    qubits, circuits = payload
    t = world.tick()
    challenge, job_circuits = v.create_challenge(world.fp.enrollment_id, binding="circuit", payload=circuits, now=t)
    assert [p.kind for p in challenge.circuits].count("bound") == 2
    assert [p.kind for p in challenge.circuits].count("probe") == 2  # 4 probe-carrying circuits in total
    device = sim.device(HONEST)
    near_payload = set(qubits).union(*(adj[q] for q in qubits))
    worst_tv = 0.0
    for plan, qc in zip(challenge.circuits, job_circuits):
        if plan.kind != "bound":
            continue
        user = circuits[plan.payload_index]
        # payload registers intact, "att" added last
        assert [(r.name, r.size) for r in qc.cregs] == [(r.name, r.size) for r in user.cregs] + [("att", len(plan.att_bits))]
        # spectators: disjoint from the payload and not coupled to it
        assert plan.specs and not near_payload & set(plan.att_bits)
        # every payload instruction is still there, in order
        strip = lambda c: [(i.operation.name, [c.find_bit(q).index for q in i.qubits], list(i.operation.params)) for i in c.data if i.operation.name not in ("measure", "barrier")]
        mine = [row for row in strip(qc) if set(row[1]) <= set(qubits) and row[0] != "delay"]
        assert mine == [row for row in strip(user) if row[0] != "delay"]
        # timing: every patch program ends when the payload's last gate ends, and all measured
        # qubits are measured at the same time
        timing = cal.timing
        starts = schedule(qc, timing)
        assert len(set(starts.values())) == 1
        t_meas = next(iter(starts.values()))
        assert last_gate_end(qc, timing, qubits) == t_meas
        for spec, (a, b) in zip(plan.specs, plan.spec_slices):
            assert plan.att_bits[a:b] == spec.qubits
            if spec.family != "readout" or any(spec.settings.get("pattern", [])):
                assert last_gate_end(qc, timing, spec.qubits) == t_meas
        # exact payload distribution with and without the spectators
        tv = tv_distance(device.exact(qc).register("c"), device.exact(user).register("c"))
        worst_tv = max(worst_tv, tv)
    print(f"\nL1: exact total-variation distance of the payload distribution, bound vs alone: {worst_tv:.2e}")
    assert worst_tv < 1e-9

    job = v.submit(sim, challenge, job_circuits, now=t)
    transcript = v.fetch_transcript(sim, challenge, job.job_id, now=t)
    cert = v.verify(challenge.challenge_id, provider=sim, job_id=job.job_id, now=t)
    print("L1 honest:", cert.body.verdict.value, round(cert.body.evidence.min_db, 1), "dB")
    assert cert.body.verdict == Verdict.ACCEPT and cert.body.binding_level == BindingLevel.CIRCUIT
    assert any("L1 (circuit) binding" in line for line in cert.body.limitations)
    assert any("standalone probe circuits" in line for line in cert.body.limitations)

    # sampled payload counts: bound run vs the payload run alone (same shots), chi-square test
    alone = sim.result(sim.submit(HONEST, circuits, challenge.shots).job_id)
    bound = binding.payload_results(challenge, transcript)
    for i, res in enumerate(alone):
        keys = sorted(set(res.registers["c"]) | set(bound[i]["c"]))
        table = np.array([[res.registers["c"].get(k, 0) for k in keys], [bound[i]["c"].get(k, 0) for k in keys]])
        table = table[:, table.sum(axis=0) >= 10]
        pvalue = chi2_contingency(table).pvalue
        print(f"L1 payload {i}: chi-square p-value of sampled counts, bound vs alone: {pvalue:.3f}")
        assert pvalue > 1e-4


def test_payload_barrier_over_other_qubits_does_not_delay_the_payload(world):
    """Regression: a payload barrier that spans non-payload qubits (what `measure_all()` emits)
    used to be copied as it was. It tied the spectators' clock to the payload's, the spectator
    programs were scheduled after the payload body, and the payload then idled in its final state
    until they were done (18 us for a 3-qubit GHZ payload on fake_torino). The simulator applies
    idle noise to explicit delays only, so only the schedule shows it."""
    fp = world.fp
    cal = fp.public
    timing = cal.timing

    def user(qubits, style):
        qc = ghz_payload(cal, qubits)
        out = QuantumCircuit(cal.num_qubits)
        out.add_register(ClassicalRegister(len(qubits), "c"))
        for inst in qc.data:
            if inst.operation.name == "barrier":
                if style == "payload":
                    out.barrier(qubits)
                elif style == "full":
                    out.barrier()
                else:  # payload qubits plus some far-away ones, and a barrier on non-payload qubits only
                    others = [q for q in range(cal.num_qubits) if q not in qubits]
                    out.barrier(others[:5])
                    out.barrier(list(qubits) + others[-40:])
            else:
                out.append(inst.operation, [qc.find_bit(q).index for q in inst.qubits], [qc.find_bit(c).index for c in inst.clbits])
        return out

    device = world.sim.device(HONEST)
    _, l2_qubits = l2_site(fp, 3, 0)
    for level, qubits in (("circuit", chain(cal, 3)), ("correlated", l2_qubits)):
        seen = {}
        for style in ("payload", "full", "mixed"):
            p = user(qubits, style)
            info = binding.analyse_payload(p, cal)
            assert info.qubits == tuple(sorted(qubits))
            assert info.body_dt == binding.analyse_payload(ghz_payload(cal, qubits), cal).body_dt
            challenge, (qc,) = binding.build_challenge(
                fp, nonce=b"k" * 32, issued_at=NOW, ttl=10, shots=64, binding=level, payload=[p], n_probe_circuits=0
            )
            (plan,) = challenge.circuits
            window = plan.binding["window_dt"]
            starts = schedule(qc, timing)
            assert len(set(starts.values())) == 1
            t_meas = next(iter(starts.values()))
            idle_dt = t_meas - window - last_gate_end(qc, timing, qubits)
            # no barrier of the bound circuit before the final one touches both a payload qubit
            # and an L1 spectator
            l1 = {x for spec in plan.specs for x in spec.qubits}
            mixed_barriers = [
                i for i in qc.data
                if i.operation.name == "barrier"
                and {qc.find_bit(q).index for q in i.qubits} & set(qubits)
                and {qc.find_bit(q).index for q in i.qubits} & l1
            ]
            assert len(mixed_barriers) == 1  # the one in front of the measurements
            assert idle_dt == 0, f"{level}/{style}: payload idles {idle_dt * timing.dt * 1e6:.2f} us before readout"
            # the planned duration is the real one: start of the shot to start of the measurements
            assert cost.circuit_duration_dt(qc, timing) - timing.meas_dt == t_meas
            assert challenge.est_qpu_seconds == pytest.approx(64 * (t_meas * timing.dt + timing.meas_dt * timing.dt + timing.rep_delay))
            seen[style] = (t_meas, challenge.est_qpu_seconds, device.exact(qc).register("c"))
        print(f"\n{level}: measurement start (dt) by payload barrier style:", {k: x[0] for k, x in seen.items()})
        assert seen["full"][:2] == seen["payload"][:2] == seen["mixed"][:2]
        assert tv_distance(seen["full"][2], seen["payload"][2]) < 1e-9
        assert tv_distance(seen["mixed"][2], seen["payload"][2]) < 1e-9


# --- L2 --------------------------------------------------------------------------------------------


def test_l2_structure_model_and_payload_perturbation(world):
    """The L2 window sits after the last payload gate; the conditional model of the spectator bit
    agrees with the device's exact probabilities; the payload distribution moves by relaxation
    over the window only."""
    fp = world.fp
    cal = fp.public
    device = world.sim.device(HONEST)
    truth = device.truth()
    worst = {1e-6: 0.0, 4e-6: 0.0}
    worst_tv = {1e-6: 0.0, 4e-6: 0.0}
    for rank in (0, 1, 2):
        s, q = l2_site(fp, 3, rank)
        user = ghz_payload(cal, q)
        for tau in list(worst):
            challenge, circuits = binding.build_challenge(
                fp, nonce=bytes([rank]) * 32, issued_at=NOW, ttl=10, shots=512, binding="correlated", payload=[user], tau_b_s=tau, n_probe_circuits=0
            )
            (plan,), (qc,) = challenge.circuits, circuits
            pair = plan.binding["pairs"][0]
            assert (pair["spectator"], pair["payload_qubit"]) == (s, q[0])  # the strongest zz next to the payload
            assert pair["tau_dt"] * cal.timing.dt <= tau + 1e-12
            assert plan.att_bits[pair["att_bit"]] == s and plan.binding["window_dt"] == pair["tau_dt"] + 2 * cal.timing.sx_dt
            adj = topology.neighbour_map(cal)
            l1_qubits = {x for spec in plan.specs for x in spec.qubits}
            assert not l1_qubits & ({s} | adj[s] | set(q) | set().union(*(adj[x] for x in q)))
            starts = schedule(qc, cal.timing)
            t_meas = next(iter(starts.values()))
            assert len(set(starts.values())) == 1
            assert last_gate_end(qc, cal.timing, [s]) == t_meas
            assert last_gate_end(qc, cal.timing, q) == t_meas - plan.binding["window_dt"]

            exact = device.exact(qc)
            m = exact.marginal([plan.binding["payload_clbits"] + pair["att_bit"], pair["payload_clbit"]])  # index = s + 2 p
            cond = [m[1 + 2 * r] / (m[2 * r] + m[1 + 2 * r]) for r in (0, 1)]
            g = lambda kind, *qq: truth[pname(kind, *qq)]
            p = q[0]
            tt, sx = pair["tau_dt"] * cal.timing.dt, cal.timing.sx_dt * cal.timing.dt
            args = (tt, pair["phi"], g("delta", s), g("eps", s), g("t1", s), g("t2", s), g("sxerr", s), sx)
            r0 = forward.ramsey_p1(*args)
            r1 = forward.ramsey_p1(*args, zz=g("zz", s, p), neighbour_p1=1.0, neighbour_t1=g("t1", p))
            pi1 = (m[2] + m[3] - g("e0", p)) / (1 - g("e0", p) - g("e1", p))
            model = binding.conditional_read_probability((r0, r1), pi1, g("e0", s), g("e1", s), g("e0", p), g("e1", p), g("roc", s, p))
            worst[tau] = max(worst[tau], *(abs(float(a) - b) for a, b in zip(model, cond)))
            # the nonce-chosen phase puts the two curves on a slope: they differ
            assert abs(cond[1] - cond[0]) > 0.5 * abs(math.sin(0.5 * g("zz", s, p) * tt)) * 0.8
            # payload distribution: moved by relaxation of the payload qubits over the window only.
            # Bound: every payload qubit excited for the whole window.
            tv = tv_distance(exact.register("c"), device.exact(user).register("c"))
            window_s = plan.binding["window_dt"] * cal.timing.dt
            assert tv <= sum(1.0 - math.exp(-window_s / g("t1", x)) for x in q) + 1e-9
            worst_tv[tau] = max(worst_tv[tau], tv)
    print("\nL2 conditional model vs exact, max |error| by tau_b:", {k: round(x, 5) for k, x in worst.items()})
    print("L2 exact TV distance of the payload distribution, bound vs alone, by tau_b:", {k: round(x, 5) for k, x in worst_tv.items()})
    assert worst[1e-6] < 2e-3 and worst[4e-6] < 6e-3
    assert worst_tv[1e-6] < worst_tv[4e-6] < 0.1


def test_l2_binding_evidence(world):
    """binding_db is positive for honest runs and negative when the spectator bits are paired with
    payload bits of other shots (same marginals, no correlation). Settings chosen so that the
    effect is resolvable: tau_b = 4 us, 1024 shots, two payload circuits.

    At the protocol default (tau_b = 1 us, 512 shots, two payload circuits, strongest enrolled
    pair zz / 2 pi = 17.7 kHz) the effect is mostly not resolvable; measured over 40 challenges
    with the plug-in "independent" alternative: honest median +3.4 dB (5th percentile -9.7,
    12.5 % above 10 dB), decorrelated median -4.1 dB (max +4.4). The default L2 setting does not
    establish binding; more shots or a longer window are needed."""
    sim, fp = world.sim, world.fp
    cal = fp.public
    _, q = l2_site(fp, 3, 0)
    users = [ghz_payload(cal, q), ghz_payload(cal, q, extra_layers=2)]
    rng = np.random.default_rng(5)
    prior = evidence.build_hypotheses(fp, None, 100.0)[0]
    honest, mixed = [], []
    for rep in range(6):
        t = world.tick()
        challenge, circuits = binding.build_challenge(
            fp, nonce=bytes([40 + rep]) * 32, issued_at=t, ttl=100, shots=1024, binding="correlated", payload=users, tau_b_s=4e-6, max_patches=2, n_probe_circuits=0
        )
        transcript = answer(sim, HONEST, challenge, circuits, t)
        honest.append(binding.binding_evidence(challenge, transcript, fp, prior))
        results = []
        for plan, res, qc in zip(challenge.circuits, transcript.results, circuits):
            columns = [plan.binding["payload_clbits"] + pair["att_bit"] for pair in plan.binding["pairs"]]
            results.append(decorrelate(res, qc, columns, rng))
        mixed.append(binding.binding_evidence(challenge, transcript.model_copy(update={"results": results}), fp, prior))
    show = lambda xs: [(round(x.vs_idle0_db, 1), round(x.vs_independent_db, 1)) for x in xs]
    print("\nL2 honest (vs idle0, vs independent) dB:", show(honest))
    print("L2 spectator from other shots (vs idle0, vs independent) dB:", show(mixed))
    assert all(x.db > 10.0 for x in honest)
    assert all(x.db < 0.0 for x in mixed)
    assert np.median([x.db for x in mixed]) < -10.0
    assert all(x.db == min(x.vs_idle0_db, x.vs_independent_db) for x in honest + mixed)
    assert binding.binding_evidence(*_plain(world), prior) is None


def _plain(world):
    challenge, circuits = binding.build_challenge(world.fp, nonce=b"p" * 32, issued_at=NOW, ttl=10, shots=64, n_circuits=1, max_patches=2)
    return challenge, answer(world.sim, HONEST, challenge, circuits, NOW), world.fp


def test_l2_full_flow(world):
    v, sim, fp = world.verifier, world.sim, world.fp
    s, q = l2_site(fp, 3, 0)
    users = [ghz_payload(fp.public, q), ghz_payload(fp.public, q, extra_layers=2)]
    t = world.tick()
    challenge, circuits = v.create_challenge(fp.enrollment_id, binding="correlated", payload=users, now=t, shots=1024, tau_b_s=4e-6, n_probe_circuits=0)
    assert [p.kind for p in challenge.circuits].count("bound") == 2
    before = dict(v.registry.exposure(fp.enrollment_id))
    job = v.submit(sim, challenge, circuits, now=t)
    transcript = v.fetch_transcript(sim, challenge, job.job_id, now=t)
    cert = v.verify(challenge.challenge_id, provider=sim, job_id=job.job_id, now=t)
    body = cert.body
    print("\nL2 honest:", body.verdict.value, round(body.evidence.min_db, 1), "dB identity,", round(body.evidence.binding_db, 1), "dB binding")
    assert body.verdict == Verdict.ACCEPT and body.binding_level == BindingLevel.CORRELATED
    assert body.evidence.binding_db is not None and body.evidence.binding_db > 10.0
    assert any("L2 (correlated) binding" in line and "resamples the spectator" in line for line in body.limitations)
    assert not any("not established" in line for line in body.limitations)
    assert v.check_certificate(cert, transcript).fully_verified
    record = v.registry.read_log()[-1]["record"]
    assert s in [pair["spectator"] for pair in record["binding_evidence"]["pairs"]]
    assert record["binding_evidence"]["db"] == body.evidence.binding_db
    after = v.registry.exposure(fp.enrollment_id)
    zz = pname("zz", s, q[0])
    assert after[zz] >= before.get(zz, 0) + 2 and after[pname("delta", s)] >= before.get(pname("delta", s), 0) + 2


def test_barriers_chained_through_a_non_payload_qubit(world):
    """Regression: two barriers that share a non-payload qubit must not carry time from one
    payload qubit to another (the bound circuit keeps barriers on payload qubits only).
    `analyse_payload` used to count that, and `compose_bound` then failed with a bare ValueError."""
    fp = world.fp
    cal = fp.public
    timing = cal.timing
    q = chain(cal, 3)
    adj = topology.neighbour_map(cal)
    other = next(i for i in topology.usable_qubits(cal) if i not in q and not adj[i] & set(q))
    qc = QuantumCircuit(cal.num_qubits)
    qc.add_register(ClassicalRegister(3, "c"))
    for _ in range(50):
        qc.x(q[0])
    qc.barrier(q[0], other)
    qc.sx(q[1])
    qc.barrier(other, q[1])
    qc.sx(q[1])
    for i, a in enumerate(q):
        qc.measure(a, i)
    info = binding.analyse_payload(qc, cal)
    assert info.qubits == tuple(sorted(q)) and info.body_dt == 50 * timing.x_dt
    _challenge, circuits = binding.build_challenge(
        fp, nonce=b"b" * 32, issued_at=NOW, ttl=10, shots=64, binding="circuit", payload=[qc], n_probe_circuits=0
    )
    (bound,) = circuits
    assert [reg.name for reg in bound.cregs] == ["c", "att"]
    assert last_gate_end(bound, timing, [q[0]]) >= 50 * timing.x_dt
    # a barrier between payload qubits still synchronises them
    qc2 = QuantumCircuit(cal.num_qubits)
    qc2.add_register(ClassicalRegister(2, "c"))
    for _ in range(50):
        qc2.x(q[0])
    qc2.barrier(q[0], q[1])
    qc2.sx(q[1])
    qc2.measure(q[0], 0)
    qc2.measure(q[1], 1)
    assert binding.analyse_payload(qc2, cal).body_dt == 50 * timing.x_dt + timing.sx_dt


def test_l2_biased_payload_qubit_gives_no_binding_evidence(world):
    """Regression: with the payload qubit always in |1> the spectator carries no information
    about which execution the payload bits came from. The "independent" alternative (spectator
    from another execution of the same circuit) then predicts the same data as "bound", so
    binding_db must stay near zero, with or without shot-level correlation. With the earlier
    uniform mixture weight it was about +7 dB (max +13) for decorrelated bits.

    Measured after the change, 80 challenges, tau_b = 4 us, 1024 shots, two payload circuits:
    honest median +0.6 dB (95th percentile +7.4, max +12.9, 1 of 80 above 10 dB), decorrelated
    median -7.0 dB (95th percentile +2.5, max +5.9). The assertions are on medians, with a loose
    cap on the largest value, because single values scatter by several dB."""
    sim, fp = world.sim, world.fp
    cal = fp.public
    _, q = l2_site(fp, 3, 0)

    def x_payload(extra: int) -> QuantumCircuit:
        qc = QuantumCircuit(cal.num_qubits)
        qc.add_register(ClassicalRegister(3, "c"))
        qc.x(q[0])
        for _ in range(extra):
            qc.x(q[1])
            qc.x(q[1])
        qc.barrier(q)
        for i, a in enumerate(q):
            qc.measure(a, i)
        return qc

    users = [x_payload(0), x_payload(2)]
    rng = np.random.default_rng(11)
    prior = evidence.build_hypotheses(fp, None, 100.0)[0]
    honest, mixed = [], []
    for rep in range(8):
        t = world.tick()
        challenge, circuits = binding.build_challenge(
            fp, nonce=bytes([80 + rep]) * 32, issued_at=t, ttl=100, shots=1024, binding="correlated", payload=users, tau_b_s=4e-6, max_patches=2, n_probe_circuits=0
        )
        transcript = answer(sim, HONEST, challenge, circuits, t)
        honest.append(binding.binding_evidence(challenge, transcript, fp, prior).db)
        results = []
        for plan, res, qc in zip(challenge.circuits, transcript.results, circuits):
            columns = [plan.binding["payload_clbits"] + pair["att_bit"] for pair in plan.binding["pairs"]]
            results.append(decorrelate(res, qc, columns, rng))
        mixed.append(binding.binding_evidence(challenge, transcript.model_copy(update={"results": results}), fp, prior).db)
    print("\nL2 x-payload honest dB:", [round(x, 1) for x in honest])
    print("L2 x-payload decorrelated dB:", [round(x, 1) for x in mixed])
    assert np.median(mixed) < 3.0 and max(mixed) < 20.0
    assert abs(np.median(honest)) < 8.0 and max(honest) < 25.0


# --- regressions: review round 4 -------------------------------------------------------------------


def test_pair_counts_rejects_keys_that_are_not_bitstrings():
    assert binding.pair_counts({"0 1": 3, "11": 1}, 1, 0, 4) == binding.PairCounts(n=(0, 4), k=(0, 1))
    for key in ("x1", "12", "1x", "0b"):
        with pytest.raises(ValueError, match="not a bitstring"):
            binding.pair_counts({key: 3, "11": 1}, 1, 0, 4)


def test_challenge_id_formula_is_the_one_of_derive_challenge(world):
    from qattest import challenge as challenge_module

    kwargs = {"nonce": b"i" * 32, "issued_at": NOW, "ttl": 10, "shots": 64, "n_circuits": 1, "max_patches": 2}
    mine, _ = binding.build_challenge(world.fp, **kwargs)
    reference, _ = challenge_module.derive_challenge(world.fp, **kwargs)
    assert mine == reference


def test_joint_counts_must_agree_with_the_payload_registers(world):
    """Regression: `registers` and `joint` of one result were never compared. The binding evidence
    reads the payload bit from `joint`, the user reads the payload from `registers`; they must be
    the same data. Payload with two registers, so the register order is part of the check."""
    from qattest import protocol

    fp, sim = world.fp, world.sim
    cal = fp.public
    _s, q = l2_site(fp, 3, 0)
    user = QuantumCircuit(cal.num_qubits)
    first, second = ClassicalRegister(2, "a"), ClassicalRegister(1, "b")
    user.add_register(first)
    user.add_register(second)
    user.sx(q[0])
    user.x(q[1])
    user.sx(q[2])
    user.measure(q[0], first[0])
    user.measure(q[1], first[1])
    user.measure(q[2], second[0])
    challenge, circuits = binding.build_challenge(
        fp, nonce=b"j" * 32, issued_at=NOW, ttl=10, shots=256, binding="correlated", payload=[user], n_probe_circuits=0, max_patches=2
    )
    transcript = answer(sim, HONEST, challenge, circuits, NOW)
    honest = protocol.assess(challenge, transcript, fp, now=NOW)
    assert honest.binding is not None
    res = transcript.results[0]

    def replaced(**update):
        return transcript.model_copy(update={"results": [res.model_copy(update=update)]})

    # the order of the keys of `registers` does not matter
    reordered = replaced(registers=dict(reversed(list(res.registers.items()))))
    assert protocol.assess(challenge, reordered, fp, now=NOW).evidence == honest.evidence

    # payload register "a" from another execution: same totals, different bits than `joint`
    a = dict(res.registers["a"])
    key = max(a, key=a.get)
    flipped = "".join("1" if ch == "0" else "0" for ch in key)
    a[flipped] = a.get(flipped, 0) + a.pop(key)
    with pytest.raises(protocol.TranscriptError, match="joint counts do not agree"):
        protocol.assess(challenge, replaced(registers={**res.registers, "a": a}), fp, now=NOW)

    # a register missing from, or added to, the result changes the total width
    with pytest.raises(protocol.TranscriptError):
        protocol.assess(challenge, replaced(registers={k: c for k, c in res.registers.items() if k != "b"}), fp, now=NOW)
    with pytest.raises(protocol.TranscriptError):
        protocol.assess(challenge, replaced(registers={**res.registers, "z": {"0": challenge.shots}}), fp, now=NOW)
