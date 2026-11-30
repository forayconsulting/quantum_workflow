# Spec

## Round r01 (2026-11-29): do the fingerprint parameters exist on real hardware?

Source for every row: the user's request on 2026-11-28 to test the hardware attestation feature against the
real APIs, which the build session did not have. The branch under test is `ccr-bcc32b63-5jdby2` at `8063461`,
a WIP checkpoint. It has probes, the forward model, the simulator, and the trust layer. It has no IBM
provider, enrollment, evidence, or binding yet. This round tests the physics those missing parts depend on.

| ID | Requirement | Source | Test |
|---|---|---|---|
| R1 | The enrollment probe circuits run unchanged on a real Heron backend through SamplerV2 | PROTOCOL.md sections 4 and 10 | Jobs finish with status DONE and return the `att` register for every circuit |
| R2 | The forward model fits real probe data when only hidden parameters are free and public values are fixed | PROTOCOL.md section 4, target accuracy | Reduced chi-square per patch, stage 1 fit |
| R3 | Each hidden parameter kind is large enough to measure in a default enrollment | PROTOCOL.md section 2 and the section 3 presets | Median size per kind and share of estimates beyond 3 standard errors |
| R4 | Hidden parameters repeat between two enrollments of the same device | PROTOCOL.md section 7 drift classes | Pearson r between runs, back to back and about 45 minutes apart |
| R5 | Data from a device favours its own enrolled values over the public calibration, another device, and another patch | PROTOCOL.md section 7 hypotheses | Proxy evidence in decibans from the harness, since `evidence.py` does not exist yet |
| R6 | A cost estimate predicts billed QPU seconds | `types.CostEstimate`, `Challenge.est_qpu_seconds` | Billed seconds divided by the estimate, per job |
| R7 | A real backend's public calibration can be turned into a `PublicCalibration` without errors | PROTOCOL.md section 10 | Adapter result and the list of excluded qubits per backend |

### Proposed for round r02

| Proposal | From | Decision |
|---|---|---|
| Repeat the same circuits on all 3 backends about 3 hours later to measure how each parameter kind survives several calibrations | F2, F3 | Adopt. It needs no new feature code |
| Score ZZ-only evidence at default attestation size, with the nuisance values re-fitted from the new job | F2, F3 | Adopt as a harness metric |
| Screen unstable patches with the two back-to-back r01 fits and report the honest pass rate with and without the screen | F1, F9 | Adopt as a harness metric |
| Run the feature's own enroll and attest path on real hardware and count honest ACCEPT and cross-device REJECT | R5 | Defer until the build session ships `providers/ibm.py`, `enroll.py`, and `evidence.py` |
| Review the README and tool descriptions for claims the hardware does not support | user request | Defer until the build session writes them |

## Round r02 (2026-11-29): what survives 3 hours and several calibrations?

Rows R1 to R7 stayed. The one change was the time since the first job. Result: 14 of 14 predictions in band.

### Proposed for round r03

| ID | Proposed change | Why (round r02 evidence) | Decision |
|---|---|---|---|
| P1 | Build the missing feature modules (`providers/ibm.py`, `enroll.py`, `drift.py`, `evidence.py`, `protocol.py`) on the local branch, with the fixes for F1, F2, F4, F5, F6 and F9 built in | The build session's branch has not moved since 06:24Z. On 2026-11-29 the user asked for more rounds "to get the implementation better" | Adopt |
| P2 | Score the feature's own ACCEPT and REJECT decisions, not a proxy | R5 was only ever tested with a proxy | Adopt |
| P3 | Report every metric per backend | F14 | Adopt |
| P4 | Replay the 8 stored hardware jobs through the feature's evidence code for hundreds of free trials | Stored jobs hold full enrollment sets from 3 devices at 3 times | Adopt |
| P5 | Run live nonce-derived attestations, honest and cross-device, right after a fresh enrollment | The replay cannot test the same calibration epoch, the IBM provider, or the cost of a 4-circuit job | Adopt |
| P6 | Partial reset of detuning after a stamp change | F13 | Defer to r04. It needs more time points |
| P7 | Review the README and tool descriptions | No user-facing docs exist yet | Adopt in part: the limitation lines in `protocol.py` and the PROTOCOL.md changes are written from the findings |

