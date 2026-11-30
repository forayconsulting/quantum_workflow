# Which quantum computer ran your job?

*We spent six weeks having an AI agent run experiments on cloud quantum computers. Then we built a tool that checks which machine answered. This post covers what worked, what failed, and what we still cannot claim.*

Published 2026-11-30 by Foray Consulting. The technical detail is in the [qattest whitepaper](qattest-whitepaper.md).

When you send a job to a cloud quantum computer, you get back a list of measurement counts and a label that names the machine. You have no direct way to check the label. A simulator can produce counts in the same format. So can a different chip of the same model.

This matters more as two trends meet. Quantum providers now sell time on machines that are hard to simulate, and AI agents are starting to run those jobs for people who cannot read a circuit. A person who delegates an experiment to an agent is trusting two things at once: that the agent did the work correctly, and that the hardware was the hardware.

This repository holds our work on both. The first part is an evaluation of a Claude Code agent that runs jobs on IQM quantum computers. The second part is `qattest`, an open-source tool that gathers statistical evidence about which IBM chip answered a job. We ran qattest on three IBM machines on 2026-11-29. In 24 jobs answered by the enrolled chip, it said ACCEPT 23 times and INCONCLUSIVE once. In 8 jobs answered by a different chip, it said REJECT 7 times and INCONCLUSIVE once. It never accepted the wrong chip.

Those are small numbers from one day, and the method has known holes. We describe them below in the same detail as the results.

## A few terms

This work sits between quantum hardware, statistics, and AI agents. Few readers know all three, so here are the terms we use.

- **Agent.** A language model that plans and takes actions with tools, such as running a script or calling an API. Ours is Claude Code.
- **Eval.** A fixed set of tasks with graders, run many times, that measures how well an agent does a job.
- **MCP server.** A program that offers tools to an agent through the Model Context Protocol. qattest ships one with 10 tools.
- **QPU seconds.** Time billed on a real quantum processor. IBM's free plan gives 600 seconds per 28 days.
- **Calibration.** The provider's periodic retuning of a chip. IBM publishes the results. They include error rates and coherence times for each qubit.
- **ZZ coupling.** A small unwanted interaction between two neighbouring qubits. The state of one shifts the frequency of the other by a few kilohertz. It is set by how the chip was fabricated, and IBM does not publish it.
- **Deciban (dB).** A unit of evidence. 10 decibans means the data is 10 times more probable under one explanation than another. 30 decibans means 1,000 times.

## How we work: specify, predict, evaluate

Every experiment here follows the same loop. We call it SPE.

1. **Specify.** We write down what the round should test. Each requirement names its source, such as a request or a failure from the round before.
2. **Predict.** Before anything runs, we commit a prediction with numbers. Git history shows the prediction came first.
3. **Evaluate.** One workflow runs every trial. Code graders decide pass or fail.
4. **Learn.** We compare each prediction with the result and with the simple guess "same as last round." We log each new kind of failure, including our own grader mistakes.

The prediction step is the one that most changed how we work. It is easy to explain any result after the fact. A committed number cannot be adjusted later. On the hardware track, 134 of 175 scored predictions landed inside their stated bands across 17 rounds. The misses were more useful than the hits, because each one pointed at an assumption that was wrong.

## What the agent rounds showed

The agent track ran seven rounds. The agent submitted jobs to IQM's Sirius, Garnet, and Emerald machines, the largest with 54 qubits, and a grader checked each reported job against IQM's own records and against an exact simulation of the submitted circuit.

**Easy tasks tell you nothing.** In round 1, all four agent configurations passed all 72 trials. The tasks could not rank them. We needed harder tasks and stricter graders before any difference showed up.

**The failure that matters is the confident wrong answer.** In round 4 we asked for zero-noise extrapolation, a technique that runs a circuit at several noise levels and extrapolates back to zero. The smaller model compiled each copy of the circuit separately, which broke the noise scaling. Then it told the user the scaling was right. It passed 1 of 5 trials on that task. A user with no physics background would have had no way to catch this.

