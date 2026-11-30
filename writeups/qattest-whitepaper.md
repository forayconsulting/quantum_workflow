# qattest: statistical attestation of cloud quantum hardware

Whitepaper, version 1.0, 2026-11-30. Foray Consulting.

A shorter account for general readers is in [Which quantum computer ran your job?](which-quantum-computer-ran-your-job.md)

## Abstract

A cloud quantum job returns measurement counts and a claim about which machine produced them. `qattest` tests that claim. It measures parameters of one chip that are absent from the published calibration, issues probe circuits derived from a fresh nonce, and computes a Bayes factor for the answers under the enrolled chip against a set of named alternatives. The output is a signed certificate with a verdict of ACCEPT, REJECT, INCONCLUSIVE, or STALE.

We evaluated the method on simulated devices and on three 156-qubit IBM Heron devices on 2026-11-29. Of 24 stored jobs answered by the enrolled device, 23 were accepted and 1 was inconclusive. Of 8 stored jobs answered by another device of the same family, 7 were rejected and 1 was inconclusive. No job answered by another device was accepted.

The method is statistical. It is not a cryptographic proof. In simulation, an attacker with about 100 measurement shots on the enrolled chip passes, and so does an observer of 3 earlier attestations. The verdict is not bound to a user's payload. An enrollment was tested for at most 3 hours. This paper states the method, the threat model, the results, and the limits.

## 1. The problem

A user of a cloud quantum service submits circuits and receives counts. The provider reports a backend name and a job identifier. Both are claims. The user cannot observe the machine.

Three substitutions are possible without any change to the response format:

1. An ideal classical simulator answers.
2. A simulator built from the device's published noise data answers.
3. A different device of the same family answers.

For small circuits, all three produce plausible counts. The question for this work is whether a user can gather evidence against these substitutions with a few seconds of machine time and no cooperation from the provider beyond running circuits.

## 2. The claim and the threat model

### 2.1 What an ACCEPT says

A certificate with verdict ACCEPT says two things. The answers to this challenge's probe circuits are at least 30 decibans more probable under the enrolled fingerprint than under each listed alternative. They also pass a goodness-of-fit test against the enrolled fingerprint.

A deciban is 10 times the base-10 logarithm of a likelihood ratio. 30 decibans is a ratio of 1,000.

For data distributed exactly as the modelled likelihood of one alternative, averaged over that alternative's prior, the chance of reaching 30 decibans against it is at most 10^-3. This follows from the Markov inequality applied to a likelihood ratio. It is not a bound for one fixed device. Where the claimed calibration stamp can switch the enrolled hypothesis, the bound is 2 x 10^-3.

This is a statement about a model. It is not a proof of where a job ran.

### 2.2 Parties

- **Verifier.** Runs qattest and holds the signing key and the fingerprint. Trusted.
- **Provider.** Runs the circuits. Not trusted after enrollment.
- **Enrollment session.** Trusted. If the provider substituted another machine during enrollment, the fingerprint describes that machine.

### 2.3 Attackers evaluated

We evaluated 11 built-in attackers in simulation, labelled A0 to A8, plus two classes found by open-ended red-team rounds.

| Id | Attacker | Knows |
|---|---|---|
| A0 | Ideal simulator | Circuits |
| A1 | Simulator with the published calibration | Circuits, public calibration |
| A2 | A different chip of the same family | Circuits |
| A3, A8 | Replay of an earlier answer | Recorded transcripts |
| A4 | The enrolled chip after drift | Honest device, old enrollment |
| A5, A5b | Split routing: probes to the real chip, payload elsewhere | Circuits, and for A5b the binding scheme |
| A6 | Own characterisation of the real chip | Metered access to the chip |
| A7 | Eavesdropper on M honest attestations | Those transcripts |
| R-cal | Designed characterisation through metered access | 60 to 1,000 shots |
| R-obs | Model fitted to eavesdropped attestations | 3 or 4 transcripts |

The full table is in [THREAT_MODEL.md](../qattest/docs/THREAT_MODEL.md).

## 3. Method

### 3.1 Parameters

IBM publishes relaxation and dephasing times, readout error, and gate error for each qubit. qattest uses four kinds of parameter that are not published.

