# Findings and failure types

Each entry says what real hardware showed and what the feature should change. Numbers come from
`evals/results/r01/metrics.json` unless a line says otherwise.

## F1 Unstable qubits break an honest attestation
- Kind: hardware behaviour the protocol does not model. Round: r01.
- What: on ibm_fez, 4 of 36 target qubits (32, 96, 20, 0) changed fitted detuning by 16 to 70 kHz between two jobs a few minutes apart, or did not fit the Ramsey model at all (reduced chi-square 62 on qubit 32).
- How to spot it: mean squared standardised residual above 50 for one patch while the median patch is near 2.
- Seen in: fez_A2 scored under fez_A values.
- Fix: enroll twice in one session and drop any patch whose two fits disagree. Give the evidence a per-patch cap or a heavy-tailed likelihood, so one bad qubit cannot push an honest device to REJECT.

## F2 Calibrations happen every 1 to 3 hours and reset detuning
- Kind: wrong constant in the drift model. Round: r01.
- What: the ibm_fez calibration stamp read 23:17, 02:37, and 04:09 Pacific over one night. Across the 04:09 change, detuning correlation fell from 0.97 to 0.26 (Spearman 0.67) and over-rotation from 0.81 to 0.59. ZZ stayed at 0.998.
- How to spot it: `calibration_stamp_after` in a job record differs from the plan's stamp.
- Seen in: fez_A against fez_B.
- Fix: the spec's 12 hour correlation time for the calibration_epoch class is too long for these backends. Treat detuning and over-rotation as usable only until the next stamp change. `expected_db` and the `stale` flag should assume ZZ-only evidence after a stamp change. Without the reset, 20 percent of patches scored below 0 decibans against the public values, and one group of 10 patches summed to minus 114.

## F3 ZZ is real and stable, but it varies little from pair to pair
- Kind: simulator preset far from hardware. Round: r01.
- What: 98 percent of pairs have the same sign. The 10th to 90th percentile of the magnitude is 3.6 to 13 kHz on ibm_fez, 3.2 to 4.8 on ibm_marrakesh, and 3.9 to 6.7 on ibm_kingston. The robust spread across ibm_fez is 2.4 kHz and the run-to-run difference is 0.6 kHz. The simulator draws a positive lognormal with median 8 kHz and log-sigma 0.6.
- How to spot it: compare the fitted ZZ histogram with `default_population`.
- Fix: set the preset from these numbers, including the sign under the model's convention. Expect simulated identity evidence against the `population` and `other` alternatives to drop. In an exploratory check, ZZ alone gave a median of 2 to 6 decibans per patch from 2 neighbour-excited Ramsey circuits against another patch, another device, or the population median. Against zero ZZ it gave 40.

## F4 Correlated readout is too small to use
- Kind: parameter not measurable. Round: r01.
- What: the mean fitted double-flip rate was 0.0002 to 0.0005 per backend. No pair out of 158 was 3 standard errors above zero, and back-to-back estimates did not correlate (r = -0.02). The preset is 0.003.
- Fix: move `roc` from a strong parameter to a nuisance term, or drop the double-flip statistics from the evidence. Keep the readout probe for measuring e0 and e1.

## F5 Public readout errors are stale, so beating the "public" alternative says little about identity
- Kind: hypothesis design and wording. Round: r01.
- What: with public values fixed, only 36 percent of patches fit. The readout statistics carried the misfit. Fitted e0 and e1 differ from the public numbers by 0.011 to 0.062 (root mean square). Any device beats its own published calibration for this reason alone.
- Fix: give e0 and e1 a wide prior in every hypothesis, including `enrolled`, or re-measure them inside each attestation. In the docs, do not present a large margin over `public` as proof of identity. The margins over `population` and `other:<id>` are the identity claim.

## F6 Some qubits have no published T1 or T2, and the SDK raises on them
- Kind: provider robustness. Round: r01.
- What: `properties().t1(q)` or `t2(q)` raises `BackendPropertyError` for ibm_fez 72, ibm_marrakesh 82, 94, and 130, and ibm_kingston 146.
- Fix: the IBM provider must catch the error per qubit and leave the value out. `topology.is_usable` already excludes a qubit with a missing value.

