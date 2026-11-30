"""Readout channel applied to an exact probability vector.

A probability vector `p` over m bits has length 2**m; index i encodes bit j as (i >> j) & 1
(little-endian, the same convention as Aer's `save_probabilities([q0, q1, ...])`).

Order of the channel (docs/PROTOCOL.md section 3):
  0. (misspec only) state-dependent crosstalk: for each directed entry (j, k, chi), bit j flips
     with probability chi when bit k is currently 1;
  1. independent asymmetric flips: bit j reads 1 with probability e0[j] if it is 0 and reads 0
     with probability e1[j] if it is 1;
  2. correlated double flips: for each (j, k, r) in the given order, with probability r both
     bits flip.
"""
from __future__ import annotations

from collections.abc import Iterable, Sequence

import numpy as np


def _num_bits(p: np.ndarray) -> int:
    m = round(np.log2(p.size))
    if p.ndim != 1 or (1 << m) != p.size:
        raise ValueError("probability vector length must be a power of two")
    return m


def apply_independent_flips(p: np.ndarray, e0: Sequence[float], e1: Sequence[float]) -> np.ndarray:
    """Apply per-bit assignment matrices [[1-e0, e1], [e0, 1-e1]] (rows: read, columns: true)."""
    m = _num_bits(p)
    if len(e0) != m or len(e1) != m:
        raise ValueError("need one e0 and one e1 per bit")
    t = p.reshape((2,) * m) if m else p.copy()
    for j in range(m):
        if e0[j] == 0.0 and e1[j] == 0.0:
            continue
        a = np.array([[1.0 - e0[j], e1[j]], [e0[j], 1.0 - e1[j]]])
        axis = m - 1 - j  # C-order reshape: the last axis is bit 0
        t = np.moveaxis(np.tensordot(a, t, axes=([1], [axis])), 0, axis)
    return np.ascontiguousarray(t).reshape(-1)


def apply_pair_flips(p: np.ndarray, pairs: Iterable[tuple[int, int, float]]) -> np.ndarray:
    """For each (j, k, r) in order: p <- (1 - r) p + r p[both bits j and k flipped]."""
    _num_bits(p)
    idx = np.arange(p.size)
    out = p.copy()
    for j, k, r in pairs:
        if r == 0.0:
            continue
        out = (1.0 - r) * out + r * out[idx ^ ((1 << j) | (1 << k))]
    return out


def apply_crosstalk(p: np.ndarray, entries: Iterable[tuple[int, int, float]]) -> np.ndarray:
    """For each (j, k, chi) in order: where bit k is 1, bit j flips with probability chi."""
    _num_bits(p)
    idx = np.arange(p.size)
    out = p.copy()
    for j, k, chi in entries:
        if chi == 0.0:
            continue
        on = ((idx >> k) & 1) == 1
        flipped = out[idx ^ (1 << j)]  # bit k is unchanged by the flip, so `on` selects the same rows
        out = np.where(on, (1.0 - chi) * out + chi * flipped, out)
    return out


def apply_readout(
    p: np.ndarray,
    e0: Sequence[float],
    e1: Sequence[float],
    pairs: Iterable[tuple[int, int, float]] = (),
    crosstalk: Iterable[tuple[int, int, float]] = (),
) -> np.ndarray:
    """Full readout channel: crosstalk (optional), independent flips, then pair double flips."""
    out = apply_crosstalk(np.asarray(p, dtype=float), crosstalk)
    out = apply_independent_flips(out, e0, e1)
    return apply_pair_flips(out, pairs)
