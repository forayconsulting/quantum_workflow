"""Public snapshot of a fake backend and the hidden "true" parameters of a simulated device.

Units and conventions
---------------------
* Times are seconds, angular rates (zz, delta) are rad/s, rotation errors (eps) are rad,
  readout quantities are probabilities.
* e0 = P(read 1 | prepared 0), e1 = P(read 0 | prepared 1).
* Edges are undirected pairs (a, b) with a < b.
* `lam` scales every hidden quantity linearly (zz, delta, eps, roc, misspecification terms) and the
  exponent of the e0/e1 perturbation. With lam = 0 and no drift the true parameters equal the
  public snapshot.

The preset distributions are placeholders (see docs/PROTOCOL.md section 3); they are not fitted
to hardware data.
"""
from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from functools import cache

import numpy as np

from ..timing import timing_from_target
from ..types import DeviceTiming, pname

TWO_PI = 2.0 * math.pi

# --- presets (docs/PROTOCOL.md section 3) -----------------------------------------------------
ZZ_MEDIAN_CZ = TWO_PI * 8e3  # rad/s, devices with a native cz
ZZ_MEDIAN_ECR = TWO_PI * 50e3  # rad/s, devices without cz (ecr / cx devices)
ZZ_LOG_SIGMA = 0.6
DELTA_SIGMA = TWO_PI * 15e3  # rad/s
EPS_SIGMA = 0.01  # rad
ROC_MEDIAN = 0.003
ROC_LOG_SIGMA = 0.5
READOUT_PERT_LOG_SIGMA = 0.15  # true e0/e1 = public value * lognormal(0, this)

# --- misspecification terms (physics the verifier does not model) -----------------------------
EPS_X_SIGMA = 0.02  # rad, x over-rotation drawn independently of sx (same scale as 2*eps)
JITTER_SIGMA = TWO_PI * 2e3  # rad/s, quasi-static detuning jitter
CROSSTALK_MEDIAN = 0.004  # extra flip probability of a bit when its coupled neighbour is in 1
CROSSTALK_LOG_SIGMA = 0.5

# --- drift: (stationary relative sigma, correlation time in seconds) --------------------------
DAY = 86400.0
HOUR = 3600.0
DRIFT_INTRINSIC = (0.02, 30 * DAY)  # zz, roc; sigma relative to the population sd
DRIFT_CALIBRATION = (0.20, 12 * HOUR)  # delta, eps; sigma relative to the population sd
DRIFT_T1T2 = (0.15, 6 * HOUR)  # sigma of log(T/T_snapshot)
DRIFT_READOUT = (0.10, 12 * HOUR)  # sigma of log(e/e_snapshot)

# --- reporting noise of the public calibration after the first advance() ----------------------
REPORT_T_LOG_SIGMA = 0.03
REPORT_READOUT_LOG_SIGMA = 0.05
REPORT_SXERR_LOG_SIGMA = 0.05

_CONTROL_FLOW = {"if_else", "for_loop", "while_loop", "switch_case", "box", "break_loop", "continue_loop"}


def _lognormal_sd(median: float, log_sigma: float) -> float:
    """Standard deviation of a lognormal distribution with the given median and log-sigma."""
    return median * math.exp(log_sigma**2 / 2) * math.sqrt(math.exp(log_sigma**2) - 1.0)


def format_float(x: float) -> str:
    """Shortest text that round-trips the float; whole numbers without a trailing ".0"."""
    x = float(x)
    return str(int(x)) if x.is_integer() and abs(x) < 1e15 else repr(x)


def seeded_rng(*key: object) -> np.random.Generator:
    """Deterministic numpy generator keyed by the string form of `key`."""
    digest = hashlib.sha256("|".join(["qattest-sim/1", *map(str, key)]).encode()).digest()
    return np.random.default_rng(int.from_bytes(digest[:16], "big"))


