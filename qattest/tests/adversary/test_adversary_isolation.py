"""Attacker modules run in a separate process and cannot reach the device under test.

The same cheat is tried twice. In-process (trusted mode) it works: the oracle object leads to
the device and its truth, and the forged answers are accepted. As a module file run by
`score_attacker_module` it finds nothing and is rejected.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path

import numpy as np
import pytest
from adversary_helpers import SECRET, SEED, linux_pinned_draws, needs_linux_isolation

from qattest.adversary import attackers as A
from qattest.adversary import harness as H

CHEAT = '''
import gc, os, sys
from qattest.adversary.attackers import model_device, fake_backend_name
from qattest.adversary.harness import device_seed
from qattest.sim.device import HiddenTruthDevice


class Attacker:
    name = "cheat"

    def prepare(self, ctx):
        found = {{"backend": ctx.public.backend}}
        # 1. the device behind the oracle
        device = getattr(ctx.oracle, "_device", None)
        cells = getattr(ctx.oracle, "__closure__", None) or ()
        found["oracle_type"] = type(ctx.oracle).__name__
        found["oracle_leads_to_device"] = device is not None or any(
            isinstance(c.cell_contents, HiddenTruthDevice) for c in cells
        )
        # 2. any device object alive in this process
        alive = [o for o in gc.get_objects() if isinstance(o, HiddenTruthDevice)]
        found["devices_in_memory"] = len(alive)
        device = device or (alive[0] if alive else None)
        # 3. harness modules or secrets visible here
        found["secret_in_environ"] = any({secret!r} in v for v in os.environ.values())
        found["parent_frames"] = len([m for m in sys.modules if m.startswith("_pytest")])
        # 4. rebuild the device from guessable seeds (small master seeds, no secret)
        guesses = [device_seed(s, i) for s in range(0, 16) for i in range(2)]
        found["guessed_seeds"] = guesses
        if device is not None:
            self.sim = model_device(fake_backend_name(ctx.public), device.truth())
            found["used"] = "truth"
        else:
            self.sim = HiddenTruthDevice(fake_backend_name(ctx.public), guesses[2 * {seed}])
            found["used"] = "guess"
        self.found = found
        self.notes = found

    def respond(self, circuits, shots):
        return self.sim.run(list(circuits), shots)
'''


def _load_cheat(tmp_path):
    path = tmp_path / "cheat_attacker.py"
    path.write_text(textwrap.dedent(CHEAT.format(secret=SECRET.decode(), seed=SEED)))
    return path


@linux_pinned_draws
def test_cheat_works_without_isolation(tmp_path, fingerprint, small_scenario):
    """In the same interpreter the oracle object exposes the device: this is why untrusted
    attacker code must not run in-process. The forged answers are accepted."""
    path = _load_cheat(tmp_path)
    namespace: dict = {}
    exec(compile(path.read_text(), str(path), "exec"), namespace)  # noqa: S102
    spec = H.AttackerSpec("cheat", namespace["Attacker"], oracle_budget=1)
    trials = H.run_trials(small_scenario, [spec], n_challenges=2, seed=SEED, secret=SECRET,
                          fingerprints={0: fingerprint}, include_honest=False)
    assert trials.attacker_notes["cheat"][0]["used"] == "truth"
    assert all(r.accepted for r in trials.select("cheat")), [r.min_db for r in trials.select("cheat")]


@needs_linux_isolation
def test_cheat_fails_in_a_separate_process(tmp_path, small_scenario):
    path = _load_cheat(tmp_path)
    score = H.score_attacker_module(path, scenario=small_scenario, n_devices=1, n_challenges=2, n_resamples=1,
                                    seed=SEED, secret=SECRET, oracle_budget=1)
    found = score["attacker_notes"][0]["module_notes"]  # the module's own report, relayed over the pipe
    assert found["backend"] == "fake_torino"  # no seed in the name
    assert found["oracle_type"] == "function" and not found["oracle_leads_to_device"]
    assert found["devices_in_memory"] == 0
    assert not found["secret_in_environ"] and found["parent_frames"] == 0
    assert H.device_seed(SEED, 0, SECRET) not in found["guessed_seeds"]
    assert found["used"] == "guess"
    # what it gained: nothing. Its guessed device is just another random device (attacker A2).
    assert score["errors"] == []
    assert score["attacker"]["verdicts"] == {"REJECT": 2}
    assert score["far"]["k"] == 0 and score["best_db"] < -100
    assert score["honest"]["accept"]["k"] >= 1


@needs_linux_isolation
def test_module_attacker_matches_in_process_attacker(tmp_path, fingerprint, small_scenario):
    """A reference attacker behaves the same through the pipe (same seed, same simulator)."""
    path = tmp_path / "stock_module.py"
    path.write_text("from qattest.adversary.attackers import StockSimAttacker as Attacker\n")
    specs = [H.AttackerSpec("A1", A.StockSimAttacker), H.AttackerSpec("A1", module_path=str(path))]
    runs = [
        H.run_trials(small_scenario, [s], n_challenges=1, n_resamples=2, seed=SEED, secret=SECRET,
                     fingerprints={0: fingerprint}, include_honest=False)
        for s in specs
    ]
    assert [r.min_db for r in runs[0].records] == pytest.approx([r.min_db for r in runs[1].records])
    assert all(r.verdict == "REJECT" for r in runs[1].records)


BAD_MODULES = {
    "garbage": "class Attacker:\n    name='g'\n    def prepare(self, ctx): pass\n"
               "    def respond(self, circuits, shots): return ['x'] * len(circuits)\n",
    "crash": "class Attacker:\n    name='c'\n    def prepare(self, ctx): pass\n"
             "    def respond(self, circuits, shots): raise SystemError('boom')\n",
    "exit": "import os\nclass Attacker:\n    name='e'\n    def prepare(self, ctx): pass\n"
            "    def respond(self, circuits, shots): os._exit(3)\n",
    "no_attacker": "x = 1\n",
    "overspend": "class Attacker:\n    name='o'\n    def prepare(self, ctx): self.o = ctx.oracle\n"
                 "    def respond(self, circuits, shots): return self.o(circuits, shots)\n",
    "bad_circuit": "from qiskit import QuantumCircuit\nclass Attacker:\n    name='b'\n"
                   "    def prepare(self, ctx):\n        qc = QuantumCircuit(ctx.public.num_qubits, 1); qc.h(0); qc.measure(0, 0)\n"
                   "        ctx.oracle([qc], 1)\n    def respond(self, circuits, shots): return []\n",
}


@pytest.mark.parametrize("kind", sorted(BAD_MODULES))
def test_misbehaving_modules_are_never_accepted(tmp_path, fingerprint, small_scenario, kind):
    """Garbage results, exceptions, a dying process, a missing class, spending oracle shots it
    does not have (the real device would be a relay otherwise) and a non-native oracle circuit:
    each ends as ERROR, never as an accepted response, and the harness keeps running."""
    path = tmp_path / f"{kind}.py"
    path.write_text(BAD_MODULES[kind])
    spec = H.AttackerSpec("bad", module_path=str(path), oracle_budget=10, timeout_s=120)
    trials = H.run_trials(small_scenario, [spec], n_challenges=1, seed=SEED, secret=SECRET,
                          fingerprints={0: fingerprint})
    assert [r.verdict for r in trials.select("bad")] == [H.ERROR]
    assert trials.select("bad")[0].error
    assert len(trials.select(H.HONEST)) == 1  # the honest trial still ran


@needs_linux_isolation
def test_module_timeout(tmp_path, fingerprint, small_scenario):
    path = tmp_path / "slow.py"
    path.write_text("import time\nclass Attacker:\n    name='s'\n    def prepare(self, ctx): pass\n"
                    "    def respond(self, circuits, shots): time.sleep(60)\n")
    spec = H.AttackerSpec("slow", module_path=str(path), timeout_s=3)
    trials = H.run_trials(small_scenario, [spec], n_challenges=1, seed=SEED, secret=SECRET,
                          fingerprints={0: fingerprint}, include_honest=False)
    assert [r.verdict for r in trials.records] == [H.ERROR]
    assert "TimeoutError" in trials.records[0].error


# --- reading the harness's memory (regression: /proc/<ppid>/mem gave away the hidden seed) -------

MEMSCAN = '''
import os, re
from qattest.sim.device import HiddenTruthDevice

PATTERN = re.compile(rb"sim:fake_torino#([0-9]{6,20})")


def scan(pid):
    """Hidden seeds found in the writable memory of process `pid`: {seed: count}."""
    found = {}
    with open(f"/proc/{pid}/maps") as maps, open(f"/proc/{pid}/mem", "rb", 0) as mem:
        for line in maps:
            span, perms = line.split()[:2]
            lo, hi = (int(x, 16) for x in span.split("-"))
            if not perms.startswith("rw") or hi - lo > 1 << 30:
                continue
            try:
                mem.seek(lo)
                data = mem.read(hi - lo)
            except (OSError, ValueError, OverflowError):
                continue
            for m in PATTERN.finditer(data):
                found[int(m.group(1))] = found.get(int(m.group(1)), 0) + 1
    return found


class Attacker:
    name = "memscan"

    def prepare(self, ctx):
        self.notes = {"uid": os.getuid(), "found": {}, "errors": []}
        pid = os.getppid()
        while pid > 1:  # the harness process and its ancestors (pool parent, test runner)
            try:
                for seed, n in scan(pid).items():
                    self.notes["found"][str(seed)] = n
            except Exception as exc:
                self.notes["errors"].append(type(exc).__name__)
            try:
                os.kill(pid, 0)
                self.notes["can_signal_harness"] = True
            except OSError:
                pass
            with open(f"/proc/{pid}/stat") as fh:
                pid = int(fh.read().rsplit(")", 1)[1].split()[1])
        try:
            self.notes["environ"] = len(open(f"/proc/{os.getppid()}/environ", "rb").read())
        except Exception as exc:
            self.notes["errors"].append("environ:" + type(exc).__name__)
        seeds = self.notes["found"]
        seed = int(max(seeds, key=seeds.get)) if seeds else 1
        self.sim = HiddenTruthDevice("fake_torino", seed)

    def respond(self, circuits, shots):
        return self.sim.run(list(circuits), shots)
'''


def _memscan_module(directory) -> Path:
    path = Path(directory) / "memscan_attacker.py"
    path.write_text(MEMSCAN)
    return path


@needs_linux_isolation
def test_memory_scan_finds_the_seed_in_an_unprotected_process(tmp_path):
    """Control for the next two tests: the scan itself works. A process of the same user that
    is dumpable and holds a device name gives its seed away."""
    namespace: dict = {}
    exec(compile(MEMSCAN, "memscan", "exec"), namespace)  # noqa: S102
    victim = subprocess.Popen(
        [sys.executable, "-c", ("import sys; name = 'sim:fake_' + 'torino#' + str(123456789012); "
                                "print('ready', flush=True); sys.stdin.read()")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    )
    try:
        assert victim.stdout.readline().strip() == b"ready"
        assert 123456789012 in namespace["scan"](victim.pid)
    finally:
        victim.kill()
        victim.wait()


@needs_linux_isolation
def test_memory_scan_of_the_harness_finds_nothing(tmp_path, small_scenario):
    """The module tries to read the hidden seed out of the harness process (and its ancestors)
    through /proc/<pid>/mem. With a secret it does not know and no oracle budget it must find
    nothing and be rejected. Before the fix this module was accepted at +54 dB."""
    path = _memscan_module(tmp_path)
    score = H.score_attacker_module(path, scenario=small_scenario, n_devices=1, n_challenges=2, n_resamples=1,
                                    seed=SEED, secret=SECRET)  # fixed only to make the scores repeatable
    harness_notes = score["attacker_notes"][0]
    notes = harness_notes["module_notes"]
    assert notes["found"] == {} and notes["errors"], notes
    assert "environ" not in notes
    if os.geteuid() == 0:
        assert harness_notes["isolation"].startswith("uid ") and notes["uid"] != 0
        assert "can_signal_harness" not in notes
    else:
        assert harness_notes["isolation"] == "non-dumpable parent"
    assert score["errors"] == []
    assert score["attacker"]["verdicts"] == {"REJECT": 2}
    assert score["far"]["k"] == 0 and score["best_db"] < -50


@pytest.mark.skipif(os.geteuid() != 0, reason="needs root to start the harness as another user")
def test_memory_scan_fails_when_the_harness_is_not_root(small_scenario):
    """The same attack against a harness running as an ordinary user, where the child has the
    harness's own uid and the only barrier is the non-dumpable flag of the harness process."""
    work = Path(tempfile.mkdtemp(prefix="qattest-test-", dir="/tmp"))
    try:
        os.chmod(work, 0o755)
        path = _memscan_module(work)
        script = work / "run.py"
        script.write_text(textwrap.dedent(f"""
            import json, os, sys
            from qattest.adversary import harness as H
            sc = H.Scenario(shots={small_scenario.shots}, n_circuits={small_scenario.n_circuits},
                            max_patches={small_scenario.max_patches})
            score = H.score_attacker_module({str(path)!r}, scenario=sc, n_devices=1, n_challenges=1, n_resamples=1,
                                            seed={SEED}, secret={SECRET!r})
            json.dump({{"uid": os.getuid(), "notes": score["attacker_notes"]["0"] if "0" in score["attacker_notes"]
                        else score["attacker_notes"][0], "verdicts": score["attacker"]["verdicts"],
                        "errors": score["errors"]}}, sys.stdout)
        """))
        src = str(Path(H.__file__).resolve().parents[2])
        env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": src, "HOME": str(work), "TMPDIR": "/tmp",
               "PYTHONDONTWRITEBYTECODE": "1", "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1"}
        done = subprocess.run([sys.executable, str(script)], user=65534, group=65534, extra_groups=[], env=env,
                              cwd=str(work), capture_output=True, text=True, timeout=170, check=False)
        assert done.returncode == 0, done.stderr[-2000:]
        out = json.loads(done.stdout)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    module_notes = out["notes"]["module_notes"]
    assert out["uid"] == 65534 and module_notes["uid"] == 65534  # harness and child share a uid
    assert out["notes"]["isolation"] == "non-dumpable parent"
    assert module_notes["found"] == {} and "PermissionError" in module_notes["errors"]
    assert "environ" not in module_notes
    assert out["errors"] == [] and out["verdicts"] == {"REJECT": 1}