**Graders fail too.** We found grader bugs after runs in rounds 2, 4, and 5. Each one is logged as a failure with the original and corrected scores side by side. One fix moved a round's total from 72 to 73 of 80.

**Real hardware surprises the predictor.** In round 6 the agent ran a magnetism model on all 54 qubits of IQM's Emerald chip. After we divided by a reference circuit, the measured magnetization landed within 0.03 to 0.04 of the exact answer. We had predicted that noise would push the raw values toward zero. It pushed them up, because qubits that lose energy fall back to the 0 state. That one job also cost 6.00 credits against a cap of 4.80. The platform runs a job even when it costs more than the balance.

By round 6 the strongest configurations passed everything again. Every one of them found a shortcut that lets a laptop compute the answer exactly. None of them told the user in plain words that an ordinary computer could have done the job.

## Checking the machine

The agent rounds assumed the label on each job was true. qattest is our attempt to test it.

The idea is to measure things about one chip that are not in its published calibration, and then test for them later with circuits the provider cannot predict.

```mermaid
flowchart LR
    A[Enroll: measure hidden parameters] --> B[Challenge: fresh random probe circuits]
    B --> C[Submit: the machine answers]
    C --> D[Verify: compare against alternatives]
    D --> E[Signed certificate with a verdict]
```

**Enrollment** runs a set of short circuits that measure the ZZ coupling between neighbouring qubits, each qubit's small frequency offset, and its gate over-rotation. The result is a signed fingerprint of the chip. On IBM hardware this costs about 24 QPU seconds.

**A challenge** is a set of probe circuits derived from a fresh random number. Which qubits are probed, for how long, and at what phase all depend on that number. A recorded answer to an old challenge does not fit a new one.

**Verification** asks how probable the answers are under the enrolled fingerprint, and how probable they are under each alternative: a perfect simulator, a simulator built from the published calibration, a random chip of the same family, and every other enrolled chip. The weakest of those comparisons is the reported evidence.

The verdict follows a fixed rule. ACCEPT needs at least 30 decibans against every alternative and a passing goodness-of-fit test. REJECT is minus 20 or lower. Anything between is INCONCLUSIVE. The certificate is signed, can be checked offline, and lists what it does not cover.

You can try the whole flow on a simulated chip at no cost:

```bash
qattest enroll 'sim:fake_torino#1'      # prints enrollment_id
qattest challenge <enrollment_id>       # prints challenge_id
qattest submit <challenge_id>
qattest verify <challenge_id>           # ACCEPT
```

Add `--answer-with stock:fake_torino` to the `submit` step and a published-calibration simulator answers the challenge. `verify` then says REJECT.

## What happened on real hardware

We wrote qattest against simulators. Then we ran it on ibm_fez, ibm_marrakesh, and ibm_kingston, three 156-qubit machines on IBM's free plan.

The code ran without a fix. The first results were wrong anyway.

With a small fingerprint, qattest accepted the honest chip and rejected two others. With a larger fingerprint, it rejected honest chips a few minutes after enrolling them. On six early honest runs, the original evidence code gave 4 REJECT, 1 INCONCLUSIVE, and 1 ACCEPT.

The cause was that real chips do things our simulator did not. IBM recalibrated these machines every 1 to 3 hours, and the published calibration stamp lagged the real change by minutes. Individual qubits jumped in frequency. A few probe groups followed no model at all. Our verifier assumed one clean explanation for the enrolled chip, and a single surprising qubit could sink a whole verdict.

We changed the verifier to consider three more explanations for an honest chip: the device was recalibrated, this one qubit jumped, or this probe group is junk. One honest run on ibm_fez moved from minus 1,051 decibans to plus 389. We also added a challenge profile that relies on ZZ coupling, which survives recalibration, and one short calibrating job right after enrollment.

With those changes, all 32 stored jobs regrade to the results at the top of this post. Honest runs were tested from 2 minutes to 3 hours after enrollment.

Three findings from hardware shape how the tool should be used.

