"""Regression tests for the defects found in the review of keys.py, registry.py and certificate.py."""
from __future__ import annotations

import datetime
import json
import os

import pytest
from trust_helpers import T0, make_challenge, make_evidence, make_fingerprint, make_transcript

from qattest import keys as K
from qattest.certificate import (
    build_certificate,
    fingerprint_hash,
    sign_fingerprint,
    transcript_hash,
    verify_certificate,
    verify_fingerprint,
)
from qattest.registry import (
    GENESIS_HASH,
    ChallengeExpiredError,
    IntegrityError,
    Registry,
    RegistryError,
)
from qattest.types import Certificate, Evidence, Fingerprint, Transcript, Verdict


@pytest.fixture
def reg(tmp_path) -> Registry:
    return Registry(tmp_path / "home")


def build(keys, **over):
    args = {
        "challenge": make_challenge(), "transcript": make_transcript(),
        "fingerprint": sign_fingerprint(make_fingerprint(), keys), "evidence": make_evidence(),
        "verdict": Verdict.ACCEPT,
    }
    kw = {"provider": "simulated", "limitations": ["sim"], "now": T0}
    for k, v in over.items():
        (args if k in args else kw)[k] = v
    return build_certificate(
        args["challenge"], args["transcript"], args["fingerprint"], args["evidence"], args["verdict"],
        keys, **kw,
    )


# ----------------------------------------------------------------------------- re-validation


def test_int_in_float_field_survives_json_roundtrip(reg, keys):
    fp = make_fingerprint().model_copy(update={"created_at": 1799996400})  # int, not validated
    signed = sign_fingerprint(fp, keys)
    assert type(signed.created_at) is float
    again = Fingerprint.model_validate_json(signed.model_dump_json())
    assert verify_fingerprint(again, trusted_pubkey=keys.public_hex)
    assert fingerprint_hash(again) == fingerprint_hash(fp) == fingerprint_hash(signed)
    reg.save_fingerprint(signed)
    assert reg.load_fingerprint("enr-0001") == signed


def test_unvalidated_transcript_and_evidence_survive_json_roundtrip(keys):
    tr = make_transcript().model_copy(update={"received_at": 1799999995})
    ev = make_evidence().model_copy(update={"min_db": 44})
    fp = sign_fingerprint(make_fingerprint(), keys)
    cert = build(keys, transcript=tr, evidence=ev, fingerprint=fp)
    assert transcript_hash(tr) == transcript_hash(Transcript.model_validate_json(tr.model_dump_json()))
    cert2 = Certificate.model_validate_json(cert.model_dump_json())
    tr2 = Transcript.model_validate_json(tr.model_dump_json())
    r = verify_certificate(cert2, trusted_pubkey=keys.public_hex, transcript=tr2, fingerprint=fp)
    assert r.ok and r.failed == []


def test_field_that_does_not_validate_is_refused(reg, keys):
    bad = make_fingerprint().model_copy(update={"created_at": "yesterday"})
    with pytest.raises(ValueError):
        sign_fingerprint(bad, keys)
    signed = sign_fingerprint(make_fingerprint(), keys).model_copy(update={"num_qubits": "three"})
    with pytest.raises(IntegrityError):
        reg.save_fingerprint(signed)
    cert = build(keys)
    r = verify_certificate(cert, trusted_pubkey=keys.public_hex, fingerprint=signed)
    assert r.status("fingerprint_hash") == "fail" and r.status("fingerprint_signature") == "fail"


# ----------------------------------------------------------------------------- hex encoding


def test_verify_requires_lowercase_hex_without_whitespace(keys):
    sig = keys.sign(b"m")
    pub = keys.public_hex
    assert K.verify(pub, b"m", sig)
    spaced = " ".join(sig[i:i + 2] for i in range(0, len(sig), 2))
    for bad_sig in (sig.upper(), spaced, sig + " ", " " + sig, sig + "\n"):
        assert not K.verify(pub, b"m", bad_sig)
    for bad_pub in (pub.upper(), pub + " ", " ".join(pub[i:i + 2] for i in range(0, len(pub), 2))):
        assert not K.verify(bad_pub, b"m", sig)
    assert not K.verify(pub.encode(), b"m", sig)  # type: ignore[arg-type]