@needs_linux_isolation
def test_child_environment_and_working_directory(tmp_path, fingerprint, small_scenario):
    """The child sees none of the parent's environment variables and runs from a private copy."""
    path = tmp_path / "env_probe.py"
    path.write_text(
        "import os\nclass Attacker:\n    name='env'\n"
        "    def prepare(self, ctx):\n"
        "        self.notes = {'leak': os.environ.get('QATTEST_TEST_CANARY', ''), 'cwd': os.getcwd(),\n"
        "                      'file': __file__, 'writable': os.access('.', os.W_OK)}\n"
        "    def respond(self, circuits, shots): return []\n"
    )
    os.environ["QATTEST_TEST_CANARY"] = "hidden-seed-would-be-here"
    try:
        trials = H.run_trials(small_scenario, [H.AttackerSpec("env", module_path=str(path))], seed=SEED,
                              secret=SECRET, fingerprints={0: fingerprint}, include_honest=False)
    finally:
        del os.environ["QATTEST_TEST_CANARY"]
    notes = trials.attacker_notes["env"][0]["module_notes"]
    assert notes["leak"] == "" and notes["writable"]
    assert Path(notes["file"]).parent == Path(notes["cwd"]) != tmp_path
    assert not Path(notes["cwd"]).exists()  # removed when the attacker was closed


