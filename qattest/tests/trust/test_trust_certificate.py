"""certificate.py: fingerprint signing, certificate build/verify, tampering, wrong keys."""
from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from trust_helpers import (
    SEED_A,
    T0,
    leaf_paths,
    make_challenge,
    make_evidence,
    make_fingerprint,
    make_transcript,
    mutate_leaf,
)

from qattest.canonical import canonical_bytes
from qattest.certificate import (
    build_certificate,
    fingerprint_hash,
    sign_fingerprint,
    transcript_hash,
    verify_certificate,
    verify_fingerprint,
)
from qattest.keys import KeyPair
from qattest.types import Certificate, Evidence, Fingerprint, Transcript, Verdict

ALL_CHECKS = [
    "signature", "trusted_key", "verdict_consistency", "transcript_hash", "transcript_fields",
    "circuit_hashes", "fingerprint_hash", "fingerprint_fields", "fingerprint_signature",
    "recomputed_evidence",
]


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


# ----------------------------------------------------------------------------- fingerprints


def test_fingerprint_sign_and_verify(keys, other_keys):
    fp = make_fingerprint()
    assert not verify_fingerprint(fp)  # unsigned
    signed = sign_fingerprint(fp, keys)
    assert fp.signature is None  # input not modified
    assert signed.signer_pubkey == keys.public_hex
    assert verify_fingerprint(signed)
    assert verify_fingerprint(signed, trusted_pubkey=keys.public_hex)
    assert not verify_fingerprint(signed, trusted_pubkey=other_keys.public_hex)


def test_fingerprint_signature_swaps_fail(keys, other_keys):
    signed = sign_fingerprint(make_fingerprint(), keys)
    # claim another signer, keep the signature
    assert not verify_fingerprint(signed.model_copy(update={"signer_pubkey": other_keys.public_hex}))
    # signature from a different fingerprint
    other = sign_fingerprint(make_fingerprint("enr-0002"), keys)
    assert not verify_fingerprint(signed.model_copy(update={"signature": other.signature}))
    assert not verify_fingerprint(signed.model_copy(update={"signature": None}))
    assert not verify_fingerprint(signed.model_copy(update={"signature": "00"}))
    # an attacker re-signing with their own key is valid in itself but not under the pinned key
    forged = sign_fingerprint(signed.model_copy(update={"attestability_db": 1.0}), other_keys)
    assert verify_fingerprint(forged)
    assert not verify_fingerprint(forged, trusted_pubkey=keys.public_hex)


def _fp_paths():
    data = sign_fingerprint(make_fingerprint(), KeyPair.from_seed(SEED_A)).model_dump(mode="json")
    return [p for p in leaf_paths(data) if p[0] not in ("signature", "signer_pubkey")]


@pytest.mark.parametrize("path", _fp_paths(), ids=lambda p: ".".join(map(str, p)))
def test_tampering_any_fingerprint_field_fails(path, keys):
    signed = sign_fingerprint(make_fingerprint(), keys)
    data = signed.model_dump(mode="json")
    tampered = Fingerprint.model_validate(mutate_leaf(data, path))
    assert tampered != signed
    assert not verify_fingerprint(tampered)
    assert fingerprint_hash(tampered) != fingerprint_hash(signed)


def test_fingerprint_paths_cover_every_field():
    top = {p[0] for p in _fp_paths()}
    assert top == set(Fingerprint.model_fields) - {"signature", "signer_pubkey"}


# ----------------------------------------------------------------------------- build


