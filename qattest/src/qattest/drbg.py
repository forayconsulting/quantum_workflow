"""Deterministic random stream derived from a nonce. Verifier and re-verifier get identical draws."""
from __future__ import annotations

import hashlib
from collections.abc import Sequence
from typing import TypeVar

T = TypeVar("T")


class Drbg:
    """SHAKE-256 based stream. `Drbg(nonce, "label")`; child streams via `.child("sub")`."""

    def __init__(self, seed: bytes, label: str = ""):
        self._key = hashlib.sha256(b"qattest-drbg/1|" + seed + b"|" + label.encode()).digest()
        self._ctr = 0

    def child(self, label: str) -> Drbg:
        return Drbg(self._key, label)

    def bytes(self, n: int) -> bytes:
        out = hashlib.shake_256(self._key + self._ctr.to_bytes(8, "big")).digest(n)
        self._ctr += 1
        return out

    def randbelow(self, n: int) -> int:
        """Uniform integer in [0, n) by rejection sampling (no modulo bias)."""
        if n <= 0:
            raise ValueError("n must be positive")
        k = max(1, (n - 1).bit_length())
        nbytes = (k + 7) // 8
        while True:
            v = int.from_bytes(self.bytes(nbytes), "big") >> (nbytes * 8 - k)
            if v < n:
                return v

    def choice(self, seq: Sequence[T]) -> T:
        return seq[self.randbelow(len(seq))]

    def shuffle(self, seq: Sequence[T]) -> list[T]:
        out = list(seq)
        for i in range(len(out) - 1, 0, -1):
            j = self.randbelow(i + 1)
            out[i], out[j] = out[j], out[i]
        return out

    def sample(self, seq: Sequence[T], k: int) -> list[T]:
        return self.shuffle(seq)[:k]

    def uniform(self) -> float:
        return self.randbelow(1 << 53) / float(1 << 53)

    def bit(self) -> int:
        return self.randbelow(2)
