"""Shared builders and mutation helpers for the trust tests. Small, fixed, deterministic objects."""
from __future__ import annotations

from qattest.types import (
    BindingLevel,
    Challenge,
    CircuitPlan,
    CircuitResult,
    DeviceTiming,
    Evidence,
    Fingerprint,
    ParamEstimate,
    Patch,
    ProbeSpec,
    PublicCalibration,
    Stability,
    Transcript,
)

SEED_A = bytes(range(32))
SEED_B = bytes(range(1, 33))
T0 = 1_800_000_000.0  # fixed "now" (unix seconds)
H1 = "11" * 32
H2 = "22" * 32


def make_fingerprint(enrollment_id: str = "enr-0001", backend: str = "sim:fake_torino#1") -> Fingerprint:
    cal = PublicCalibration(
        backend=backend,
        num_qubits=3,
        edges=[(0, 1), (1, 2)],
        timing=DeviceTiming(dt=4e-9, sx_dt=8, x_dt=8, cz_dt=17, meas_dt=390),
        stamp="2027-01-15T00:00:00Z",
        values={"t1:0": 1.5e-4, "t2:0": 9e-5, "e0:0": 0.01, "e1:0": 0.02, "sxerr:0": 3e-4},
    )
    return Fingerprint(
        enrollment_id=enrollment_id,
        backend=backend,
        provider="simulated",
        created_at=T0 - 3600.0,
        calibration_stamp=cal.stamp,
        num_qubits=3,
        patches=[Patch(target=1, neighbours=[0, 2])],
        params=[
            ParamEstimate(name="zz:0-1", mean=5.0e4, var=1.0e4, stability=Stability.INTRINSIC),
            ParamEstimate(name="delta:1", mean=-9.4e4, var=2.5e5, stability=Stability.CALIBRATION),
            ParamEstimate(name="t1:1", mean=1.4e-4, var=1e-10, stability=Stability.FLUCTUATING),
        ],
        population={"zz": (5.0e4, 9.0e8), "delta": (0.0, 8.9e9)},
        discrepancy={"ramsey": 0.004, "amplify": 0.003},
        attestability_db=85.5,
        exposure={"zz:0-1": 2},
        public=cal,
        job_ids=["job-enroll-1"],
        shots_total=40960,
    )


def make_challenge(enrollment_id: str = "enr-0001", challenge_id: str = "ch-0001") -> Challenge:
    spec = ProbeSpec(
        family="ramsey", target=1, neighbours=[0, 2], qubits=[1, 0, 2],
        settings={"tau_dt": 500, "phi": 0.39269908169872414, "excite": None},
    )
    plans = [
        CircuitPlan(circuit_hash=h, kind="probe", specs=[spec], att_bits=[1, 0, 2], spec_slices=[(0, 3)])
        for h in (H1, H2)
    ]
    return Challenge(
        challenge_id=challenge_id,
        nonce="ab" * 32,
        enrollment_id=enrollment_id,
        backend="sim:fake_torino#1",
        issued_at=T0 - 60.0,
        expires_at=T0 + 840.0,
        binding=BindingLevel.JOB,
        profile="default",
        shots=512,
        circuits=plans,
        est_qpu_seconds=1.25,
        expected_db=72.0,
    )


def make_transcript(challenge_id: str = "ch-0001") -> Transcript:
    return Transcript(
        challenge_id=challenge_id,
        job_id="job-att-7",
        backend_reported="sim:fake_torino#1",
        received_at=T0 - 5.0,
        results=[
            CircuitResult(circuit_hash=H1, shots=512, registers={"att": {"000": 300, "001": 212}}),
            CircuitResult(circuit_hash=H2, shots=512, registers={"att": {"000": 100, "010": 412}},
                          joint={"000": 100, "010": 412}),
        ],
        job_metadata={"tags": ["qattest"], "usage_s": 1.3},
    )


def make_evidence() -> Evidence:
    return Evidence(
        identity_db={"ideal": 412.5, "public": 61.25, "population": 44.0, "other:enr-0002": 58.125},
        min_db=44.0,
        binding_db=None,
        gof_pvalue=0.37,
        n_statistics=24,
        per_family_db={"ramsey": 30.5, "amplify": 13.5},
    )


def leaf_paths(obj, prefix=()):
    """All paths to leaves (scalars, None, and empty containers) of nested JSON data."""
    if isinstance(obj, dict) and obj:
        for k, v in obj.items():
            yield from leaf_paths(v, prefix + (k,))
    elif isinstance(obj, list) and obj:
        for i, v in enumerate(obj):
            yield from leaf_paths(v, prefix + (i,))
    else:
        yield prefix


ENUM_SWAPS = {
    "ACCEPT": "INCONCLUSIVE", "job": "circuit", "intrinsic": "fluctuating",
    "calibration_epoch": "intrinsic", "fluctuating": "intrinsic",
}


def mutate_leaf(data, path):
    """Return a deep copy of `data` with the leaf at `path` changed to a different valid-typed value."""
    import copy

    out = copy.deepcopy(data)
    parent = out
    for k in path[:-1]:
        parent = parent[k]
    v = parent[path[-1]]
    if isinstance(v, bool):
        new = not v
    elif isinstance(v, int):
        new = v + 1
    elif isinstance(v, float):
        new = v * 1.001 + 1e-3
    elif isinstance(v, str):
        if v in ENUM_SWAPS:
            new = ENUM_SWAPS[v]
        elif v and all(c in "0123456789abcdef" for c in v):
            new = ("0" if v[0] != "0" else "1") + v[1:]  # stays valid hex of the same length
        else:
            new = v + "x"
        # dict keys that encode parameter names are values elsewhere; plain append is fine
    elif v is None:
        new = {"binding_db": 1.0, "joint": {"0": 1}, "binding": {"a": 1}, "payload_index": 0}.get(path[-1], "x")
    elif isinstance(v, dict):
        new = {"extra:0": 1}
    elif isinstance(v, list):
        new = ["extra"]
    else:  # pragma: no cover
        raise TypeError(type(v))
    parent[path[-1]] = new
    return out
