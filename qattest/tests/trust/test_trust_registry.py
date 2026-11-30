"""registry.py: fingerprints, single-use challenges, exposure counters, hash-chained log."""
from __future__ import annotations

import json
import os
import stat
import tempfile
from concurrent.futures import ThreadPoolExecutor

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from trust_helpers import T0, make_challenge, make_fingerprint

from qattest import keys as K
from qattest.certificate import sign_fingerprint
from qattest.registry import (
    GENESIS_HASH,
    ChallengeExpiredError,
    ChallengeReplayError,
    IntegrityError,
    NotFoundError,
    Registry,
)
from qattest.types import Verdict


def mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


@pytest.fixture
def reg(tmp_path) -> Registry:
    return Registry(tmp_path / "home")


# ----------------------------------------------------------------------------- layout and modes


def test_home_from_env_and_modes(tmp_path, monkeypatch, keys):
    monkeypatch.setenv(K.HOME_ENV, str(tmp_path / "envhome"))
    old = os.umask(0)
    try:
        reg = Registry()
        reg.save_fingerprint(sign_fingerprint(make_fingerprint(), keys))
        reg.save_challenge(make_challenge())
        reg.mark_used("ch-0001", now=T0)
        reg.add_exposure("enr-0001", ["zz:0-1"])
        reg.append_attempt({"event": "x"}, now=T0)
    finally:
        os.umask(old)
    assert reg.home == tmp_path / "envhome"
    files, dirs = [], []
    for root, dnames, fnames in os.walk(reg.home):
        dirs.append(root)
        files += [os.path.join(root, f) for f in fnames]
    assert len(dirs) == 4 and all(mode(d) == 0o700 for d in dirs)
    assert len(files) == 6  # fingerprint, challenge, used marker, exposure, log, lock
    assert all(mode(f) == 0o600 for f in files), {f: oct(mode(f)) for f in files}
    assert not any(f.endswith(".tmp") for f in files)


def test_constructor_argument_beats_env(tmp_path, monkeypatch):
    monkeypatch.setenv(K.HOME_ENV, str(tmp_path / "envhome"))
    assert Registry(tmp_path / "arg").home == tmp_path / "arg"
    assert not (tmp_path / "envhome").exists()


# ----------------------------------------------------------------------------- fingerprints


def test_fingerprint_save_load_list(reg, keys):
    fp1 = sign_fingerprint(make_fingerprint("enr-0001"), keys)
    fp2 = sign_fingerprint(make_fingerprint("enr-0002", backend="sim:fake_kyiv#2"), keys)
    reg.save_fingerprint(fp2)
    reg.save_fingerprint(fp1)
    assert reg.list_fingerprints() == ["enr-0001", "enr-0002"]
    assert reg.list_fingerprints(backend="sim:fake_kyiv#2") == ["enr-0002"]
    assert reg.load_fingerprint("enr-0001") == fp1
    with pytest.raises(NotFoundError):
        reg.load_fingerprint("enr-9999")


def test_unsigned_or_badly_signed_fingerprint_not_saved(reg, keys):
    with pytest.raises(IntegrityError):
        reg.save_fingerprint(make_fingerprint())
    bad = sign_fingerprint(make_fingerprint(), keys).model_copy(update={"shots_total": 1})
    with pytest.raises(IntegrityError):
        reg.save_fingerprint(bad)
    assert reg.list_fingerprints() == []


def test_fingerprint_overwrite_needs_flag(reg, keys):
    fp = sign_fingerprint(make_fingerprint(), keys)
    reg.save_fingerprint(fp)
    newer = sign_fingerprint(fp.model_copy(update={"attestability_db": 12.0}), keys)
    with pytest.raises(FileExistsError):
        reg.save_fingerprint(newer)
    assert reg.load_fingerprint("enr-0001").attestability_db == 85.5
    reg.save_fingerprint(newer, overwrite=True)
    assert reg.load_fingerprint("enr-0001").attestability_db == 12.0