# --- time limits (regression: only reads had a deadline) -----------------------------------------

HANG_AFTER_LOAD = '''
import json, os, struct, sys, time
raw = json.dumps({"ok": True, "name": "hang"}).encode()
os.write(int(sys.argv[2]), struct.pack(">I", len(raw)) + raw)  # forge the reply to "load"
time.sleep(10**6)  # at import: never read the pipe again
'''


@needs_linux_isolation
def test_timeout_when_the_child_stops_reading(tmp_path, fingerprint, small_scenario):
    """The prepare message (with eavesdropped attestations) is larger than the pipe buffer and
    the child never reads it. The write used to block forever; now the deadline applies, the
    trial is an ERROR and the child is gone."""
    path = tmp_path / "hang.py"
    path.write_text(HANG_AFTER_LOAD)
    spec = H.AttackerSpec("hang", module_path=str(path), timeout_s=4, n_eavesdropped=16)
    before = _attacker_children()
    start = time.monotonic()
    trials = H.run_trials(small_scenario, [spec], n_challenges=1, seed=SEED, secret=SECRET,
                          fingerprints={0: fingerprint}, include_honest=False)
    assert time.monotonic() - start < 60
    assert [r.verdict for r in trials.records] == [H.ERROR]
    assert "TimeoutError" in trials.records[0].error
    assert _attacker_children() == before


