import sys, warnings
warnings.filterwarnings("ignore"); sys.path.insert(0, "cosmic")
import numpy as np, experiments as ex, lab, look
stare, cs = ex.stare()
j = lab.submit("ibm_kingston", stare * 4, 12500, rep_delay=200e-6, init_qubits=False, label="T15-kingston-long-gap", circuit_s=2.3e-6)
print("submitted", j.job_id(), flush=True)
m = lab.save_result(j, label="T15"); lab.record_billed(m["job_id"], m["billed_s"]); J = m["job_id"]
x = look.stream(J); err = (x[:-1] == x[1:]).astype(np.float32)[5000:]
cc = x[:5000].astype(float); cc -= cc.mean(0); print("clock check lag-1", round(float(np.median((cc[:-1] * cc[1:]).mean(0) / np.maximum(cc.var(0), 1e-9))), 3))
w = 5; n = len(err) // w; r = err[: n * w].reshape(n, w, 156).mean(1); r -= r.mean(0); idx = np.arange(n) * w; z = r * np.hanning(n)[:, None]
def P(fs): return np.array([(np.abs((z * np.exp(-2j * np.pi * f * idx)[:, None]).sum(0)) ** 2 / ((z ** 2).sum(0) + 1e-12)).sum() for f in fs])
fs = np.arange(5400e-6, 6600e-6, 1e-6); p = P(fs); floor = np.median(P(np.arange(1000e-6, 12000e-6, 37e-6))); i = p.argmax(); L200 = fs[i] * 1e6; L20 = 663.0
print(J, "billed", m["billed_s"], "chunk", look.chunk_seconds(J), "L200", round(L200, 1), "strength", round(float(p[i] / floor), 1), "resolution", round(1e6 / (n * w), 1))
c = (20 * L200 - 200 * L20) / (L20 - L200); fk = L20 / (20 + c); print("c =", round(c, 3), "us ; kingston line", round(fk, 3), "Hz ; ratio to fez 9.80:", round(fk / 9.80, 4))
top = np.argsort(-P(np.arange(1000e-6, 12000e-6, 5e-6)))[:6]; print("strongest features 1000 to 12000 cpm:", sorted([int(1000 + 5 * t) for t in top]))
print("spent", lab.spent())