| Parameter | Meaning | Behaviour over time |
|---|---|---|
| ZZ rate of a coupled pair | The phase rate acquired when both qubits are in state 1 | Fixed by fabrication. Survived recalibration on hardware |
| Idle detuning of a qubit | A small frame-frequency error | Reset at each recalibration |
| Over-rotation of the `sx` gate | A small excess rotation angle | Reset at each recalibration |
| Correlated readout of a pair | The chance that both bits flip together | Not measurable on the devices we tested. No pair out of 158 showed it |

### 3.2 Probes

A patch is a target qubit and its coupled neighbours. Patches in one circuit are disjoint and not coupled to each other. Each probe uses at most 4 qubits.

- **Ramsey.** An `sx` gate, a delay, a phase rotation, and a second `sx` gate on the target, with or without one neighbour excited. The outcome depends on detuning. With an excited neighbour it also depends on the ZZ rate.
- **Amplify.** An odd number of `sx` gates in a row. The outcome depends on over-rotation.
- **Readout.** A prepared bit pattern, then measurement. The outcome depends on readout errors.

Each statistic is a binomial count with a predicted probability from a closed-form model. The forward model was written from the protocol specification. Verifier-side modules never import the simulator, and a test enforces this.

### 3.3 Enrollment

Enrollment runs the probes on many patches and fits the hidden parameters by least squares, with a covariance for each estimate. It also estimates the population mean and variance of each parameter kind across patches. The result is a fingerprint signed with the verifier's Ed25519 key.

On hardware we use the `wide` profile: one conflict-free set of about 36 patches. It billed 20 to 24 QPU seconds and kept 25 to 33 patches per device.

### 3.4 Challenge

A challenge is derived from a nonce: a hash of fresh local randomness, the backend name, the enrollment identifier, and the issue time. A deterministic generator seeded by the nonce chooses the patches, the probe family for each, the settings, and the circuit order. A challenge is single-use and expires.

On hardware we use the `paired` profile. For each enrolled patch it runs one delay of at least 8 microseconds at two phases, without and with one neighbour excited. The difference between the two isolates the ZZ rate from the detuning. A paired attestation at 512 shots bills about 3 QPU seconds.

### 3.5 Evidence

A hypothesis is a prior over every parameter that a statistic depends on.

- `enrolled`: the fingerprint estimates, with variance from the fit and from drift since enrollment.
- `public`: hidden parameters at zero and public parameters at the published calibration.
- `ideal`: no noise.
- `population`: hidden parameters drawn from the population. This models a random device of the same family.
- `other:<id>`: each other enrolled device of the same family.

The marginal likelihood of the data under each hypothesis is computed by deterministic grid quadrature. We do not use Monte Carlo, because an undersampled broad alternative inflates the Bayes factor and breaks the bound. Each statistic is beta-binomial, which adds a model-error term calibrated at enrollment.

For each alternative, the identity evidence is 10 log10 of the ratio of the enrolled likelihood to the alternative's likelihood. The reported figure, `min_db`, is the minimum over alternatives.

### 3.6 Decision

| Verdict | Rule |
|---|---|
| ACCEPT | `min_db` is at least 30 and the goodness-of-fit p-value is at least 10^-4 |
| REJECT | `min_db` is minus 20 or lower |
| INCONCLUSIVE | Anything else |
| STALE | The challenge was flagged as too old to reach the accept threshold, and the result is not ACCEPT |

### 3.7 Certificate

The certificate records the verdict, the evidence against each alternative, the enrollment age, the provider (`simulated` for simulated devices), and a list of limitations. The signature covers a canonical encoding of the body. Anyone with the verifier's public key can check it offline. A check can also recompute the evidence from the stored transcript and fingerprint.

## 4. How we evaluated it

We used the SPE loop: Specify, Predict, Evaluate. Each round has a written requirement table, a numeric prediction committed to git before the first job, an evaluation, and a comparison of predicted and measured values. Each finding receives an F-number in a failure log.