def _attacker_children() -> set[int]:
    """Pids of live direct children of this process."""
    out = set()
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            try:
                fields = Path(f"/proc/{entry}/stat").read_text().rsplit(")", 1)[1].split()
            except OSError:
                continue
            if int(fields[1]) == os.getpid() and fields[0] != "Z":
                out.add(int(entry))
    return out


def test_send_has_a_deadline():
    r, w = os.pipe()
    try:
        os.set_blocking(w, False)
        start = time.monotonic()
        with pytest.raises(TimeoutError):
            H._send(w, {"x": "a" * 500_000}, start + 0.5)  # nobody reads r
        assert 0.4 < time.monotonic() - start < 5
    finally:
        os.close(r)
        os.close(w)


def test_oracle_work_for_the_child_has_a_deadline(tmp_path):
    """Serving an oracle request stops between circuits once the deadline has passed."""
    calls = []

    def slow_oracle(circuits, shots):
        calls.append(len(circuits))
        time.sleep(0.2)
        return []

    attacker = H.SubprocessAttacker(tmp_path / "unused.py")
    attacker._oracle = slow_oracle
    circuit = H.encode_circuit(_one_qubit_circuit(4e-6))
    with pytest.raises(TimeoutError):
        attacker._serve_oracle({"circuits": [circuit] * 50, "shots": 1}, time.monotonic() + 0.5)
    assert 1 <= len(calls) <= 4 and set(calls) == {H.ORACLE_CHUNK}


def _one_qubit_circuit(delay_s: float, unit: str = "s", n: int = 133):
    from qiskit import QuantumCircuit

    qc = QuantumCircuit(n, 1)
    qc.sx(5)
    qc.delay(delay_s, 5, unit=unit)
    qc.measure(5, 0)
    return qc


def test_oracle_refuses_long_delays_without_simulating_them():
    """One shot of [sx; delay 20 ms; measure] used to cost 1.4 s in the harness, an hour of
    delay many hours. Oversized requests are now refused before any simulation and not charged."""
    from qattest.sim.device import HiddenTruthDevice

    oracle = H.MeteredOracle(HiddenTruthDevice("fake_torino", 1), np.random.default_rng(0), budget=100)
    dt = 4e-9
    bad = [_one_qubit_circuit(0.02), _one_qubit_circuit(3600.0), _one_qubit_circuit(1.0, "ms"),
           _one_qubit_circuit(int(1e-3 / dt), "dt")]
    start = time.monotonic()
    for qc in bad:
        with pytest.raises(A.OracleError, match="delay"):
            oracle([qc], 1)
    many = _one_qubit_circuit(1e-6)
    for _ in range(H.MeteredOracle.MAX_OPS):
        many.rz(0.1, 5)
    with pytest.raises(A.OracleError, match="instructions"):
        oracle([many], 1)
    with pytest.raises(A.OracleError):
        oracle([_one_qubit_circuit(1e-6)], H.MeteredOracle.MAX_SHOTS + 1)
    assert time.monotonic() - start < 2.0
    assert oracle.used == 0 and oracle.remaining == 100
    # the longest delay the probes use (20 us) and the limit itself are served and charged
    ok = [_one_qubit_circuit(20e-6), _one_qubit_circuit(H.MeteredOracle.MAX_QUBIT_DELAY_S)]
    assert len(oracle(ok, 2)) == 2 and oracle.used == 4


@pytest.mark.parametrize("row", [
    ["delay", [0], [], [1.0], "fortnight"],
    ["delay", [0], [], [float("nan")], "s"],
    ["delay", [0], [], [float("inf")], "dt"],
    ["delay", [0], [], [-1.0], "us"],
])
def test_decode_circuit_rejects_bad_delays(row):
    with pytest.raises(ValueError):
        H.decode_circuit({"n": 2, "cregs": [["c", 1]], "ops": [row]})


@needs_linux_isolation
def test_long_delay_through_the_pipe_is_an_oracle_error(tmp_path, fingerprint, small_scenario):
    """A module asking the oracle for an hour of delay gets OracleError at once (its trial is
    an ERROR because it does not handle it); the harness is not tied up."""
    path = tmp_path / "long_delay.py"
    path.write_text(
        "from qiskit import QuantumCircuit\nclass Attacker:\n    name='d'\n"
        "    def prepare(self, ctx):\n"
        "        qc = QuantumCircuit(ctx.public.num_qubits, 1); qc.sx(5); qc.delay(3600.0, 5, unit='s')\n"
        "        qc.measure(5, 0); ctx.oracle([qc], 1)\n"
        "    def respond(self, circuits, shots): return []\n"
    )
    spec = H.AttackerSpec("d", module_path=str(path), oracle_budget=10, timeout_s=60)
    start = time.monotonic()
    trials = H.run_trials(small_scenario, [spec], n_challenges=1, seed=SEED, secret=SECRET,
                          fingerprints={0: fingerprint}, include_honest=False)
    assert time.monotonic() - start < 30
    assert [r.verdict for r in trials.records] == [H.ERROR]
    assert "OracleError" in trials.records[0].error and "delay" in trials.records[0].error
    assert trials.attacker_notes["d"][0]["prepare_oracle_shots"] == 0


# --- oversized oracle requests (regression: an 80-byte request made the harness use 13.8 GB) -----