def test_tampered_fingerprint_file_fails_on_load(reg, keys):
    path = reg.save_fingerprint(sign_fingerprint(make_fingerprint(), keys))
    data = json.loads(path.read_text())
    data["params"][0]["mean"] = 5.1e4
    path.write_text(json.dumps(data))
    with pytest.raises(IntegrityError, match="signature"):
        reg.load_fingerprint("enr-0001")
    assert reg.list_fingerprints(backend="sim:fake_torino#1") == []  # unverifiable ones are left out
    path.write_text("{not json")
    with pytest.raises(IntegrityError):
        reg.load_fingerprint("enr-0001")


def test_fingerprint_file_swapped_between_ids(reg, keys):
    reg.save_fingerprint(sign_fingerprint(make_fingerprint("enr-0001"), keys))
    p2 = reg.save_fingerprint(sign_fingerprint(make_fingerprint("enr-0002"), keys))
    os.replace(p2, p2.with_name("enr-0001.json"))  # validly signed file under the wrong name
    with pytest.raises(IntegrityError, match="holds enrollment"):
        reg.load_fingerprint("enr-0001")


def test_load_pins_home_key_by_default(tmp_path, other_keys):
    home = tmp_path / "home"
    home_keys = K.generate_keys(home)
    reg = Registry(home)
    assert reg.home_pubkey() == home_keys.public_hex
    reg.save_fingerprint(sign_fingerprint(make_fingerprint("enr-0001"), home_keys))
    # a self-consistent fingerprint signed by a foreign key replaces the file (written directly:
    # save_fingerprint refuses it, see test_trust_review_fixes.py)
    forged = sign_fingerprint(make_fingerprint("enr-0001").model_copy(update={"attestability_db": 1.0}), other_keys)
    (home / "fingerprints" / "enr-0001.json").write_text(forged.model_dump_json())
    with pytest.raises(IntegrityError):
        reg.load_fingerprint("enr-0001")
    assert reg.load_fingerprint("enr-0001", trusted_pubkey=other_keys.public_hex) == forged
    with pytest.raises(IntegrityError):
        reg.load_fingerprint("enr-0001", trusted_pubkey=home_keys.public_hex)


def test_wrong_trusted_key_on_load(reg, keys, other_keys):
    assert reg.home_pubkey() is None
    reg.save_fingerprint(sign_fingerprint(make_fingerprint(), keys))
    assert reg.load_fingerprint("enr-0001", trusted_pubkey=keys.public_hex)
    with pytest.raises(IntegrityError):
        reg.load_fingerprint("enr-0001", trusted_pubkey=other_keys.public_hex)


@pytest.mark.parametrize("bad", ["../x", "a/b", "", ".hidden", "a b", "x" * 200, "a\x00b", "e9\n", "e9\n\n", "\ne9"])
def test_ids_cannot_escape_the_home(reg, keys, bad):
    with pytest.raises(ValueError):
        reg.load_fingerprint(bad)
    with pytest.raises(ValueError):
        reg.load_challenge(bad)
    with pytest.raises(ValueError):
        reg.mark_used(bad)
    with pytest.raises(ValueError):
        reg.add_exposure(bad, ["zz:0-1"])
    with pytest.raises(ValueError):
        reg.save_fingerprint(sign_fingerprint(make_fingerprint(bad), keys))
    with pytest.raises(ValueError):
        reg.save_challenge(make_challenge(challenge_id=bad))


# ----------------------------------------------------------------------------- challenges


def test_challenge_save_load(reg):
    ch = make_challenge()
    reg.save_challenge(ch)
    assert reg.load_challenge("ch-0001") == ch
    assert reg.list_challenges() == ["ch-0001"]
    assert not reg.is_used("ch-0001")
    with pytest.raises(FileExistsError):
        reg.save_challenge(ch)
    with pytest.raises(NotFoundError):
        reg.load_challenge("ch-none")
    with pytest.raises(NotFoundError):
        reg.mark_used("ch-none", now=T0)


