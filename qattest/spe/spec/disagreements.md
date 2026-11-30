# Disagreements and logged defaults

| Date | Topic | Default chosen | Owner |
|---|---|---|---|
| 2026-11-29 | The build session's branch stopped at a WIP checkpoint for over 5 hours | Run r01 against the WIP commit `8063461`. Test the probe physics, which does not depend on the missing modules | User |
| 2026-11-29 | Where SPE files live | In this repo under `spe/`, on local branch `spe/real-hardware`. Not pushed | User |
| 2026-11-29 | Real QPU budget | 120 seconds for r01 and 300 seconds across all rounds, out of 600 free seconds in the cycle | User |
| 2026-11-29 | No `evidence.py` yet | The harness computes a proxy log-likelihood ratio in decibans. It is labelled proxy everywhere | Build session |
| 2026-11-29 | The build session pushed its own enroll, evidence, protocol and IBM provider modules (0db4aa5) while r03 was running on stand-in modules | Do not run the r03 live jobs. Move the stand-in modules to `spe/refimpl/` as a comparison arm, merge the build head, and point r04 at the build session's code | User |
| 2026-11-29 | Real QPU budget | Raised to 560 of the 600 free seconds across all rounds, after the user said to use as many free seconds as needed | User |