## Round r03 (2026-11-29): does the feature accept the honest device and reject another one?

| ID | Requirement | Source | Test |
|---|---|---|---|
| R8 | Enrollment drops unstable patches and sets `discrepancy` from a second run | F1, F9 | `enroll.build_fingerprint` on fez_A and fez_A2, and on fresh live runs: patches kept, discrepancy per family |
| R9 | An honest device is never REJECTED, including after a stamp change | F1, F2, user request | Replay: fez_B and fez_C data under the fez_A fingerprint, 200 simulated default-size attestations each. Live: attestations after a fresh enrollment |
| R10 | An honest device is ACCEPTED in the same calibration epoch | PROTOCOL.md section 7 | Live attestations on ibm_fez and ibm_marrakesh within minutes of enrollment |
| R11 | Another device answering the challenge is REJECTED and never ACCEPTED | PROTOCOL.md section 7 | Replay: ibm_marrakesh and ibm_kingston data relabelled onto ibm_fez patches of the same shape. Live: the ibm_fez challenge run on another backend |
| R12 | `expected_db` predicts the measured identity evidence | PROTOCOL.md section 6, F12 | Measured `identity_db[population]` divided by `Challenge.expected_db`, live honest runs |
| R13 | The cost estimate holds for small jobs | R6 | Billed seconds of a 4-circuit attestation job against `IBMProvider.estimate` |

### Proposed for round r04

| ID | Proposed change | Why (round r03 evidence) | Decision |
|---|---|---|---|
| P8 | Paired challenge design: per patch, one delay at 2 phases without and with one neighbour excited | F15 | Adopt. Test it on stored jobs with the reference evidence code, which costs nothing |
| P9 | Use every enrolled patch in a challenge, not 10 | F15. The QPU cost is the same 4 circuits | Adopt as its own config |
| P10 | Restrict the paired delays to 9 microseconds and longer | F15. ZZ phase is ZZ times delay, and short delays carry almost none | Adopt as its own config |
| P11 | Evaluate the build session's own modules (0db4aa5) on the stored jobs and live | User request. They arrived during r03 | Defer to r05, so that r04 changes only the challenge design |
| P12 | Find why 1 percent of honest trials were rejected | F18 | Adopt as a diagnostic in the r04 harness |

## Round r04 (2026-11-29): does a paired challenge design restore ZZ evidence after a calibration?

The grader is the reference evidence code in `spe/refimpl/` at the same commit as r03. The data are the same stored jobs. The only change per config is how the 4 probes of each patch are chosen.

| ID | Requirement | Source | Test |
|---|---|---|---|
| R14 | After a calibration stamp change, an honest ibm_fez is ACCEPTED in most default attestations | r03 F15, PROTOCOL.md section 7 | `r04_replay.py`, honest fez_B and fez_C, 200 trials per config |
| R15 | Another device, or the same device answering for the wrong patch, is REJECTED in most attestations and never ACCEPTED | r03 F15 | `r04_replay.py`, 3 impostor configs |
| R16 | An honest device is not REJECTED | r03 F18 | Same trials, REJECT share, plus the list of patches that cost the most |

### Proposed for round r05

