"""Golden vectors for canonical bytes of the objects that get signed, and JSON round-trips."""
from __future__ import annotations

import math

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from trust_helpers import make_evidence, make_fingerprint, make_transcript

from qattest.canonical import canonical_bytes, object_hash
from qattest.certificate import (
    fingerprint_body_bytes,
    fingerprint_hash,
    sign_fingerprint,
    transcript_hash,
)
from qattest.keys import KeyPair
from qattest.types import Evidence, Fingerprint, Stability, Transcript, Verdict


def test_literal_vectors():
    assert canonical_bytes({"b": 1.5, "a": [True, None, 2, "s"]}) == b'{"a":[true,null,2,"s"],"b":"f:1.5"}'
    assert canonical_bytes((1, 2.0)) == b'[1,"f:2"]'
    assert canonical_bytes({"x": b"\x00\xff"}) == b'{"x":"b:00ff"}'
    assert canonical_bytes(0.1 + 0.2) == b'"f:0.3"'  # 12 significant digits
    assert canonical_bytes(-0.0) == b'"f:-0"'
    assert canonical_bytes(1e-7) == b'"f:1e-07"'
    assert canonical_bytes("é") == b'"\\u00e9"'
    assert canonical_bytes(Verdict.ACCEPT) == b'"ACCEPT"'
    assert canonical_bytes(Stability.CALIBRATION) == b'"calibration_epoch"'
    assert object_hash({}) == "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"


def test_ints_and_floats_are_distinct():
    assert canonical_bytes(1) != canonical_bytes(1.0)
    assert canonical_bytes(True) != canonical_bytes(1)


def test_non_finite_rejected():
    for bad in (math.nan, math.inf, -math.inf):
        with pytest.raises(ValueError):
            canonical_bytes({"x": bad})


def test_evidence_golden():
    assert canonical_bytes(make_evidence()) == (
        b'{"binding_db":null,"gof_pvalue":"f:0.37","identity_db":{"ideal":"f:412.5",'
        b'"other:enr-0002":"f:58.125","population":"f:44","public":"f:61.25"},"min_db":"f:44",'
        b'"n_statistics":24,"per_family_db":{"amplify":"f:13.5","ramsey":"f:30.5"}}'
    )


def test_fingerprint_and_transcript_golden_hashes():
    # Recorded from this implementation; a change here means every stored signature breaks.
    fp = make_fingerprint()
    assert fingerprint_hash(fp) == GOLDEN_FP
    assert transcript_hash(make_transcript()) == GOLDEN_TR
    body = fingerprint_body_bytes(fp)
    assert b'"signature"' not in body and b'"signer_pubkey"' not in body
    assert body.startswith(b'{"attestability_db":"f:85.5","backend":"sim:fake_torino#1",')
    assert b'"edges":[[0,1],[1,2]]' in body and b'"zz":["f:50000","f:900000000"]' in body


def test_fingerprint_hash_ignores_signature_fields():
    fp = make_fingerprint()
    s1 = sign_fingerprint(fp, KeyPair.from_seed(bytes(32)))
    s2 = sign_fingerprint(fp, KeyPair.from_seed(bytes([7]) * 32))
    assert s1.signature != s2.signature
    assert fingerprint_hash(fp) == fingerprint_hash(s1) == fingerprint_hash(s2)


def test_known_limit_float_resolution_and_string_collision():
    """Documented limits of the frozen canonical form, pinned so a change is noticed.

    Floats keep 12 significant digits, so a relative change of 1e-14 is invisible to hashes and
    signatures; and a string that looks like an encoded float collides with that float.
    """
    assert canonical_bytes(44.0) == canonical_bytes(44.0 * (1 + 1e-14))
    assert canonical_bytes(44.0) != canonical_bytes(44.0 * (1 + 1e-10))
    assert canonical_bytes("f:1.5") == canonical_bytes(1.5)


GOLDEN_FP = "ffb778994bc48e688bbcd01f96b72efdd5eccac175fd68e24dc8f18a3078e8e0"
GOLDEN_TR = "52d766aacf1365bda2fb7be3247d953220fa81a4f990360f49bc42b9949c0525"

finite = st.floats(allow_nan=False, allow_infinity=False, width=64)
names = st.text(alphabet="abcdefgh:0123456789-", min_size=1, max_size=8)


@st.composite
def evidences(draw):
    ident = draw(st.dictionaries(names, finite, max_size=4))
    return Evidence(
        identity_db=ident,
        min_db=draw(finite),
        binding_db=draw(st.none() | finite),
        gof_pvalue=draw(st.floats(0.0, 1.0)),
        n_statistics=draw(st.integers(0, 10**6)),
        per_family_db=draw(st.dictionaries(names, finite, max_size=3)),
    )


@settings(max_examples=150, deadline=None)
@given(ev=evidences())
def test_evidence_json_roundtrip_preserves_canonical_bytes(ev):
    again = Evidence.model_validate_json(ev.model_dump_json())
    assert canonical_bytes(again) == canonical_bytes(ev)
    again2 = Evidence.model_validate(ev.model_dump(mode="json"))
    assert canonical_bytes(again2) == canonical_bytes(ev)


@settings(max_examples=60, deadline=None)
@given(
    counts=st.lists(st.dictionaries(st.text("01", min_size=1, max_size=5), st.integers(0, 4096), max_size=5),
                    min_size=1, max_size=3),
    meta=st.dictionaries(names, st.one_of(finite, st.integers(-10, 10), st.text(max_size=5), st.booleans()),
                         max_size=3),
    t=finite,
)
def test_transcript_json_roundtrip_preserves_hash(counts, meta, t):
    tr = make_transcript().model_copy(update={"received_at": t, "job_metadata": meta})
    tr.results[0].registers = {f"r{i}": c for i, c in enumerate(counts)}
    again = Transcript.model_validate_json(tr.model_dump_json())
    assert transcript_hash(again) == transcript_hash(tr)


@settings(max_examples=60, deadline=None)
@given(
    seed=st.binary(min_size=32, max_size=32),
    mean=finite, var=st.floats(0, 1e12), att=finite,
    pop=st.dictionaries(st.sampled_from(["zz", "delta", "eps", "roc"]), st.tuples(finite, st.floats(0, 1e12))),
    exposure=st.dictionaries(names, st.integers(0, 1000), max_size=3),
)
def test_signed_fingerprint_survives_json_roundtrip(seed, mean, var, att, pop, exposure):
    from qattest.certificate import verify_fingerprint

    fp = make_fingerprint().model_copy(update={"attestability_db": att, "population": pop, "exposure": exposure})
    fp.params[0].mean, fp.params[0].var = mean, var
    kp = KeyPair.from_seed(seed)
    signed = sign_fingerprint(fp, kp)
    again = Fingerprint.model_validate_json(signed.model_dump_json())
    assert verify_fingerprint(again, trusted_pubkey=kp.public_hex)
    assert fingerprint_hash(again) == fingerprint_hash(fp)