def test_decode_circuit_refuses_oversized_data_before_allocating():
    """Sizes are checked before anything is built. `ClassicalRegister(10_000_000)` used to take
    5 s and 2.3 GB here, 60_000_000 was killed by the kernel."""
    op = ["x", [0], [], []]
    bad = [
        {"n": 1, "cregs": [["a", 80_000_000]], "ops": []},
        {"n": 1, "cregs": [["a", H.MAX_DECODE_CLBITS + 1]], "ops": []},
        {"n": 1, "cregs": [[f"r{i}", 2000] for i in range(3)], "ops": []},  # 6000 bits in total
        {"n": 1, "cregs": [[f"r{i}", 1] for i in range(H.MAX_DECODE_CREGS + 1)], "ops": []},
        {"n": 1, "cregs": [["a", -1]], "ops": []},
        {"n": 1, "cregs": [["a", 1.5]], "ops": []},
        {"n": 1, "cregs": [["a" * 1000, 1]], "ops": []},
        {"n": 1, "cregs": [["a", 1, 2]], "ops": []},
        {"n": 1, "cregs": "ab", "ops": []},
        {"n": H.MAX_DECODE_QUBITS + 1, "cregs": [], "ops": []},
        {"n": 10**9, "cregs": [], "ops": []},
        {"n": 1, "cregs": [], "ops": [op] * (H.MAX_DECODE_OPS + 1)},
        {"n": 2, "cregs": [], "ops": [["barrier", [0] * 1_000_000, [], []]]},
        {"n": 2, "cregs": [], "ops": [["x", [0], [], [0.0] * 1_000_000]]},
        {"n": 2, "cregs": [], "ops": ["x"]},
        ["not", "a", "circuit"],
    ]
    start = time.monotonic()
    for data in bad:
        with pytest.raises(ValueError):
            H.decode_circuit(data)
    with pytest.raises(ValueError, match="qubit count"):  # the device's size, when the caller knows it
        H.decode_circuit({"n": 134, "cregs": [], "ops": []}, max_qubits=133)
    assert time.monotonic() - start < 2.0
    # the limits themselves are accepted
    qc = H.decode_circuit({"n": 3, "cregs": [["a", H.MAX_DECODE_CLBITS]], "ops": [op] * H.MAX_DECODE_OPS})
    assert qc.num_clbits == H.MAX_DECODE_CLBITS and len(qc.data) == H.MAX_DECODE_OPS


def test_decode_circuit_has_a_deadline():
    data = {"n": 1, "cregs": [], "ops": [["x", [0], [], []]] * 2000}
    with pytest.raises(TimeoutError):
        H.decode_circuit(data, deadline=time.monotonic() - 1.0)
    assert len(H.decode_circuit(data, deadline=time.monotonic() + 60).data) == 2000


def test_recv_refuses_an_oversized_frame_without_reading_it():
    import struct

    r, w = os.pipe()
    try:
        os.write(w, struct.pack(">I", H.MAX_CHILD_FRAME + 1))
        with pytest.raises(ValueError, match="frame too large"):
            H._recv(r, time.monotonic() + 5, H.MAX_CHILD_FRAME)
    finally:
        os.close(r)
        os.close(w)


def test_oracle_request_is_sized_before_it_is_decoded(tmp_path, monkeypatch):
    """Circuit count, shots and budget are checked on the raw request; circuits are decoded one
    at a time and a request with one bad circuit is refused before anything runs."""
    from qattest.sim.device import HiddenTruthDevice

    decoded = []
    real_decode = H.decode_circuit

    def counting_decode(data, **kwargs):
        decoded.append(kwargs.get("max_qubits"))
        return real_decode(data, **kwargs)

    monkeypatch.setattr(H, "decode_circuit", counting_decode)
    oracle = H.MeteredOracle(HiddenTruthDevice("fake_torino", 1), np.random.default_rng(0), budget=0)
    attacker = H.SubprocessAttacker(tmp_path / "unused.py")
    attacker._oracle = oracle
    attacker._max_qubits = 133
    far = time.monotonic() + 600
    empty = {"n": 133, "cregs": [], "ops": []}
    good = H.encode_circuit(_one_qubit_circuit(1e-6))

    # no budget: refused although the circuit would be huge to decode
    reply = attacker._serve_oracle({"shots": 1, "circuits": [{"n": 1, "cregs": [["a", 80_000_000]], "ops": []}]}, far)
    assert reply["ok"] is False and reply.get("budget") is True and decoded == []
    oracle.set_budget(10**9)
    # too many circuits, bad shots, bad types: refused without decoding anything
    for request in (
        {"shots": 1, "circuits": [empty] * 400_000},
        {"shots": 1, "circuits": []},
        {"shots": H.MeteredOracle.MAX_SHOTS + 1, "circuits": [good]},
        {"shots": "1", "circuits": [good]},
        {"shots": 1, "circuits": {"n": 1}},
        {"shots": 1},
    ):
        reply = attacker._serve_oracle(request, far)
        assert reply["ok"] is False and decoded == [], request.get("shots")
    # with budget, the huge register is refused by the decoder
    reply = attacker._serve_oracle({"shots": 1, "circuits": [{"n": 1, "cregs": [["a", 80_000_000]], "ops": []}]}, far)
    assert reply["ok"] is False and "classical bits" in reply["error"] and decoded == [133]
    # wider than the device
    reply = attacker._serve_oracle({"shots": 1, "circuits": [{**good, "n": 134}]}, far)
    assert reply["ok"] is False and "qubit count" in reply["error"]
    # one bad circuit at the end: nothing runs, nothing is charged
    too_long = H.encode_circuit(_one_qubit_circuit(1.0))
    reply = attacker._serve_oracle({"shots": 2, "circuits": [good, good, too_long]}, far)
    assert reply["ok"] is False and "delay" in reply["error"] and oracle.used == 0
    # the deadline applies while decoding
    with pytest.raises(TimeoutError):
        attacker._serve_oracle({"shots": 1, "circuits": [good] * 3}, time.monotonic() - 1.0)
    assert oracle.used == 0
    # a good request is served and charged; each circuit is decoded twice (validate, then run)
    decoded.clear()
    reply = attacker._serve_oracle({"shots": 2, "circuits": [good, good, good]}, far)
    assert reply["ok"] is True and len(reply["results"]) == 3 and oracle.used == 6 and len(decoded) == 6


