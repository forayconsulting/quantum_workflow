# qattest on real hardware: findings and hand-off

Date: 2026-11-29. Backends: ibm_fez, ibm_marrakesh, ibm_kingston (156-qubit Heron, IBM Open Plan).
Spend so far: 378 of 600 free QPU seconds. The running total per round is in `spe/prediction-log.md`. Branch: `spe/real-hardware`.

The build session wrote qattest against simulators. This note says what happened when the code met
real devices, what was changed on this branch, and what is still open. Every number comes from a
stored job. The round-by-round record is in `spe/prediction-log.md`, and each finding has an
F-number in `spe/failures.md`.

## The short version

The build session's code ran on real hardware without a code fix. With a small fingerprint it
accepted the honest device and rejected two others. With a larger fingerprint it rejected honest
devices minutes after enrollment (F29). This branch fixes that in the verifier, adds a challenge
profile that survives recalibration, and adds one cheap calibration job. With all of it, on 3
devices:

| When | Honest runs | Runs answered by another device |
|---|---|---|
| 3 to 7 minutes after enrollment | 6 of 6 ACCEPT (plus 52 to plus 399 decibans) | 3 of 3 REJECT (minus 171 to minus 365) |
| About 1 hour after, 512 shots | 2 of 3 ACCEPT, 1 INCONCLUSIVE (ibm_kingston at plus 4) | not run |
| About 70 minutes after, 2048 shots | 3 of 3 ACCEPT (plus 143, plus 55, plus 32) | 1 of 1 REJECT (minus 206) |
| About 3 hours after, 512 shots | 3 of 3 ACCEPT (plus 130, plus 69, plus 41) | not run |
| Full flow through the MCP tools on ibm_kingston, minutes after | 3 of 3 ACCEPT (plus 386, plus 389, plus 444) | not run |
| Same ibm_kingston enrollment at 1 hour and at 2 hours, 512 shots | 6 of 6 ACCEPT (plus 80 to plus 135) | not run |

The same 6 early honest runs under the build session's original evidence code: 4 REJECT, 1
INCONCLUSIVE, 1 ACCEPT.

The recommended flow below was also run once on ibm_fez through the MCP tool functions alone, with
no code fix: enrollment, a calibrating run, and two attestations, all ACCEPT at plus 353 to plus 497.

## What was changed on this branch

| Change | Where | Evidence |
|---|---|---|
| `paired` challenge profile: per patch one delay of at least 8 microseconds at two phases, without and with one neighbour excited, on every enrolled patch | `challenge.py` | F15. After a calibration, honest ACCEPT went from 3 of 40 to 40 of 40 on stored jobs |
| `wide` enrollment profile: one greedy conflict-free patch set, about 36 patches for the circuits of `quick` | `enroll.py` | F24. Billed 20 to 24 seconds and kept 25 to 33 patches per device |
| Robust enrolled hypothesis: a mixture over "the device was recalibrated", "this patch jumped" and "this probe group is junk". Default for every fingerprint that is not simulated | `protocol.reset_mixture_evidence`, `protocol.assess(robust=)` | F29. Honest ibm_fez went from minus 1051 to plus 389 |
| Discrepancy from one honest job run right after enrollment, with moved targets left out | `enroll.discrepancy_from_self_attestation`, `Verifier.apply_self_attestation` | F30, F31. Without it honest runs with plus 290 to plus 360 decibans failed the fit test |
| MCP `create_challenge` takes `profile` (default `auto`, which picks `paired` without a payload), passes the current calibration to the verifier, and reports `recalibrated_since_enrollment` | `mcp_server.py` | The tool could only issue the default profile |
| Wording in the server instructions, tool descriptions and certificate limitations | `mcp_server.py`, `protocol.py` | See "What to tell a user" |

Tried and withdrawn, each because a measurement or a test refuted it: a looser enrollment fit
screen (F27), no readout probes in the default profile, and measured readout values in the
`population` alternative (F32).

## Recommended use on hardware today

1. Enroll with `profile="wide"`. About 24 QPU seconds.
2. Run one paired challenge at once and judge it with `verify_result(challenge_id, calibrate=True)`
   (or `Verifier.apply_self_attestation`). About 3 seconds.
3. Attest with the paired profile. Use 2048 shots if more than a few minutes have passed. About 5
   seconds.
4. Enroll again after 1 to 2 hours. Nothing was tested beyond 3 hours.

## What is still open, in priority order

1. **The self-attestation step is manual, and the tools now say when it is missing.**
   `verify_result(challenge_id, calibrate=True)` in the MCP server and `qattest verify --calibrate`
   apply it. `enroll_device` and `list_enrollments` return `needs_calibration`, `create_challenge`
   returns `calibration_pending`, and each message names the next call. A script steered only by
   those fields ran the flow on ibm_kingston in r15. The step stays a caller's decision, because
   only the caller can say that the answer came from the enrolled device. `enroll_device` could
   still submit the job by itself.
   An independent review in r17 found that the step could be repeated and could run late (F38). It
   is now allowed once, within 30 minutes of enrollment, before any certificate exists. The same
   review found that an all-zero or random answer ended INCONCLUSIVE and not REJECT (F37). The
   alternative `unmodelled` now rejects it. Six smaller review items are open in F39.
