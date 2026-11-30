"""Ed25519 verifier key stored under QATTEST_HOME.

Conventions
-----------
* Home directory: constructor/function argument, else the `QATTEST_HOME` environment variable,
  else `~/.qattest`. Created with mode 0o700.
* Private key file `<home>/verifier_ed25519.key`: unencrypted PKCS8 PEM. It is created with
  `os.open(..., O_CREAT | O_EXCL, 0o600)`; the mode is set at creation and never by a later chmod.
  Loading refuses a key file that is a symlink or is accessible by group/other.
* Public keys and signatures are lowercase hex: 32-byte raw public key (64 hex chars),
  64-byte signature (128 hex chars).
* Key id: first 16 hex chars of SHA-256 over the raw public key bytes.

The key is not password protected. Anyone who can read the file as its owner can sign.
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import stat
from pathlib import Path
from typing import Union

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

HOME_ENV = "QATTEST_HOME"
KEY_FILENAME = "verifier_ed25519.key"
DIR_MODE = 0o700
FILE_MODE = 0o600

PathLike = Union[str, "os.PathLike[str]"]

_PUB_RE = re.compile(r"[0-9a-f]{64}")  # always used with fullmatch
_SIG_RE = re.compile(r"[0-9a-f]{128}")


class KeyError_(Exception):
    """Base class for key storage problems."""


class KeyNotFoundError(KeyError_):
    pass


class KeyPermissionError(KeyError_):
    pass


def resolve_home(home: PathLike | None = None) -> Path:
    """Return the qattest home directory path (not created)."""
    if home is not None:
        return Path(home).expanduser()
    env = os.environ.get(HOME_ENV)
    if env:
        return Path(env).expanduser()
    return Path.home() / ".qattest"


def ensure_dir(path: PathLike) -> Path:
    """Create `path` (and parents) if missing; the leaf gets mode 0o700. Existing dirs are untouched."""
    p = Path(path)
    os.makedirs(p, mode=DIR_MODE, exist_ok=True)
    return p


def key_path(home: PathLike | None = None) -> Path:
    return resolve_home(home) / KEY_FILENAME


def key_id(pubkey_hex: str) -> str:
    """Short identifier of a public key: first 16 hex chars of SHA-256(raw public key)."""
    return hashlib.sha256(bytes.fromhex(pubkey_hex)).hexdigest()[:16]


class KeyPair:
    """An Ed25519 signing key. Use `generate_keys`, `load_keys` or `load_or_create_keys`."""

    def __init__(self, private_key: Ed25519PrivateKey):
        self._sk = private_key
        self._pub_hex = private_key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        ).hex()

    @classmethod
    def generate(cls) -> KeyPair:
        """A fresh in-memory key (not written anywhere)."""
        return cls(Ed25519PrivateKey.generate())

    @classmethod
    def from_seed(cls, seed: bytes) -> KeyPair:
        """Key from a 32-byte Ed25519 seed (RFC 8032 secret key). For tests and deterministic vectors."""
        return cls(Ed25519PrivateKey.from_private_bytes(seed))

    @property
    def public_hex(self) -> str:
        return self._pub_hex

    @property
    def key_id(self) -> str:
        return key_id(self._pub_hex)

    def sign(self, data: bytes) -> str:
        """Ed25519 signature of `data` as 128 hex chars. Deterministic for a given key and message."""
        if not isinstance(data, (bytes, bytearray)):
            raise TypeError("sign() takes bytes")
        return self._sk.sign(bytes(data)).hex()

    def verify(self, data: bytes, sig_hex: str) -> bool:
        return verify(self._pub_hex, data, sig_hex)

    def _pem(self) -> bytes:
        return self._sk.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )

    def __repr__(self) -> str:  # never print key material
        return f"KeyPair(key_id={self.key_id})"


_P = 2**255 - 19
_D = (-121665 * pow(121666, -1, _P)) % _P
_SQRT_M1 = pow(2, (_P - 1) // 4, _P)


def _is_small_order(pub: bytes) -> bool:
    """True if the 32-byte Ed25519 point encoding has order 1, 2, 4 or 8 (or does not decode).

    Such keys are not produced by key generation, and a signature under one can be valid for every
    message. The check computes 8*P with affine twisted-Edwards doubling and compares with the
    identity (0, 1). The sign of x does not affect the order, so the sign bit is ignored; y is
    reduced mod p so non-canonical encodings of small-order points are caught too.
    """
    y = (int.from_bytes(pub, "little") & ((1 << 255) - 1)) % _P
    u, v = (y * y - 1) % _P, (_D * y * y + 1) % _P
    x2 = u * pow(v, -1, _P) % _P
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P:
        x = x * _SQRT_M1 % _P
    if (x * x - x2) % _P:
        return True  # not a curve point at all
    for _ in range(3):
        t = _D * x * x * y * y % _P
        x, y = (
            2 * x * y * pow(1 + t, -1, _P) % _P,
            (y * y + x * x) * pow(1 - t, -1, _P) % _P,
        )
    return x == 0 and y == 1


def verify(pubkey_hex: str, data: bytes, sig_hex: str) -> bool:
    """True iff `sig_hex` is an Ed25519 signature of `data` that verifies under `pubkey_hex`
    and `pubkey_hex` is not a small-order point.

    Small-order public keys (order 1, 2, 4, 8) are rejected because they admit signatures that
    verify for every message. Both hex strings must be in the one encoding this package writes:
    lowercase, no whitespace, exactly 64 and 128 characters. `bytes.fromhex` alone would also accept
    upper case and embedded whitespace, which would let a signed object be re-encoded without
    failing verification. Malformed input (bad hex, wrong lengths, wrong types) returns False;
    this never raises. Acceptance of other edge cases (non-canonical encodings, mixed-order keys)
    follows the `cryptography`/OpenSSL implementation.
    """
    try:
        if not isinstance(pubkey_hex, str) or not isinstance(sig_hex, str):
            return False
        if not _PUB_RE.fullmatch(pubkey_hex) or not _SIG_RE.fullmatch(sig_hex):
            return False
        pub = bytes.fromhex(pubkey_hex)
        sig = bytes.fromhex(sig_hex)
        if _is_small_order(pub):
            return False
        Ed25519PublicKey.from_public_bytes(pub).verify(sig, bytes(data))
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False


def generate_keys(home: PathLike | None = None) -> KeyPair:
    """Create a new key under `home`. Raises FileExistsError if a key file is already there."""
    d = ensure_dir(resolve_home(home))
    final = d / KEY_FILENAME
    kp = KeyPair.generate()
    # Write a private temp file, then hard-link it to the final name. link() fails if the name
    # exists, so two racing processes cannot both install a key and nobody reads a partial file.
    tmp = d / f".{KEY_FILENAME}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), FILE_MODE)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(kp._pem())
            f.flush()
            os.fsync(f.fileno())
        os.link(tmp, final)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
    return kp


def load_keys(home: PathLike | None = None) -> KeyPair:
    """Load the key under `home`.

    Raises KeyNotFoundError if absent, KeyPermissionError if the file is a symlink, not a regular
    file, or has any group/other permission bit set.
    """
    path = key_path(home)
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        raise KeyNotFoundError(f"no verifier key at {path}") from None
    except OSError as e:  # ELOOP when the path is a symlink
        raise KeyPermissionError(f"cannot open key file {path}: {e.strerror}") from None
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise KeyPermissionError(f"key file {path} is not a regular file")
        if st.st_mode & 0o077:
            raise KeyPermissionError(
                f"key file {path} has mode {stat.S_IMODE(st.st_mode):04o}; expected 0600"
            )
        data = f.read()
    try:
        sk = serialization.load_pem_private_key(data, password=None)
    except (ValueError, TypeError) as e:
        raise KeyError_(f"key file {path} is not a valid PEM private key") from e
    if not isinstance(sk, Ed25519PrivateKey):
        raise KeyError_(f"key file {path} does not hold an Ed25519 key")
    return KeyPair(sk)


def load_or_create_keys(home: PathLike | None = None) -> KeyPair:
    """Load the key under `home`, creating it on first use."""
    try:
        return load_keys(home)
    except KeyNotFoundError:
        pass
    try:
        return generate_keys(home)
    except FileExistsError:  # another process created it in between
        return load_keys(home)