def test_reencoded_signature_fields_fail_verification(cert, keys, fingerprint):
    for update in ({"signature": cert.signature.upper()}, {"signer_pubkey": cert.signer_pubkey.upper()},
                   {"signature": cert.signature + " "}):
        r = verify_certificate(cert.model_copy(update=update), trusted_pubkey=keys.public_hex)
        assert r.status("signature") == "fail" and not r.ok
    assert not verify_fingerprint(fingerprint.model_copy(update={"signature": fingerprint.signature.upper()}))
    # the trusted key supplied by the caller is still compared case-insensitively
    assert verify_certificate(cert, trusted_pubkey=keys.public_hex.upper()).ok


# ----------------------------------------------------------------------------- challenges


def test_nan_clock_does_not_consume_a_challenge(reg):
    reg.save_challenge(make_challenge())
    with pytest.raises(ChallengeExpiredError):
        reg.mark_used("ch-0001", now=T0 + 10_000)
    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError):
            reg.mark_used("ch-0001", now=bad)
    assert not reg.is_used("ch-0001")


def test_nan_expiry_in_stored_challenge_counts_as_expired(reg):
    path = reg.save_challenge(make_challenge())
    data = json.loads(path.read_text())
    data["expires_at"] = float("nan")
    path.write_text(json.dumps(data))
    with pytest.raises(ChallengeExpiredError):
        reg.mark_used("ch-0001", now=T0)
    assert not reg.is_used("ch-0001")


# ----------------------------------------------------------------------------- fingerprints on disk


def test_save_pins_home_key(tmp_path, other_keys):
    home = tmp_path / "home"
    home_keys = K.generate_keys(home)
    reg = Registry(home)
    good = sign_fingerprint(make_fingerprint(), home_keys)
    reg.save_fingerprint(good)
    foreign = sign_fingerprint(make_fingerprint().model_copy(update={"attestability_db": 1.0}), other_keys)
    with pytest.raises(IntegrityError, match="pinned key"):
        reg.save_fingerprint(foreign, overwrite=True)
    assert reg.load_fingerprint("enr-0001") == good  # the good enrollment was not replaced
    with pytest.raises(IntegrityError):
        reg.save_fingerprint(sign_fingerprint(make_fingerprint("enr-0002"), other_keys))
    assert reg.list_fingerprints() == ["enr-0001"]
    # an explicit pin is honoured on save as on load
    reg.save_fingerprint(sign_fingerprint(make_fingerprint("enr-0003"), other_keys),
                         trusted_pubkey=other_keys.public_hex)
    assert reg.load_fingerprint("enr-0003", trusted_pubkey=other_keys.public_hex)
    with pytest.raises(IntegrityError):
        reg.save_fingerprint(good, overwrite=True, trusted_pubkey=other_keys.public_hex)


def test_directory_in_place_of_a_file_is_a_registry_error(reg, keys):
    reg.save_fingerprint(sign_fingerprint(make_fingerprint("enr-0001"), keys))
    os.mkdir(reg.home / "fingerprints" / "enr-0002.json")
    os.mkdir(reg.home / "challenges" / "ch-0009.json")
    os.mkdir(reg.home / "exposure" / "enr-0001.json")
    with pytest.raises(IntegrityError):
        reg.load_fingerprint("enr-0002")
    assert reg.list_fingerprints("sim:fake_torino#1") == ["enr-0001"]
    with pytest.raises(IntegrityError):
        reg.load_challenge("ch-0009")
    with pytest.raises(IntegrityError):
        reg.exposure("enr-0001")


@pytest.mark.parametrize("damage", ["mode", "junk"])
def test_unusable_home_key_is_a_registry_error(tmp_path, damage):
    home = tmp_path / "home"
    home_keys = K.generate_keys(home)
    reg = Registry(home)
    reg.save_fingerprint(sign_fingerprint(make_fingerprint(), home_keys))
    key_file = home / K.KEY_FILENAME
    if damage == "mode":
        os.chmod(key_file, 0o644)
    else:
        key_file.write_text("not a key")
    for call in (reg.home_pubkey, lambda: reg.load_fingerprint("enr-0001"),
                 lambda: reg.list_fingerprints("sim:fake_torino#1"),
                 lambda: reg.save_fingerprint(sign_fingerprint(make_fingerprint("enr-0002"), home_keys))):
        with pytest.raises(RegistryError) as info:
            call()
        assert not isinstance(info.value, IntegrityError)  # not silently skipped by list_fingerprints
    assert reg.list_fingerprints() == ["enr-0001"]
    # an explicit pin does not need the home key
    assert reg.load_fingerprint("enr-0001", trusted_pubkey=home_keys.public_hex)