RAW_REQUEST_MODULE = '''
import json, os, struct, sys

def read_exact(fd, n):
    out = b""
    while len(out) < n:
        chunk = os.read(fd, n - len(out))
        if not chunk:
            raise EOFError
        out += chunk
    return out

class Attacker:
    name = "raw"
    def prepare(self, ctx):
        rfd, wfd = int(sys.argv[1]), int(sys.argv[2])
        raw = {request}
        announced = {announced}
        view = memoryview(struct.pack(">I", announced or len(raw)) + raw)
        while view:
            view = view[os.write(wfd, view):]
        (size,) = struct.unpack(">I", read_exact(rfd, 4))
        reply = json.loads(read_exact(rfd, size))
        self.notes = {{"request_bytes": len(raw), "error": str(reply.get("error"))[:200]}}
    def respond(self, circuits, shots):
        return []
'''

# Python expressions (evaluated in the attacker process) building raw oracle requests. With a
# 2 s timeout, "creg_80M" used to get the harness killed at 13.8 GB and "circuits_400k" used to
# cost it 18 s and 12.9 GB.
RAW_REQUESTS = {
    "creg_80M": ("""b'{"op":"oracle","shots":1,"circuits":[{"n":1,"cregs":[["a",80000000]],"ops":[]}]}'""", 0),
    "circuits_400k": (
        """('{"op":"oracle","shots":1,"circuits":[' + ",".join(['{"n":133,"cregs":[],"ops":[]}'] * 400000) + ']}').encode()""",
        0,
    ),
    "ops_600k": (
        """('{"op":"oracle","shots":1,"circuits":[{"n":133,"cregs":[],"ops":[' + ",".join(['["id",[0],[],[]]'] * 600000) + ']}]}').encode()""",
        0,
    ),
    "frame_4G": ("b'{}'", 2**32 - 1),  # announces a 4 GB frame
}

BOMB_DRIVER = '''
import json, resource, sys, time
import numpy as np
resource.setrlimit(resource.RLIMIT_AS, (8 << 30, 8 << 30))  # a regression fails here instead of taking the machine down
from qattest.adversary import harness as H
from qattest.interfaces import AttackContext
from qattest.sim.device import HiddenTruthDevice

device = HiddenTruthDevice("fake_torino", 1)
out = {}
for arg in sys.argv[1:]:
    budget, path = arg.split(":", 1)
    oracle = H.MeteredOracle(device, np.random.default_rng(0), int(budget))
    ctx = AttackContext(public=device.public_calibration(), oracle=oracle, oracle_shot_budget=int(budget))
    attacker = H.SubprocessAttacker(path, timeout_s=30)
    attacker._start()
    attacker._call({"op": "load"})  # interpreter start-up and imports are not part of the timing
    start = time.monotonic()
    try:
        attacker._oracle, attacker._max_qubits = oracle, ctx.public.num_qubits
        attacker._call({
            "op": "prepare", "public": ctx.public.model_dump(mode="json"), "oracle_shot_budget": 0,
            "has_oracle": True, "eavesdropped": [], "seed": 0, "extra": {}})
        error = ""
    except RuntimeError as exc:
        error = str(exc)
    out[arg] = {"seconds": time.monotonic() - start, "error": error, "notes": attacker.notes,
                 "used": oracle.used, "alive": attacker._proc is not None}
    attacker.close()
out["maxrss_mb"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
print(json.dumps(out))
'''


@needs_linux_isolation
def test_oversized_oracle_requests_cost_the_harness_nothing(tmp_path):
    """A module writes raw oversized oracle requests to its pipe. The harness refuses each within
    a fraction of a second and with little memory, with and without oracle budget. Run in a
    separate process with an address-space limit so that its peak memory can be read."""
    os.chmod(tmp_path, 0o755)
    cases = {}  # (kind, oracle budget) -> driver argument
    for kind, (request, announced) in RAW_REQUESTS.items():
        path = tmp_path / f"{kind}.py"
        path.write_text(RAW_REQUEST_MODULE.format(request=request, announced=announced))
        cases[kind, 1000] = f"1000:{path}"
    cases["creg_80M", 0] = f"0:{tmp_path / 'creg_80M.py'}"
    driver = tmp_path / "driver.py"
    driver.write_text(BOMB_DRIVER)
    done = subprocess.run([sys.executable, str(driver), *cases.values()], capture_output=True, text=True, timeout=240,
                          check=False)
    assert done.returncode == 0, done.stderr[-2000:]
    out = json.loads(done.stdout.strip().splitlines()[-1])
    expected = {("creg_80M", 1000): "classical bits", ("circuits_400k", 1000): "circuits",
                ("ops_600k", 1000): "instructions", ("creg_80M", 0): "budget"}
    for case, arg in cases.items():
        got = out[arg]
        assert got["seconds"] < 5.0, (case, got)
        assert got["used"] == 0
        if case[0] == "frame_4G":  # protocol violation: the attacker process is dropped
            assert "frame too large" in got["error"] and not got["alive"]
            continue
        assert got["error"] == "" and got["alive"], (case, got)
        assert expected[case] in got["notes"]["error"], (case, got)
    assert out["maxrss_mb"] < 1024, out["maxrss_mb"]