def test_build_fills_body(cert, keys, challenge, transcript, fingerprint, evidence):
    b = cert.body
    assert cert.signer_pubkey == keys.public_hex
    assert keys.verify(canonical_bytes(b), cert.signature)
    assert (b.challenge_id, b.nonce, b.job_id) == (challenge.challenge_id, challenge.nonce, transcript.job_id)
    assert b.backend_claim == challenge.backend and b.provider == "simulated"
    assert b.enrollment_id == fingerprint.enrollment_id
    assert b.fingerprint_sha256 == fingerprint_hash(fingerprint)
    assert b.transcript_sha256 == transcript_hash(transcript)
    assert b.circuit_hashes == [c.circuit_hash for c in challenge.circuits]
    assert b.enrollment_age_s == 3600.0 and b.issued_at == T0
    assert b.binding_level == challenge.binding
    assert b.evidence == evidence and b.verdict == Verdict.ACCEPT
    assert (b.accept_db, b.reject_db) == (30.0, -20.0)
    assert b.limitations == ["simulated device; not hardware evidence"]
    assert b.software["qattest"] == "0.1.0" and "qiskit" in b.software


def test_build_is_deterministic(keys):
    assert build(keys) == build(keys)  # Ed25519 signatures are deterministic


def test_build_rejects_mismatched_inputs(keys):
    with pytest.raises(ValueError, match="different challenge"):
        build(keys, transcript=make_transcript("ch-other"))
    with pytest.raises(ValueError, match="different enrollment"):
        build(keys, fingerprint=sign_fingerprint(make_fingerprint("enr-0002"), keys))
    with pytest.raises(ValueError, match="backend"):
        build(keys, fingerprint=sign_fingerprint(make_fingerprint(backend="sim:fake_kyiv#1"), keys))
    with pytest.raises(ValueError, match="provider"):
        build(keys, provider="ibm")  # a simulated fingerprint cannot yield a hardware certificate
    tr = make_transcript()
    tr.results.reverse()
    with pytest.raises(ValueError, match="circuits"):
        build(keys, transcript=tr)
    tr = make_transcript()
    tr.results.pop()
    with pytest.raises(ValueError, match="circuits"):
        build(keys, transcript=tr)


def test_build_rejects_inconsistent_verdict(keys):
    weak = make_evidence().model_copy(update={"min_db": 10.0, "identity_db": {"public": 10.0}})
    with pytest.raises(ValueError, match="ACCEPT"):
        build(keys, evidence=weak)
    assert build(keys, evidence=weak, verdict=Verdict.INCONCLUSIVE).body.verdict == Verdict.INCONCLUSIVE
    assert build(keys, evidence=weak, verdict=Verdict.STALE).body.verdict == Verdict.STALE
    with pytest.raises(ValueError, match="REJECT"):
        build(keys, evidence=weak, verdict=Verdict.REJECT)
    with pytest.raises(ValueError, match="ACCEPT conditions"):
        build(keys, verdict=Verdict.INCONCLUSIVE)
    badfit = make_evidence().model_copy(update={"gof_pvalue": 1e-6})
    with pytest.raises(ValueError, match="gof"):
        build(keys, evidence=badfit)
    assert build(keys, evidence=badfit, verdict=Verdict.INCONCLUSIVE)
    neg = make_evidence().model_copy(update={"min_db": -25.0, "identity_db": {"public": -25.0}})
    assert build(keys, evidence=neg, verdict=Verdict.REJECT).body.verdict == Verdict.REJECT
    assert build(keys, evidence=neg, verdict=Verdict.STALE)
    with pytest.raises(ValueError, match="INCONCLUSIVE"):
        build(keys, evidence=neg, verdict=Verdict.INCONCLUSIVE)
    wrongmin = make_evidence().model_copy(update={"min_db": 60.0})
    with pytest.raises(ValueError, match="minimum"):
        build(keys, evidence=wrongmin)
    # custom thresholds are recorded and used
    c = build(keys, evidence=weak, accept_db=5.0)
    assert c.body.accept_db == 5.0 and verify_certificate(c).ok


def test_backend_mismatch_recorded_as_limitation(keys):
    tr = make_transcript().model_copy(update={"backend_reported": "sim:other#9"})
    c = build(keys, transcript=tr)
    assert any("sim:other#9" in x for x in c.body.limitations)
    assert c.body.backend_claim == "sim:fake_torino#1"


# ----------------------------------------------------------------------------- verify