# ----------------------------------------------------------------------------- exposure


@pytest.mark.parametrize("name", ["zz", "zz:", "delta:x", "zz:1-0", "zz:1-1", "zz:01-2", "eps:1-2", "roc:3", "delta:-1", "zz:0-1 "])
def test_malformed_hidden_names_are_rejected(reg, name):
    with pytest.raises(ValueError):
        reg.add_exposure("enr-0001", ["zz:0-1", name])
    assert reg.exposure("enr-0001") == {}  # nothing stored, not even the valid name


def test_exposure_counts_must_be_integers(reg):
    for bad in (2.9, "2", True, None, -1):
        with pytest.raises(ValueError):
            reg.add_exposure("enr-0001", {"zz:0-1": bad})
    with pytest.raises(ValueError):
        reg.add_exposure("enr-0001", "zz:0-1")  # a bare string is not a list of names
    assert reg.exposure("enr-0001") == {}
    assert reg.add_exposure("enr-0001", {"zz:0-1": 2, "delta:10": 0, "t1:0": 5, "roc:2-11": 1}) == {"zz:0-1": 2, "roc:2-11": 1}


@pytest.mark.parametrize("content", ['{"zz:0-1": -3}', '{"zz:0-1": 1.5}', '{"zz:0-1": true}', '{"zz:0-1": "2"}', "[1]", "3"])
def test_exposure_file_with_bad_counts_is_corrupt(reg, content):
    (reg.home / "exposure" / "enr-0001.json").write_text(content)
    with pytest.raises(IntegrityError):
        reg.exposure("enr-0001")
    with pytest.raises(IntegrityError):
        reg.add_exposure("enr-0001", ["zz:0-1"])


# ----------------------------------------------------------------------------- attempt log


def test_bad_expected_head_is_reported_not_raised(reg):
    for i in range(3):
        reg.append_attempt({"i": i}, now=T0 + i)
    head = reg.log_head()
    assert reg.verify_log(expected_head=head).ok
    for bad in ((-1, head[1]), (2.0, head[1]), (True, head[1]), ("3", head[1]), (3, None), (3, "zz"),
                (3, head[1].upper()), (3,), 3, (0, "0" * 63)):
        v = reg.verify_log(expected_head=bad)  # type: ignore[arg-type]
        assert not v.ok and v.reason == "bad expected head" and v.bad_line is None


def test_deeply_nested_log_line_is_reported_not_raised(reg):
    reg.append_attempt({"i": 0}, now=T0)
    depth = 200_000
    with open(reg.log_path, "ab") as f:
        f.write(b'{"seq":1,"ts":1.0,"prev":"x","hash":"y","record":' + b"[" * depth + b"]" * depth + b"}\n")
    v = reg.verify_log()
    assert not v.ok and v.bad_line == 2 and v.entries == 1
    with pytest.raises(IntegrityError):
        reg.log_head()
    with pytest.raises(IntegrityError):
        reg.append_attempt({"i": 1})
    with pytest.raises(IntegrityError):
        reg.read_log()


@pytest.mark.parametrize("line", [b"{not json\n", b"\xff\xfe\n", b"[1, 2]\n", b"7\n"])
def test_read_log_raises_integrity_error_on_a_corrupt_line(reg, line):
    reg.append_attempt({"i": 0}, now=T0)
    with open(reg.log_path, "ab") as f:
        f.write(line)
    with pytest.raises(IntegrityError, match="line 2"):
        reg.read_log()