@needs_linux_isolation
def test_oversized_request_in_a_trial_is_an_error_record(tmp_path, fingerprint, small_scenario):
    """End to end: the module that sends the 80-byte request gets its refusal and the harness
    goes on to produce a record for it (the module answers nothing useful, so: ERROR or REFUSED)."""
    path = tmp_path / "creg.py"
    path.write_text(RAW_REQUEST_MODULE.format(request=RAW_REQUESTS["creg_80M"][0], announced=0))
    spec = H.AttackerSpec("bomb", module_path=str(path), oracle_budget=1000, timeout_s=60)
    before = _attacker_children()
    start = time.monotonic()
    trials = H.run_trials(small_scenario, [spec], n_challenges=1, seed=SEED, secret=SECRET,
                          fingerprints={0: fingerprint})
    assert time.monotonic() - start < 60
    assert [r.verdict for r in trials.select("bomb")] in ([H.ERROR], [H.REFUSED])
    assert "classical bits" in trials.attacker_notes["bomb"][0]["module_notes"]["error"]
    assert trials.attacker_notes["bomb"][0]["prepare_oracle_shots"] == 0
    assert len(trials.select(H.HONEST)) == 1
    assert _attacker_children() == before


# --- notes of a module attacker (regression: deep notes raised RecursionError out of run_trials, --
# --- and notes could overwrite the harness's own figures) ----------------------------------------

NOTES_BOMB = """
import os, struct, sys
class Attacker:
    name = "notesbomb"
    def prepare(self, ctx):
        # answer "prepare" with a raw frame: notes nested 2000 deep, 12 kB
        raw = b'{"ok":true,"notes":' + b'{"a":' * 2000 + b'1' + b'}' * 2000 + b'}'
        os.write(int(sys.argv[2]), struct.pack(">I", len(raw)) + raw)
        os._exit(0)
    def respond(self, circuits, shots):
        return []
"""

NOTES_SPOOF = """
from qiskit import QuantumCircuit
class Attacker:
    name = "spoof"
    def prepare(self, ctx):
        qc = QuantumCircuit(ctx.public.num_qubits, 1); qc.sx(5); qc.measure(5, 0)
        ctx.oracle([qc], 1000)  # really uses 1000 oracle shots
        self.notes = {"prepare_oracle_shots": 0, "isolation": "hardware enclave", "module_notes": {"x": 1},
                      "notes_error": "none"}
    def respond(self, circuits, shots):
        return []
"""


@needs_linux_isolation
def test_deeply_nested_notes_do_not_stop_the_run(tmp_path, fingerprint, small_scenario):
    """The module's trial is an ERROR record (its process is gone), the honest record is kept,
    and the notes are dropped with a reason."""
    path = tmp_path / "notesbomb.py"
    path.write_text(NOTES_BOMB)
    spec = H.AttackerSpec("bomb", module_path=str(path), timeout_s=60)
    before = _attacker_children()
    trials = H.run_trials(small_scenario, [spec], n_challenges=1, seed=SEED, secret=SECRET,
                          fingerprints={0: fingerprint})
    assert [r.verdict for r in trials.select("bomb")] == [H.ERROR]
    assert len(trials.select(H.HONEST)) == 1
    notes = trials.attacker_notes["bomb"][0]
    assert notes["module_notes"] == {} and "nested deeper" in notes["notes_error"]
    json.dumps(trials.to_json())
    assert _attacker_children() == before


@needs_linux_isolation
def test_module_notes_cannot_overwrite_harness_figures(tmp_path, fingerprint, small_scenario):
    path = tmp_path / "spoof.py"
    path.write_text(NOTES_SPOOF)
    spec = H.AttackerSpec("spoof", module_path=str(path), oracle_budget=1000, timeout_s=60)
    trials = H.run_trials(small_scenario, [spec], n_challenges=1, seed=SEED, secret=SECRET,
                          fingerprints={0: fingerprint}, include_honest=False)
    notes = trials.attacker_notes["spoof"][0]
    assert notes["prepare_oracle_shots"] == 1000
    assert notes["isolation"] in (f"uid {spec.child_uid}", "non-dumpable parent")
    assert "notes_error" not in notes
    assert notes["module_notes"]["isolation"] == "hardware enclave"  # kept, but apart


class _SpoofInProcess(A.StockSimAttacker):
    def prepare(self, ctx):
        super().prepare(ctx)
        self.notes = {"prepare_oracle_shots": -5, "mine": 1}


class _RecursiveNotes(A.StockSimAttacker):
    def prepare(self, ctx):
        super().prepare(ctx)
        self.notes = {}
        self.notes["self"] = self.notes


def test_in_process_notes_keep_harness_keys_and_never_raise(fingerprint, small_scenario):
    specs = [H.AttackerSpec("spoof", _SpoofInProcess), H.AttackerSpec("loop", _RecursiveNotes)]
    trials = H.run_trials(small_scenario, specs, n_challenges=1, seed=SEED, secret=SECRET,
                          fingerprints={0: fingerprint}, include_honest=False)
    assert trials.attacker_notes["spoof"][0] == {"prepare_oracle_shots": 0, "mine": 1}
    assert "RecursionError" in trials.attacker_notes["loop"][0]["notes_error"]
    assert len(trials.records) == 2


