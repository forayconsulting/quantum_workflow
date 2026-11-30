# Prediction log

## Round r01 (2026-11-29)

9 of 18 predictions landed inside their bands. There was no earlier round, so there is no naive "same as last round" guess to compare with.

| Metric | Config | Predicted (band) | Measured | Verdict | Closer |
|---|---|---|---|---|---|
| jobs_done | all | 5 (5 to 5) | 5 | hit | |
| stage1_fit_share | first job per backend | 0.30 (0.10 to 0.50) | 0.36 | hit | The Why was wrong, see below |
| t2star_over_public_t2 | first job per backend | 0.5 (0.25 to 0.75) | 0.84 | miss | Public T2 is close to the Ramsey decay time |
| stage2_fit_share | first job per backend | 0.70 (0.50 to 0.90) | 0.84 | hit | |
| delta_median_khz | first job per backend | 3 (1 to 10) | 6.2 | hit | The tail is heavy: standard deviation 27 kHz, largest 176 kHz |
| zz_median_khz | first job per backend | 1 (0.1 to 3) | 4.6 | miss | The spec preset of 8 kHz was closer than Claude |
| zz_significant_share | first job per backend | 0.5 (0.25 to 0.75) | 0.97 | miss | |
| eps_median_rad | first job per backend | 0.003 (0.001 to 0.008) | 0.0036 | hit | |
| roc_significant_share | first job per backend | 0.10 (0 to 0.20) | 0.00 | hit | |
| repeat_r_delta_back_to_back | fez_A, fez_A2 | 0.90 (0.80 to 1.0) | 0.97 | hit | |
| repeat_r_delta_40min | fez_A, fez_B | 0.70 (0.50 to 0.90) | 0.26 | miss | ibm_fez recalibrated between the two jobs. Spearman is 0.67 |
| repeat_r_eps_back_to_back | fez_A, fez_A2 | 0.80 (0.65 to 0.95) | 0.81 | hit | |
| repeat_r_zz_back_to_back | fez_A, fez_A2 | 0.70 (0.45 to 0.95) | 0.997 | miss | ZZ repeats far better than predicted. It is 0.998 across the recalibration too |
| proxy_db_vs_public_per_patch | fez_A2 under fez_A | 100 (30 to 400) | 10179 | miss | |
| proxy_db_vs_other_patch | fez_A2 under fez_A | 80 (30 to 400) | 6273 | miss | |
| proxy_db_vs_other_device | fez_A2 under fez_A | 80 (30 to 400) | 7264 | miss | |
| enrolled_residual_variance | fez_A2 under fez_A | 2.5 (1.5 to 5.0) | 13.7 | miss | The median patch is 2.1. Four unstable qubits carry the rest |
| billed_over_estimate | all | 1.3 (1.0 to 1.6) | 1.18 | hit | Each job billed 12 or 13 seconds against 10.2 estimated |

Total billed: 61 QPU seconds against a 120 second cap.

### Which Why broke

- "IBM's public T2 comes from an echo experiment, and Ramsey decay is usually faster." The fitted Ramsey decay time was 0.84 of the public T2 at the median. The stage 1 misfit came from readout. Fitted e0 and e1 differ from the public values by 0.01 to 0.06 (root mean square) per backend.
- "Heron devices use tunable couplers that suppress idle ZZ." The fitted rate with a neighbour excited was 3 to 7 kHz on nearly every pair, with the same sign on 98 percent of pairs. Claude assumed a smaller value and a wider spread.
- "At 1 kHz the phase over 20 microseconds is 0.13 rad." The rate is about 5 times larger, so almost every pair is resolved.
- "Qubit frequencies wander over tens of minutes, and a recalibration may land in between." A recalibration did land, and it moved detuning much more than wandering would. The calibration stamp changed from 02:37 to 04:09 Pacific.
- "A few kHz of detuning moves Ramsey points by many standard errors." True, but the proxy has no marginalisation and the full enrollment set has 73 circuits, so the totals are in the thousands of decibans. The band assumed a default-size attestation.
- "Fit error and drift add to binomial noise." Four qubits changed frequency by 16 to 70 kHz between back-to-back jobs or did not fit the model at all. Claude did not predict unstable qubits.

## Round r02 (2026-11-29)

14 of 14 predictions landed inside their bands. The bands were wide, so this is a weak pass. The naive "same as last round" guess was closer on 4 metrics, the prediction was closer on 4, and 6 were ties or had no naive value.