## F7 Gate and measurement times differ per backend
- Kind: spec text. Round: r01.
- What: sx is 6, 9, and 8 dt on ibm_fez, ibm_marrakesh, and ibm_kingston. Measurement is 415, 671, and 545 dt. Section 10 of the protocol lists the Torino numbers only. `timing_from_target` read all three correctly.
- Fix: say in section 10 that the numbers are per backend.

## F8 Full-width probe circuits do not run in local SamplerV2 on a fake backend
- Kind: spec text. Round: r01.
- What: a 156-qubit probe circuit fails with "a circuit requires more memory than max_memory_mb". The same circuits ran on Aer's matrix product state method.
- Fix: section 10 says `SamplerV2(mode=FakeTorino())` runs locally. Add that this holds only for compacted circuits.

## F9 Honest runs are overdispersed
- Kind: decision rule. Round: r01.
- What: back-to-back data under the enrolled fit had a median per-patch mean squared residual of 2.1 and a pooled variance of 13.7. Only 44 percent of patches were under 2.
- Fix: the `discrepancy` term is required on hardware. Calibrate it from a second job, not from the same job. Check that the goodness-of-fit gate at p >= 1e-4 passes honest hardware runs before shipping the threshold.

## F10 Detuning has a heavy tail
- Kind: simulator preset. Round: r01.
- What: median 6 kHz, standard deviation 27 kHz, and two ibm_fez qubits above 100 kHz. The preset is a normal with a 15 kHz standard deviation.
- Fix: use a heavy-tailed population prior for `delta`. The harness searches plus or minus 150 kHz and bounds the fit at 300 kHz, so larger values would be missed.

## F11 The WIP checkpoint has 2 failing tests
- Kind: build state. Round: r01.
- What: at `8063461`, `pytest -m "not slow"` gives 302 passed and 2 failed: `test_per_qubit_gate_duration_mismatch[amplify]` (0.0029 against a 0.002 target) and `test_against_stock_from_backend_noise_model` (KeyError 'e0:40').

## F12 On some devices ZZ cannot tell one pair from another
- Kind: hardware behaviour that limits the identity claim. Round: r02.
- What: on ibm_marrakesh the ZZ values of two jobs 3 hours apart correlate at 0.02 across pairs (Spearman 0.13). The values did not move. They sit between 3.2 and 4.8 kHz, and the run-to-run difference (median 0.57 kHz) is as large as the spread between pairs. With ZZ alone, ibm_marrakesh data preferred another ibm_marrakesh patch's values as often as its own (61 percent of patches at or below 0 decibans, 2 circuits each). ibm_kingston correlates at 0.84 and ibm_fez at 0.998.
- How to spot it: the population variance of `zz` in a fingerprint is not much larger than the mean estimate variance.
- Seen in: marrakesh against marrakesh_C.
- Fix: `attestability_db` and `expected_db` must be computed per device from its own fingerprint, never from a preset. After a calibration, an ibm_marrakesh attestation can still separate it from ibm_fez (median 111 decibans per patch on the full circuit set), but it cannot separate it from "some device with typical Heron ZZ". The docs must say that the strength of the claim depends on the device. More shots or longer delays per ZZ probe would shrink the fit noise.

## F13 Part of the detuning survives recalibration
- Kind: drift model too pessimistic in one place. Round: r02.
- What: after about 3 hours and at least one stamp change on every backend, detuning rank order still correlated with the first job (Spearman 0.74 on ibm_fez, 0.47 on ibm_marrakesh, 0.66 on ibm_kingston, 0.63 pooled). The median absolute change was 2 to 5 kHz, against a population spread of about 27 kHz with a heavy tail. Pearson stays low (0.25 pooled on ibm_fez) because a few qubits move a lot.
- How to spot it: Spearman well above Pearson for `delta` across a stamp change.
- Seen in: all three backends, first job against the 3 hour job.
- Fix: open. Resetting detuning to the full population prior after a stamp change throws away usable evidence. A partial reset (enrolled value with a variance of a few kHz, plus a heavy tail) would keep it. This needs more than two time points per backend before the constants can be set.