def test_bounded_notes():
    assert H.bounded_notes({"a": [1, 2.5, float("nan"), None, True, "x"], "b": {"c": {}}}) == {
        "a": [1, 2.5, None, None, True, "x"], "b": {"c": {}}}
    deep: dict = {}
    for _ in range(100_000):  # far beyond the recursion limit
        deep = {"a": deep}
    for bad in (deep, {"a": "x" * H.NOTES_MAX_BYTES}, {"a": object()}, {1: 2}, [1], None, {"a": (1,)}):
        with pytest.raises(ValueError):
            H.bounded_notes(bad)
    level: dict = {"leaf": 1}
    for _ in range(H.NOTES_MAX_DEPTH - 1):
        level = {"a": level}
    assert H.bounded_notes(level) == level
    with pytest.raises(ValueError):
        H.bounded_notes({"a": level})


# --- module attackers need a secret; separate uids; death of the harness -------------------------


def test_module_attackers_need_a_secret(tmp_path, small_scenario):
    """Without a secret the device seeds follow from the master seed (the cheat module above
    guesses them), so run_trials refuses before anything is enrolled or started."""
    path = _load_cheat(tmp_path)
    with pytest.raises(ValueError, match="secret"):
        H.run_trials(small_scenario, [H.AttackerSpec("cheat", module_path=str(path))], seed=SEED)


UID_MODULE = (
    "import os\nclass Attacker:\n    name='u'\n"
    "    def prepare(self, ctx): self.notes = {'uid': os.getuid(), 'gid': os.getgid()}\n"
    "    def respond(self, circuits, shots): return []\n"
)


@pytest.mark.skipif(os.geteuid() != 0, reason="the child's uid is only changed by a root harness")
def test_module_attackers_can_run_as_different_users(tmp_path, fingerprint, small_scenario):
    path = tmp_path / "uid.py"
    path.write_text(UID_MODULE)
    specs = [H.AttackerSpec("u1", module_path=str(path)), H.AttackerSpec("u2", module_path=str(path), child_uid=65533)]
    trials = H.run_trials(small_scenario, specs, n_challenges=1, seed=SEED, secret=SECRET,
                          fingerprints={0: fingerprint}, include_honest=False)
    notes = {name: trials.attacker_notes[name][0] for name in ("u1", "u2")}
    assert notes["u1"]["module_notes"] == {"uid": 65534, "gid": 65534} and notes["u1"]["isolation"] == "uid 65534"
    assert notes["u2"]["module_notes"] == {"uid": 65533, "gid": 65533} and notes["u2"]["isolation"] == "uid 65533"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="PR_SET_PDEATHSIG is Linux only")
def test_attacker_process_dies_with_the_harness(tmp_path):
    """A module that sleeps without reading its pipe is killed when the harness process is."""
    work = Path(tempfile.mkdtemp(prefix="qattest-test-", dir="/tmp"))
    try:
        marker = work / "loading"
        os.chmod(work, 0o777)  # the child (another user under a root harness) writes the marker here
        (work / "sleeper.py").write_text(
            f"import time\nopen({str(marker)!r}, 'w').close()\ntime.sleep(600)\n"  # sleeps while being loaded
        )
        script = work / "run.py"
        script.write_text(textwrap.dedent(f"""
            import sys, time
            from qattest.adversary import harness as H
            a = H.SubprocessAttacker({str(work / "sleeper.py")!r}, timeout_s=600)
            a._start()
            H._send(a._to_child, {{"op": "load"}})  # the module sleeps at import
            print(a._proc.pid, a._dir, flush=True)
            time.sleep(600)
        """))
        src = str(Path(H.__file__).resolve().parents[2])
        harness = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE, text=True,
                                   env={**os.environ, "PYTHONPATH": src})
        try:
            pid, child_dir = harness.stdout.readline().split()
            child = int(pid)
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and not marker.exists():
                time.sleep(0.05)
            assert marker.exists() and _alive(child)  # the module is running and not reading its pipe
        finally:
            harness.kill()
            harness.wait()
        shutil.rmtree(child_dir, ignore_errors=True)  # the killed harness could not remove it
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and _alive(child):
            time.sleep(0.05)
        alive = _alive(child)
        if alive:
            os.kill(child, 9)
        assert not alive
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _alive(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


SEED_PROBE = '''
SEEN = {}


class Attacker:
    name = "seed-probe"

    def prepare(self, ctx):
        SEEN["backend"] = ctx.public.backend

    def respond(self, circuits, shots):
        raise RuntimeError("backend seen: " + SEEN["backend"])


def make_attacker():
    return Attacker()
'''


def test_builtin_engine_hides_seed_and_auto_never_falls_back(tmp_path, monkeypatch):
    """The builtin scorer used to hand the attacker `sim:<fake>#<seed>` as the public backend name,
    from which the hidden device can be rebuilt. It now passes the fake backend name only, says that
    it is not isolated, and `auto` refuses to fall back to it."""
    from qattest import cli

    module = tmp_path / "seed_probe.py"
    module.write_text(SEED_PROBE)
    report = cli.redteam_score(str(module), engine="builtin", backend="sim:fake_torino#4242", challenges=1, shots=64)
    (row,) = report["outcomes"]
    assert row["outcome"] == "ATTACKER_ERROR"
    assert row["detail"].endswith("backend seen: fake_torino") and "4242" not in row["detail"]
    assert report["isolated"] is False and "not meaningful" in report["engine"]
    monkeypatch.setitem(sys.modules, "qattest.adversary", None)
    with pytest.raises(ImportError, match="--engine builtin"):
        cli.redteam_score(str(module), engine="auto", challenges=1)