def test_verify_minimal_reports_skips(cert):
    r = verify_certificate(cert)
    assert [c.name for c in r.checks] == ALL_CHECKS
    assert r.ok and not r.fully_verified
    assert not bool(r)  # signer not pinned: see test_truthiness_requires_pinned_signer
    assert r.passed == ["signature", "verdict_consistency"]
    assert set(r.skipped) == set(ALL_CHECKS) - {"signature", "verdict_consistency"}
    d = r.to_dict()
    assert d["ok"] is True and d["fully_verified"] is False and len(d["checks"]) == len(ALL_CHECKS)


def test_verify_full(cert, keys, transcript, fingerprint, evidence):
    calls = []

    def recompute(body, tr, fp):
        calls.append((body.challenge_id, tr.job_id, fp.enrollment_id))
        return make_evidence()

    r = verify_certificate(cert, trusted_pubkey=keys.public_hex, transcript=transcript,
                           fingerprint=fingerprint, recompute=recompute)
    assert r.fully_verified and r.failed == [] and r.passed == ALL_CHECKS
    assert calls == [("ch-0001", "job-att-7", "enr-0001")]


def test_wrong_trusted_key(cert, other_keys, transcript, fingerprint):
    r = verify_certificate(cert, trusted_pubkey=other_keys.public_hex, transcript=transcript,
                           fingerprint=fingerprint)
    assert not r.ok
    assert r.failed == ["trusted_key", "fingerprint_signature"]
    assert r.status("signature") == "pass"


def test_resigned_by_attacker(cert, keys, other_keys):
    """An attacker edits the body and signs with their own key: self-consistent, but not trusted."""
    body = cert.body.model_copy(update={"backend_claim": "ibm_fez", "provider": "ibm"})
    forged = Certificate(body=body, signer_pubkey=other_keys.public_hex,
                         signature=other_keys.sign(canonical_bytes(body)))
    assert verify_certificate(forged).ok  # nothing pins the signer here
    r = verify_certificate(forged, trusted_pubkey=keys.public_hex)
    assert not r.ok and r.failed == ["trusted_key"]


def test_signer_swap_and_signature_garbage(cert, other_keys):
    assert verify_certificate(cert.model_copy(update={"signer_pubkey": other_keys.public_hex})).failed == ["signature"]
    for sig in ("", "00", "zz" * 64, "0" * 128, cert.signature[:-1] + ("0" if cert.signature[-1] != "0" else "1")):
        r = verify_certificate(cert.model_copy(update={"signature": sig}))
        assert not r.ok and "signature" in r.failed
    assert verify_certificate(cert.model_copy(update={"signer_pubkey": "nothex"})).failed == ["signature"]


def _cert_paths():
    data = build(KeyPair.from_seed(SEED_A)).body.model_dump(mode="json")
    return list(leaf_paths(data))


@pytest.mark.parametrize("path", _cert_paths(), ids=lambda p: ".".join(map(str, p)))
def test_tampering_any_body_field_fails_signature(path, keys):
    cert = build(keys)
    data = cert.model_dump(mode="json")
    data["body"] = mutate_leaf(data["body"], path)
    tampered = Certificate.model_validate(data)
    assert tampered.body != cert.body
    r = verify_certificate(tampered, trusted_pubkey=keys.public_hex)
    assert not r.ok and "signature" in r.failed


def test_cert_paths_cover_every_body_field():
    from qattest.types import CertificateBody

    assert {p[0] for p in _cert_paths()} == set(CertificateBody.model_fields)


def test_list_edits_fail_signature(keys):
    cert = build(keys)
    for field, new in (
        ("limitations", []),  # dropping the limitations
        ("limitations", cert.body.limitations + ["extra"]),
        ("circuit_hashes", list(reversed(cert.body.circuit_hashes))),
        ("circuit_hashes", cert.body.circuit_hashes[:1]),
    ):
        t = cert.model_copy(update={"body": cert.body.model_copy(update={field: new})})
        assert verify_certificate(t).failed == ["signature"]


