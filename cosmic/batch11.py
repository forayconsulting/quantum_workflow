"""Entry 11 jobs. Submit everything, then save results as they finish."""
import json, sys, warnings
warnings.filterwarnings("ignore")
sys.path.insert(0, "cosmic")
import numpy as np
from qiskit import ClassicalRegister, QuantumCircuit
import experiments as ex, lab, look

svc = lab.service()
lay = json.load(open("cosmic/s2_layout.json"))["ramsey_qubits"]
plus, minus = lay[::2], lay[1::2]
json.dump({"plus": plus, "minus": minus, "wait_dt": 1250}, open("cosmic/s7_layout.json", "w"))

def tilted():
    qc = QuantumCircuit(156); cr = ClassicalRegister(156, "c"); qc.add_register(cr)
    for q in range(156):
        if q in plus or q in minus:
            qc.sx(q); qc.delay(1250, q, unit="dt"); qc.rz(np.pi / 2 if q in plus else -np.pi / 2, q); qc.sx(q)
        else:
            qc.x(q)
    qc.measure(range(156), cr); return qc

def t1probe():
    qc = QuantumCircuit(156); cr = ClassicalRegister(156, "c"); qc.add_register(cr)
    for q in range(156):
        qc.x(q); qc.delay(10000, q, unit="dt")
    qc.measure(range(156), cr); return qc

stare, cs = ex.stare()
jobs = []
def go(*a, **k):
    try:
        j = lab.submit(*a, **k); jobs.append((k["label"], j)); print("submitted", k["label"], j.job_id(), flush=True)
    except Exception as e:
        print("SUBMIT FAILED", k["label"], type(e).__name__, str(e)[:200], flush=True)
go("ibm_marrakesh", stare, 20000, rep_delay=20e-6, init_qubits=False, label="K-marrakesh-short", circuit_s=2.7e-6)
go("ibm_kingston", stare, 20000, rep_delay=20e-6, init_qubits=False, label="K-kingston-short", circuit_s=2.3e-6)
go("ibm_kingston", stare * 4, 100000, rep_delay=20e-6, init_qubits=False, label="S8-kingston-x-stare", circuit_s=2.3e-6)
go("ibm_fez", [tilted()] * 4, 100000, rep_delay=20e-6, init_qubits=False, label="A-tilted-sensors", circuit_s=6.8e-6)
go("ibm_fez", stare * 4, 12500, rep_delay=200e-6, init_qubits=False, label="B-long-gap", circuit_s=cs)
go("ibm_fez", [t1probe()] * 4, 45000, rep_delay=20e-6, init_qubits=True, label="C-reset-each-shot", circuit_s=41.8e-6)
for label, j in jobs:
    try:
        m = lab.save_result(j, label=label); lab.record_billed(m["job_id"], m["billed_s"])
        print("done", label, m["job_id"], "billed", m["billed_s"], "chunk", round(look.chunk_seconds(m["job_id"]), 3), m["timestamps"]["running"], flush=True)
    except Exception as e:
        print("FAILED", label, j.job_id(), type(e).__name__, str(e)[:300], flush=True)
print("spent", lab.spent(), flush=True)
