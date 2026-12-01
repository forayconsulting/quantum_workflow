import json, sys, warnings
warnings.filterwarnings("ignore"); sys.path.insert(0, "cosmic")
import numpy as np
from qiskit import ClassicalRegister, QuantumCircuit
import lab, look

svc = lab.service(); b = svc.backend("ibm_fez"); info, edges, dist, pos = look.chip()
used, pairs = set(), []
for a, c in edges:                       # greedy set of non-overlapping pairs, skipping pairs that touch a used pair
    if a in used or c in used: continue
    if not (b.target.instruction_supported("cz", (a, c)) or b.target.instruction_supported("cz", (c, a))): continue
    d = (a, c) if b.target.instruction_supported("cz", (a, c)) else (c, a)
    pairs.append(d); used |= {a, c}
json.dump({"pairs": pairs, "hold_dt": 5000, "probe_wait_dt": 10000}, open("cosmic/s17_layout.json", "w")); print("pairs", len(pairs), flush=True)

probe = QuantumCircuit(156); cr = ClassicalRegister(156, "c"); probe.add_register(cr)
for q in range(156): probe.x(q); probe.delay(10000, q, unit="dt")
probe.measure(range(156), cr)

pay = QuantumCircuit(156); cr2 = ClassicalRegister(156, "c"); pay.add_register(cr2)
def h(q): pay.rz(np.pi / 2, q); pay.sx(q); pay.rz(np.pi / 2, q)
for a, c in pairs: h(a); h(c)
for a, c in pairs: pay.cz(a, c)
for a, c in pairs: h(c)
for a, c in pairs: pay.delay(5000, a, unit="dt"); pay.delay(5000, c, unit="dt")
pay.measure(range(156), cr2)

j = lab.submit("ibm_fez", [probe, pay], 70000, rep_delay=20e-6, init_qubits=True, label="T17-probe-plus-pairs", circuit_s=39e-6)
print("submitted", j.job_id(), flush=True)
m = lab.save_result(j, label="T17"); lab.record_billed(m["job_id"], m["billed_s"])
print("done", m["job_id"], "billed", m["billed_s"], "chunk", look.chunk_seconds(m["job_id"]), m["arrays"], "spent", lab.spent(), flush=True)