def _tr_paths():
    return list(leaf_paths(make_transcript().model_dump(mode="json")))


@pytest.mark.parametrize("path", _tr_paths(), ids=lambda p: ".".join(map(str, p)))
def test_tampering_any_transcript_field_fails_hash(path, cert, keys, fingerprint):
    tampered = Transcript.model_validate(mutate_leaf(make_transcript().model_dump(mode="json"), path))
    r = verify_certificate(cert, trusted_pubkey=keys.public_hex, transcript=tampered, fingerprint=fingerprint)
    assert not r.ok and "transcript_hash" in r.failed
    assert r.status("signature") == "pass" and r.status("fingerprint_hash") == "pass"


def test_transcript_specific_checks(cert, transcript):
    t = transcript.model_copy(update={"job_id": "job-other"})
    assert set(verify_certificate(cert, transcript=t).failed) == {"transcript_hash", "transcript_fields"}
    t = transcript.model_copy(update={"challenge_id": "ch-old"})
    assert "transcript_fields" in verify_certificate(cert, transcript=t).failed
    t = transcript.model_copy(deep=True)
    t.results.reverse()
    assert set(verify_certificate(cert, transcript=t).failed) == {"transcript_hash", "circuit_hashes"}
    # counts moved between outcomes without changing totals
    t = transcript.model_copy(deep=True)
    t.results[0].registers["att"] = {"000": 299, "001": 213}
    assert verify_certificate(cert, transcript=t).failed == ["transcript_hash"]


def test_fingerprint_checks(cert, keys, other_keys, fingerprint):
    other = sign_fingerprint(make_fingerprint("enr-0002"), keys)
    assert set(verify_certificate(cert, fingerprint=other).failed) == {"fingerprint_hash", "fingerprint_fields"}
    # same content, tampered then left with the old signature
    t = fingerprint.model_copy(update={"attestability_db": 99.0})
    assert set(verify_certificate(cert, fingerprint=t).failed) == {"fingerprint_hash", "fingerprint_signature"}
    # unsigned copy: hash still matches (hash excludes signature fields) but the signature check fails
    unsigned = fingerprint.model_copy(update={"signature": None, "signer_pubkey": None})
    assert verify_certificate(cert, fingerprint=unsigned).failed == ["fingerprint_signature"]
    # signed by someone else: fine unpinned, fails when pinned
    resigned = sign_fingerprint(fingerprint, other_keys)
    assert verify_certificate(cert, fingerprint=resigned).ok
    assert verify_certificate(cert, fingerprint=resigned, trusted_pubkey=keys.public_hex).failed == [
        "fingerprint_signature"
    ]


def test_verdict_consistency_check_on_signed_but_wrong_body(keys, cert):
    """A signer (or a bug) that marks weak evidence ACCEPT is caught without any extra input."""
    ev = make_evidence().model_copy(update={"min_db": 3.0, "identity_db": {"public": 3.0}})
    body = cert.body.model_copy(update={"evidence": ev})
    bad = Certificate(body=body, signer_pubkey=keys.public_hex, signature=keys.sign(canonical_bytes(body)))
    r = verify_certificate(bad, trusted_pubkey=keys.public_hex)
    assert r.failed == ["verdict_consistency"] and not r.ok