The protocol track ran 17 rounds on 2026-11-29. Summing the per-round counts, 134 of 175 scored predictions fell inside their stated bands. The live runner enforces a QPU cap on every submission. The rounds used 378 of the 600 free QPU seconds in the account's 28-day cycle.

All raw counts are stored. Seven of the 17 rounds were regrades or replays of stored jobs and spent no QPU time.

## 5. Results on simulated devices

Simulated devices are IBM fake backends with hidden parameters drawn from presets that this project chose. Trial counts are small, 8 to 12 per cell from 2 to 3 devices. A result of 0 of 12 has a 95 percent upper limit of 26 percent. None of this section is a measurement of hardware.

### 5.1 Where the method separated the device from the alternatives

| Responder | Accepted (4 circuits, 512 shots each) |
|---|---|
| Enrolled chip | 12 of 12, median 151 dB |
| Ideal simulator (A0) | 0 of 12 |
| Simulator with published calibration (A1) | 0 of 12, median minus 5,350 dB |
| Different chip of the same family (A2) | 0 of 12, median minus 8,065 dB |
| Replay of an old answer (A3, A8) | 0 of 12 |
| Null control: hidden features scaled to zero | 0 of 12 |

The null control matters. When the hidden features are removed, the honest device is no longer accepted. The evidence comes from the hidden features and from nothing else.

### 5.2 Where it did not

| Attacker | Budget | Accepted |
|---|---|---|
| A6, repeating the enrollment design | 16,000 shots on the enrolled chip | 11 of 12 |
| R-cal, sequential designed characterisation | 100 shots | 8 of 8 and 7 of 8 on two devices |
| R-cal, same | 60 shots | 2 of 8 and 6 of 8 |
| A7, eavesdropper | 16 attestations | 12 of 12 |
| R-obs, grid posterior from transcripts | 3 attestations | 6, 8, and 7 of 8 on three devices |
| R-obs, same | 2 attestations | 0 of 8 on two devices |
| A5, split router | Circuits only | 12 of 12 |
| Enrolled chip after a recalibration | None | 0 of 8 |

Four conclusions follow.

**Characterising the chip is cheap.** The verdict rests on a few static parameters per patch, each with a closed-form model. 100 shots is about 5 percent of one honest attestation.

**Each attestation leaks the fingerprint.** The provider sees every challenge and every answer. Against a provider that records them, a quick enrollment did not reliably survive 2 attestations.

**Binding to the payload does not hold.** Probe circuits can be placed on spectator qubits inside a user's job. A router that sends only those qubits to the real chip is accepted.

**The goodness-of-fit test is one-sided.** It rejects answers that fit too badly. It does not reject answers with less scatter than shot noise allows.

The red team proposed three defences: an alternative hypothesis built from released transcripts, an exposure cap enforced in the verdict, and a lower-tail dispersion test. None is implemented.

## 6. Results on IBM hardware

The devices were ibm_fez, ibm_marrakesh, and ibm_kingston on the IBM Open Plan.

### 6.1 The original code on real devices

The code written against simulators ran on hardware without a fix. With a small fingerprint on ibm_fez, 3 of 3 honest paired attestations were accepted and 2 of 2 cross-device runs were rejected.

With the `wide` fingerprint on all 3 devices, 4 of 6 honest runs were rejected minutes after enrollment. One honest ibm_fez run scored minus 1,051 decibans.

### 6.2 What the simulator lacked

The simulator had none of the failure modes that caused this.

- Calibration stamps lagged the real recalibration by minutes.
- Single qubits jumped in frequency between enrollment and attestation.
- Some probe groups followed no model.
- Readout errors moved over hours.

The single `enrolled` hypothesis treated each of these as strong evidence against the honest device.

### 6.3 Changes

| Change | Effect on stored jobs |
|---|---|
| Robust enrolled hypothesis: a mixture over "the device was recalibrated", "this patch jumped", and "this probe group is junk" | The honest ibm_fez run moved from minus 1,051 to plus 389 dB |
| `paired` challenge profile | After a calibration, honest ACCEPT rose from 3 of 40 to 40 of 40 in replay |
| Model-error calibration from one honest job run right after enrollment | Without it, honest runs at plus 290 to plus 360 dB failed the fit test |
| Rejection of all-zero and random answers | These had ended INCONCLUSIVE |