2. **The simulator does not have the failure modes that mattered** (F33): calibration stamps that
   lag, qubits that jump in frequency, probe groups that follow no model, and readout errors that
   move over hours. The adversary harness therefore still judges with the single hypothesis.
3. **The default profile is unsafe on hardware** (F22). Its readout probes gave plus 163 decibans 20
   minutes after enrollment and down to minus 110 after 3 hours. They are useful against a
   simulator of the published calibration and harmful against `population`.
4. **Identity strength depends on the device** (F12, F34). The spread of ZZ between pairs is 4.3 kHz
   on ibm_fez, 0.9 on ibm_kingston and 0.5 on ibm_marrakesh. After a recalibration only ZZ counts,
   so the last two sit near the accept threshold. More shots helped ibm_kingston and not
   ibm_marrakesh, because model error (discrepancy 0.02 to 0.06) is now larger than shot noise.
5. **Impostor margins are smaller under the robust hypothesis.** Cross-device runs moved from
   thousands of negative decibans to between minus 171 and minus 390, because a mismatched patch
   is capped at about 60. That is still far past the reject threshold of minus 20. One 6-patch
   fingerprint gave an impostor only minus 15 (INCONCLUSIVE). Use `wide`.
6. **Correlated readout is not measurable** (F4). No pair out of 158 showed it.
7. **`standard` enrollment costs about 138 QPU seconds** (F24), a quarter of the free allowance.
8. **The `population` alternative is one normal distribution per kind** (F19). Real ZZ values cluster
   tightly with a few large ones.
9. **Simulator presets** (F3, F10) are far from hardware for ZZ and detuning.
10. **Small items.** `Challenge.est_qpu_seconds` has no per-job overhead (F25). `run_enrollment`
    discards a finished, paid job when the stamp changes during it. `Verifier.others_for` gave
    ibm_fez only one of the two other devices. The process-isolation tests and the tests pinned to Linux draws are skipped outside Linux (F26).

11. **ZZ stability rests on three hours of data.** Heron qubits are joined by tunable couplers, so
    the residual ZZ rate depends on a coupler setting the provider controls. ZZ repeated across the
    recalibrations seen in r01 and r02 (r = 0.998 on ibm_fez). Nothing longer was measured.
12. **Most stored jobs are the ones the verifier was tuned on.** Of the 32 regraded jobs, 22 (r05,
    r06 and the r07 t0 jobs) were used to choose the r08 to r11 changes. Outside that set there are
    22 honest jobs (21 ACCEPT, 1 INCONCLUSIVE) and 1 cross-device job (REJECT). The pairs
    ibm_kingston answered by ibm_fez and ibm_marrakesh answered by ibm_kingston were never run.

## What to tell a user

These sentences are safe to say about a result on real hardware today.

- An ACCEPT means the probe answers of this one job fit the enrolled fingerprint at least 30
  decibans better than each listed alternative. It is evidence, and it is not a proof.
- Without payload binding it says which device answered the probe circuits. It says nothing about
  any other job or about a payload.
- The margins over `population` and `other:<id>` are the identity claim. The margins over `public`
  and `ideal` are in the thousands on any real device and only rule out a simulator built from the
  published calibration.
- An enrollment is short-lived. IBM recalibrated these backends every 1 to 3 hours, and the
  published stamp lagged by minutes. Enroll and attest within the same hour or two.
- A few probe groups can be set aside as junk or as recalibrated. The certificate says how many.
- `expected_db` and `attestability_db` are simulations from the fingerprint. After a recalibration
  they overstated the measured evidence by 2 to 3 times.
- Single runs vary. On ibm_kingston after a recalibration, 3 runs at one time point spread over about
  40 decibans around plus 110. An enrollment can also be weak as a whole: the r07 enrollment of the
  same device gave plus 4 to plus 69. A margin of under 40 above the threshold is not safe.
- Results are from 3 devices on one day and 47 attestation jobs.

These claims are not supported and should not be made.

- "The result holds for hours or days." Nothing was tested beyond 3 hours.
- "The false-accept rate is below 1 in 1000." That bound holds for the modelled alternatives. No
  live impostor run was accepted, out of 11.
- "Any enrolled device can be told apart from its siblings." On ibm_marrakesh and ibm_kingston the
  margin after a recalibration is small.
- Any number from the simulator presets, as if it described hardware.

## How to rerun

All raw counts are stored, so every result can be regraded without QPU time.

- `spe/evals/harness/regrade.py OUT HOME_R05 HOME_R07` regrades every stored live attestation with
  the single hypothesis and with the robust one.
- `spe/evals/harness/per_patch.py HOME FILE...` breaks one attestation down by patch.
- `spe/evals/harness/r05_replay.py` scores the build session's enrollment and evidence on the
  stored enrollment-size jobs of r01 and r02.
- `spe/evals/harness/r05_live.py` is the live runner, with a QPU cap on every submission.
- `spe/refimpl/` is a small reference implementation kept as a comparison arm. It is not part of
  the feature.
