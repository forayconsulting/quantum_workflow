"""Shared helpers for probe families.

Conventions used by every built-in family
-----------------------------------------
* `spec.qubits == [target, *neighbours]`: bit 0 of a probe's bitstring is the target.
* Bitstrings follow Qiskit: bit i is the character at position len-1-i.
* `strong_params` are the hidden parameters the probe is designed to measure (at most 2).
  `weak_params` lists every other parameter the prediction depends on: the public-kind ones first,
  then hidden nuisance parameters (e.g. `roc` of the target's pairs, which shift any measured bit
  by about roc * (1 - 2p)). A hidden parameter missing from `params` is taken as 0.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..types import DeviceTiming, Patch, ProbeSpec, PublicCalibration, pname

__all__ = ["bit_of", "check_counts", "check_spec", "count_ones", "dedupe", "make_spec", "nn_pairs", "patch_qubits", "total_shots"]


def patch_qubits(patch: Patch) -> list[int]:
    return [patch.target, *patch.neighbours]


def make_spec(family: str, patch: Patch, settings: dict[str, Any]) -> ProbeSpec:
    return ProbeSpec(
        family=family,
        target=patch.target,
        neighbours=list(patch.neighbours),
        qubits=patch_qubits(patch),
        settings=settings,
    )


def check_spec(spec: ProbeSpec, family: str) -> None:
    if spec.family != family:
        raise ValueError(f"spec of family {spec.family!r} given to {family!r}")
    if list(spec.qubits) != [spec.target, *spec.neighbours]:
        raise ValueError("spec.qubits must be [target, *neighbours]")


def clean_bits(bitstring: str) -> str:
    return bitstring.replace(" ", "")


def bit_of(bitstring: str, i: int) -> int:
    """Bit i of a Qiskit bitstring (bit 0 is the rightmost character)."""
    b = clean_bits(bitstring)
    return 1 if b[len(b) - 1 - i] == "1" else 0


def count_ones(counts: Mapping[str, int], i: int) -> int:
    """Number of shots in which bit i reads 1."""
    return sum(n for b, n in counts.items() if bit_of(b, i))


def total_shots(counts: Mapping[str, int]) -> int:
    return sum(counts.values())


def check_counts(spec: ProbeSpec, counts: Mapping[str, int]) -> None:
    """Raise ValueError unless every bitstring has one 0/1 character per qubit of `spec`.

    `reduce` expects the counts of the spec's own slice of the register (see
    `program.split_counts`); a wider string would otherwise be read from its low bits.
    """
    m = len(spec.qubits)
    for bits in counts:
        b = clean_bits(bits)
        if len(b) != m or b.strip("01"):
            raise ValueError(f"bitstring {bits!r} is not {m} bits of 0/1 (probe on qubits {list(spec.qubits)})")


def nn_pairs(patch: Patch, cal: PublicCalibration) -> list[list[int]]:
    """Coupled pairs among the neighbours of a patch (empty on heavy-hex devices)."""
    nb = set(patch.neighbours)
    return sorted([a, b] for a, b in cal.edges if a in nb and b in nb)


def dedupe(names) -> tuple[str, ...]:
    """Drop repeated names, keeping first occurrences."""
    return tuple(dict.fromkeys(names))


def target_roc_names(spec: ProbeSpec) -> list[str]:
    """roc parameters of the measured pairs that contain the target."""
    return [pname("roc", spec.target, j) for j in spec.neighbours]


def sx_seconds(timing: DeviceTiming) -> float:
    return timing.sx_dt * timing.dt


def x_seconds(timing: DeviceTiming) -> float:
    return timing.x_dt * timing.dt
