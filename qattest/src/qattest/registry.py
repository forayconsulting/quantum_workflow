"""On-disk verifier state under QATTEST_HOME.

Layout (directories 0o700, files 0o600, modes set at creation):

    <home>/fingerprints/<enrollment_id>.json   signed Fingerprint
    <home>/challenges/<challenge_id>.json      issued Challenge
    <home>/challenges/<challenge_id>.used      single-use marker, created with O_EXCL
    <home>/exposure/<enrollment_id>.json       {hidden param name: times probed}
    <home>/attempts.jsonl                      append-only hash-chained log
    <home>/.lock                               advisory lock (fcntl.flock) for read-modify-write

Attempt log entry (one JSON object per line):

    {"seq": int, "ts": unix seconds, "prev": hash of previous entry (64 zeros for the first),
     "record": caller's JSON object, "hash": sha256(canonical_bytes({seq, ts, prev, record}))}

Limits, stated plainly: the chain detects edits, insertions, deletions and reordering of entries,
but not removal of entries from the END (keep `log_head()` elsewhere and pass it to `verify_log`
to detect that), and not a full rewrite by someone who can write the file. Stored challenges and
exposure counters are not signed. Locking is POSIX advisory locking; this module is POSIX only.
Times are unix seconds.
"""
from __future__ import annotations

import fcntl
import json
import math
import operator
import os
import re
import secrets
import time
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError

from .canonical import canonical_bytes, sha256_hex
from .certificate import verify_fingerprint
from .keys import (
    FILE_MODE,
    KeyError_,
    KeyNotFoundError,
    PathLike,
    ensure_dir,
    load_keys,
    resolve_home,
)
from .types import HIDDEN_KINDS, Challenge, Fingerprint, pkind

CLOCK_SKEW_S = 300.0  # a `now` this far before a challenge's issued_at is still accepted by mark_used
GENESIS_HASH = "0" * 64
_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")  # always used with fullmatch
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_INDEX = r"(?:0|[1-9][0-9]*)"
_HIDDEN_NAME_RE = re.compile(rf"(?:(?P<pair>zz|roc):(?P<a>{_INDEX})-(?P<b>{_INDEX})|(?:delta|eps):{_INDEX})")
_HASH_RE = re.compile(r"[0-9a-f]{64}")


class RegistryError(Exception):
    """Base class for registry failures."""


class NotFoundError(RegistryError):
    pass


class IntegrityError(RegistryError):
    """Stored data failed a signature, hash or consistency check."""


class ChallengeError(RegistryError):
    pass


class ChallengeReplayError(ChallengeError):
    pass


class ChallengeExpiredError(ChallengeError):
    pass


@dataclass(frozen=True)
class LogVerification:
    """Result of `Registry.verify_log`. `bad_line` is 1-based; None when the chain is intact."""

    ok: bool
    entries: int  # number of entries that verified before any failure
    head: str  # hash of the last verified entry (GENESIS_HASH for an empty log)
    bad_line: int | None = None
    reason: str = ""

    def __bool__(self) -> bool:
        return self.ok


def _check_id(value: str, what: str) -> str:
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise ValueError(f"{what} {value!r} is not usable as a file name (allowed: A-Z a-z 0-9 . _ -)")
    return value


def _hidden_name_ok(name: str) -> bool:
    """True if `name` is a hidden parameter name exactly as `types.pname` writes it."""
    m = _HIDDEN_NAME_RE.fullmatch(name)
    if not m:
        return False
    return m.group("pair") is None or int(m.group("a")) < int(m.group("b"))


def _read_bytes(path: Path, what: str) -> bytes:
    """File content; NotFoundError if absent, IntegrityError if it cannot be read as a file."""
    try:
        return path.read_bytes()
    except FileNotFoundError:
        raise NotFoundError(f"no {what}") from None
    except OSError as e:  # a directory under that name, unreadable file, ...
        raise IntegrityError(f"{what}: {path.name} cannot be read ({e.strerror})") from None


def _jsonable(obj: Any) -> Any:
    """Convert a record to plain JSON data; rejects NaN/inf and unsupported types."""
    if isinstance(obj, BaseModel):
        obj = obj.model_dump(mode="json")
    return json.loads(json.dumps(obj, allow_nan=False, default=_json_default))