| Metric | Config | Predicted (band) | Measured | Same as last round | Verdict | Closer |
|---|---|---|---|---|---|---|
| jobs_done | all | 3 (3 to 3) | 3 | none | hit | tie |
| backends_recalibrated | all | 3 (2 to 3) | 3 | none | hit | tie |
| zz_repeat_r | pooled | 0.99 (0.97 to 1.0) | 0.971 | 0.998 | hit | prediction |
| zz_median_abs_diff_khz | pooled | 0.6 (0.4 to 1.0) | 0.52 | 0.6 | hit | tie |
| delta_spearman | pooled | 0.5 (0.25 to 0.75) | 0.63 | 0.67 | hit | naive |
| eps_spearman | pooled | 0.6 (0.35 to 0.85) | 0.69 | 0.70 | hit | naive |
| unstable_screen_count | fez | 4 (3 to 6) | 5 | none | hit | tie |
| full_model_share_le_0_vs_public | fez_C under fez_A | 0.25 (0.10 to 0.40) | 0.22 | 0.20 | hit | naive |
| zz_only_share_le_0_vs_other_patch | fez_C | 0.30 (0.15 to 0.45) | 0.24 | 0.32 | hit | prediction |
| zz_only_share_le_0_vs_other_patch_screened | fez_C | 0.28 (0.10 to 0.45) | 0.21 | none | hit | tie |
| zz_only_ten_patch_db_vs_other_patch | fez_C | 70 (20 to 200) | 196 | 74 | hit | naive |
| zz_only_full_set_db_vs_other_device | marrakesh_C | 150 (50 to 400) | 111 | 159 | hit | prediction |
| zz_only_full_set_share_le_0_vs_other_device | marrakesh_C | 0.15 (0.03 to 0.30) | 0.13 | 0.15 | hit | prediction |
| billed_over_estimate | all | 1.18 (1.10 to 1.30) | 1.18 | 1.18 | hit | tie |

Total billed: 37 QPU seconds against a 60 second cap. Running total: 98 of 300.

### Which Why broke

No prediction missed. Two Why lines were still wrong in a way the pooled numbers hide.

- "Same as last round. ZZ did not move across one recalibration." This held on ibm_fez (r = 0.998). It did not hold on ibm_marrakesh, where the pair-to-pair correlation between the two jobs was 0.02 (Spearman 0.13). ZZ on ibm_marrakesh did not drift. Its values sit in a 3.2 to 4.8 kHz range, and the run-to-run fit noise of 0.57 kHz is about as large as the differences between pairs. ibm_kingston was in between at 0.84. The pooled 0.971 passed because ibm_fez has a few large values that dominate the correlation.
- "Two or more recalibrations should lower it." Detuning rank order held at 0.63 after 3 hours, about the same as after one recalibration (0.67). Part of each qubit's detuning comes back after every calibration.

## Round r03 (2026-11-29)

5 of 11 scored predictions landed in band. 10 live predictions were not run and are not scored. At 15:18Z the build session pushed its own `enroll.py`, `evidence.py`, `protocol.py` and `providers/ibm.py`, so spending QPU seconds on the stand-in modules written for this round would have tested code that will not ship. The replay part cost nothing and ran in full. There is no naive guess this round, because the grader changed from a proxy to the feature's own verdicts.

| Metric | Config | Predicted (band) | Measured | Verdict |
|---|---|---|---|---|
| replay_patches_kept | replay_enroll | 31 (29 to 33) | 32 | hit |
| replay_discrepancy_ramsey | replay_enroll | 0.03 (0.01 to 0.06) | 0.016 | hit |
| replay_honest_reject_share | honest B and C | 0.0 (0 to 0.02) | 0.01 and 0.01 | hit, but 2 honest trials in each 200 were rejected |
| replay_honest_accept_share_B | honest B | 0.75 (0.50 to 0.95) | 0.025 | miss |
| replay_honest_accept_share_C | honest C | 0.75 (0.50 to 0.95) | 0.03 | miss |
| replay_honest_population_db_B | honest B | 60 (25 to 130) | 8 | miss |
| replay_honest_gof_pass_share | honest B and C | 0.90 (0.70 to 1.0) | 1.0 and 1.0 | hit |
| replay_impostor_accept_share | 3 impostor configs | 0.0 (0 to 0.01) | 0.0, 0.0, 0.0 | hit |
| replay_impostor_reject_share_marrakesh | impostor marrakesh | 0.95 (0.80 to 1.0) | 0.325 | miss |
| replay_impostor_reject_share_kingston | impostor kingston | 0.95 (0.80 to 1.0) | 0.445 | miss |
| replay_impostor_reject_share_shuffled | impostor shuffled | 0.90 (0.70 to 1.0) | 0.36 | miss |
| 10 live metrics | live_fez, live_marrakesh, live_cross | see r03.yaml | not run | not scored |

