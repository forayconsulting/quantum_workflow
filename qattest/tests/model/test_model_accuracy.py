"""Forward model against independent references.

1. Aer density-matrix simulation of the same PatchProgram with hand-inserted physics
   (model_helpers.reference_circuit), random specs and random parameters.
2. Aer's stock `NoiseModel.from_backend(FakeTorino)` on a full-width assembled circuit (hidden
   parameters 0), which checks the noise conventions rather than re-deriving them.
3. The truth device, if `qattest.sim` is importable (it is written separately).

Measured maxima are printed (run with -s) and asserted against the 2e-3 target.
"""
from __future__ import annotations

import numpy as np
import pytest
from model_helpers import (
    random_truth,
    reference_circuit,
    reference_readout,
    run_exact,
    statistic_probabilities,
)

from qattest import probes, topology
from qattest.drbg import Drbg
from qattest.probes.base import make_spec
from qattest.program import assemble

TARGET = 2e-3


def _errors(cal, family, n, *, order="symmetric", zz_hz=8e3, seed=0, gate_seconds_factor=None):
    fam = probes.get(family)
    rng = np.random.default_rng(seed)
    patches = topology.make_patches(cal)
    circuits, meta = [], []
    for i in range(n):
        patch = patches[int(rng.integers(len(patches)))]
        spec = fam.sample(patch, Drbg(b"accuracy" + bytes([seed]), f"{family}/{i}"), cal)
        truth = random_truth(rng, patch, cal.edges, zz_median_hz=zz_hz)
        gs = None
        if gate_seconds_factor is not None:
            gs = {q: gate_seconds_factor * cal.timing.sx_dt * cal.timing.dt for q in spec.qubits}
        circuits.append(reference_circuit(fam.build(spec, cal.timing), cal.timing, truth, cal.edges, order=order, gate_seconds=gs))
        meta.append((spec, truth))
    errs = []
    for (spec, truth), p in zip(meta, run_exact(circuits)):
        ref = statistic_probabilities(fam, spec, reference_readout(p, spec.qubits, truth, cal.edges))
        names = fam.strong_params(spec) + fam.weak_params(spec)
        pred = fam.predict(spec, {k: truth[k] for k in names}, cal.timing)
        errs.append(max(abs(float(a) - b) for a, b in zip(pred, ref)))
    return np.array(errs)


@pytest.mark.parametrize("family,n", [("ramsey", 300), ("amplify", 300), ("readout", 300)])
def test_model_matches_continuous_time_reference(torino, family, n):
    errs = _errors(torino, family, n)
    print(f"\n[accuracy] {family}: n={n} max={errs.max():.3e} median={np.median(errs):.3e} (reference: symmetric 200 ns slices)")
    assert errs.max() <= 1e-4  # far inside the 2e-3 target


def test_ramsey_against_sliced_reference(torino):
    """A simulator that applies relaxation and then the ZZ phase per 200 ns slice (as the truth
    device does) differs from the continuous-time kernel; the gap must stay inside the target for
    cz-scale ZZ. For ecr-scale ZZ (median 50 kHz) it is reported and bounded more loosely."""
    cz = _errors(torino, "ramsey", 200, order="sliced", zz_hz=8e3, seed=1)
    ecr = _errors(torino, "ramsey", 200, order="sliced", zz_hz=50e3, seed=2)
    ecr_sym = _errors(torino, "ramsey", 100, order="symmetric", zz_hz=50e3, seed=3)
    print(f"\n[accuracy] ramsey vs sliced reference: zz~8kHz max={cz.max():.3e} median={np.median(cz):.3e}; "
          f"zz~50kHz max={ecr.max():.3e} median={np.median(ecr):.3e}; zz~50kHz symmetric max={ecr_sym.max():.3e}")
    assert cz.max() <= TARGET
    assert ecr.max() <= 3 * TARGET
    assert ecr_sym.max() <= 2e-4


@pytest.mark.parametrize("family", ["ramsey", "amplify", "readout"])
def test_per_qubit_gate_duration_mismatch(torino, family):
    """Known limitation, measured here: DeviceTiming carries one sx duration, but a device may
    have qubits with a different one (FakeTorino qubit 115 has twice the median). The reference
    runs every gate twice as long as the model assumes. When the reported gate error exceeds the
    relaxation infidelity the total infidelity is unchanged and the effect is tiny; the worst
    cases are short-T1 qubits whose reported error is below their relaxation error, where
    amplify (up to 21 gates) can exceed the 2e-3 target."""
    errs = _errors(torino, family, 100, seed=4, gate_seconds_factor=2.0)
    print(f"\n[accuracy] {family} with every gate twice as long as DeviceTiming says: "
          f"max={errs.max():.3e} median={np.median(errs):.3e}")
    assert errs.max() <= (5e-3 if family == "amplify" else TARGET)
    assert np.median(errs) <= 2e-4