## F14 Pooled correlations hid a per-device failure
- Kind: grader design. Round: r02.
- What: the r02 prediction for `zz_repeat_r` pooled three backends and passed at 0.971. One backend was at 0.02.
- How to spot it: a pooled Pearson r that is far above the smallest per-backend value.
- Fix: from r03 on, every repeatability and identity metric is reported per backend, and predictions are per backend.

## F15 After a calibration, a default-size challenge cannot measure ZZ
- Kind: challenge design. Round: r03.
- What: with detuning reset to the population prior (28 kHz spread on ibm_fez), 200 replayed default attestations of an honest ibm_fez gave a median of 8 decibans against `population` and 3 percent ACCEPT. Impostor devices gave 33 to 45 percent REJECT and 0 percent ACCEPT. A Ramsey point with a neighbour excited measures detuning plus ZZ. Each patch gets about 3 random Ramsey points, so there is no reference to subtract.
- How to spot it: `identity_db.population` near 0 while `identity_db.public` is in the hundreds.
- Seen in: replay_honest_B, replay_honest_C and all 3 impostor configs, stand-in evidence code at 23ac1f5.
- Fix: give each patch a matched set: the same delay at 2 phases without a neighbour excited, and the same delay at 2 phases with one neighbour excited. The difference in phase is ZZ times the delay and does not depend on detuning. The stored enrollment jobs contain exactly these sets, so the design can be tested for free. Also raise `max_patches` from 10 to every enrolled patch. All patches of a conflict-free set fit in the same 4 circuits, so the QPU cost does not change.

## F16 A responder that returns noise is not rejected
- Kind: decision rule, design trade-off. Round: r03.
- What: with the junk mixture, random counts make every group junk under every hypothesis. The result is INCONCLUSIVE with about 0 decibans (2 of 30 control trials were REJECT, none ACCEPT). Before the mixture, one unstable qubit could reject an honest device (F1).
- Fix: open. Count junk groups and treat "most groups are junk" as its own outcome. The goodness-of-fit gate already fails in this case, which is why nothing was accepted.

## F17 The r02 proxy overstated ZZ evidence
- Kind: grader design. Round: r03, about the r02 grader.
- What: `zz_only()` in `r02_metrics.py` took detuning and readout values from a fit of the whole new job, then scored 2 circuits. A verifier never has that fit. The proxy reported 196 decibans for 10 patches where the marginal evidence is about 8.
- How to spot it: a metric that conditions on values fitted from the data it scores.
- Fix: done. From r03 on, identity numbers come from the feature's evidence code on only the statistics an attestation would hold.

## F18 An honest device was rejected in 1 percent of replayed trials
- Kind: open. Round: r03.
- What: 2 of 200 trials on fez_B data and 2 of 200 on fez_C data ended at or below minus 20 decibans against `population`.
- Fix: open. Find the patches involved and check whether their ZZ estimate moved or the screen missed them.

## F19 A device with typical ZZ can be accepted against a population prior that is too wide
- Kind: hypothesis design. Round: r04.
- What: with the paired design on all patches, 5 impostor trials of 1200 were ACCEPTED (4 with uniform delays, 1 with long delays). The accept threshold of 30 decibans promises at most 1 in 1000. The `population` alternative is a normal distribution with the mean and variance of the enrolled ZZ values. A few large ibm_fez values inflate that variance (sd 4.5 kHz), while most real pairs sit within about 1.5 kHz of each other. An impostor with typical values then fits many enrolled patches better than the wide prior does. Its mismatched patches are set aside as junk at a bounded cost.
- How to spot it: impostor trials with `identity_db.population` above 0 and several junk groups.
- Seen in: c2_paired_all and c3_paired_all_long, impostor configs.
- Fix: use the empirical distribution of the enrolled values as the `population` prior (a kernel density or a two-part mixture), not one normal. Enrol the other devices of the same family, so that `other:<id>` covers the real alternatives. Require that junk groups stay below a share of all groups before ACCEPT.