def test_recompute_mismatch_and_errors(cert, transcript, fingerprint):
    def lower(body, tr, fp):
        ev = make_evidence()
        ev.identity_db["population"] = 43.9
        ev.min_db = 43.9
        return ev

    r = verify_certificate(cert, transcript=transcript, fingerprint=fingerprint, recompute=lower)
    assert r.failed == ["recomputed_evidence"]
    assert "identity_db['population']" in r.checks[-1].detail

    def tiny(body, tr, fp):  # within tolerance
        ev = make_evidence()
        ev.identity_db["public"] += 1e-9
        return ev

    assert verify_certificate(cert, transcript=transcript, fingerprint=fingerprint, recompute=tiny).fully_verified is False
    assert verify_certificate(cert, transcript=transcript, fingerprint=fingerprint, recompute=tiny).ok

    def boom(body, tr, fp):
        raise RuntimeError("model exploded")

    r = verify_certificate(cert, transcript=transcript, fingerprint=fingerprint, recompute=boom)
    assert r.failed == ["recomputed_evidence"] and "model exploded" in r.checks[-1].detail

    for change in (
        {"gof_pvalue": 0.5}, {"n_statistics": 25}, {"binding_db": 3.0},
        {"per_family_db": {"ramsey": 30.5}}, {"per_family_db": {"ramsey": 31.0, "amplify": 13.5}},
        {"identity_db": {"public": 61.25, "population": 44.0}},
    ):
        fn = lambda b, t, f, change=change: make_evidence().model_copy(update=change)
        r = verify_certificate(cert, transcript=transcript, fingerprint=fingerprint, recompute=fn)
        assert r.failed == ["recomputed_evidence"], change


def test_recompute_not_called_on_wrong_inputs(cert, transcript, fingerprint):
    called = []

    def rec(body, tr, fp):
        called.append(1)
        return make_evidence()

    t = transcript.model_copy(update={"received_at": 1.0})
    r = verify_certificate(cert, transcript=t, fingerprint=fingerprint, recompute=rec)
    assert "recomputed_evidence" in r.failed and called == []
    with pytest.raises(ValueError):
        verify_certificate(cert, recompute=rec)
    with pytest.raises(ValueError):
        verify_certificate(cert, transcript=transcript, recompute=rec)


def test_certificate_json_roundtrip(cert, keys, transcript, fingerprint):
    again = Certificate.model_validate_json(cert.model_dump_json())
    assert again == cert
    assert verify_certificate(again, trusted_pubkey=keys.public_hex, transcript=transcript,
                              fingerprint=fingerprint).ok


finite = st.floats(allow_nan=False, allow_infinity=False, width=64)


@settings(max_examples=100, deadline=None)
@given(
    seed=st.binary(min_size=32, max_size=32),
    dbs=st.dictionaries(st.sampled_from(["ideal", "public", "population", "other:a"]), finite, min_size=1),
    gof=st.floats(0.0, 1.0),
    binding=st.none() | finite,
    now=st.floats(1e9, 3e9),
    lims=st.lists(st.text(max_size=20), max_size=3),
    factor=st.floats(1e-6, 1.0),
)
def test_random_certificates_roundtrip_and_detect_tamper(seed, dbs, gof, binding, now, lims, factor):
    kp = KeyPair.from_seed(seed)
    m = min(dbs.values())
    ev = Evidence(identity_db=dbs, min_db=m, binding_db=binding, gof_pvalue=gof, n_statistics=7)
    if m >= 30.0 and gof >= 1e-4:
        verdict = Verdict.ACCEPT
    elif m <= -20.0:
        verdict = Verdict.REJECT
    else:
        verdict = Verdict.INCONCLUSIVE
    fp = sign_fingerprint(make_fingerprint(), kp)
    tr = make_transcript()
    cert = build_certificate(make_challenge(), tr, fp, ev, verdict, kp,
                             provider="simulated", limitations=lims, now=now)
    again = Certificate.model_validate_json(cert.model_dump_json())
    assert canonical_bytes(again.body) == canonical_bytes(cert.body)
    assert verify_certificate(again, trusted_pubkey=kp.public_hex, transcript=tr, fingerprint=fp,
                              recompute=lambda b, t, f: ev).fully_verified
    # change one number by a relative amount well above the 12-digit canonical resolution
    shifted = again.body.model_copy(update={"issued_at": now * (1.0 + factor)})
    assert "signature" in verify_certificate(again.model_copy(update={"body": shifted})).failed


# --------------------------------------------------------------------------- non-finite numbers


