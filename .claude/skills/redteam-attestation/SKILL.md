---
name: redteam-attestation
description: Write and score an attacker against qattest on simulated devices. Use when asked to red-team, attack or stress the attestation protocol.
---

# Red-team the attestation

1. Read `qattest/src/qattest/interfaces.py` (`Attacker`, `AttackContext`) and the built-in attackers in
   `qattest/src/qattest/adversary/attackers.py`.
2. Write one Python file with an attacker. It receives the public calibration, the challenge
   circuits, optionally a metered oracle and eavesdropped transcripts. It never receives hidden
   device parameters; do not import `qattest.sim` to obtain them.
3. Score it: `qattest redteam score FILE.py --backend 'sim:fake_torino#0' --shots 512
   --challenges 8 [--oracle-shots N] [--eavesdrop M]`. The file is executed, so score only files
   you wrote or reviewed.
4. An attack counts when it gets ACCEPT at a budget where the honest device is still required
   (state oracle shots and transcripts used).
5. A fix must be general. Do not special-case the attacker. After a fix, check that honest runs
   are still accepted and run `pytest tests/protocol tests/adversary`.
6. Record unbeaten attacks in `qattest/docs/THREAT_MODEL.md` as limits.

Simulation only. This scoring never contacts IBM.