## F20 The goodness-of-fit gate ignores junk groups
- Kind: decision rule in the reference code. Round: r04.
- What: residuals of groups with a junk probability above 0.5 are left out of the chi-square. An impostor whose mismatched groups are all junk can then pass the gate on the groups that match by chance. The gate still failed 55 to 66 percent of impostor trials.
- Fix: add a cap on the junk share (see F19), or score the junk count itself against the 1 in 8 rate seen at enrollment.

F18 update (r04): the honest rejections under the default design came from single patches, target 84 in fez_B data (12 trials with a cost over 15 decibans) and target 12 in fez_C data (6 trials). Under the paired designs no honest trial was rejected and no patch cost over 15 decibans.

## F21 Impostor relabelling missed the readout probe's neighbour list
- Kind: harness. Round: r05.
- What: `relabel()` in `r03_replay.py` remapped `excite` but not the readout settings `pairs` and `nn_pairs`. r03 and r04 never drew readout probes. In r05 every c0_kingston trial raised "pairs must be at most two distinct neighbours".
- How to spot it: a cell with 100 percent ERROR and 0 seconds per trial.
- Seen in: c0_kingston, first run.
- Fix: done. The 40 error rows were discarded and the cell rerun.

## F22 The default challenge rejects the honest device after a few hours
- Kind: feature defect on real data. Round: r05.
- What: with the build session's evidence code and its default design (Ramsey 2, amplify 1, readout 1, 10 patches), fez_C data under the fez_A fingerprint gave REJECT in 20 of 40 trials and ACCEPT in 3. The readout probes cause it. In 12 trials scored per family, readout alone gave between minus 110 and plus 22 decibans against `population`, and Ramsey gave between minus 24 and plus 47. Readout errors move by 0.01 to 0.06 over hours (F5), and the enrolled prior allows a 21 percent relative change of a value near 0.01. Inside one calibration epoch, 3 of 40 honest trials were rejected. An ibm_kingston impostor reached up to plus 344 decibans against `population` in this design and escaped ACCEPT only through the goodness-of-fit gate.
- How to spot it: `per_family_db.readout` strongly negative on an honest run.
- Seen in: c0_honest and same_epoch_default.
- Fix: use the paired profile for any attestation that may follow a calibration: 40 of 40 honest ACCEPT and 80 of 80 impostor REJECT on the same data, and 3 of 3 and 2 of 2 live. For the default profile, set the readout weight to 0 or give e0 and e1 an absolute drift of about 0.02.

## F23 The enrollment fit screen is tuned to the simulator's model error
- Kind: wrong constant. Round: r05.
- What: `FIT_MODEL_SD = 2e-3` in `enroll.py`. A real 1024-shot quick enrollment on ibm_fez kept 6 of 12 patches. The dropped ones had a reduced chi-square of 2 to 5. Refits of the same job: 8 kept at 0.005, 11 kept at 0.01 and above. At 0.01 the one dropped patch is target 0, a qubit that changed frequency within minutes in r01. On the 512-shot stored job, every value from 0.002 to 0.02 keeps the same 31 of 36.
- How to spot it: `dropped` entries that say "bad residuals" with a chi-square only 2 to 5 times the degrees of freedom.
- Fix: set to 0.01 on the local branch. Verified by refit. A live check follows in r06.

## F24 A standard enrollment costs about a quarter of the free monthly allowance
- Kind: cost. Round: r05.
- What: `plan_enrollment(cal, "standard")` gives 489 circuits at 1024 shots on ibm_fez, estimated at 138 QPU seconds (134 on ibm_marrakesh, 116 on ibm_kingston). The Open Plan allows 600 seconds per 28 days. `quick` is 69 circuits and billed 21 seconds.
- Fix: open. One conflict-free set of about 36 patches costs 73 circuits, the same as `quick`, and gives 3 times the patches. All of them fit in one 4-circuit paired challenge. Make that the default and keep the 7-class version as `full`.

