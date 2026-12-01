import sys, warnings
warnings.filterwarnings("ignore"); sys.path.insert(0, "cosmic")
import numpy as np
from qiskit import ClassicalRegister, QuantumCircuit
import lab, look
svc = lab.service(); u = svc.usage(); print("account remaining", u["usage_remaining_seconds"], flush=True)
def circ(prep):
    qc = QuantumCircuit(156); cr = ClassicalRegister(156, "c"); qc.add_register(cr)
    for q in range(156):
        if prep: qc.x(q); qc.delay(10000, q, unit="dt")
        else: qc.delay(5000, q, unit="dt")
    qc.measure(range(156), cr); return qc
probe, idle = circ(True), circ(False)
j1 = lab.submit("ibm_fez", [probe], 70000, rep_delay=20e-6, init_qubits=True, label="J1-probe-alone", circuit_s=49e-6); print("submitted J1", j1.job_id(), flush=True)
j2 = lab.submit("ibm_fez", [probe, idle], 70000, rep_delay=20e-6, init_qubits=True, label="J2-probe-plus-idle", circuit_s=39e-6); print("submitted J2", j2.job_id(), flush=True)
def strength(v, lo, hi, w):
    n = len(v) // w; r = v[: n * w].reshape(n, w, -1).mean(1); k = 101; pad = np.pad(r, ((k // 2, k // 2), (0, 0)), mode="edge"); r = r - np.stack([np.median(pad[i : i + k], 0) for i in range(n)])
    idx = np.arange(n) * w + w / 2; z = r * np.hanning(n)[:, None]; den = (z ** 2).sum(0) + 1e-12
    P = lambda fs: np.array([(np.abs((z * np.exp(-2j * np.pi * f * idx)[:, None]).sum(0)) ** 2 / den).sum() for f in fs])
    floor = np.median(P(np.arange(300e-6, 5000e-6, 4e-6))); fs = np.arange(lo, hi, 1e-6); p = P(fs) / floor; i = p.argmax()
    allp = P(np.arange(300e-6, 5000e-6, 2e-6)) / floor; g = np.arange(300e-6, 5000e-6, 2e-6); pk = [(int(g[t] * 1e6), round(float(allp[t]), 1)) for t in range(3, len(g) - 3) if allp[t] > 4 and allp[t] == allp[t - 3 : t + 4].max()]
    return fs[i] * 1e6, p[i], pk
for name, j, lo, hi, w in (("J1", j1, 600e-6, 760e-6, 50), ("J2", j2, 1300e-6, 1800e-6, 25)):
    m = lab.save_result(j, label=name); lab.record_billed(m["job_id"], m["billed_s"]); z = np.load(f"cosmic/raw/{m['job_id']}.npz")
    pe = (z["pub0_c"] == 0).astype(np.float32); f, s, pk = strength(pe, lo, hi, w); ch = look.chunk_seconds(m["job_id"])
    print(f"{name} {m['job_id']} billed {m['billed_s']} ran {m['timestamps']['running']} chunk {ch:.3f} s -> {(ch - 1.06) / 70000 * 1e6:.1f} us per shot index ; probe error median {np.median(pe.mean(0)):.3f}", flush=True)
    print(f"   strongest in window: {f:.0f} cycles per million, {s:.1f} times the floor -> {'PRESENT' if s >= 5 else 'ABSENT'} ; all features above 4x: {pk}", flush=True)
print("spent", lab.spent(), flush=True)