Total billed: 0 QPU seconds. Running total: 98 of 300.

### Which Why broke

- "After a stamp change only ZZ counts. About 19 ZZ probes per attestation at a few decibans each should usually clear 30." The few decibans came from the r02 proxy, which took detuning from a fit of the full 73-circuit job and then scored ZZ. A real attestation has about 3 Ramsey points per patch and no other knowledge of the detuning after a reset. One Ramsey point with a neighbour excited measures detuning plus ZZ. Without a reference point at the same delay, the two cannot be separated. The median evidence against `population` was 8 decibans.
- "Another device's ZZ values differ from the enrolled ones by several standard errors on most pairs." True, and for the same reason it could not be seen. The impostor's detuning is also unknown, so its ZZ is not measured either. Impostors were never accepted, but only 33 to 45 percent were rejected.
- "The screen removes unstable patches and the junk mixture bounds what one bad group can cost." The share stayed inside the band, but 4 honest trials of 400 fell below minus 20 decibans. The cause is not yet known.

## Round r04 (2026-11-29)

16 of 17 predictions landed in band. The naive "same as last round" guess (the c0 numbers) would have missed every changed config, so the predictions beat it by a wide margin this round. Cost: 0 QPU seconds.

| Metric | Config | Predicted (band) | Measured | Same as last round | Verdict | Closer |
|---|---|---|---|---|---|---|
| c0_control | c0_default | identical to r03 | identical on all 5 sources | same | hit | tie |
| honest_population_db_median | c1_paired_10 | 20 (8 to 40) | 22 | 9 | hit | prediction |
| honest_population_db_median | c2_paired_all | 65 (30 to 110) | 77 | 9 | hit | prediction |
| honest_population_db_median | c3_paired_all_long | 150 (70 to 250) | 136 | 9 | hit | prediction |
| honest_accept_share | c1_paired_10 | 0.20 (0.05 to 0.45) | 0.275 | 0.03 | hit | prediction |
| honest_accept_share | c2_paired_all | 0.90 (0.70 to 1.0) | 0.995 | 0.03 | hit | prediction |
| honest_accept_share | c3_paired_all_long | 0.97 (0.85 to 1.0) | 1.0 | 0.03 | hit | prediction |
| honest_accept_share_B_c3 | c3_paired_all_long | 0.97 (0.85 to 1.0) | 1.0 | 0.025 | hit | prediction |
| honest_reject_share | c1_paired_10 | 0.01 (0 to 0.03) | 0.0 | 0.01 | hit | tie |
| honest_reject_share | c2_paired_all | 0.0 (0 to 0.01) | 0.0 | 0.01 | hit | prediction |
| honest_reject_share | c3_paired_all_long | 0.0 (0 to 0.01) | 0.0 | 0.01 | hit | prediction |
| impostor_accept_share | c1_paired_10 | 0.0 (0 to 0.01) | 0.0 | 0.0 | hit | tie |
| impostor_accept_share | c2_paired_all | 0.0 (0 to 0.01) | 0.01 (shuffled), 0.005, 0.005 | 0.0 | hit, but 4 impostor trials of 600 were accepted | naive |
| impostor_accept_share | c3_paired_all_long | 0.0 (0 to 0.01) | 0.005 (kingston), 0, 0 | 0.0 | hit, but 1 impostor trial of 600 was accepted | naive |
| impostor_reject_share_c3 | marrakesh | 0.95 (0.80 to 1.0) | 0.845 | 0.325 | hit | prediction |
| impostor_reject_share_c3 | kingston | 0.95 (0.80 to 1.0) | 0.73 | 0.445 | miss | prediction |
| impostor_reject_share_c3 | shuffled | 0.97 (0.85 to 1.0) | 0.95 | 0.36 | hit | prediction |
| impostor_reject_share_c2_shuffled | c2_paired_all | 0.90 (0.70 to 1.0) | 0.855 | 0.36 | hit | prediction |

