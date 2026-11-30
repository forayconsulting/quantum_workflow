"""Canonical serialisation and hashing. Everything that is signed or hashed goes through here."""
from __future__ import annotations

import hashlib
import json
import math
from typing import Any

from pydantic import BaseModel


def _norm(obj: Any) -> Any:
    if isinstance(obj, BaseModel):
        return _norm(obj.model_dump(mode="python"))
    if isinstance(obj, bool) or obj is None or isinstance(obj, (int, str)):
        return obj
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError("non-finite float in canonical data")
        return "f:" + format(obj, ".12g")
    if isinstance(obj, (bytes, bytearray)):
        return "b:" + bytes(obj).hex()
    if isinstance(obj, dict):
        return {str(k): _norm(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_norm(v) for v in obj]
    if hasattr(obj, "value") and obj.__class__.__module__ != "builtins":  # Enum
        return _norm(obj.value)
    if hasattr(obj, "item"):  # numpy scalar
        return _norm(obj.item())
    raise TypeError(f"cannot canonicalise {type(obj)!r}")


def canonical_bytes(obj: Any) -> bytes:
    """Deterministic bytes. Floats become 'f:<12 significant digits>' strings."""
    return json.dumps(_norm(obj), sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def object_hash(obj: Any) -> str:
    return sha256_hex(canonical_bytes(obj))


def circuit_hash(circuit) -> str:
    """Stable hash of a QuantumCircuit: instruction names, qubit/clbit indices, numeric params.

    Independent of qiskit object identity and of QPY/QASM formatting.
    """
    qi = {q: i for i, q in enumerate(circuit.qubits)}
    ci = {c: i for i, c in enumerate(circuit.clbits)}
    rows = []
    for inst in circuit.data:
        op = inst.operation
        params: list[float | str] = []
        for p in op.params:
            try:
                params.append(float(p))
            except (TypeError, ValueError):
                params.append(str(p))
        unit = getattr(op, "unit", None) if op.name == "delay" else None
        rows.append([op.name, [qi[q] for q in inst.qubits], [ci[c] for c in inst.clbits], params, unit])
    head = [circuit.num_qubits, [[r.name, r.size] for r in circuit.cregs]]
    return object_hash([head, rows])