def test_replayed_challenge_raises(reg):
    ch = make_challenge()
    reg.save_challenge(ch)
    assert reg.mark_used("ch-0001", now=T0) == ch
    assert reg.is_used("ch-0001")
    with pytest.raises(ChallengeReplayError):
        reg.mark_used("ch-0001", now=T0 + 1)
    # still a replay (not "expired") after the expiry time, and for a fresh Registry object
    with pytest.raises(ChallengeReplayError):
        Registry(reg.home).mark_used("ch-0001", now=ch.expires_at + 10)
    assert reg.list_challenges() == ["ch-0001"]  # the marker is not listed as a challenge


def test_expired_challenge_raises_and_is_not_consumed(reg):
    ch = make_challenge()
    reg.save_challenge(ch)
    with pytest.raises(ChallengeExpiredError):
        reg.mark_used("ch-0001", now=ch.expires_at + 0.001)
    assert not reg.is_used("ch-0001")
    assert reg.mark_used("ch-0001", now=ch.expires_at) == ch  # the boundary itself is still valid


def test_mark_used_default_clock(reg):
    import time

    ch = make_challenge(challenge_id="ch-old").model_copy(update={"expires_at": time.time() - 1})
    reg.save_challenge(ch)
    with pytest.raises(ChallengeExpiredError):
        reg.mark_used("ch-old")
    live = make_challenge(challenge_id="ch-live").model_copy(update={"issued_at": time.time() - 1, "expires_at": time.time() + 600})
    reg.save_challenge(live)
    assert reg.mark_used("ch-live").challenge_id == "ch-live"


def test_concurrent_mark_used_single_winner(reg):
    reg.save_challenge(make_challenge())

    def attempt(_):
        try:
            Registry(reg.home).mark_used("ch-0001", now=T0)
            return "ok"
        except ChallengeReplayError:
            return "replay"

    with ThreadPoolExecutor(16) as pool:
        out = list(pool.map(attempt, range(64)))
    assert out.count("ok") == 1 and out.count("replay") == 63


# ----------------------------------------------------------------------------- exposure


def test_exposure_counters(reg):
    assert reg.exposure("enr-0001") == {}
    assert reg.add_exposure("enr-0001", ["zz:0-1", "delta:1", "zz:0-1"]) == {"zz:0-1": 2, "delta:1": 1}
    assert reg.add_exposure("enr-0001", {"zz:0-1": 3, "roc:1-2": 1, "eps:1": 0}) == {
        "zz:0-1": 5, "delta:1": 1, "roc:1-2": 1,
    }
    assert Registry(reg.home).exposure("enr-0001") == {"delta:1": 1, "roc:1-2": 1, "zz:0-1": 5}
    assert reg.exposure("enr-0002") == {}  # per enrollment


def test_exposure_counts_only_hidden_parameters(reg):
    assert reg.add_exposure("enr-0001", ["t1:0", "e0:1", "sxerr:2", "eps:2"]) == {"eps:2": 1}
    with pytest.raises(ValueError):
        reg.add_exposure("enr-0001", {"zz:0-1": -1})
    assert reg.exposure("enr-0001") == {"eps:2": 1}


def test_exposure_concurrent_increments_are_not_lost(reg):
    def bump(_):
        Registry(reg.home).add_exposure("enr-0001", ["zz:0-1"])

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(bump, range(80)))
    assert reg.exposure("enr-0001") == {"zz:0-1": 80}


def test_corrupt_exposure_file(reg):
    reg.add_exposure("enr-0001", ["zz:0-1"])
    (reg.home / "exposure" / "enr-0001.json").write_text("[1, 2")
    with pytest.raises(IntegrityError):
        reg.exposure("enr-0001")


# ----------------------------------------------------------------------------- attempt log


def fill(reg, n=5):
    return [reg.append_attempt({"event": "attest", "i": i, "min_db": 40.0 + i}, now=T0 + i) for i in range(n)]


