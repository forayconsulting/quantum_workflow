"""keys.py: storage modes, load/create, sign/verify, key id."""
from __future__ import annotations

import os
import stat

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from qattest import keys as K
from qattest.keys import KeyPair

# RFC 8032 section 7.1, test 1 (empty message)
RFC_SEED = "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60"
RFC_PUB = "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"
RFC_SIG = (
    "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46b"
    "d25bf5f0595bbe24655141438e7a100b"
)


def mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def test_rfc8032_vector():
    kp = KeyPair.from_seed(bytes.fromhex(RFC_SEED))
    assert kp.public_hex == RFC_PUB
    assert kp.sign(b"") == RFC_SIG
    assert K.verify(RFC_PUB, b"", RFC_SIG)
    assert not K.verify(RFC_PUB, b"\x00", RFC_SIG)
    assert kp.key_id == K.key_id(RFC_PUB) == "21fe31dfa154a261"


def test_create_sets_modes(tmp_path):
    home = tmp_path / "qhome"
    old = os.umask(0)  # a permissive umask must not widen the modes
    try:
        kp = K.generate_keys(home)
    finally:
        os.umask(old)
    assert mode(home) == 0o700
    assert mode(home / K.KEY_FILENAME) == 0o600
    assert [p.name for p in home.iterdir()] == [K.KEY_FILENAME]  # temp file removed
    assert K.load_keys(home).public_hex == kp.public_hex


def test_generate_refuses_to_overwrite(tmp_path):
    kp = K.generate_keys(tmp_path)
    with pytest.raises(FileExistsError):
        K.generate_keys(tmp_path)
    assert K.load_keys(tmp_path).public_hex == kp.public_hex


def test_load_or_create_is_stable(tmp_path):
    a = K.load_or_create_keys(tmp_path / "h")
    b = K.load_or_create_keys(tmp_path / "h")
    assert a.public_hex == b.public_hex
    msg = b"hello"
    assert K.verify(b.public_hex, msg, a.sign(msg))


def test_missing_key(tmp_path):
    with pytest.raises(K.KeyNotFoundError):
        K.load_keys(tmp_path)


@pytest.mark.parametrize("bad_mode", [0o640, 0o604, 0o644, 0o660])
def test_load_rejects_loose_permissions(tmp_path, bad_mode):
    K.generate_keys(tmp_path)
    os.chmod(tmp_path / K.KEY_FILENAME, bad_mode)
    with pytest.raises(K.KeyPermissionError):
        K.load_keys(tmp_path)


def test_load_rejects_symlink(tmp_path):
    real = tmp_path / "real"
    K.generate_keys(real)
    link_home = tmp_path / "link"
    link_home.mkdir()
    os.symlink(real / K.KEY_FILENAME, link_home / K.KEY_FILENAME)
    with pytest.raises(K.KeyPermissionError):
        K.load_keys(link_home)


def test_load_rejects_garbage(tmp_path):
    fd = os.open(tmp_path / K.KEY_FILENAME, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.write(fd, b"not a key")
    os.close(fd)
    with pytest.raises(K.KeyError_):
        K.load_keys(tmp_path)


def test_home_resolution(tmp_path, monkeypatch):
    monkeypatch.setenv(K.HOME_ENV, str(tmp_path / "from_env"))
    assert K.resolve_home() == tmp_path / "from_env"
    assert K.resolve_home(tmp_path / "arg") == tmp_path / "arg"  # argument wins over env
    monkeypatch.delenv(K.HOME_ENV)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert K.resolve_home() == tmp_path / ".qattest"
    kp = K.load_or_create_keys()
    assert (tmp_path / ".qattest" / K.KEY_FILENAME).exists()
    assert K.load_keys().public_hex == kp.public_hex


def test_verify_never_raises_on_malformed_input():
    kp = KeyPair.from_seed(bytes(32))
    sig = kp.sign(b"m")
    assert K.verify(kp.public_hex, b"m", sig)
    assert not K.verify(kp.public_hex, b"m", "zz")
    assert not K.verify(kp.public_hex, b"m", sig[:-2])
    assert not K.verify("abcd", b"m", sig)
    assert not K.verify("nothex", b"m", sig)
    assert not K.verify(None, b"m", sig)  # type: ignore[arg-type]
    assert not K.verify(kp.public_hex, b"m", None)  # type: ignore[arg-type]
    assert not K.verify(KeyPair.from_seed(bytes([1]) * 32).public_hex, b"m", sig)


def test_sign_requires_bytes_and_repr_hides_key():
    kp = KeyPair.from_seed(bytes(32))
    with pytest.raises(TypeError):
        kp.sign("text")  # type: ignore[arg-type]
    assert repr(kp) == f"KeyPair(key_id={kp.key_id})"


@settings(max_examples=60, deadline=None)
@given(seed=st.binary(min_size=32, max_size=32), msg=st.binary(max_size=200), flip=st.integers(0, 10_000))
def test_sign_verify_roundtrip(seed, msg, flip):
    kp = KeyPair.from_seed(seed)
    sig = kp.sign(msg)
    assert len(sig) == 128 and len(kp.public_hex) == 64
    assert K.verify(kp.public_hex, msg, sig)
    # flipping one bit of the message or of the signature breaks it
    if msg:
        i = flip % (len(msg) * 8)
        bad = bytearray(msg)
        bad[i // 8] ^= 1 << (i % 8)
        assert not K.verify(kp.public_hex, bytes(bad), sig)
    j = flip % 512
    raw = bytearray(bytes.fromhex(sig))
    raw[j // 8] ^= 1 << (j % 8)
    assert not K.verify(kp.public_hex, msg, raw.hex())


# The eight small-order points of edwards25519 (canonical encodings) plus two non-canonical ones.
SMALL_ORDER = [
    "0100000000000000000000000000000000000000000000000000000000000000",  # identity, order 1
    "ecffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f",  # order 2
    "0000000000000000000000000000000000000000000000000000000000000000",  # order 4
    "0000000000000000000000000000000000000000000000000000000000000080",  # order 4
    "26e8958fc2b227b045c3f489f2ef98f0d5dfac05d3c63339b13802886d53fc05",  # order 8
    "26e8958fc2b227b045c3f489f2ef98f0d5dfac05d3c63339b13802886d53fc85",  # order 8
    "c7176a703d4dd84fba3c0b760d10670f2a2053fa2c39ccc64ec7fd7792ac037a",  # order 8
    "c7176a703d4dd84fba3c0b760d10670f2a2053fa2c39ccc64ec7fd7792ac03fa",  # order 8
    "0100000000000000000000000000000000000000000000000000000000000080",  # identity, sign bit set
    "eeffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f",  # y = p + 1 (identity)
]


def test_small_order_public_keys_are_rejected():
    """Regression: the identity key with signature R=identity, S=0 verified for every message."""
    for pub in SMALL_ORDER:
        assert K._is_small_order(bytes.fromhex(pub)), pub
    ident = SMALL_ORDER[0]
    forged = ident + "00" * 32
    for msg in (b"anything", b"something else", b""):
        assert K.verify(ident, msg, forged) is False
    for pub in SMALL_ORDER:
        assert K.verify(pub, b"m", pub + "00" * 32) is False


@settings(max_examples=40, deadline=None)
@given(seed=st.binary(min_size=32, max_size=32))
def test_generated_keys_are_not_small_order(seed):
    kp = KeyPair.from_seed(seed)
    assert not K._is_small_order(bytes.fromhex(kp.public_hex))
    assert K.verify(kp.public_hex, b"m", kp.sign(b"m"))