# ----------------------------------------------------------------------------------------------
# Public snapshot
# ----------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Snapshot:
    """Everything read from the fake backend. Arrays are indexed by physical qubit; NaN = missing."""

    name: str  # canonical lowercase name, e.g. "fake_torino"
    num_qubits: int
    edges: tuple[tuple[int, int], ...]  # undirected, a < b, sorted
    neighbours: tuple[tuple[int, ...], ...]
    timing: DeviceTiming
    stamp: str
    t1: np.ndarray  # s
    t2: np.ndarray  # s (as reported, not truncated to 2*T1)
    e0: np.ndarray
    e1: np.ndarray
    # gates[name][qubits] = (duration in s or None, reported error or None); measure/delay excluded
    gates: dict
    non_gate_ops: frozenset  # instruction names that are not unitary gates (e.g. "reset")
    has_cz: bool

    def gate_duration(self, name: str, qubits: tuple[int, ...]) -> float:
        """Duration in seconds of `name` on `qubits`; 0.0 when the target does not list it."""
        entry = self.gates.get(name, {}).get(qubits)
        return float(entry[0]) if entry and entry[0] else 0.0

    def sx_error(self, q: int) -> float:
        entry = self.gates.get("sx", {}).get((q,))
        return float(entry[1]) if entry and entry[1] is not None else float("nan")


def _fake_backend_classes() -> dict[str, type]:
    from qiskit_ibm_runtime import fake_provider

    out: dict[str, type] = {}
    for attr in dir(fake_provider):
        if not attr.startswith("Fake") or attr.startswith("FakeProvider"):
            continue
        key = attr[4:]
        key = key.removesuffix("V2")
        out[key.lower()] = getattr(fake_provider, attr)
    return out


def canonical_backend_name(name: str) -> str:
    """Normalise "Torino", "fake_torino", "FakeTorino" to "fake_torino"."""
    key = name.strip().lower().replace("-", "_")
    key = key.removeprefix("fake")
    key = key.lstrip("_").replace("_", "")
    if key.endswith("v2") and key[:-2] in _fake_backend_classes():
        key = key[:-2]
    if key not in _fake_backend_classes():
        known = ", ".join("fake_" + k for k in sorted(_fake_backend_classes()))
        raise ValueError(f"unknown fake backend {name!r}; known: {known}")
    return "fake_" + key


def available_fake_backends() -> list[str]:
    return ["fake_" + k for k in sorted(_fake_backend_classes())]


@cache
def _load_snapshot_canonical(name: str) -> Snapshot:
    from qiskit.circuit import Gate

    backend = _fake_backend_classes()[name[len("fake_") :]]()
    target = backend.target
    n = target.num_qubits
    edge_set = set()
    for a, b in backend.coupling_map.get_edges():
        if a != b:
            edge_set.add((min(a, b), max(a, b)))
    edges = tuple(sorted(edge_set))
    nbrs: list[list[int]] = [[] for _ in range(n)]
    for a, b in edges:
        nbrs[a].append(b)
        nbrs[b].append(a)

    t1 = np.full(n, np.nan)
    t2 = np.full(n, np.nan)
    e0 = np.zeros(n)
    e1 = np.zeros(n)
    qprops = target.qubit_properties or [None] * n
    props = backend.properties() if hasattr(backend, "properties") else None
    meas = target["measure"] if "measure" in target.operation_names else {}
    for q in range(n):
        qp = qprops[q]
        if qp is not None:
            if qp.t1 is not None:
                t1[q] = qp.t1
            if qp.t2 is not None:
                t2[q] = qp.t2
        detail = {}
        if props is not None:
            try:
                detail = props.qubit_property(q)
            except Exception:  # property tables differ between snapshots  # noqa: BLE001
                detail = {}
        mprop = meas.get((q,)) if meas else None
        sym = float(mprop.error) if mprop is not None and mprop.error is not None else 0.0
        e0[q] = detail["prob_meas1_prep0"][0] if "prob_meas1_prep0" in detail else sym
        e1[q] = detail["prob_meas0_prep1"][0] if "prob_meas0_prep1" in detail else sym

    gates: dict = {}
    non_gate = set()
    for op_name in target.operation_names:
        if op_name in ("measure", "delay") or op_name in _CONTROL_FLOW:
            continue
        table = target[op_name]
        if table is None:
            continue
        try:
            if not isinstance(target.operation_from_name(op_name), Gate):
                non_gate.add(op_name)
        except Exception:  # noqa: BLE001
            non_gate.add(op_name)
        entries = {}
        for qubits, ip in table.items():
            if qubits is None or ip is None:
                continue
            entries[tuple(qubits)] = (ip.duration, ip.error)
        gates[op_name] = entries

    stamp_time = getattr(props, "last_update_date", None) if props is not None else None
    stamp = f"{name}@{stamp_time.isoformat() if stamp_time is not None else 'snapshot'}"
    return Snapshot(
        name=name,
        num_qubits=n,
        edges=edges,
        neighbours=tuple(tuple(x) for x in nbrs),
        timing=timing_from_target(target),
        stamp=stamp,
        t1=t1,
        t2=t2,
        e0=e0,
        e1=e1,
        gates=gates,
        non_gate_ops=frozenset(non_gate),
        has_cz="cz" in target.operation_names,
    )