## F25 `Challenge.est_qpu_seconds` is about a fifth of what a small job bills
- Kind: cost estimate. Round: r05.
- What: 5 attestation jobs of 4 circuits and 512 shots each billed 3 seconds. `IBMProvider.estimate` said 2.55. `Challenge.est_qpu_seconds` said 0.55, because it has no per-job overhead.
- Fix: add the provider's fixed overhead to `Challenge.est_qpu_seconds`, or document it as shot time only.

## F26 19 tests fail on the build session's head on this machine
- Kind: environment. Round: r05, recounted after r12.
- What: at the build head `a15fdd7`, `pytest -m "not slow"` on macOS with Python 3.12 fails 13 process-isolation tests in `tests/adversary/test_adversary_isolation.py`, 5 tests in `test_adversary_harness.py`, and `test_redteam_score`. The build session reports the suite green, so these depend on its Linux environment. The local branch fails the same 19 and passes 786.
- How to spot it: run the failing files on a clean checkout of the build head before blaming a local change.
- Cause: two separate ones. The 13 isolation tests and `test_redteam_score` need Linux. The harness keeps an attacker process out of its memory with `prctl(PR_SET_DUMPABLE)` and checks it through `/proc`, and it refuses to start a module attacker where it cannot do that. The 5 harness tests and `test_cheat_works_without_isolation` assert scores measured once on Linux at 128 shots. The same seeds give other counts on macOS arm64. Across 8 seeds on this Mac, 18 of 32 honest runs cleared the accept line, so the pinned thresholds hold for the Linux draw only. Why the draws differ by platform was not traced. The package versions are the same on both.
- Fix: the Linux-only tests carry `needs_linux_isolation` or `linux_pinned_draws` from `tests/adversary/adversary_helpers.py` and are skipped elsewhere with the reason. `test_redteam_score` uses the built-in engine outside Linux.

## F27 A looser fit screen admits patches that later give negative evidence
- Kind: a local change that live data refuted. Round: r06.
- What: with `FIT_MODEL_SD` at 0.01 the live enrollment kept 11 of 12 patches where 0.002 kept 6. About 20 minutes later, with the paired profile, the 6-patch fingerprint gave ACCEPT at 94 and 78 decibans. The 11-patch fingerprint gave INCONCLUSIVE at 28 and 4, with goodness-of-fit p-values of 0.015 and 0.00002. `Challenge.expected_db` was 153 and 175.
- How to spot it: measured evidence far below `expected_db`, with a low goodness-of-fit p-value, on a fingerprint that kept patches with a reduced chi-square above 2.
- Seen in: B11p_honest0_fez, B11p_honest1_fez.
- Fix: reverted. F23 stands as an observation (half the patches are lost at 1024 shots), but the answer is not a looser screen. Open options: scale each patch's parameter covariance by its reduced chi-square, or enroll one conflict-free set of about 36 patches so that losing half still leaves 18 (F24).

## F28 The calibration stamp is not a recalibration of detuning
- Kind: drift model. Round: r06.
- What: the ibm_fez stamp changed from 15:07:44Z to 16:00:14Z. The 3 honest r05 attestations ran at 16:00:55Z to 16:01:14Z, after the new stamp's time. The provider still showed the old stamp then, so detuning was used as evidence, and all 3 were accepted at 121 to 158 decibans, close to the expected 146 to 160. Detuning had not moved. The new stamp became visible some time before 16:19Z.
- How to spot it: a strong ACCEPT with `stamp_changed` false on a job that ran after the next stamp's time.
- Seen in: r05 honest0_fez, honest1_fez, honest2_fez.
- Fix: open. Two consequences. First, the stamp is published late, so a verifier can treat detuning as valid across a real recalibration and reject an honest device. Second, not every stamp change moves detuning (see also F13), so a full reset throws away evidence. A safer rule is to let the data decide: evaluate the enrolled hypothesis both with and without the reset and report the smaller evidence. The paired profile does not depend on this at all.