### Which Why broke

- "Typical ZZ differences between devices or patches are 2 to 6 kHz." This is true for ibm_fez against itself. ibm_kingston values sit in a 3.9 to 6.7 kHz range that overlaps many ibm_fez pairs, so 27 percent of ibm_kingston impostor trials ended INCONCLUSIVE or better.
- "An impostor's ZZ is now measured, and it differs from the enrolled values." It did not differ enough in 5 trials of 1200. See F19.

## Round r05 (2026-11-29)

18 of 22 predictions landed in band. This was the first round on the build session's own code. The naive guess (r04's reference-code numbers) was closer on the paired design's honest numbers, and the predictions were closer on enrollment and cost. Cost: 36 QPU seconds (21 for enrollment, 3 for each of 5 attestations). Running total: 134 of 300.

| Metric | Config | Predicted (band) | Measured | Same as last round | Verdict | Closer |
|---|---|---|---|---|---|---|
| patches_kept | enroll_same_job | 28 (22 to 33) | 31 | 32 | hit | naive |
| unstable_targets_kept | enroll_same_job | 2 (1 to 3) | 1 (target 96) | none | hit | |
| discrepancy_ramsey_same_job | enroll_same_job | 0.02 (0.005 to 0.05) | 0.008 | 0.016 | hit | naive |
| discrepancy_ramsey_second_job | enroll_second_job | 0.08 (0.04 to 0.2) | 0.041 | 0.016 | hit | naive |
| same_epoch_honest_reject_share | same_epoch_default | 0.30 (0.08 to 0.60) | 0.075 | none | miss | |
| same_epoch_honest_accept_share | same_epoch_default | 0.50 (0.20 to 0.80) | 0.75 | none | hit | |
| c0_honest_accept_share | c0_default | 0.05 (0 to 0.20) | 0.075 | 0.03 | hit | prediction |
| c3_honest_accept_share | c3_paired_all_long | 0.75 (0.40 to 1.0) | 1.0 | 1.0 | hit | naive |
| c3_honest_reject_share | c3_paired_all_long | 0.02 (0 to 0.15) | 0.0 | 0.0 | hit | naive |
| c3_honest_population_db_median | c3_paired_all_long | 70 (20 to 150) | 172 | 136 | miss | naive |
| c3_impostor_reject_share | kingston | 0.97 (0.85 to 1.0) | 1.0 | 0.73 | hit | prediction |
| c3_impostor_reject_share | shuffled | 0.97 (0.85 to 1.0) | 1.0 | 0.95 | hit | prediction |
| c3_impostor_accept_share | 80 trials | 0.0 (0 to 0) | 0.0 | 0.005 | hit | prediction |
| c0_kingston_reject_share | c0_default | 0.5 (0.25 to 0.80) | 0.75 | 0.445 | hit | tie |
| standard_enrollment_estimate_s | plan_cost | 150 (90 to 230) | 138 | none | hit | |
| quick_enrollment_estimate_s | plan_cost | 26 (20 to 32) | 21.2 | none | hit | |
| live_code_fixes_needed | live | 1 (0 to 3) | 0 | none | hit | |
| live_enrollment_billed_s | live | 29 (24 to 36) | 21 | none | miss | |
| live_patches_kept | live | 10 (7 to 12) | 6 | none | miss | |
| live_honest_accept | live | 2 (1 to 3) | 3 of 3 | none | hit | |
| live_cross_reject | live | 2 (2 to 2) | 2 of 2 | none | hit | |
| live_attestation_billed_s | live | 2 (1 to 4) | 3 | none | hit | |

The c0_kingston cell first ran with a harness bug (F21). The 40 error rows were discarded and the cell was rerun. No other number changed.

Not predicted, and the largest result of the round: under the default design after a calibration, the build session's evidence code REJECTED the honest ibm_fez in 20 of 40 trials (F22).

### Which Why broke

