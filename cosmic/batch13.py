import sys, warnings
warnings.filterwarnings("ignore"); sys.path.insert(0, "cosmic")
import numpy as np, experiments as ex, lab, lines, look
OVER = {"ibm_fez": 1.056, "ibm_marrakesh": 1.136, "ibm_kingston": 0.967}
stare, cs = ex.stare(); jobs = []
for b, c in (("ibm_fez", cs), ("ibm_marrakesh", 2.7e-6), ("ibm_kingston", 2.3e-6)):
    j = lab.submit(b, stare * 4, 100000, rep_delay=20e-6, init_qubits=False, label="T13-" + b[4:], circuit_s=c); jobs.append((b, j)); print("submitted", b, j.job_id(), flush=True)
out = {}
for b, j in jobs:
    m = lab.save_result(j, label="T13"); lab.record_billed(m["job_id"], m["billed_s"])
    f, S, rel = lines.line_scan(m["job_id"], overhead_s=OVER[b]); out[b] = (f, S, rel)
    i = int(np.argmax(S)); top = np.argsort(-S)[:5]
    print(b, m["job_id"], "billed", m["billed_s"], "chunk", look.chunk_seconds(m["job_id"]), "strongest", round(float(f[i]), 3), "Hz, qubits above 12x", int((rel[i] > 12).sum()), "top lines", [(round(float(f[t]), 2), int(S[t])) for t in sorted(top)], flush=True)
f, S, rel = out["ibm_fez"]; band = (f > 9.4) & (f < 10.2); b0 = float(f[np.where(band)[0][np.argmax(S[band])]]); print("base b =", round(b0, 3))
for b in ("ibm_marrakesh", "ibm_kingston"):
    f, S, rel = out[b]; fl = float(f[int(np.argmax(S))]); k = min(range(1, 5), key=lambda k: abs(fl - k * b0)); print(b, "strongest", round(fl, 3), "nearest multiple", k, "offset", round(fl - k * b0, 3), "PASS" if abs(fl - k * b0) <= 0.15 else "FAIL")
print("spent", lab.spent())