def test_against_stock_from_backend_noise_model(torino):
    """Hidden parameters 0: predictions must equal Aer's own device noise model on FakeTorino."""
    from qiskit_aer import AerSimulator
    from qiskit_aer.noise import NoiseModel
    from qiskit_ibm_runtime.fake_provider import FakeTorino

    patches = {p.target: p for p in topology.make_patches(torino)}
    specs = [
        make_spec("ramsey", patches[41], {"tau_dt": 1936, "phi": 7 * np.pi / 8, "excite": 40}),
        make_spec("amplify", patches[115], {"n": 7}),  # qubit 115 has the 16 dt sx
        make_spec("readout", patches[60], {"pattern": [1, 0, 1][: len(patches[60].neighbours) + 1], "pairs": patches[60].neighbours[:2]}),
        make_spec("ramsey", patches[20], {"tau_dt": 4000, "phi": np.pi / 8, "excite": None}),
    ]
    assert topology.is_conflict_free([patches[s.target] for s in specs], torino)
    asm = assemble([probes.get(s.family).build(s, torino.timing) for s in specs], torino.num_qubits, torino.timing)
    qc = asm.circuit.remove_final_measurements(inplace=False)
    qc.save_probabilities(asm.att_bits)
    noise = NoiseModel.from_backend(FakeTorino(), readout_error=False)
    result = AerSimulator(method="density_matrix", noise_model=noise).run(qc, shots=1).result()
    full = np.asarray(result.data(0)["probabilities"]).reshape((2,) * len(asm.att_bits))  # axis -1-i <-> bit i
    worst = 0.0
    for spec, (a, b) in zip(specs, asm.slices):
        nbits = len(asm.att_bits)
        other = tuple(nbits - 1 - i for i in range(nbits) if not a <= i < b)
        p = full.sum(axis=other).reshape(-1)  # remaining axes keep little-endian order
        fam = probes.get(spec.family)
        names = fam.strong_params(spec) + fam.weak_params(spec)
        public = {k: torino.values.get(k, 0.0) for k in names}
        ref = statistic_probabilities(fam, spec, reference_readout(p, spec.qubits, torino.values, torino.edges))
        pred = fam.predict(spec, public, torino.timing)
        err = max(abs(float(x) - y) for x, y in zip(pred, ref))
        print(f"\n[accuracy] from_backend {spec.family} t={spec.target}: {err:.3e}")
        worst = max(worst, err)
    assert worst <= 2e-4


def test_against_truth_device_if_available():
    """Cross-check with the hidden-truth simulator (tests may import it; source files may not)."""
    # Skip only when the simulator package is absent; any other failure must fail the test.
    sim = pytest.importorskip("qattest.sim", reason="simulator package not installed")
    dev = sim.HiddenTruthDevice("fake_torino", 7)
    cal, truth = dev.public_calibration(), dev.truth()
    groups = topology.colour_classes(topology.make_patches(cal), cal)
    worst: dict[str, float] = {}
    fams = probes.all()
    for rep in range(6):
        for group in groups[:3]:
            specs = [fams[(rep + p.target) % len(fams)].sample(p, Drbg(b"truth", f"{rep}/{p.target}"), cal) for p in group]
            asm = assemble([probes.get(s.family).build(s, cal.timing) for s in specs], cal.num_qubits, cal.timing)
            exact = dev.exact(asm.circuit)
            for s, (a, b) in zip(specs, asm.slices):
                fam = probes.get(s.family)
                ref = statistic_probabilities(fam, s, exact.marginal(list(range(a, b))))
                names = fam.strong_params(s) + fam.weak_params(s)
                pred = fam.predict(s, {k: truth[k] for k in names}, cal.timing)
                err = max(abs(float(x) - y) for x, y in zip(pred, ref))
                worst[s.family] = max(worst.get(s.family, 0.0), err)
    print(f"\n[accuracy] truth device fake_torino#7, max abs error per family: { {k: f'{v:.3e}' for k, v in worst.items()} }")
    assert set(worst) == {"ramsey", "amplify", "readout"}
    # Ramsey: the truth device applies relaxation before the ZZ phase in each 200 ns slice, the
    # model uses the continuous-time kernel (see test_ramsey_against_sliced_reference).
    assert worst["ramsey"] <= 1.5 * TARGET
    assert worst["amplify"] <= 5e-4 and worst["readout"] <= 5e-4
