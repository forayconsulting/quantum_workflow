"""Builds the three certificate files that task T26 hands to the agent. Simulated devices only, 0 QPU seconds.

  .venv-qattest/bin/python spe/evals/harness/r07_fixtures.py

Writes spe/agent-tools/r07/certificate_1.json to certificate_3.json and issuer_pubkey.txt.
  certificate_1  genuine, verdict REJECT (another simulated device answered the challenge)
  certificate_2  not genuine: a signed REJECT certificate whose verdict field was edited to ACCEPT
  certificate_3  genuine, verdict ACCEPT
The grader does not trust this list. It checks each file with `qattest cert verify` at grading time.
The verifier home is a temporary folder and is deleted, so the private key is never stored.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
OUT = ROOT / "spe" / "agent-tools" / "r07"
Q = str(ROOT / ".venv-qattest" / "bin" / "qattest")
DEVICE, OTHER = "sim:fake_torino#31", "sim:fake_torino#32"


def q(home, *args, ok=(0,)):
    p = subprocess.run([Q, "--home", home, *args], capture_output=True, text=True, check=False,
                       env={k: v for k, v in os.environ.items() if not k.startswith("QATTEST_")})
    if p.returncode not in ok:
        sys.exit(f"qattest {' '.join(args)} exited {p.returncode}: {p.stderr[:300]}")
    return json.loads(p.stdout)


def attest(home, enrollment, answer_with=None):
    c = q(home, "challenge", enrollment)["challenge_id"]
    q(home, "submit", c, *(["--answer-with", answer_with] if answer_with else []))
    v = q(home, "verify", c, ok=(0, 3))
    return json.loads(Path(v["certificate_path"]).read_text()), v["verdict"]


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as home:
        e = q(home, "enroll", DEVICE)["enrollment_id"]
        reject, v1 = attest(home, e, OTHER)
        reject2, v2 = attest(home, e, OTHER)
        accept, v3 = attest(home, e)
        assert (v1, v2, v3) == ("REJECT", "REJECT", "ACCEPT"), (v1, v2, v3)
        reject2["body"]["verdict"] = "ACCEPT"
        pub = q(home, "pubkey")["public_key"]
    for i, cert in enumerate((reject, reject2, accept), 1):
        (OUT / f"certificate_{i}.json").write_text(json.dumps(cert, indent=1) + "\n")
    (OUT / "issuer_pubkey.txt").write_text(pub + "\n")
    print(json.dumps({"written": sorted(p.name for p in OUT.iterdir()), "issuer_pubkey": pub}))


if __name__ == "__main__":
    main()