- "A kept target that jumped between jobs gives hundreds of negative decibans when a Ramsey probe lands on it." The build fit dropped 4 of the 5 unstable targets by itself, so only target 96 was left. 3 honest trials of 40 were still rejected.
- "Without a junk mixture, the 2 or 3 groups per trial that do not follow the model cost more than in the reference code." The opposite happened. The build code's exact marginal likelihood and beta-binomial spread gave more evidence than the reference code (172 against 136 decibans), with no honest rejection.
- "The quick estimate times the 1.18 ratio from r01 and r02." The build code's estimate uses the longest circuit for every circuit and adds 2 seconds, which already covers the overhead. Billed and estimated matched at 21 seconds.
- "Same drop rate as the replay." The live job used 1024 shots, the replay data 512. With twice the shots the same model error is twice as significant, and the fit screen allows only 0.002 (F23).

## Round r06 (2026-11-29)

5 of 11 predictions landed in band. The naive guess was closer on the paired profile's evidence per patch, and nothing predicted the two results that matter most (F27, F28). Cost: 24 QPU seconds for 8 attestation jobs of 3 seconds each. Running total: 158 of 300.

The calibration stamp had already changed to 16:00:14Z when the watcher first looked at 16:19Z, so the jobs ran about 20 minutes after it and about 22 minutes after the enrollment job.

| Metric | Config | Predicted (band) | Measured | Same as last round | Verdict | Closer |
|---|---|---|---|---|---|---|
| stamp_changed_seen | paired runs | 5 (5 to 5) | 6 of 6 | none | miss | The prediction miscounted. There were 6 paired runs, and all 6 saw the change |
| A6_paired_expected_db | A6_paired | 33 (15 to 60) | 81 | none | miss | |
| A6_paired_population_db | A6_paired | 33 (10 to 70) | 86 (94 and 78) | 121 to 158 inside one epoch | miss | naive |
| A6_paired_accept | A6_paired | 1 (0 to 2) | 2 of 2 | 3 of 3 | hit | naive |
| B11_paired_population_db | B11_paired | 60 (25 to 110) | 16 (28 and 4) | none | miss | |
| B11_paired_accept | B11_paired | 2 (1 to 2) | 0 of 2, both INCONCLUSIVE | none | miss | |
| honest_paired_reject | A6 and B11 | 0 (0 to 0) | 0 of 4 | 0 | hit | tie |
| A6_default_accept | A6_default | 0 (0 to 1) | 2 of 2 | 0.075 share in replay | miss | |
| A6_default_reject | A6_default | 1 (0 to 2) | 0 of 2 | 0.5 share in replay | hit | prediction |
| cross_reject | A6 and B11 cross | 2 (2 to 2) | 2 of 2 (minus 629 and minus 756) | 2 of 2 | hit | tie |
| attestation_billed_s | all | 3 (2 to 4) | 3 | 3 | hit | tie |

### Which Why broke

- "The replay gave 5.5 decibans per patch from ZZ alone. 6 patches." The live fingerprint came from a 1024-shot job and kept only the 6 best-fitting patches. Each gave about 14 decibans.
- "11 patches at 5.5 decibans each." The 5 extra patches gave negative evidence. A fit that passes a looser test at enrollment does not predict later data (F27). `expected_db` said 153 and 175 for these two challenges, so it did not see the problem either.
- "The default design cannot measure ZZ after a reset, and its readout probes cost evidence." With only 6 patches, each patch gets 4 probes, not about 1.3, so some detuning information comes back. The larger effect is readout: in one run the readout family gave 163 of the 177 decibans against `population`. The `population` hypothesis uses the stale published readout errors and the `enrolled` one uses the values measured 20 minutes earlier. That is knowledge of readout errors. It is not device identity, and in the 3-hour replay the same probes cost up to 110 decibans (F22).

## Rounds r07 to r11 (2026-11-29)

These five rounds form one chain. r07 was live. r08 to r11 each changed one thing in the evidence or the enrollment and regraded the stored live jobs for free.

| Round | Change | In band | Headline |
|---|---|---|---|
| r07 | `wide` enrollment on 3 devices, live | 8 of 14 | With the build session's evidence, 4 of 6 honest runs minutes after enrollment were REJECTED |
| r08 | Enrolled hypothesis as a reset mixture | 6 of 8 | ibm_fez went from minus 1051 and minus 1646 to plus 355 and plus 292, but failed the fit test. ibm_marrakesh still rejected |
| r09 | Junk component per probe group | 5 of 8 | ibm_marrakesh went to plus 51 and minus 39. ibm_fez still failed the fit test |
| r10 | Discrepancy from one honest self-attestation job | 6 of 7 so far | 6 of 6 honest runs ACCEPT, 3 of 3 cross runs REJECT. The ibm_marrakesh value came out at 0.117, which is too large |
| r11 | Leave moved targets out of that calibration | 7 of 7 | 6 of 6 honest ACCEPT (52 to 399 decibans), 3 of 3 cross REJECT (minus 171 to minus 365) |

