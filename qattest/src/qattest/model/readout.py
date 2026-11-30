"""Readout model: independent asymmetric flips, then correlated double flips of coupled pairs.

Conventions
-----------
* e0 = P(read 1 | state 0), e1 = P(read 0 | state 1), roc = probability that both bits of a
  coupled, jointly measured pair flip together. Order: all independent flips first, then the pair
  flips. Pair flips commute with each other, so their order does not matter.
* A joint distribution over m bits is an array of shape (2**m, *S): axis 0 is the outcome index
  with bit i of the index belonging to bit i (little-endian), S is the broadcast shape of the
  parameters.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

import numpy as np


def flip_marginal(p1: Any, e0: Any, e1: Any, rocs: Iterable[Any] = ()) -> np.ndarray:
    """P(read 1) of one bit with true P(1) = p1, for any joint state of the other bits.

    Each pair flip involving the bit flips it with probability roc independently of everything
    else, so the marginal only needs the list of `rocs` of the measured pairs containing the bit.
    """
    q = np.asarray(e0, dtype=float) + (1.0 - np.asarray(e0, dtype=float) - np.asarray(e1, dtype=float)) * np.asarray(p1, dtype=float)
    for r in rocs:
        q = q + np.asarray(r, dtype=float) * (1.0 - 2.0 * q)
    return q


def joint_readout(
    p1s: Sequence[Any],
    e0s: Sequence[Any],
    e1s: Sequence[Any],
    pair_flips: Iterable[tuple[int, int, Any]] = (),
) -> np.ndarray:
    """Read-out distribution of m independent bits (bit i has true P(1) = p1s[i]).

    `pair_flips` lists (i, j, roc) over bit positions. Returns shape (2**m, *S).
    """
    m = len(p1s)
    pair_flips = [(i, j, np.asarray(r, dtype=float)) for i, j, r in pair_flips]
    arrays = [np.asarray(v, dtype=float) for v in (*p1s, *e0s, *e1s)] + [r for _, _, r in pair_flips]
    shape = np.broadcast_shapes(*(a.shape for a in arrays)) if arrays else ()
    idx = np.arange(1 << m)
    out = np.ones((1 << m, *shape))
    for i in range(m):
        p1 = np.asarray(p1s[i], dtype=float)
        e0 = np.asarray(e0s[i], dtype=float)
        e1 = np.asarray(e1s[i], dtype=float)
        read1 = np.broadcast_to(e0 + (1.0 - e0 - e1) * p1, shape)
        bit = ((idx >> i) & 1).reshape((-1,) + (1,) * len(shape))
        out = out * np.where(bit == 1, read1, 1.0 - read1)
    for i, j, r in pair_flips:
        out = (1.0 - r) * out + r * out[idx ^ ((1 << i) | (1 << j))]
    return out


def event_probability(joint: np.ndarray, bits: Mapping[int, int]) -> np.ndarray:
    """P(bit i reads bits[i] for every listed i), marginalising the other bits. Shape S."""
    idx = np.arange(joint.shape[0])
    keep = np.ones(joint.shape[0], dtype=bool)
    for i, v in bits.items():
        keep &= ((idx >> i) & 1) == int(v)
    return joint[keep].sum(axis=0)