## F29 Honest devices are rejected minutes after enrollment
- Kind: feature defect on hardware, the largest found. Round: r07.
- What: with `wide` fingerprints of 25 to 33 patches and the build session's evidence code, 4 of 6 honest paired attestations 3 to 7 minutes after enrollment were REJECTED: ibm_fez at minus 1051 and minus 1646, ibm_marrakesh at minus 6193 and minus 4808. Two causes. On ibm_fez one patch (target 19) had jumped in frequency. It cost 1100 to 1900 decibans and the other 23 patches gave plus 400 together. ibm_marrakesh had been recalibrated after enrollment and its published stamp had not changed yet, so the verifier trusted every enrolled detuning.
- How to spot it: a REJECT of thousands of decibans against `population` while `public` and `ideal` are positive, on a run with `stamp_changed` false.
- Seen in: r07 t0_honest0_fez, t0_honest1_fez, t0_honest0_marrakesh, t0_honest1_marrakesh. The 6-patch quick fingerprint of r05 did not hit it.
- Fix: done on the local branch, in 3 parts that were each regraded on the stored jobs. The enrolled hypothesis is a mixture fixed before the data (whole-device recalibration, or a per-group jump, r08). Every hypothesis allows a probe group to be junk (r09). The discrepancy comes from a separate honest job (r10, r11). After all 3, the same 6 runs are ACCEPT at plus 52 to plus 399, and the 3 cross-device runs are REJECT at minus 171 to minus 365.

## F30 The discrepancy from the enrollment job fails honest runs at the fit test
- Kind: wrong estimator on hardware. Round: r08, r10. Confirms F9 on live data.
- What: held-out circuits of the same job gave a Ramsey discrepancy of 0.0028 on ibm_fez, 0.0082 on ibm_kingston and 0.0145 on ibm_marrakesh. One honest paired job minutes later gave 0.018, 0.017 and 0.056. With the small values, honest ibm_fez runs with plus 290 to plus 360 decibans of evidence failed the goodness-of-fit test (p near 1e-6).
- Fix: `enroll.discrepancy_from_self_attestation` and `Verifier.apply_self_attestation`. One paired job of about 3 QPU seconds right after enrollment.

## F31 A recalibration between enrollment and self-attestation inflates the discrepancy
- Kind: defect in the r10 change. Round: r10.
- What: on ibm_marrakesh most targets had moved, and the median-based estimate came out at 0.117. That flattened all evidence, and an impostor run sat at only minus 41.
- Fix: done in r11. Targets whose median squared residual is over 25 variances are left out. The value became 0.056 and the impostor run minus 171.

## F32 Two local changes to the default profile were withdrawn
- Kind: local changes that the build session's tests refuted. Round: r07 to r09.
- What: readout weight 0 in the default profile removed the readout swing of F22, and on stored data the honest reject share fell from 0.5 to 0.175. It also weakened the rejection of the public-noise and ideal simulators in the adversary tests (minus 30 where the test asks for minus 100), because readout probes are strong evidence against a simulator of the published calibration. Giving `population` the measured readout values broke 7 simulator tests.
- Fix: both withdrawn. The default profile is as the build session wrote it. Real hardware gets the paired profile through the MCP tool's `auto`. F22 stays open for the default profile.

## F33 The mixture weakens the default profile against a device of the same family
- Kind: trade-off. Round: r08.
- What: in the simulator, another device of the same family answering a default-profile challenge went from REJECT at thousands of decibans to about minus 17, because the mixture forgives a detuning mismatch and the default profile barely measures ZZ. It was never accepted. With the paired profile the same impostor is rejected at under minus 50.
- Fix: `assess(robust=None)` uses the mixture for fingerprints whose provider is not simulated. The simulator keeps its exact single hypothesis, and the adversary harness is unchanged. The build session should add late stamps and jumping qubits to the simulated device and move the harness to the mixture.