Each change was tested by regrading stored jobs. Three other changes were tried and withdrawn because a measurement refuted them.

The robust hypothesis has a cost. A mismatched patch is capped at about 60 decibans, so impostor margins shrank from thousands of negative decibans to between minus 171 and minus 390. That is still far past the reject threshold.

### 6.4 Current results

With the current verifier, the 32 stored attestation jobs regrade as follows.

| Who answered | Jobs | ACCEPT | REJECT | INCONCLUSIVE |
|---|---|---|---|---|
| The enrolled device | 24 | 23 | 0 | 1 |
| Another device of the same family | 8 | 0 | 7 | 1 |

The honest INCONCLUSIVE is ibm_kingston about 1 hour after enrollment, at plus 5 decibans. The other INCONCLUSIVE is an early run against the 6-patch fingerprint, at minus 15.

By time since enrollment, under the recommended flow:

| When | Honest runs | Runs answered by another device |
|---|---|---|
| 3 to 7 minutes | 6 of 6 ACCEPT (plus 52 to plus 399 dB) | 3 of 3 REJECT (minus 171 to minus 365) |
| About 1 hour, 512 shots | 2 of 3 ACCEPT, 1 INCONCLUSIVE | Not run |
| About 70 minutes, 2,048 shots | 3 of 3 ACCEPT (plus 32 to plus 143) | 1 of 1 REJECT (minus 206) |
| About 3 hours, 512 shots | 3 of 3 ACCEPT (plus 41 to plus 130) | Not run |

### 6.5 Identity strength depends on the device

After a recalibration, detuning and over-rotation are reset and only the ZZ rates carry identity. The spread of ZZ between pairs was 4.3 kHz on ibm_fez, 0.9 kHz on ibm_kingston, and 0.5 kHz on ibm_marrakesh. The last two sit near the accept threshold after a recalibration. More shots helped ibm_kingston and did not help ibm_marrakesh, because model error there is larger than shot noise.

Single runs vary. Three runs at one time point on ibm_kingston spread over about 40 decibans.

### 6.6 Recommended use on hardware

1. Enroll with the `wide` profile. About 24 QPU seconds.
2. Run one paired challenge at once and use it to calibrate model error. About 3 seconds. This step is allowed once, within 30 minutes of enrollment, before any certificate exists.
3. Attest with the paired profile. Use 2,048 shots if more than a few minutes have passed. About 5 seconds.
4. Enroll again after 1 to 2 hours.

## 7. Limits

The complete list is in [KNOWN_LIMITS.md](../qattest/docs/KNOWN_LIMITS.md). The limits that most affect a reader's interpretation are these.

1. **The hardware results cover 3 devices on one day.** They are evidence about those devices. They are not a general false-accept rate.
2. **Nothing was tested beyond 3 hours after enrollment.**
3. **A party with modest access to the chip can pass.** This includes the provider and any other user of the device. The attacks in section 5.2 were run in simulation only.
4. **The verdict says which device answered the probe circuits.** It says nothing about a payload or about any other job.
5. **The job identifier and backend name are recorded as the provider claimed them.**
6. **The margins over `public` and `ideal` are in the thousands on any real device.** They rule out only a simulator built from published data. The margins over `population` and `other:<id>` are the identity claim.
7. **The false-accept bound is for the modelled alternatives.** An attacker who is not distributed as any listed alternative is outside it.
8. **The simulator still lacks the hardware failure modes.** The adversary harness therefore judges with the single hypothesis, and no attacker has been scored against the robust one.
9. **The process-isolation tests for attacker modules run on Linux only.**

## 8. The agent interface

qattest is a Python package, a command-line tool, and an MCP server with 10 tools. Three design rules apply to the agent interface.

- No tool submits to IBM without an explicit `confirm` flag. A plan with estimated QPU seconds is shown first.
- No tool takes a token or runs code supplied by the caller.
- The tools report state the agent needs for its next call, such as `needs_calibration` after enrollment.

A script steered only by those state fields completed the recommended flow on ibm_kingston, with a calibrating run and 3 attestations accepted at plus 386 to plus 444 decibans.