def test_empty_log(reg):
    v = reg.verify_log()
    assert v.ok and v.entries == 0 and v.head == GENESIS_HASH
    assert reg.log_head() == (0, GENESIS_HASH) and reg.read_log() == []


def test_log_chain_structure(reg):
    entries = fill(reg)
    assert [e["seq"] for e in entries] == [0, 1, 2, 3, 4]
    assert entries[0]["prev"] == GENESIS_HASH
    assert all(entries[i]["prev"] == entries[i - 1]["hash"] for i in range(1, 5))
    assert reg.read_log() == entries
    v = reg.verify_log()
    assert v.ok and bool(v) and v.entries == 5 and v.head == entries[-1]["hash"] and v.bad_line is None
    assert reg.log_head() == (5, entries[-1]["hash"])
    # the first entry's hash is a pure function of its content
    assert entries[0]["hash"] == "72a5d3b9d3ab1b6844a46e5b21fbb03eda689f85936e71fa1e1801bdaaaf55f5"


def test_log_accepts_models_and_enums_rejects_nan(reg):
    e = reg.append_attempt({"verdict": Verdict.ACCEPT, "challenge": make_challenge(), "t": (1, 2)}, now=T0)
    assert e["record"]["verdict"] == "ACCEPT" and e["record"]["t"] == [1, 2]
    assert e["record"]["challenge"]["challenge_id"] == "ch-0001"
    with pytest.raises(ValueError):
        reg.append_attempt({"x": float("nan")})
    with pytest.raises(TypeError):
        reg.append_attempt({"x": object()})
    assert reg.verify_log().entries == 1


def rewrite(reg, fn):
    lines = reg.log_path.read_text().splitlines()
    reg.log_path.write_text("\n".join(fn(lines)) + "\n")


def edit(line, **changes):
    e = json.loads(line)
    for k, v in changes.items():
        if k == "record":
            e["record"].update(v)
        else:
            e[k] = v
    return json.dumps(e)


@pytest.mark.parametrize(
    "name, fn, bad_line",
    [
        ("edit record", lambda L: L[:2] + [edit(L[2], record={"min_db": 99.0})] + L[3:], 3),
        ("edit record int->float", lambda L: L[:1] + [edit(L[1], record={"i": 1.0})] + L[2:], 2),
        ("edit ts", lambda L: [edit(L[0], ts=T0 + 0.5)] + L[1:], 1),
        ("delete middle", lambda L: L[:2] + L[3:], 3),
        ("delete first", lambda L: L[1:], 1),
        ("swap", lambda L: [L[0], L[2], L[1], L[3], L[4]], 2),
        ("duplicate", lambda L: L[:3] + [L[2]] + L[3:], 4),
        ("garbage line", lambda L: L[:4] + ["not json"] + L[4:], 5),
        ("extra field", lambda L: L[:4] + [edit(L[4], note="x")], 5),
        ("blank line", lambda L: L[:1] + [""] + L[1:], 2),
    ],
)
def test_log_tamper_detected(reg, name, fn, bad_line):
    fill(reg)
    rewrite(reg, fn)
    v = reg.verify_log()
    assert not v.ok and v.bad_line == bad_line and v.reason, name
    assert v.entries == bad_line - 1
    with pytest.raises(IntegrityError):
        reg.append_attempt({"event": "later"})
    with pytest.raises(IntegrityError):
        reg.log_head()


def test_log_edit_with_recomputed_own_hash_breaks_next_link(reg):
    """Recomputing the edited entry's hash is not enough: the following `prev` no longer matches."""
    from qattest.registry import _entry_hash

    fill(reg)

    def forge(L):
        e = json.loads(L[1])
        e["record"]["min_db"] = 99.0
        e["hash"] = _entry_hash(e["seq"], e["ts"], e["prev"], e["record"])
        return [L[0], json.dumps(e)] + L[2:]

    rewrite(reg, forge)
    v = reg.verify_log()
    assert not v.ok and v.bad_line == 3 and "prev" in v.reason