def _nonfinite_certs(cert):
    """Certificates carrying NaN/inf, built the ways an untrusted file can produce them."""
    js = cert.model_dump_json()
    assert '"gof_pvalue":0.37' in js
    out = {"json:gof_pvalue=NaN": Certificate.model_validate_json(
        js.replace('"gof_pvalue":0.37', '"gof_pvalue":NaN'))}
    assert '"min_db":44.0' in js
    out["json:min_db=Infinity"] = Certificate.model_validate_json(
        js.replace('"min_db":44.0', '"min_db":Infinity'))
    for path, value in [
        (("evidence", "min_db"), float("nan")),
        (("evidence", "min_db"), float("-inf")),
        (("evidence", "gof_pvalue"), float("inf")),
        (("evidence", "binding_db"), float("nan")),
        (("evidence", "identity_db", "public"), float("nan")),
        (("evidence", "per_family_db", "ramsey"), float("inf")),
        (("issued_at",), float("inf")),
        (("enrollment_age_s",), float("nan")),
        (("accept_db",), float("nan")),
        (("reject_db",), float("-inf")),
    ]:
        data = cert.model_dump(mode="python")
        parent = data["body"]
        for k in path[:-1]:
            parent = parent[k]
        parent[path[-1]] = value
        out["py:" + ".".join(path) + "=" + repr(value)] = Certificate.model_validate(data)
    return out


def test_verify_reports_nonfinite_certificate_instead_of_raising(cert, keys, transcript, fingerprint):
    """Regression: NaN/inf in an untrusted certificate used to raise ValueError from canonical_bytes."""
    cases = _nonfinite_certs(cert)
    assert len(cases) == 12
    for name, bad in cases.items():
        for kwargs in (
            {},
            {"trusted_pubkey": keys.public_hex, "transcript": transcript, "fingerprint": fingerprint,
             "recompute": lambda b, t, f: make_evidence()},
        ):
            r = verify_certificate(bad, **kwargs)
            assert r.status("signature") == "fail", name
            assert "canonicalised" in r.checks[0].detail, name
            assert not r.ok and not r, name
            assert [c.name for c in r.checks] == ALL_CHECKS, name
            r.to_dict()
        # numbers the decision rule reads must also fail verdict_consistency
        decision_inputs = ("min_db", "gof_pvalue", "identity_db", "accept_db", "reject_db")
        if any(part in name for part in decision_inputs):
            assert r.status("verdict_consistency") == "fail", name
            assert "finite" in r.checks[2].detail, name


def test_nan_evidence_never_counts_as_consistent(cert, keys):
    """NaN compares False with everything; the decision-rule check must not read that as 'fine'."""
    for verdict in Verdict:
        for field in ("min_db", "gof_pvalue"):
            ev = make_evidence().model_copy(update={field: float("nan")})
            body = cert.body.model_copy(update={"evidence": ev, "verdict": verdict})
            bad = Certificate(body=body, signer_pubkey=keys.public_hex, signature="00" * 64)
            assert verify_certificate(bad).status("verdict_consistency") == "fail"


def test_build_rejects_nonfinite_inputs(keys):
    for update in ({"min_db": float("nan")}, {"gof_pvalue": float("inf")},
                   {"identity_db": {"public": float("nan")}}):
        with pytest.raises(ValueError, match="finite"):
            build(keys, evidence=make_evidence().model_copy(update=update))
    with pytest.raises(ValueError, match="finite"):
        build(keys, accept_db=float("nan"))
    with pytest.raises(ValueError):
        build(keys, now=float("inf"))


def test_verify_reports_nonfinite_transcript_and_fingerprint(cert, keys, transcript, fingerprint):
    tr = transcript.model_copy(update={"job_metadata": {"usage_s": float("nan")}})
    assert verify_certificate(cert, transcript=tr).failed == ["transcript_hash"]
    tr = transcript.model_copy(update={"job_metadata": {"when": object()}})
    assert verify_certificate(cert, transcript=tr).failed == ["transcript_hash"]
    fp = fingerprint.model_copy(update={"attestability_db": float("inf")})
    assert verify_certificate(cert, fingerprint=fp).failed == ["fingerprint_hash", "fingerprint_signature"]