Cost: 95 QPU seconds for r07 t0 (3 enrollments at 24, 20 and 24, and 9 attestations at 3). r08 to r11 cost nothing. The hourly series of r07 is scored when it ends.

### r07 detail

| Metric | Predicted (band) | Measured | Verdict |
|---|---|---|---|
| replay_noreadout_reject_share | 0.10 (0 to 0.25) | 0.175 | hit |
| replay_noreadout_accept_share | 0.10 (0 to 0.30) | 0.30 | hit |
| enroll_billed_s | 24 (21 to 28) | 24, 20, 24 | 2 of 3. ibm_marrakesh needed 63 circuits, not 79 |
| patches_kept fez | 18 (12 to 26) | 26 | hit |
| patches_kept marrakesh | 18 (10 to 28) | 25 | hit |
| patches_kept kingston | 18 (10 to 28) | 33 | miss |
| others_available | 2 (2 to 2) | 1 or 2 | miss. The ibm_fez results listed only ibm_kingston |
| t0_honest_accept fez | 2 (2 to 2) | 0, both REJECT | miss |
| t0_honest_accept marrakesh | 2 (1 to 2) | 0, both REJECT | miss |
| t0_honest_accept kingston | 2 (1 to 2) | 1, the other INCONCLUSIVE | hit |
| t0_cross_reject | 3 (3 to 3) | 3 | hit |

### Which Why broke

- r07, "Inside one calibration detuning counts as evidence on every device." It counted against the honest device. On ibm_fez one patch of 24 had jumped in frequency and cost 1100 to 1900 decibans. ibm_marrakesh had been recalibrated between enrollment and attestation, 7 minutes apart, and the stamp did not show it.
- r07, "The strict screen kept half the patches of the 1024-shot quick job." The wide sets kept 26 of 36, 25 of 36 and 33 of 37. The quick profile takes the 12 lowest-numbered patches, which were worse than average on ibm_fez that hour.
- r08, "23 patches gave plus 350 to plus 400 together, and patch 19 becomes about 0." The evidence came out as predicted. The verdict did not, because the goodness-of-fit test failed at p near 1e-6. The discrepancy from the enrollment job's own held-out circuits was 0.003 for Ramsey on ibm_fez.
- r09, "On ibm_marrakesh 3 or 4 patches of 23 carried all the negative evidence." One of the two runs still ended at minus 39. The cause was again the small discrepancy, not the junk patches.
- r10, "The median is lower." On ibm_marrakesh most targets had moved, so the median was a moved target and the value came out at 0.117.

## Round r12 (2026-11-29)

4 of 6 predictions landed in band. Cost: 19 QPU seconds for 4 jobs at 2048 shots (4, 5, 5 and 5). Running total: 281.

| Metric | Config | Predicted (band) | Measured | Same as last round (512 shots) | Verdict | Closer |
|---|---|---|---|---|---|---|
| population_db_2048 | fez | 250 (150 to 400) | 143 | 135 | miss | naive |
| population_db_2048 | kingston | 80 (30 to 160) | 55 | 4 | hit | prediction |
| population_db_2048 | marrakesh | 90 (40 to 170) | 32 | 31 | miss | naive |
| honest_accept_2048 | all 3 | 3 (2 to 3) | 3 | 2 | hit | prediction |
| cross_reject_2048 | kingston challenge on marrakesh | 1 (1 to 1) | 1, at minus 206 | none | hit | |
| billed_s_2048 | per job | 5 (4 to 7) | 4 to 5 | 3 | hit | prediction |

### Which Why broke

- "Four times the shots halves the measurement noise on ZZ." The noise that limits the evidence is no longer shot noise. The discrepancy is 0.018 on ibm_fez and 0.056 on ibm_marrakesh, against a binomial standard deviation of 0.011 at 2048 shots. Only ibm_kingston, with a discrepancy of 0.017 and little evidence to start from, gained.

## Round r13 (2026-11-29)

7 of 7 predictions landed in band. Cost: 34 QPU seconds (24 for enrollment, 3, 3 and 4 for the attestations). Running total: 315.

