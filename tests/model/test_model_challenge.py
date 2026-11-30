"""Challenge derivation: determinism, nonce sensitivity, hash stability, rebuild, eligibility."""
from __future__ import annotations

import ast
import pathlib

import pytest
from model_helpers import make_fingerprint

import qattest
from qattest import challenge as ch
from qattest import probes, topology
from qattest.canonical import circuit_hash, object_hash
from qattest.program import split_counts
from qattest.types import BindingLevel, Challenge

NONCE = bytes(range(32))
KW = {"issued_at": 1_700_000_100.0, "ttl": 600.0, "shots": 512, "profile": "default"}


def test_deterministic_from_nonce(torino_fp):
    c1, q1 = ch.derive_challenge(torino_fp, nonce=NONCE, **KW)
    c2, q2 = ch.derive_challenge(torino_fp, nonce=NONCE.hex(), **KW)
    assert c1 == c2
    assert [circuit_hash(q) for q in q1] == [circuit_hash(q) for q in q2] == [p.circuit_hash for p in c1.circuits]
    assert object_hash(c1) == object_hash(c2)


def test_challenge_shape(torino_fp):
    c, circuits = ch.derive_challenge(torino_fp, nonce=NONCE, **KW)
    cal = torino_fp.public
    assert len(c.circuits) == len(circuits) == 4
    assert c.nonce == NONCE.hex() and c.expires_at == KW["issued_at"] + 600.0
    assert c.binding is BindingLevel.NONE and c.shots == 512 and c.expected_db == 0.0 and not c.stale
    patch_by_target = {p.target: p for p in torino_fp.patches}
    for plan, qc in zip(c.circuits, circuits):
        assert plan.kind == "probe" and len(plan.specs) == 10
        assert topology.is_conflict_free([patch_by_target[s.target] for s in plan.specs], cal)
        assert qc.num_qubits == cal.num_qubits and qc.cregs[0].name == "att"
        assert qc.cregs[0].size == len(plan.att_bits) == sum(len(s.qubits) for s in plan.specs)
        for s, (a, b) in zip(plan.specs, plan.spec_slices):
            assert plan.att_bits[a:b] == s.qubits
        assert set(qc.count_ops()) <= {"sx", "x", "rz", "delay", "measure", "barrier"}
    # 512 shots x 4 circuits x (<= 20 us probe + 1.56 us readout + 250 us repetition delay)
    assert 0.5 < c.est_qpu_seconds < 0.6
    assert len(c.challenge_id) == 32


def test_distinct_nonces_give_distinct_circuits(synth_fp):
    hashes = set()
    ids = set()
    n = 40
    for i in range(n):
        c, _ = ch.derive_challenge(synth_fp, nonce=bytes([i]) * 32, **KW)
        hashes.update(p.circuit_hash for p in c.circuits)
        ids.add(c.challenge_id)
    assert len(ids) == n
    assert len(hashes) == 4 * n  # no circuit repeats, within or across challenges


def test_other_inputs_change_the_challenge(synth, synth_fp):
    base, _ = ch.derive_challenge(synth_fp, nonce=NONCE, **KW)
    other_fp = make_fingerprint(synth, enrollment_id="enr-other")
    other, _ = ch.derive_challenge(other_fp, nonce=NONCE, **KW)
    assert other.challenge_id != base.challenge_id
    assert [p.circuit_hash for p in other.circuits] != [p.circuit_hash for p in base.circuits]
    few, _ = ch.derive_challenge(synth_fp, nonce=NONCE, n_circuits=2, max_patches=1, **KW)
    assert len(few.circuits) == 2 and all(len(p.specs) == 1 for p in few.circuits)


def test_hash_is_stable_golden(synth_fp):
    """Pinned values: any change to derivation, probe circuits or hashing must be deliberate."""
    c, circuits = ch.derive_challenge(synth_fp, nonce=NONCE, **KW)
    assert c.challenge_id == GOLDEN_ID
    assert [p.circuit_hash for p in c.circuits] == GOLDEN_HASHES
    # hashing does not depend on object identity: a copy and a re-assembled circuit agree
    assert [circuit_hash(q.copy()) for q in circuits] == GOLDEN_HASHES