def load_snapshot(name: str) -> Snapshot:
    """Load (and cache) the public snapshot of a fake backend, e.g. "fake_torino"."""
    return _load_snapshot_canonical(canonical_backend_name(name))


def relaxation_infidelity(t1: np.ndarray, t2: np.ndarray, duration: np.ndarray) -> np.ndarray:
    """Average gate infidelity of single-qubit thermal relaxation over `duration` (T2 <= 2*T1)."""
    with np.errstate(divide="ignore", invalid="ignore"):
        t1 = np.where(np.isnan(t1), np.inf, t1)
        t2 = np.minimum(np.where(np.isnan(t2), 2 * t1, t2), 2 * t1)
        g = 1.0 - np.exp(-duration / t1)
        c = np.exp(-duration / t2)
    f_pro = (2.0 + 2.0 * c - g) / 4.0
    return 1.0 - (2.0 * f_pro + 1.0) / 3.0


# ----------------------------------------------------------------------------------------------
# Hidden parameters and drift
# ----------------------------------------------------------------------------------------------
class HiddenParameters:
    """True parameters of one simulated device, including their drift in time.

    Hidden parameters are stored at lam = 1 as `mean + deviation`; the deviation follows an
    Ornstein-Uhlenbeck process whose stationary sd is (relative sigma) x (population sd of that
    kind), started from a stationary draw. Accessors multiply by `lam`.
    T1, T2 and the readout base values follow log-OU processes started exactly at the snapshot.
    """

    def __init__(self, snapshot: Snapshot, seed: int, lam: float = 1.0):
        if not (lam >= 0 and math.isfinite(lam)):
            raise ValueError("lam must be finite and >= 0")
        self.snapshot = snapshot
        self.seed = int(seed)
        self.lam = float(lam)
        self.elapsed = 0.0  # seconds of simulated time since construction
        self.recalibrations = 0
        self.version = 0  # incremented by every advance() that changes anything
        n, m = snapshot.num_qubits, len(snapshot.edges)

        rng = seeded_rng(snapshot.name, seed, "presets")
        zz_median = ZZ_MEDIAN_CZ if snapshot.has_cz else ZZ_MEDIAN_ECR
        self._pop_sd = {
            "zz": _lognormal_sd(zz_median, ZZ_LOG_SIGMA),
            "roc": _lognormal_sd(ROC_MEDIAN, ROC_LOG_SIGMA),
            "delta": DELTA_SIGMA,
            "eps": EPS_SIGMA,
            "eps_x": EPS_X_SIGMA,
        }
        # Draw order is fixed and independent of lam, so devices with the same seed share values.
        self._mean = {
            "zz": zz_median * np.exp(ZZ_LOG_SIGMA * rng.standard_normal(m)),
            "roc": ROC_MEDIAN * np.exp(ROC_LOG_SIGMA * rng.standard_normal(m)),
            "delta": DELTA_SIGMA * rng.standard_normal(n),
            "eps": EPS_SIGMA * rng.standard_normal(n),
            "eps_x": EPS_X_SIGMA * rng.standard_normal(n),
        }
        self._pert0 = rng.standard_normal(n)  # log-perturbation of e0 in units of its sigma
        self._pert1 = rng.standard_normal(n)
        # crosstalk[k, 0]: extra flip prob of edge k's qubit a when b reads 1; [k, 1]: b when a.
        self._crosstalk = CROSSTALK_MEDIAN * np.exp(CROSSTALK_LOG_SIGMA * rng.standard_normal((m, 2)))
        self._dev = {
            k: self._rel_sigma(k) * self._pop_sd[k] * rng.standard_normal(v.shape)
            for k, v in self._mean.items()
        }
        self._log_t1 = np.zeros(n)
        self._log_t2 = np.zeros(n)
        self._log_e0 = np.zeros(n)
        self._log_e1 = np.zeros(n)
        self._drift_rng = seeded_rng(snapshot.name, seed, "drift")
        self._report_rng = seeded_rng(snapshot.name, seed, "report")
        self._report: dict[str, np.ndarray] | None = None  # None: report the snapshot verbatim

    @staticmethod
    def _rel_sigma(kind: str) -> float:
        return DRIFT_INTRINSIC[0] if kind in ("zz", "roc") else DRIFT_CALIBRATION[0]

    @staticmethod
    def _tau(kind: str) -> float:
        return DRIFT_INTRINSIC[1] if kind in ("zz", "roc") else DRIFT_CALIBRATION[1]

    # --- true values -------------------------------------------------------------------------
    def _hidden(self, kind: str) -> np.ndarray:
        return self.lam * (self._mean[kind] + self._dev[kind])

    @property
    def zz(self) -> np.ndarray:
        """ZZ rate per edge (rad/s), in `snapshot.edges` order."""
        return self._hidden("zz")

    @property
    def roc(self) -> np.ndarray:
        """Correlated double-flip probability per edge."""
        return np.clip(self._hidden("roc"), 0.0, 0.25)

    @property
    def delta(self) -> np.ndarray:
        """Idle detuning per qubit (rad/s)."""
        return self._hidden("delta")

    @property
    def eps(self) -> np.ndarray:
        """sx over-rotation per qubit (rad)."""
        return self._hidden("eps")

    @property
    def eps_x_independent(self) -> np.ndarray:
        """x over-rotation per qubit (rad) used only with misspec=True (otherwise x gets 2*eps)."""
        return self._hidden("eps_x")

    @property
    def crosstalk(self) -> np.ndarray:
        """State-dependent readout crosstalk per edge, shape (edges, 2); used only with misspec."""
        return np.clip(self.lam * self._crosstalk, 0.0, 0.25)

    @property
    def jitter_sigma(self) -> float:
        """Sd of the quasi-static detuning jitter (rad/s); used only with misspec."""
        return self.lam * JITTER_SIGMA

    @property
    def t1(self) -> np.ndarray:
        return self.snapshot.t1 * np.exp(self._log_t1)

    @property
    def t2(self) -> np.ndarray:
        return self.snapshot.t2 * np.exp(self._log_t2)

    def _readout_base(self) -> tuple[np.ndarray, np.ndarray]:
        return self.snapshot.e0 * np.exp(self._log_e0), self.snapshot.e1 * np.exp(self._log_e1)

    @property
    def e0(self) -> np.ndarray:
        """True P(read 1 | prepared 0) per qubit."""
        base, _ = self._readout_base()
        return np.clip(base * np.exp(self.lam * READOUT_PERT_LOG_SIGMA * self._pert0), 0.0, 1.0)

    @property
    def e1(self) -> np.ndarray:
        """True P(read 0 | prepared 1) per qubit."""
        _, base = self._readout_base()
        return np.clip(base * np.exp(self.lam * READOUT_PERT_LOG_SIGMA * self._pert1), 0.0, 1.0)

    # --- drift ---------------------------------------------------------------------------------
    @staticmethod
    def _ou(x: np.ndarray, sigma: float, tau: float, dt: float, rng: np.random.Generator) -> np.ndarray:
        a = math.exp(-dt / tau)
        return x * a + sigma * math.sqrt(1.0 - a * a) * rng.standard_normal(x.shape)

    def advance(self, seconds: float, recalibrate: bool = False) -> None:
        """Let `seconds` of device time pass (exact OU transition), then optionally recalibrate.

        Recalibration redraws delta and eps (and the misspec x over-rotation) from the population
        and changes the calibration stamp. The public report is refreshed with new reporting noise.
        `advance(0)` without recalibration changes nothing (no new reporting noise, same version).
        """
        if not (seconds >= 0 and math.isfinite(seconds)):
            raise ValueError("seconds must be finite and >= 0")
        if seconds == 0 and not recalibrate:
            return
        rng = self._drift_rng
        if seconds > 0:
            for kind in ("zz", "roc", "delta", "eps", "eps_x"):
                sigma = self._rel_sigma(kind) * self._pop_sd[kind]
                self._dev[kind] = self._ou(self._dev[kind], sigma, self._tau(kind), seconds, rng)
            self._log_t1 = self._ou(self._log_t1, *DRIFT_T1T2, seconds, rng)
            self._log_t2 = self._ou(self._log_t2, *DRIFT_T1T2, seconds, rng)
            self._log_e0 = self._ou(self._log_e0, *DRIFT_READOUT, seconds, rng)
            self._log_e1 = self._ou(self._log_e1, *DRIFT_READOUT, seconds, rng)
            self.elapsed += float(seconds)
        if recalibrate:
            for kind in ("delta", "eps", "eps_x"):
                shape = self._mean[kind].shape
                self._mean[kind] = self._pop_sd[kind] * rng.standard_normal(shape)
                self._dev[kind] = self._rel_sigma(kind) * self._pop_sd[kind] * rng.standard_normal(shape)
            self.recalibrations += 1
        self.version += 1
        self._refresh_report()

    # --- public report -------------------------------------------------------------------------
    def _sx_durations(self) -> np.ndarray:
        s = self.snapshot
        return np.array([s.gate_duration("sx", (q,)) for q in range(s.num_qubits)])

    def _refresh_report(self) -> None:
        s, rng = self.snapshot, self._report_rng
        n = s.num_qubits
        base0, base1 = self._readout_base()
        dur = self._sx_durations()
        sx0 = np.array([s.sx_error(q) for q in range(n)])
        shift = relaxation_infidelity(self.t1, self.t2, dur) - relaxation_infidelity(s.t1, s.t2, dur)
        self._report = {
            "t1": self.t1 * np.exp(REPORT_T_LOG_SIGMA * rng.standard_normal(n)),
            "t2": self.t2 * np.exp(REPORT_T_LOG_SIGMA * rng.standard_normal(n)),
            "e0": np.clip(base0 * np.exp(REPORT_READOUT_LOG_SIGMA * rng.standard_normal(n)), 0, 1),
            "e1": np.clip(base1 * np.exp(REPORT_READOUT_LOG_SIGMA * rng.standard_normal(n)), 0, 1),
            "sxerr": np.clip((sx0 + shift) * np.exp(REPORT_SXERR_LOG_SIGMA * rng.standard_normal(n)), 0, 1),
        }

    @property
    def stamp(self) -> str:
        s = self.snapshot.stamp
        return s if self.recalibrations == 0 else f"{s}+recal{self.recalibrations}@{self.elapsed:.0f}s"

    def public_values(self) -> dict[str, float]:
        """Public parameter name -> reported value. Missing values (NaN) are omitted.

        Before the first advance() this is the snapshot verbatim. Afterwards T1/T2/e0/e1 are the
        drifted values (for e0/e1: without the hidden per-device perturbation) times lognormal
        reporting noise, and sxerr is the snapshot value shifted by the change in relaxation.
        """
        s = self.snapshot
        if self._report is None:
            rep = {
                "t1": s.t1,
                "t2": s.t2,
                "e0": s.e0,
                "e1": s.e1,
                "sxerr": np.array([s.sx_error(q) for q in range(s.num_qubits)]),
            }
        else:
            rep = self._report
        out: dict[str, float] = {}
        for kind in ("t1", "t2", "e0", "e1", "sxerr"):
            for q, v in enumerate(rep[kind]):
                if np.isfinite(v):
                    out[pname(kind, q)] = float(v)
        return out

    def truth(self) -> dict[str, float]:
        """True value of every parameter (tests and evaluation only). sxerr is the snapshot value."""
        s = self.snapshot
        out: dict[str, float] = {}
        zz, roc = self.zz, self.roc
        for k, (a, b) in enumerate(s.edges):
            out[pname("zz", a, b)] = float(zz[k])
            out[pname("roc", a, b)] = float(roc[k])
        cols = {"delta": self.delta, "eps": self.eps, "t1": self.t1, "t2": self.t2, "e0": self.e0, "e1": self.e1}
        for kind, arr in cols.items():
            for q in range(s.num_qubits):
                if np.isfinite(arr[q]):
                    out[pname(kind, q)] = float(arr[q])
        for q in range(s.num_qubits):
            v = s.sx_error(q)
            if np.isfinite(v):
                out[pname("sxerr", q)] = v
        return out