The whole flow ran through the product's MCP tool functions on ibm_fez, with its default credential path and its own 40 second cost guard: `enroll_device(profile="wide")`, `create_challenge` (which chose the paired profile), `submit_challenge`, `verify_result(calibrate=True)`, then two more challenges.

| Metric | Predicted (band) | Measured | Same as last round | Verdict |
|---|---|---|---|---|
| code_fixes_needed | 1 (0 to 2) | 0 | none | hit |
| enroll_billed_s | 24 (21 to 28) | 24 | 24 | hit |
| patches_kept | 26 (18 to 32) | 28 of 36 | 26 | hit |
| calibrating_run_verdict_accept | 1 (1 to 1) | 1, at plus 478 | none | hit |
| second_run_accept | 1 (1 to 1) | 1 | 6 of 6 in the regrade | hit |
| second_run_population_db | 350 (150 to 500) | 353 | 353 to 389 | hit |
| total_billed_s | 30 (27 to 36) | 30 for the predicted steps, 34 with an extra 2048-shot run | none | hit |

Not predicted: a third run at 2048 shots was ACCEPT at plus 497. The enrollment job's own Ramsey discrepancy was 0.001, the floor. The calibrating run raised it to 0.015.

## Round r14 (2026-11-29)

5 of 6 predictions landed in band. Cost: 9 QPU seconds. Running total: 324.

One honest paired attestation per device at 512 shots, about 185 minutes after the r07 enrollment, on the self-calibrated fingerprints.

| Metric | Config | Predicted (band) | Measured | Same as last round (1 hour) | Verdict | Closer |
|---|---|---|---|---|---|---|
| honest_accept | all 3 | 2 (1 to 3) | 3 | 2 | hit | naive and prediction tie |
| honest_reject | all 3 | 0 (0 to 0) | 0 | 0 | hit | tie |
| fez_population_db | fez | 125 (70 to 200) | 130 | 135 | hit | prediction |
| marrakesh_population_db | marrakesh | 28 (5 to 60) | 41 | 31 | hit | naive |
| kingston_population_db | kingston | 6 (-10 to 30) | 69 | 4 | miss | prediction, by 2 |
| billed_s_per_job | per job | 3 (2 to 5) | 3 | 3 | hit | tie |

### Which Why broke

- "Same as 1 hour. Kingston ZZ values barely differ between pairs." The 1 hour value of plus 4 was the low one. ibm_kingston gave plus 55 at 70 minutes with 2048 shots and plus 69 at 3 hours with 512 shots. One run per time point cannot say how much a single run varies, so the 1 hour INCONCLUSIVE may be run-to-run spread and not a property of the device.

### The r07 and r10 series predictions

The 2 hour and 3 hour jobs of the r07 series never ran. The harness counted the round's spend from the r07 baseline, which by then included the r12 and r13 jobs, and its cap of 150 skipped all 6 (F35). The series predictions are scored on the points that exist: 1 hour from the series and 3 hours from this round.

| Metric | Predicted (band) | Measured | Verdict |
|---|---|---|---|
| r10 honest_accept of 9 | 6 (4 to 9) | 5 of 6 run | not scorable, 3 runs missing |
| r10 honest_reject of 9 | 0 (0 to 1) | 0 of 6 run | hit on the runs that exist |

The r07 series predictions assumed the code of that round, so they are scored on the legacy column of `spe/evals/results/r14/regrade.json` (1 hour and 3 hour points only):

| Metric | Predicted (band) of 3 | Legacy, of 2 run | Verdict |
|---|---|---|---|
| fez accept | 3 (2 to 3) | 2 (plus 140, plus 142) | hit |
| kingston accept | 2 (1 to 3) | 0 (REJECT minus 129, INCONCLUSIVE plus 19) | miss |
| marrakesh accept | 1 (0 to 3) | 1 (INCONCLUSIVE 0, ACCEPT plus 39) | hit |
| honest reject | 0 | 1 (ibm_kingston at 1 hour) | miss |
| fez population db | 150 (70 to 300) | 140 and 142 | hit |

Under the current code the same 6 runs are 5 ACCEPT and 1 INCONCLUSIVE, with no REJECT.

## Round r15 (2026-11-29)

9 of 9 predictions landed in band. Cost: 36 QPU seconds. Running total: 360.