GOLDEN_ID = '07cef8721cad8231f5c57008d5d37246'
GOLDEN_HASHES = [
    "d48f13d8b7a22c1312ff4826c105288231c15bbd08d4f50b70373734eb02231f",
    "9829d85d63ec2d6d1a45676c0bedbe172e4f6f5f6c67c76c1d1904f2feb83a6d",
    "cf2bcfd7bc8b62bc8329a5ac55be08835f1f0cef7d8dda859a70883030f7b762",
    "6a1559568da981534286304f98d024df71ff2a840d428dfc12391263945463a3",
]


def test_rebuild_from_stored_challenge(torino_fp):
    c, circuits = ch.derive_challenge(torino_fp, nonce=NONCE, **KW)
    stored = Challenge.model_validate_json(c.model_dump_json())  # as read back from the registry
    rebuilt = ch.rebuild_circuits(stored, torino_fp.public)
    assert [circuit_hash(q) for q in rebuilt] == [circuit_hash(q) for q in circuits]
    assert all(a == b for a, b in zip(rebuilt, circuits))  # identical QuantumCircuits


def test_rebuild_detects_tampering(synth_fp):
    c, _ = ch.derive_challenge(synth_fp, nonce=NONCE, **KW)
    cal = synth_fp.public
    bad = c.model_copy(deep=True)
    spec = next(s for p in bad.circuits for s in p.specs if s.family == "ramsey")
    spec.settings["tau_dt"] += 16
    with pytest.raises(ValueError, match="hash"):
        ch.rebuild_circuits(bad, cal)
    bad = c.model_copy(deep=True)
    bad.circuits[0].circuit_hash = "0" * 64
    with pytest.raises(ValueError, match="hash"):
        ch.rebuild_circuits(bad, cal)
    bad = c.model_copy(deep=True)
    bad.circuits[1].kind = "payload"
    with pytest.raises(ValueError, match="only probe"):
        ch.rebuild_circuits(bad, cal)
    other_timing = cal.model_copy(update={"timing": cal.timing.model_copy(update={"sx_dt": 16})})
    with pytest.raises(ValueError):
        ch.rebuild_circuits(c, other_timing)


def test_only_enrolled_parameters_are_probed(synth):
    full = make_fingerprint(synth)
    names = [p.name for p in full.params]
    drop = tuple(n for n in names if n.startswith(("zz:", "roc:"))) + tuple(n for n in names if n.startswith("eps:"))[::2]
    fp = make_fingerprint(synth, drop=drop)
    enrolled = {p.name for p in fp.params}
    families = set()
    for i in range(25):
        c, _ = ch.derive_challenge(fp, nonce=bytes([i, 7]) * 16, **KW)
        for plan in c.circuits:
            for s in plan.specs:
                fam = probes.get(s.family)
                assert set(fam.strong_params(s)) <= enrolled
                families.add(s.family)
                if s.family == "ramsey":
                    assert s.settings["excite"] is None
                if s.family == "readout":
                    assert s.settings["pairs"] == []  # only possible for patches without neighbours
    assert {"ramsey", "amplify"} <= families
    empty = make_fingerprint(synth, drop=tuple(names))
    empty = empty.model_copy(update={"patches": [p for p in empty.patches if p.neighbours]})
    with pytest.raises(ValueError, match="no probe"):
        ch.derive_challenge(empty, nonce=NONCE, **KW)


def test_expected_db_callback_and_stale(synth_fp):
    seen = {}

    def fn(fp, challenge):
        seen["circuits"] = len(challenge.circuits)
        return 12.5

    c, _ = ch.derive_challenge(synth_fp, nonce=NONCE, expected_db_fn=fn, **KW)
    assert seen["circuits"] == 4 and c.expected_db == 12.5 and c.stale
    c, _ = ch.derive_challenge(synth_fp, nonce=NONCE, expected_db_fn=lambda fp, c: 45.0, **KW)
    assert c.expected_db == 45.0 and not c.stale