def test_log_entry_with_non_numeric_ts_fails(reg):
    e = reg.append_attempt({"i": 0}, now=1.3)
    # canonical bytes write the float 1.3 and the string "f:1.3" the same way, so the stored hash
    # still matches; the type check is what catches the edit
    e["ts"] = "f:1.3"
    reg.log_path.write_text(json.dumps(e) + "\n")
    v = reg.verify_log()
    assert not v.ok and v.reason == "ts is not a number"
    assert GENESIS_HASH == v.head


# ----------------------------------------------------------------------------- certificates


def test_unusable_thresholds_are_refused_and_fail_verification(keys):
    ev = Evidence(identity_db={"ideal": -100.0}, min_db=-100.0, gof_pvalue=0.5, n_statistics=4)
    with pytest.raises(ValueError, match="accept_db"):
        build(keys, evidence=ev, accept_db=-1000.0, reject_db=-2000.0)
    for a, r in ((0.0, -20.0), (30.0, 30.0), (30.0, 40.0)):
        with pytest.raises(ValueError):
            build(keys, accept_db=a, reject_db=r)
    # a signer that skips build_certificate: the check on the verifying side still fails
    good = build(keys)
    body = good.body.model_copy(update={"evidence": ev, "accept_db": -1000.0, "reject_db": -2000.0})
    from qattest.canonical import canonical_bytes

    forged = Certificate(body=body, signer_pubkey=keys.public_hex, signature=keys.sign(canonical_bytes(body)))
    r = verify_certificate(forged, trusted_pubkey=keys.public_hex)
    assert r.status("signature") == "pass" and r.status("verdict_consistency") == "fail" and not r.ok


def test_non_default_thresholds_are_stated(keys):
    cert = build(keys, accept_db=40.0, reject_db=-30.0)
    assert any("accept_db 40 / reject_db -30" in x for x in cert.body.limitations)
    r = verify_certificate(cert, trusted_pubkey=keys.public_hex)
    assert r.ok
    detail = next(c.detail for c in r.checks if c.name == "verdict_consistency")
    assert "accept_db 40" in detail and "30 / -20" in detail
    default = build(keys)
    assert default.body.limitations == ["sim"]
    r = verify_certificate(default, trusted_pubkey=keys.public_hex)
    assert next(c.detail for c in r.checks if c.name == "verdict_consistency") == ""


def test_build_requires_signed_fingerprint(keys):
    with pytest.raises(ValueError, match="unsigned"):
        build(keys, fingerprint=make_fingerprint())
    tampered = sign_fingerprint(make_fingerprint(), keys).model_copy(update={"shots_total": 1})
    with pytest.raises(ValueError, match="unsigned"):
        build(keys, fingerprint=tampered)


def test_accept_needs_at_least_one_alternative(keys):
    ev = Evidence(identity_db={}, min_db=44.0, gof_pvalue=0.5, n_statistics=4)
    with pytest.raises(ValueError, match="empty identity_db"):
        build(keys, evidence=ev)
    assert build(keys, evidence=ev, verdict=Verdict.INCONCLUSIVE, accept_db=50.0).body.verdict == Verdict.INCONCLUSIVE
    good = build(keys)
    from qattest.canonical import canonical_bytes

    body = good.body.model_copy(update={"evidence": ev})
    forged = Certificate(body=body, signer_pubkey=keys.public_hex, signature=keys.sign(canonical_bytes(body)))
    assert verify_certificate(forged, trusted_pubkey=keys.public_hex).status("verdict_consistency") == "fail"


def test_non_json_job_metadata_is_a_value_error(keys):
    tr = make_transcript().model_copy(update={"job_metadata": {"when": datetime.datetime(2027, 1, 1)}})
    with pytest.raises(ValueError, match="cannot be hashed"):
        build(keys, transcript=tr)
    r = verify_certificate(build(keys), trusted_pubkey=keys.public_hex, transcript=tr)
    assert r.status("transcript_hash") == "fail"


def test_truthiness_requires_pinned_signer(cert, keys, other_keys):
    unpinned = verify_certificate(cert)
    assert unpinned.ok and not unpinned.signer_pinned and not bool(unpinned)
    pinned = verify_certificate(cert, trusted_pubkey=keys.public_hex)
    assert pinned.ok and pinned.signer_pinned and bool(pinned)
    wrong = verify_certificate(cert, trusted_pubkey=other_keys.public_hex)
    assert not wrong.ok and not bool(wrong)