The MCP tools now report whether a hardware enrollment has had its calibrating run. The script on ibm_kingston calibrated only when `create_challenge` returned `calibration_pending`, then ran 3 honest attestations back to back at 512 shots.

| Metric | Predicted (band) | Measured | Same as last round | Verdict |
|---|---|---|---|---|
| code_fixes_needed | 0 (0 to 1) | 0 | 0 | hit |
| needs_calibration_after_enroll | 1 (1 to 1) | 1 | none | hit |
| calibration_pending_sequence_correct | 1 (1 to 1) | 1 (true, false, false, false) | none | hit |
| patches_kept | 29 (20 to 34) | 31 of 36 | 29 | hit |
| calibrating_run_accept | 1 (1 to 1) | 1, at plus 377 | 1 | hit |
| attest_accept_of_3 | 3 (2 to 3) | 3 | 6 of 6 | hit |
| attest_population_db_median | 330 (150 to 500) | 389 | 350 | hit |
| attest_min_db_spread | 60 (10 to 150) | 58 (386, 389, 444) | 36 on ibm_fez | hit |
| total_billed_s | 36 (32 to 42) | 36 | none | hit |

The calibrating run raised the Ramsey discrepancy from 0.006 to 0.015. Minutes after enrollment, 3 single runs spread over 58 decibans around plus 389, so run-to-run spread is about 15 percent of the evidence there. This does not yet answer F36, which is about runs after a recalibration.

## Round r17 (2026-11-29)

4 of 4 predictions landed in band. Cost: 0 QPU seconds. Running total: 360.

An independent review of the source diff found 12 issues (F37, F38, F39). The fixes were regraded on all 32 stored hardware attestations against the r14 regrade.

| Metric | Predicted (band) | Measured | Verdict |
|---|---|---|---|
| verdict_flips_honest | 0 (0 to 1) | 0 of 24 | hit |
| verdict_flips_cross | 0 (0 to 0) | 0 of 8 | hit |
| cross_min_db_lower_count | 3 (0 to 12) | 0 | hit |
| honest_min_db_moved_count | 0 (0 to 2) | 0 | hit |

After the fixes: 23 of 24 honest runs ACCEPT and 1 INCONCLUSIVE, 7 of 8 cross runs REJECT and 1 INCONCLUSIVE (the r05 quick-profile run recorded earlier). The new alternative never set the minimum on a stored run, since even the cross runs follow some device model on most groups. In the simulator an all-zero answer went from INCONCLUSIVE at 0 to REJECT.

Full fast suite: 790 pass and 19 fail. The 19 are the ones that fail on the build session's untouched head on this Mac. One new test of mine failed once in the full run because it asserted ACCEPT on a simulated device that an earlier test had recalibrated. The assertion was wrong and is fixed.

## Round r16 (2026-11-29)

6 of 6 predictions landed in band. Cost: 18 QPU seconds. Running total: 378.

3 honest paired attestations at 512 shots on the calibrated ibm_kingston enrollment of r15, at about 1 hour and again at about 2 hours. The runs used the code with the r17 review fixes, since those were in the working tree by then.

| Metric | Predicted (band) | Measured | Same as last round | Verdict |
|---|---|---|---|---|
| accept_of_6 | 5 (3 to 6) | 6 | 3 of 3 minutes after | hit |
| reject_of_6 | 0 (0 to 0) | 0 | 0 | hit |
| recalibrated_by_1h | 1 (0 to 1) | 1 | 1 in r07 | hit |
| population_db_median_1h | 60 (15 to 200) | 114 (80, 114, 125) | 389 before the recalibration | hit |
| spread_within_time_point | 40 (10 to 90) | 44 at 1 hour, 40 at 2 hours (135, 95, 113) | 58 | hit |
| billed_s_total | 18 (16 to 22) | 18 | 3 per job | hit |

This answers F36. After a recalibration, single runs on ibm_kingston spread over about 40 decibans around plus 110. The r07 enrollment of the same device gave plus 4, plus 55 and plus 69, so that enrollment was weaker as a whole (29 patches kept against 31, and it was calibrated after the fact from a stored run). Evidence did not fall between 1 and 2 hours. `unmodelled` was plus 700 to plus 840 on every run, far from the minimum.

Stop rule: r15 (9 of 9), r16 (6 of 6) and r17 (4 of 4) all matched, which is 3 rounds in a row.