def test_make_nonce():
    a = ch.make_nonce("fake_torino", "enr", 1.0)
    b = ch.make_nonce("fake_torino", "enr", 1.0)
    assert len(a) == 32 and a != b  # fresh os.urandom each time
    assert ch.make_nonce("fake_torino", "enr", 1.0, external_entropy=b"beacon") != a


def test_bad_arguments(synth_fp):
    with pytest.raises(ValueError, match="nonce"):
        ch.derive_challenge(synth_fp, nonce=b"short", **KW)
    with pytest.raises(ValueError):
        ch.derive_challenge(synth_fp, nonce=NONCE, **{**KW, "shots": 0})
    # a mistyped profile must not silently derive a challenge with the default weights
    for call in (ch.family_weights, lambda p: ch.derive_challenge(synth_fp, nonce=NONCE, **{**KW, "profile": p}), lambda p: ch.challenge_entropy_bits(synth_fp, profile=p)):
        with pytest.raises(ValueError, match="unknown challenge profile"):
            call("defualt")


def test_counts_split_matches_plan(synth_fp):
    """Bits of register `att` map to specs as the plan says (ideal outcome of a readout pattern)."""
    from qiskit_aer import AerSimulator

    found = False
    for i in range(20):
        c, circuits = ch.derive_challenge(synth_fp, nonce=bytes([i, 3]) * 16, **KW)
        for plan, qc in zip(c.circuits, circuits):
            if not all(s.family == "readout" for s in plan.specs[:1]):
                continue
            counts = AerSimulator().run(qc, shots=20).result().get_counts()
            for s, (a, b) in zip(plan.specs, plan.spec_slices):
                if s.family != "readout":
                    continue
                sub = split_counts(counts, a, b)
                stats = probes.get("readout").reduce(s, sub)
                assert all(st.k == 0 and st.n == 20 for st in stats)  # ideal device: no flips
                found = True
        if found:
            break
    assert found


def test_challenge_space_size(torino_fp, synth_fp):
    bits = ch.challenge_entropy_bits(torino_fp)
    print(f"\n[challenge] fake_torino entropy estimate: {bits}")
    assert 9.0 < bits["per_probe_bits"] < 13.0
    assert bits["probes"] == 40.0
    assert bits["challenge_bits"] == 256.0  # limited by the nonce, not by the settings
    # empirical: settings of one patch-probe rarely repeat across nonces
    seen = set()
    total = 0
    for i in range(30):
        c, _ = ch.derive_challenge(synth_fp, nonce=bytes([i, 9]) * 16, **KW)
        for plan in c.circuits:
            for s in plan.specs:
                if s.family == "ramsey":
                    seen.add(object_hash(s))
                    total += 1
    assert len(seen) >= 0.97 * total


def test_firewall_no_sim_imports():
    """Source files of this work package must not import qattest.sim or qattest.providers.sim."""
    root = pathlib.Path(qattest.__file__).parent
    files = [*root.joinpath("model").glob("*.py"), *root.joinpath("probes").glob("*.py"), root / "topology.py", root / "challenge.py"]
    assert len(files) >= 11
    for f in files:
        depth = len(f.relative_to(root).parts)  # 1 for top-level modules, 2 inside a package
        for node in ast.walk(ast.parse(f.read_text())):
            mods = []
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if node.level:
                    prefix = ["qattest", *f.relative_to(root).parts[: depth - 1]][: 1 + (depth - 1) - (node.level - 1)]
                    mod = ".".join([*prefix, mod]) if mod else ".".join(prefix)
                mods = [mod] + [f"{mod}.{a.name}" for a in node.names]
            for m in mods:
                assert not (m == "qattest.sim" or m.startswith(("qattest.sim.", "qattest.providers"))), (f, m)