We also ran one round of agent evaluation on simulated devices. A Claude Code agent was asked to attest a job, to detect that a different device had answered, and to separate genuine certificates from an edited one. The grader checked each certificate with qattest's own verification. All 45 trials passed across 3 configurations, with 0 QPU seconds spent.

This result has two weaknesses. Every cell was at the ceiling, so the tasks did not separate the configurations. The configuration intended to run without the qattest skill loaded it in 8 of 9 trials. The round shows that an agent can complete the flow on simulated devices. It does not show which form of guidance is needed, and it says nothing about hardware. The record is in [spe/README.md](../spe/README.md).

## 9. Related work

We identified the following by web search on 2026-11-30. We have read summaries of two and have not read the others. We make no novelty claim.

- Mi et al., arXiv 2202.12731. Device-specific fingerprinting of shared quantum computers. Not read.
- arXiv 2109.11405. A classifier separates IBM machines by the noise in one test circuit. Summary read.
- QuanGuard, IEEE Transactions on Computers. Dynamic fingerprints from a probing circuit for cloud verification of hardware identity. Not read. It appears closest to qattest in purpose.
- arXiv 2311.07094. An authentication protocol for cloud access to quantum hardware. Not read. It appears closest in protocol shape.
- arXiv 2506.16614. Fingerprinting from error-correction syndromes. Summary read.

Based on that search, the features of qattest that may differ are nonce-derived challenges, a Bayes factor against explicit alternatives in place of a classifier score, a signed certificate that lists its own limits, and packaging for AI agents. QuanGuard and arXiv 2311.07094 may already cover some of these. The status of each source is in [PRIOR_ART.md](../qattest/docs/PRIOR_ART.md).

## 10. Reproducing the results

All commands run from `qattest/` after building the environment described in [qattest/README.md](../qattest/README.md).

```bash
# The full flow on a simulated device, at no cost
qattest enroll 'sim:fake_torino#1'
qattest challenge <enrollment_id>
qattest submit <challenge_id>
qattest verify <challenge_id>

# The simulated results in section 5, about 18 minutes
python -m qattest.experiments.headline --profile standard --out results/headline --figures

# The test suite
python -m pytest -q
```

The hardware results in section 6 regrade from stored counts with `spe/evals/harness/regrade.py`. That script also needs the verifier homes from the original sessions, which hold signing keys and are not in the repository. The stored counts, challenges, and per-round metrics are in `qattest/spe/evals/results/`.

Running on IBM hardware requires an IBM Quantum account. Follow [HARDWARE_RUNBOOK.md](../qattest/docs/HARDWARE_RUNBOOK.md).

## 11. Conclusions

On three IBM devices on one day, qattest separated the enrolled device from its siblings in every decided case, within 3 hours of enrollment. The version written against simulators did not. It rejected honest devices within minutes, and the fix required a change to the statistical model of an honest device.

The method gives evidence against a provider that substitutes a simulator or a sibling chip without adapting to the test. It does not hold against a provider that characterises its own chip or records attestations, and it does not bind a verdict to a payload.

The open work, in order: add the hardware failure modes to the simulator and rescore the attackers against the robust hypothesis, test enrollments past 3 hours and on more devices, implement the proposed defences, and read the related work.

## Source documents

| Document | Content |
|---|---|
| [PROTOCOL.md](../qattest/docs/PROTOCOL.md) | Parameters, physics, probes, evidence, decision rule |
| [THREAT_MODEL.md](../qattest/docs/THREAT_MODEL.md) | Claim, attackers, what does not hold |
| [RESULTS.md](../qattest/docs/RESULTS.md) | Simulated results |
| [HARDWARE_FINDINGS.md](../qattest/docs/HARDWARE_FINDINGS.md) | Hardware results and open items |
| [KNOWN_LIMITS.md](../qattest/docs/KNOWN_LIMITS.md) | Limits per module |
| [qattest/spe/prediction-log.md](../qattest/spe/prediction-log.md) | Predicted and measured values for each round |
| [qattest/spe/failures.md](../qattest/spe/failures.md) | Findings F1 to F39 |

qattest is MIT licensed.