def _json_default(o: Any) -> Any:
    if isinstance(o, BaseModel):
        return o.model_dump(mode="json")
    if hasattr(o, "value") and o.__class__.__module__ != "builtins":  # Enum
        return o.value
    if hasattr(o, "item"):  # numpy scalar
        return o.item()
    raise TypeError(f"attempt-log records must be JSON data, got {type(o)!r}")


def _entry_hash(seq: int, ts: float, prev: str, record: Any) -> str:
    return sha256_hex(canonical_bytes({"seq": seq, "ts": ts, "prev": prev, "record": record}))


class Registry:
    """Fingerprints, challenges, exposure counters and the attempt log of one qattest home."""

    def __init__(self, home: PathLike | None = None):
        self.home: Path = ensure_dir(resolve_home(home))
        self._fp_dir = ensure_dir(self.home / "fingerprints")
        self._ch_dir = ensure_dir(self.home / "challenges")
        self._ex_dir = ensure_dir(self.home / "exposure")
        self.log_path = self.home / "attempts.jsonl"

    # ------------------------------------------------------------------ file helpers

    @contextmanager
    def _lock(self) -> Iterator[None]:
        fd = os.open(self.home / ".lock", os.O_RDWR | os.O_CREAT | _NOFOLLOW, FILE_MODE)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)  # closing releases the flock

    @staticmethod
    def _write_new(path: Path, data: bytes) -> None:
        """Create `path` with mode 0o600; FileExistsError if it exists. Readers never see a partial file."""
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, FILE_MODE)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.link(tmp, path)
        finally:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass

    @staticmethod
    def _write_replace(path: Path, data: bytes) -> None:
        """Atomically create or replace `path` (mode 0o600)."""
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, FILE_MODE)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
            raise

    @staticmethod
    def _ids(directory: Path, suffix: str = ".json") -> list[str]:
        out = []
        for name in os.listdir(directory):
            if name.endswith(suffix) and _ID_RE.fullmatch(name[: -len(suffix)]):
                out.append(name[: -len(suffix)])
        return sorted(out)

    # ------------------------------------------------------------------ fingerprints

    def home_pubkey(self) -> str | None:
        """Hex public key of this home's verifier key, or None if no key has been created.

        Raises RegistryError if a key file exists but cannot be used (wrong permissions, symlink,
        not an Ed25519 key). That is not treated as "no key": doing so would silently drop the
        signer pin of `load_fingerprint`.
        """
        try:
            return load_keys(self.home).public_hex
        except KeyNotFoundError:
            return None
        except KeyError_ as e:
            raise RegistryError(f"the verifier key of this home cannot be used: {e}") from e

    def save_fingerprint(
        self, fp: Fingerprint, *, overwrite: bool = False, trusted_pubkey: str | None = None
    ) -> Path:
        """Store a signed fingerprint. Raises IntegrityError if it is unsigned, the signature is
        bad, or the signer is not the pinned key.

        Signer pinning is the same as in `load_fingerprint`: `trusted_pubkey` if given; otherwise
        this home's own verifier key if one exists; otherwise any valid signature. This keeps
        `save_fingerprint` from storing (or, with `overwrite=True`, replacing a good enrollment
        with) a fingerprint that the default `load_fingerprint` would then reject.
        An existing enrollment id is not replaced unless `overwrite=True` (FileExistsError otherwise).
        """
        _check_id(fp.enrollment_id, "enrollment_id")
        pin = trusted_pubkey if trusted_pubkey is not None else self.home_pubkey()
        try:
            ok = verify_fingerprint(fp, trusted_pubkey=pin)
        except ValueError as e:  # non-finite number or a field that does not validate
            raise IntegrityError(f"fingerprint cannot be canonicalised: {type(e).__name__}") from e
        if not ok:
            if pin is not None and verify_fingerprint(fp):
                raise IntegrityError("fingerprint is not signed by the pinned key (this home's key or trusted_pubkey)")
            raise IntegrityError("fingerprint is unsigned or its signature is invalid")
        path = self._fp_dir / f"{fp.enrollment_id}.json"
        data = fp.model_dump_json(indent=1).encode()
        if overwrite:
            self._write_replace(path, data)
        else:
            self._write_new(path, data)
        return path

    def load_fingerprint(self, enrollment_id: str, *, trusted_pubkey: str | None = None) -> Fingerprint:
        """Load a fingerprint and verify its signature.

        Signer pinning: `trusted_pubkey` if given; otherwise this home's own verifier key if one
        exists; otherwise (no key in this home) any valid self-consistent signature is accepted.
        Raises NotFoundError, or IntegrityError on a bad file, id mismatch or failed signature,
        or RegistryError if this home's key file exists but cannot be used.
        """
        _check_id(enrollment_id, "enrollment_id")
        path = self._fp_dir / f"{enrollment_id}.json"
        raw = _read_bytes(path, f"fingerprint {enrollment_id!r}")
        try:
            fp = Fingerprint.model_validate_json(raw)
        except ValidationError as e:
            raise IntegrityError(f"fingerprint file {path.name} is not a valid Fingerprint") from e
        if fp.enrollment_id != enrollment_id:
            raise IntegrityError(f"fingerprint file {path.name} holds enrollment {fp.enrollment_id!r}")
        pin = trusted_pubkey if trusted_pubkey is not None else self.home_pubkey()
        try:
            ok = verify_fingerprint(fp, trusted_pubkey=pin)
        except ValueError:  # non-finite number in the file
            ok = False
        if not ok:
            raise IntegrityError(f"fingerprint {enrollment_id!r} failed signature verification")
        return fp

    def list_fingerprints(self, backend: str | None = None) -> list[str]:
        """Sorted enrollment ids. Without `backend`, every id that has a file, unverified.

        With `backend`, only fingerprints of that backend that load and verify (pinned to this
        home's key when it has one); files that fail are left out, so this list can be shorter
        than the unfiltered one. Raises RegistryError if the home's key file cannot be used.
        """
        ids = self._ids(self._fp_dir)
        if backend is None:
            return ids
        pin = self.home_pubkey()
        out = []
        for i in ids:
            try:
                if self.load_fingerprint(i, trusted_pubkey=pin).backend == backend:
                    out.append(i)
            except IntegrityError:
                continue
        return out

    # ------------------------------------------------------------------ challenges

    def save_challenge(self, challenge: Challenge) -> Path:
        """Record an issued challenge. A challenge id can be saved only once (FileExistsError)."""
        _check_id(challenge.challenge_id, "challenge_id")
        path = self._ch_dir / f"{challenge.challenge_id}.json"
        self._write_new(path, challenge.model_dump_json(indent=1).encode())
        return path

    def load_challenge(self, challenge_id: str) -> Challenge:
        _check_id(challenge_id, "challenge_id")
        path = self._ch_dir / f"{challenge_id}.json"
        raw = _read_bytes(path, f"challenge {challenge_id!r}")
        try:
            ch = Challenge.model_validate_json(raw)
        except ValidationError as e:
            raise IntegrityError(f"challenge file {path.name} is not a valid Challenge") from e
        if ch.challenge_id != challenge_id:
            raise IntegrityError(f"challenge file {path.name} holds challenge {ch.challenge_id!r}")
        return ch

    def list_challenges(self) -> list[str]:
        return self._ids(self._ch_dir)

    def is_used(self, challenge_id: str) -> bool:
        _check_id(challenge_id, "challenge_id")
        return (self._ch_dir / f"{challenge_id}.used").exists()

    def mark_used(self, challenge_id: str, *, now: float | None = None) -> Challenge:
        """Consume a challenge and return it. `now` is unix seconds (default: time.time()).

        Raises NotFoundError (never issued here), ChallengeReplayError (already used; reported
        even if it has also expired) or ChallengeExpiredError (now > expires_at, or the stored
        expires_at is not a number; the challenge is not consumed). ValueError if `now` is NaN or
        infinite. The marker is created with O_EXCL, so of several concurrent callers exactly
        one succeeds. A `now` more than CLOCK_SKEW_S before the challenge's `issued_at` raises
        ValueError (a certificate dated before its challenge existed); nothing is consumed.
        """
        ch = self.load_challenge(challenge_id)
        t = time.time() if now is None else float(now)
        if not math.isfinite(t):
            raise ValueError(f"now must be a finite unix time, got {now!r}")
        marker = self._ch_dir / f"{challenge_id}.used"
        if marker.exists():
            raise ChallengeReplayError(f"challenge {challenge_id!r} was already used")
        # Written as "not <=" so that a NaN on either side counts as expired.
        if not (t <= ch.expires_at):
            raise ChallengeExpiredError(
                f"challenge {challenge_id!r} expired {t - ch.expires_at:.0f} s ago"
            )
        if t < ch.issued_at - CLOCK_SKEW_S:
            raise ValueError(
                f"now ({t:.0f}) is {ch.issued_at - t:.0f} s before challenge {challenge_id!r} was issued; nothing was consumed"
            )
        try:
            fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, FILE_MODE)
        except FileExistsError:
            raise ChallengeReplayError(f"challenge {challenge_id!r} was already used") from None
        with os.fdopen(fd, "w") as f:
            json.dump({"used_at": t}, f)
        return ch

    # ------------------------------------------------------------------ exposure counters

    def exposure(self, enrollment_id: str) -> dict[str, int]:
        """Times each hidden parameter of an enrollment has been probed since enrollment.

        Raises IntegrityError if the file is not a JSON object of non-negative integers. The file
        is not signed, so an edit that keeps that shape is not detected.
        """
        _check_id(enrollment_id, "enrollment_id")
        try:
            raw = _read_bytes(self._ex_dir / f"{enrollment_id}.json", f"exposure file for {enrollment_id!r}")
        except NotFoundError:
            return {}
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError) as e:
            raise IntegrityError(f"exposure file for {enrollment_id!r} is corrupt") from e
        if not isinstance(data, dict) or any(type(v) is not int or v < 0 for v in data.values()):
            raise IntegrityError(f"exposure file for {enrollment_id!r} is corrupt")
        return dict(data)

    def add_exposure(
        self, enrollment_id: str, params: Iterable[str] | Mapping[str, int]
    ) -> dict[str, int]:
        """Add probe counts and return the updated counters.

        `params` is an iterable of parameter names (each occurrence counts 1) or a mapping
        name -> non-negative integer count. Only hidden kinds (zz, delta, eps, roc) are counted;
        names of other kinds are ignored, since public values are assumed known to an attacker
        anyway. A name of a hidden kind must be written as `types.pname` writes it ("zz:0-1" with
        a < b, "delta:3"); anything else of a hidden kind ("zz", "zz:1-0", "delta:x") raises
        ValueError, as does a count that is negative or not an integer. Nothing is stored when
        ValueError is raised.
        """
        _check_id(enrollment_id, "enrollment_id")
        if isinstance(params, str):
            raise ValueError("params must be an iterable of names or a mapping, not a single string")
        if isinstance(params, Mapping):
            items = []
            for k, v in params.items():
                try:
                    if isinstance(v, bool):
                        raise TypeError
                    items.append((str(k), operator.index(v)))
                except TypeError:
                    raise ValueError(f"exposure increment for {k!r} is not an integer: {v!r}") from None
        else:
            items = [(str(k), 1) for k in params]
        for name, n in items:
            if n < 0:
                raise ValueError(f"negative exposure increment for {name!r}")
            if pkind(name) in HIDDEN_KINDS and not _hidden_name_ok(name):
                raise ValueError(f"malformed hidden parameter name {name!r}")
        with self._lock():
            cur = self.exposure(enrollment_id)
            for name, n in items:
                if pkind(name) in HIDDEN_KINDS and n:
                    cur[name] = cur.get(name, 0) + n
            data = json.dumps(dict(sorted(cur.items())), indent=1).encode()
            self._write_replace(self._ex_dir / f"{enrollment_id}.json", data)
        return cur

    # ------------------------------------------------------------------ attempt log

    def _read_log_lines(self) -> list[bytes]:
        try:
            with open(self.log_path, "rb") as f:
                return f.read().split(b"\n")
        except FileNotFoundError:
            return [b""]

    def _verify_lines(self, lines: list[bytes]) -> LogVerification:
        # `lines` is the file split on "\n": a well-formed file ends with one empty element.
        return self._scan(lines[:-1], bad_tail=lines[-1] != b"")

    def _scan(self, lines: list[bytes], bad_tail: bool) -> LogVerification:
        prev = GENESIS_HASH
        n = 0
        for i, line in enumerate(lines, start=1):
            reason, h = self._check_entry(line, n, prev)
            if reason:
                return LogVerification(False, n, prev, i, reason)
            prev = h
            n += 1
        if bad_tail:
            return LogVerification(False, n, prev, len(lines) + 1, "last line is not newline-terminated")
        return LogVerification(True, n, prev)

    @staticmethod
    def _check_entry(line: bytes, seq: int, prev: str) -> tuple[str, str]:
        """Return (reason, hash): reason is empty when the line is the valid entry number `seq`."""
        try:
            e = json.loads(line)
        except ValueError:
            return "line is not JSON", ""
        except RecursionError:
            return "line is nested too deeply", ""
        if not isinstance(e, dict) or set(e) != {"seq", "ts", "prev", "record", "hash"}:
            return "entry has wrong fields", ""
        if type(e["ts"]) not in (int, float):
            return "ts is not a number", ""
        if type(e["seq"]) is not int or e["seq"] != seq:
            return f"expected seq {seq}, found {e['seq']!r}", ""
        if e["prev"] != prev:
            return "prev hash does not match the previous entry", ""
        try:
            h = _entry_hash(e["seq"], e["ts"], e["prev"], e["record"])
        except (ValueError, TypeError, RecursionError):
            return "entry cannot be canonicalised", ""
        if e["hash"] != h:
            return "entry hash does not match its content", ""
        return "", h

    def append_attempt(self, record: Mapping[str, Any], *, now: float | None = None) -> dict:
        """Append one entry and return it (with seq, ts, prev, hash).

        `record` must be JSON data (pydantic models, enums and numpy scalars are converted; NaN/inf
        are rejected). Refuses to append (IntegrityError) if the existing log does not verify, so a
        broken chain is never silently extended.
        """
        rec = _jsonable(record)
        ts = time.time() if now is None else float(now)
        with self._lock():
            state = self._verify_lines(self._read_log_lines())
            if not state.ok:
                raise IntegrityError(
                    f"attempt log is corrupt at line {state.bad_line}: {state.reason}; not appending"
                )
            entry = {"seq": state.entries, "ts": ts, "prev": state.head, "record": rec}
            entry["hash"] = _entry_hash(entry["seq"], ts, state.head, rec)
            line = json.dumps(entry, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
            fd = os.open(self.log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | _NOFOLLOW, FILE_MODE)
            with os.fdopen(fd, "ab") as f:
                f.write(line.encode())
                f.flush()
                os.fsync(f.fileno())
        return entry

    def read_log(self) -> list[dict]:
        """All log entries, unverified. Call `verify_log` to check the chain.

        Raises IntegrityError if a line is not a JSON object.
        """
        out = []
        for i, line in enumerate(self._read_log_lines(), start=1):
            if not line.strip():
                continue
            try:
                e = json.loads(line)
            except (ValueError, RecursionError):
                e = None
            if not isinstance(e, dict):
                raise IntegrityError(f"attempt log line {i} is not a JSON object")
            out.append(e)
        return out

    def log_head(self) -> tuple[int, str]:
        """(number of entries, hash of the last entry). Raises IntegrityError if the log is corrupt."""
        v = self.verify_log()
        if not v.ok:
            raise IntegrityError(f"attempt log is corrupt at line {v.bad_line}: {v.reason}")
        return v.entries, v.head

    def verify_log(self, *, expected_head: tuple[int, str] | None = None) -> LogVerification:
        """Verify the hash chain from the first entry.

        `expected_head`, a `(count, hash)` pair saved earlier from `log_head()`, additionally
        requires that the log still contains that entry at that position; this is what detects
        truncation of the tail. An empty or missing log verifies as ok with 0 entries.
        An `expected_head` that is not such a pair (count not a non-negative int, hash not 64
        lowercase hex characters) gives ok=False with reason "bad expected head".
        """
        lines = self._read_log_lines()
        v = self._verify_lines(lines)
        if not v.ok or expected_head is None:
            return v
        bad = LogVerification(False, v.entries, v.head, None, "bad expected head")
        try:
            count, head = expected_head
        except (TypeError, ValueError):
            return bad
        if type(count) is not int or count < 0 or not isinstance(head, str) or not _HASH_RE.fullmatch(head):
            return bad
        if count == 0:
            return v if head == GENESIS_HASH else bad
        if v.entries < count:
            return LogVerification(
                False, v.entries, v.head, None, f"log has {v.entries} entries, expected at least {count}"
            )
        if json.loads(lines[count - 1])["hash"] != head:
            return LogVerification(False, v.entries, v.head, count, "entry does not match the expected head")
        return v