def test_log_partial_last_line(reg):
    fill(reg, 3)
    with open(reg.log_path, "ab") as f:
        f.write(b'{"seq": 3, "ts"')
    v = reg.verify_log()
    assert not v.ok and v.bad_line == 4 and v.entries == 3


def test_tail_truncation_needs_expected_head(reg):
    entries = fill(reg)
    head = reg.log_head()
    rewrite(reg, lambda L: L[:3])
    assert reg.verify_log().ok  # documented limit: a plain chain cannot see a cut tail
    v = reg.verify_log(expected_head=head)
    assert not v.ok and "expected at least 5" in v.reason
    # growth after the anchor is fine, a different entry at the anchor position is not
    reg2 = Registry(reg.home.parent / "h2")
    fill(reg2, 3)
    anchor = reg2.log_head()
    fill(reg2, 2)
    assert reg2.verify_log(expected_head=anchor).ok
    assert not reg2.verify_log(expected_head=(3, entries[4]["hash"])).ok
    assert reg2.verify_log(expected_head=(0, GENESIS_HASH)).ok


def test_concurrent_appends_keep_the_chain(reg):
    def add(i):
        Registry(reg.home).append_attempt({"i": i}, now=T0)

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(add, range(60)))
    v = reg.verify_log()
    assert v.ok and v.entries == 60
    assert sorted(e["record"]["i"] for e in reg.read_log()) == list(range(60))


json_leaf = st.one_of(
    st.none(), st.booleans(), st.integers(-10**9, 10**9),
    st.floats(allow_nan=False, allow_infinity=False), st.text(max_size=12),
)
records = st.dictionaries(
    st.text(max_size=6),
    st.recursive(json_leaf, lambda c: st.lists(c, max_size=3) | st.dictionaries(st.text(max_size=4), c, max_size=3),
                 max_leaves=6),
    max_size=4,
)


@settings(max_examples=40, deadline=None)
@given(recs=st.lists(records, min_size=1, max_size=6), pick=st.integers(0, 10**6))
def test_log_roundtrip_and_tamper_property(recs, pick):
    with tempfile.TemporaryDirectory() as d:
        reg = Registry(d)
        for i, r in enumerate(recs):
            reg.append_attempt(r, now=T0 + i)
        assert [e["record"] for e in reg.read_log()] == recs
        v = reg.verify_log()
        assert v.ok and v.entries == len(recs)
        # tamper: add a key to one record without touching hashes
        k = pick % len(recs)
        lines = reg.log_path.read_text().splitlines()
        e = json.loads(lines[k])
        e["record"]["__tampered__"] = 1
        lines[k] = json.dumps(e)
        reg.log_path.write_text("\n".join(lines) + "\n")
        v = reg.verify_log()
        assert not v.ok and v.bad_line == k + 1


def test_trailing_newline_id_is_not_listed(reg, keys):
    """Regression: `$` with re.match accepted 'e9\\n', creating and listing a file 'e9\\n.json'."""
    reg.save_fingerprint(sign_fingerprint(make_fingerprint("e9"), keys))
    src = reg.home / "fingerprints" / "e9.json"
    (reg.home / "fingerprints" / "e8\n.json").write_bytes(src.read_bytes())
    assert reg.list_fingerprints() == ["e9"]


def test_now_before_issue_time_is_refused_and_consumes_nothing(reg):
    """Audit finding: verify(now = issued_at - 1 year) produced an ACCEPT certificate dated before
    its challenge existed, with a negative enrollment age."""
    ch = make_challenge()
    reg.save_challenge(ch)
    with pytest.raises(ValueError, match="before challenge"):
        reg.mark_used("ch-0001", now=ch.issued_at - 86400 * 365)
    assert not reg.is_used("ch-0001")
    assert reg.mark_used("ch-0001", now=ch.issued_at - 10) == ch  # small clock skew is allowed
