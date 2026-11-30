"""Wait until a backend's public calibration stamp differs from a given one. Free: it only reads calibration data.

  wait_stamp.py ibm_fez 2026-11-29T15:07:44Z 14400     # prints the new stamp, or exits 5 after the timeout
"""
from __future__ import annotations

import os
import sys
import time

from dotenv import load_dotenv
from qiskit_ibm_runtime import QiskitRuntimeService

from qattest.providers.ibm import IBMProvider

load_dotenv(os.environ["QATTEST_ENV_FILE"])
prov = IBMProvider(service=QiskitRuntimeService(channel="ibm_quantum_platform"))
backend, old, timeout = sys.argv[1], sys.argv[2], float(sys.argv[3])
end = time.time() + timeout
while True:
    try:
        stamp = prov.public_calibration(backend).stamp
    except Exception as exc:  # noqa: BLE001  a failed poll is retried
        stamp = old
        print("poll failed:", type(exc).__name__, flush=True)
    if stamp != old:
        print(f"STAMP_CHANGED {stamp} at {time.strftime('%H:%M:%SZ', time.gmtime())}", flush=True)
        sys.exit(0)
    if time.time() > end:
        print("STAMP_TIMEOUT", flush=True)
        sys.exit(5)
    time.sleep(300)