## F34 After a recalibration, devices with similar ZZ on every pair give little evidence at 512 shots
- Kind: hardware limit, extends F12 to ibm_kingston. Round: r07 series.
- What: 1 hour after enrollment, with the final code: ibm_fez plus 135, ibm_marrakesh plus 31, ibm_kingston plus 4 (INCONCLUSIVE). The population spread of ZZ is 4.3 kHz on ibm_fez, 0.9 on ibm_kingston and 0.5 on ibm_marrakesh.
- Fix: tested in r12 with 2048 shots.

## F35 The hourly series lost its 2 hour and 3 hour points to a shared spend baseline
- Kind: harness. Round: r07 series, found in r14.
- What: the series loop passed `--baseline-used` from the start of r07 and `--cap 150`. Rounds r12 and r13 ran while it waited and spent from the same IBM account, so the guard saw 157 seconds spent and skipped all 6 later jobs. The loop still printed its DONE markers.
- How to spot it: `{"skipped": true, "reason": "cap"}` lines before a DONE marker, and no `attest_t2_*` files.
- Seen in: r07 t2 and t3, all 3 devices.
- Fix: r14 reran the 3 hour point with a fresh baseline. A waiting loop should read the usage at each wake-up and cap its own jobs only. The 2 hour point is lost.

## F36 One run per time point cannot separate drift from run-to-run spread
- Kind: eval design. Round: r14.
- What: ibm_kingston gave plus 4 at 1 hour, plus 55 at 70 minutes (2048 shots) and plus 69 at 3 hours. The r12 note that more shots rescued ibm_kingston rests on one pair of runs.
- Fix: measured in r16 on ibm_kingston. 3 runs at 1 hour gave plus 80, plus 114, plus 125. 3 runs at 2 hours gave plus 135, plus 95, plus 113. The spread is about 40 decibans. Not measured on ibm_fez or ibm_marrakesh.

## F37 An answer that follows no model avoided REJECT under the mixture
- Kind: security weakness in my r08 change, found by an independent code review in r17.
- What: the junk component has the same weight in every hypothesis, so a group that fits nothing adds about 0 decibans against every alternative. An all-zero answer to a paired challenge ended INCONCLUSIVE at exactly 0. Uniform noise gave minus 10 to minus 28 over 5 seeds, and 2 of the 5 avoided REJECT. The single hypothesis rejected the same all-zero answer at minus 37426. No path to ACCEPT was found.
- How to spot it: `groups_junk` close to `groups` with `min_db` near 0.
- Fix: a new alternative `unmodelled` (every group flat). The enrolled mixture loses 13 decibans to it for each group it has to call junk. The all-zero answer is now REJECT. The junk allowance for the fit test went from max(2, 20 percent) to max(1, 20 percent).

## F38 The calibrating run had no guards
- Kind: design gap in my r11 change, found by the same review.
- What: `apply_self_attestation` could be repeated, and each repeat on a drifted device raised the Ramsey discrepancy (0.001, 0.016, 0.024, 0.024, 0.032 at 30 minute steps in the simulator). It could run on a used challenge, long after enrollment, and after a stamp change. It overwrote the fingerprint, so every earlier certificate of that enrollment failed its hash check afterwards. It failed for a Verifier built with a key other than the home key.
- Fix: the step is allowed once per enrollment, on an unused and unexpired challenge, within 30 minutes of enrollment, before any certificate exists for the enrollment, and not after a stamp change. Otherwise it raises ProtocolError and changes nothing. The save passes the Verifier's own key. The log entry lists the calibrated families.

## F39 Review findings left open
- Kind: open items from the r17 review.
- Only Ramsey is calibrated by a paired calibrating run. A default-profile challenge (used with a payload) still carries the enrollment job's amplify and readout discrepancy. The texts now say so. No per-family state is reported.
- Certificates do not record whether the mixture was used or its priors. A change to those constants makes old hardware certificates fail `recomputed_evidence`.
- Quadrature checks and `per_family_db` come from the composite model over non-junk groups, not from the per-group models that produce `identity_db`.
- The reset prior follows the responder's claimed stamp. The gain from choosing it is at most 2.6 decibans.
- `paired` with a payload fails with a "multiple of 4" error. The MCP tool's `auto` avoids it.
- `apply_self_attestation` takes no lock.