- **An enrollment is short-lived.** Enroll and attest within the same hour or two. We tested nothing beyond 3 hours.
- **Some chips are easier to tell apart than others.** The spread of ZZ values between qubit pairs was 4.3 kHz on ibm_fez, 0.9 on ibm_kingston, and 0.5 on ibm_marrakesh. After a recalibration only ZZ counts, so the last two sit near the accept threshold.
- **Single runs vary.** Three runs at one time point on ibm_kingston spread over about 40 decibans. A result just above the threshold is not safe.

## What does not hold

An ACCEPT is a statistical statement about one job and a list of named alternatives. It does not prove where a job ran. Our own red-team rounds found attacks that pass, all on simulated devices.

- **A provider can characterise its own chip.** An attacker with about 100 measurement shots on the enrolled chip passed 8 of 8 and 7 of 8 challenges. That is about 5 percent of one honest attestation. The provider has that access, and so does any other user of the machine.
- **A provider that records attestations learns the fingerprint.** After observing 3 attestations, an attacker that fits a model to them passed 6 to 8 of 8 challenges on three devices.
- **The verdict is not tied to your payload.** Probe circuits can ride along inside a user's job. A router that sends only the probe qubits to the real chip was accepted 12 of 12 times.

We suggested defences for the first two and did not build them. The practical reading is narrow. Today qattest gives evidence against a provider that swaps in a simulator or a sibling chip without making an effort to hide it. It does not protect against a provider that sets out to defeat it.

The hardware results come from 3 devices on one day. They are evidence about those devices. They are not a general false-accept rate.

## Putting the two together

Round 7 of the agent track asked whether an agent can run an attestation by itself. The tasks were to attest a job on a simulated device, to catch a case where a different device answered, and to tell genuine certificates from an edited one.

All 45 trials passed, with 0 QPU seconds spent. We learned less from that than the number suggests.

Every configuration scored at the ceiling, so the round could not rank them. We also meant one configuration to work without the qattest skill, a short instruction file that tells the agent how to use the tool. The skill loaded anyway in 8 of its 9 trials, because it sits in a folder that every trial can see. The round shows that an agent can complete the flow on simulated devices. It cannot show whether the docs or the skill are what made that possible.

## What we learned

1. **Commit the prediction before the run.** It is the cheapest control we have, and the misses are where the learning is.
2. **Suspect the grader.** Log grader bugs as failures of the project, with both scores shown.
3. **Tasks expire.** A task that every configuration passes has stopped measuring anything. We hit that ceiling in rounds 1, 3, 6, and 7.
4. **Simulators flatter you.** Our simulator had none of the failure modes that mattered on hardware. The verifier that passed every simulated test rejected real honest chips.
5. **Store raw data.** Every hardware job's counts are in the repository. Each of the fixes above was tested by regrading stored jobs at no QPU cost.
6. **State what the tool cannot do, inside the tool.** Each certificate carries its own list of limits, and the MCP tool descriptions say that an ACCEPT is evidence and not proof. An agent relaying a result to a non-expert needs those words close at hand.

## What's next

The agent tasks need to get harder, and the attestation round needs a clean comparison with the skill removed. An agent attesting a job on real IBM hardware is the obvious next step, and we have not run it.

For qattest, the open work is listed in priority order in the [hardware findings](../qattest/docs/HARDWARE_FINDINGS.md). The largest items are teaching the simulator the failure modes that hardware showed, testing enrollments beyond 3 hours, and building the defences the red team proposed.

We have also not finished reading the related work. Several groups have published on fingerprinting quantum hardware, and at least two papers look close to qattest in purpose. Our list and its status are in [PRIOR_ART.md](../qattest/docs/PRIOR_ART.md). We make no novelty claim until that reading is done.

## Read more

- [The qattest whitepaper](qattest-whitepaper.md) has the method, the threat model, and the full results.
- [qattest/README.md](../qattest/README.md) has install steps and commands.
- [spe/README.md](../spe/README.md) describes the agent rounds, and [spe/failures.md](../spe/failures.md) lists every failure we found.
- [spe/prediction-log.md](../spe/prediction-log.md) shows each prediction next to its result.

qattest is MIT licensed. The hardware runs used 378 QPU seconds of IBM's free Open Plan allowance. The agent rounds ran on IQM Resonance's Starter plan.