| ID | Proposed change | Why (round r04 evidence) | Decision |
|---|---|---|---|
| P13 | Add the paired design to `src/qattest/challenge.py` as a profile, with every enrolled patch and delays of 8 microseconds and longer | r04: honest ACCEPT went from 3 to 100 percent after a calibration | Adopt |
| P14 | Score the build session's `enroll.py` and `evidence.py` on the stored jobs, with the default and the paired design | P11, deferred from r04 | Adopt |
| P15 | Run the build session's own path live: `IBMProvider`, enrollment, paired challenge, verdict | User request. Nothing of its code has touched hardware yet | Adopt, on the `quick` profile to fit the budget |
| P16 | Empirical population prior | F19 | Defer. First measure whether the build session's evidence code has the same false accepts |

## Round r05 (2026-11-29): the build session's own code on real data

Subject: `src/qattest/` at the merge of build head `c74dad5`, plus the paired challenge profile (`49b3cfa`). The stored jobs and the trial sampling are the same as r03 and r04. The grader is now the build session's `enroll.fit_enrollment`, `evidence.compute_evidence` and `evidence.decide`.

| ID | Requirement | Source | Test |
|---|---|---|---|
| R17 | `fit_enrollment` turns a real enrollment job into a fingerprint and drops patches that do not fit | r01 F1, PROTOCOL.md section 5 | `r05_replay.py enroll` on fez_A: patches kept, whether the 5 known unstable targets are kept, discrepancy per family |
| R18 | An honest device in the same calibration epoch is not REJECTED | r01 F1 | fez_A2 statistics under the fez_A fingerprint, default design, stamp unchanged |
| R19 | After a stamp change, the paired profile gives ACCEPT for the honest device and REJECT for another device | r03 F15, r04 | fez_C, kingston_C and shuffled fez_C statistics, default and paired designs |
| R20 | A `standard` enrollment fits a free monthly budget of 600 QPU seconds several times over | User's account limit, r01 R6 | `plan_enrollment(cal, "standard").cost` on the 3 stored calibrations. No job is run |
| R21 | The build session's `IBMProvider`, enrollment fit and paired challenge work on real hardware | User request | Live on ibm_fez: `quick` enrollment, 3 honest paired attestations, 2 cross-device runs |

### Proposed for round r06

| ID | Proposed change | Why (round r05 evidence) | Decision |
|---|---|---|---|
| P17 | `FIT_MODEL_SD` from 0.002 to 0.01 | F23 | Adopt. Refit the live r05 job and attest the 11-patch fingerprint |
| P18 | Attest again after the ibm_fez calibration stamp changes, with the paired and the default profile | F15 and F22 are replay results. Neither has been seen live | Adopt |
| P19 | Readout weight 0 in the default profile, or an absolute readout drift | F22 | Defer. It changes the default profile's golden hash, and the paired profile avoids the problem |
| P20 | One conflict-free patch set as the default enrollment | F24 | Defer to the build session. Recorded in the hand-off notes |
| P21 | Hand-off notes for the build session and user-facing wording | User request: "the explanation and language around it" | Adopt |

## Round r07 (2026-11-29): all three devices through the feature's own path, over 3 hours

On 2026-11-29 the user said: "Keep trying to improve and push to make this even better. Feel free to use as many of my free QPU seconds as necessary for this task." The QPU cap across rounds is raised from 300 to 560 of the 600 free seconds.

| ID | Requirement | Source | Test |
|---|---|---|---|
| R22 | The default profile without readout probes rejects an honest device far less often | r05 F22 | `r05_replay.py cell c0_honest_noreadout`: fez_C data, 40 trials |
| R23 | The `wide` profile enrolls each of the 3 backends for about the cost of `quick` | r05 F24 | Live: `plan_enrollment(cal, "wide")`, billed seconds, patches kept |
| R24 | Each device is accepted as itself with the paired profile | r02 F12, r05 | Live: 2 honest runs per device right after enrollment |
| R25 | Each device is rejected when it answers for another, with the other devices enrolled as `other:<id>` alternatives | PROTOCOL.md section 7 | Live: 3 cross runs |
| R26 | An honest device is still accepted 1, 2 and 3 hours after enrollment | r02 F2, r06 F28 | Live: 1 paired run per device per hour |
