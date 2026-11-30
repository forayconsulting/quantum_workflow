"""Recalibrate the discrepancy of the r07 fingerprints from each device's first honest attestation.

  selfcal.py HOME_COPY OUT     # HOME_COPY is a copy of the r07 verifier home; fingerprints there are overwritten
"""
from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

warnings.simplefilter("ignore")

from qattest import enroll as CE
from qattest import evidence as EV
from qattest import protocol as CP
from qattest.certificate import sign_fingerprint
from qattest.types import Challenge, CircuitResult, Transcript

ROOT = Path(__file__).resolve().parents[1] / "results" / "r07"


def main(home: str, out: str) -> None:
    v = CP.Verifier(home)
    fams = CP.default_families()
    rep = {}
    for b in ("fez", "kingston", "marrakesh"):
        rec = json.load(open(ROOT / b / f"attest_t0_honest0_{b}.json"))
        ch = Challenge(**rec["challenge"])
        fp = v.fingerprint(ch.enrollment_id)
        tr = Transcript(challenge_id=ch.challenge_id, job_id=rec["job_id"], backend_reported=fp.backend, received_at=fp.created_at + 300,
                        results=[CircuitResult(circuit_hash=p.circuit_hash, shots=ch.shots, registers={"att": c}) for p, c in zip(ch.circuits, rec["counts"])])
        obs = [(o.spec, o.stats) for o in EV.observations(ch, tr, fams)]
        new = CE.discrepancy_from_self_attestation(fp, obs, fams)
        rep[b] = {"before": dict(fp.discrepancy), "after": new}
        fp2 = sign_fingerprint(fp.model_copy(update={"discrepancy": new, "signature": None, "signer_pubkey": None}), v.keys)
        v.registry.save_fingerprint(fp2, overwrite=True)
        print(b, {k: round(x, 4) for k, x in fp.discrepancy.items()}, "->", {k: round(x, 4) for k, x in new.items()}, flush=True)
    Path(out).mkdir(parents=True, exist_ok=True)
    (Path(out) / "selfcal.json").write_text(json.dumps(rep, indent=1))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
