# Prior art

Checked by web search on 2026-11-30. Papers marked "not read" were identified from search
summaries only; read them before making a novelty claim in public.

| Work | What it does | Status here |
|---|---|---|
| arXiv 2202.12731 (Mi et al.) | Device- and locality-specific fingerprinting of shared NISQ computers | Identified by search listing; not read |
| arXiv 2109.11405, Quantum Machine Intelligence (doi 10.1007/s42484-022-00066-0) | Runs one testbed circuit on several IBM machines; an ML classifier tells the machines apart from their noise, above 99% test accuracy, including the same device at different times | Summary read |
| QuanGuard (IEEE Transactions on Computers; cs.wm.edu/~liqun/paper/TC26.pdf) | Dynamic fingerprints from the noisy results of a probing circuit, for cloud verification of hardware identity; seven IBM machines | Not read. Closest in purpose to qattest |
| IEEE Network 2024 (cs.wm.edu/~liqun/paper/IEEENetwork24.pdf) | Fingerprinting by noise amplification with fewer probing circuits | Not read |
| arXiv 2311.07094 (Infleqtion) | Authentication protocol for cloud access to quantum hardware, relying on device features that stay stable | Not read. Closest in protocol shape to qattest |
| arXiv 2506.16614 | Fingerprinting from error-correction syndromes, no extra circuits; notes drift as the obstacle to long-term verification | Summary read |
| arXiv 2408.11203, arXiv 2607.05281 | Cited in the planning notes of this project as fingerprinting work | The search did not find these ids. Unverified; do not cite without checking |

## What qattest adds, as far as this search shows

- A challenge is derived from a fresh nonce, so a recorded answer cannot be replayed.
- Probe circuits can be placed on spectator qubits inside the user's job (binding levels), instead
  of identifying the machine in a separate run. In the current design this does not bind the
  verdict to the payload (`RESULTS.md`, A5 and A5b).
- The verdict is a Bayes factor against explicit alternatives (ideal simulator, published
  calibration, another chip of the same family) with a goodness-of-fit guard, not a classifier
  score.
- The result is a signed certificate that can be checked offline and that lists its own limits.
- Enrollment age and drift enter the evidence. A challenge whose expected evidence at the
  enrollment's age is below the accept threshold is flagged; a non-ACCEPT answer to it is reported
  as STALE. The flag can be missing after a recalibration, and in simulation a 7-day-old enrollment
  without recalibration was still accepted 8/8.
- The false-accept rate is measured against a defined attacker suite (in simulation; red-team
  attackers outside that suite passed, `THREAT_MODEL.md`).
- It is packaged as CLI and MCP tools.

QuanGuard and arXiv 2311.07094 may already cover some of these points (dynamic challenges,
authentication). That has not been checked. Treat the list above as a hypothesis about novelty.

## Not claimed

No result on physical hardware. No cryptographic security. See `THREAT_MODEL.md`.
