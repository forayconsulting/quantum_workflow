# Attesting cloud quantum hardware

**Statistical evidence for which processor ran a job**

Foray Consulting. Version 2.0, December 2026. A typeset version is available as [qattest-whitepaper.pdf](qattest-whitepaper.pdf).

## Abstract

Quantum processors are now operated as cloud services, and their outputs are beginning to support claims in materials science, cryptography, and secure random number generation. A user sends a program over the internet, a processor in the provider's laboratory runs it, and the results come back as data with a label naming the machine. Nothing in the response lets the user check that label. We describe `qattest`, an open-source method that gathers statistical evidence about which physical processor answered. It measures properties of one chip that the provider does not publish, tests for them later with circuits the provider cannot predict, and reports how much more probable the answers are under the enrolled chip than under each named alternative. We evaluated the method on three 156-qubit IBM processors. In 24 jobs answered by the enrolled processor, it returned ACCEPT 23 times and INCONCLUSIVE once. In 8 jobs answered by a different processor of the same model, it returned REJECT 7 times and INCONCLUSIVE once. It never accepted the wrong processor. The method is statistical and makes no cryptographic guarantee: in simulation, a party with a small amount of access to the enrolled chip can pass the test. We report the method, the evaluation process, the results, and the attacks that succeed.

## 1. Introduction

Over the past several years, quantum computers have moved out of physics laboratories and onto the internet. IBM, IQM, and other companies operate processors that accept work through an application programming interface (API), the same mechanism software uses to call any other web service. A user writes a short program, submits it with an account key, and receives results a few seconds or minutes later. No specialized equipment is involved on the user's side. For many researchers and developers, running an experiment on a quantum processor is now one option among several for a given computation, alongside a laptop or a cluster.

Why would someone choose that option? A quantum processor is not a faster general-purpose computer. It is a different kind of machine that is expected to be much better at a small number of specific tasks. Three are discussed most often:

- **Simulating molecules and materials.** The behavior of a catalyst, a battery electrolyte, or a drug candidate is governed by quantum mechanics, and the cost of simulating it exactly on a classical computer grows exponentially with the size of the system. A quantum processor represents such a system directly.
- **Breaking and making cryptography.** A sufficiently large quantum computer could factor the numbers that protect most internet traffic today. One recent estimate is that a 2048-bit RSA key could be factored in under a week by a machine with fewer than a million qubits [1]. No such machine exists, but the prospect is the reason governments and companies are now replacing their encryption [2].
- **Generating randomness that can be certified.** Encryption keys, lotteries, and audits depend on numbers that nobody could have predicted. A quantum processor can produce random numbers together with evidence that they were freshly generated [3].

Other uses, including optimization and machine learning, have been proposed with less certain evidence.

The point at which a quantum computer does one of these tasks better than any classical computer is called quantum advantage. IBM defines it as the point at which quantum computing is "faster, more accurate, or more cost-effective" than all classical methods alone [4]. Claims of this kind are now arriving regularly. In October 2025, Google reported in *Nature* that an algorithm running on its 105-qubit Willow processor completed a physics calculation about 13,000 times faster than the best known classical algorithm on a leading supercomputer [5]. In July 2026, IBM and Algorithmiq announced a simulation of a quantum material, motivated by catalysts and battery electrolytes, for which classical methods gave conflicting predictions among themselves [6]. Such claims are contested, and some have been overturned when better classical methods were found [4]. Even so, the outputs of quantum processors are starting to carry scientific and commercial weight.

This raises a question that classical cloud computing answered years ago. When a quantum job completes, the user receives a table of measurement results and the name of the machine that produced them. The name is an assertion by the provider. A classical simulator can return results in the same format, and so can a different processor of the same model. Could a user find out, from the outside, which machine actually ran the job?

In this paper, we describe a method that makes progress on that question, and we report what happened when we ran it on real hardware. We make three contributions:

- **A protocol.** `qattest` enrolls a processor by measuring physical parameters that are absent from its published specifications, then challenges it with freshly generated test circuits and weighs the answers against explicit alternatives. The output is a signed certificate with a verdict.
- **An evaluation on hardware.** We ran the protocol on three IBM processors. The first version, developed against simulators, rejected genuine processors within minutes. We describe why, what we changed, and the results after the change.
- **An interface for AI agents.** The protocol is packaged as a set of tools that an AI agent can call. We describe how the tools are designed so that an agent can complete an attestation, and report it accurately, without expertise on the part of the person it is working for.

We also describe the attacks that defeat the method. An ACCEPT from `qattest` is evidence, and the conditions under which that evidence is weak are as important as the results themselves.

## 2. Why the identity of the processor matters

In classical computing, the question "which machine ran this?" has a mature answer. Processors used in confidential computing carry a secret key installed by the manufacturer, and the chip can use that key to sign a statement about itself. This is called remote attestation. A quantum processor has no equivalent. It holds no key, and its outputs are ordinary numbers that any computer could have typed.

We see five situations in which this gap has practical consequences.

**Scientific results depend on the specific device.** Today's quantum processors are noisy, and each one is noisy in its own way. A simulation of a molecule run on one chip at one hour may not be reproduced on another chip, or on the same chip a day later. Published work therefore names the processor it used. If that name cannot be checked, neither can any comparison between devices, any benchmark, or any attempt at replication.

**A claim of quantum advantage is a claim about provenance.** The statement is that a quantum device produced an output that classical computers could not have produced as quickly. As these claims move past the point where a classical computer can check the answer, the argument for believing them comes to rest on the hardware. The 2026 materials simulation is an example: because no classical method could confirm the result, its authors supported it by showing that it stayed the same across several IBM processors and under deliberately altered noise [6]. An argument of that form depends on knowing which processors ran which jobs.

**Some applications are only valid if a quantum device was used.** In 2025, a team led by JPMorganChase generated 71,313 certified random bits by sending challenge circuits to a 56-qubit Quantinuum processor that the protocol treated as an untrusted server [3]. The certification holds because no classical computer could have answered quickly enough. Confirming this took four supercomputers, which is practical for a demonstration and not for routine use.

**Processor time is scarce and billed by the second.** A provider, or an intermediary that resells access to several providers' machines, has many reasons to route a job somewhere other than the named device: maintenance, queue pressure, a failover rule, or a configuration error. None of these requires bad intent, and none is visible in the response.

**Experiments are increasingly delegated.** AI agents can now design a quantum experiment, submit it, and summarize the outcome for a person who cannot read the underlying program. A chemist who asks an agent to estimate a property of a molecule on quantum hardware is in this position. That person is trusting the agent's work and the hardware's identity at once, and has no independent view of either.

### The cryptographic route, and why we took a different one

Computer scientists have studied a related problem for some time. In 2018, Mahadev showed that a classical computer can verify the result of a quantum computation through an interactive protocol [7], and Brakerski and colleagues gave a cryptographic test that a device is quantum at all [8]. These are results of great theoretical importance. They share two properties that limit their use for our question. First, their security is conditional: both rest on the assumption that a mathematical problem called learning with errors is intractable for quantum computers. Second, they establish that *some* quantum device did the work correctly. They do not say *which* one.

The first property deserves attention in light of recent events. Learning with errors belongs to lattice cryptography, the family of problems that also underlies the new encryption standards. These standards were chosen because the quantum algorithm that breaks RSA does not apply to them, and the migration to them is under way [2]. Their security depends on lattice problems remaining hard for quantum computers as well as classical ones. In November 2026, Anthropic released four papers on lattice problems whose results were discovered by an internal Claude model, including a quantum algorithm for certain structured lattice problems that is asymptotically faster than any previously known [9]. An independent group of cryptographers reviewed the work and concluded that the attack "falls far short of compromising" current standards, that it does not improve quantum attacks on unstructured lattices (the kind used in the verification protocols above), and that some of the results strengthen the theoretical foundation of those systems [10]. So the assumptions held. But the episode shows that the question of what a quantum computer can and cannot compute efficiently is still being settled, and that AI systems are now contributing to the answer. Cryptography is the application where that question has the most immediate consequences, and it is also the foundation on which cryptographic verification of quantum hardware would be built.

Our method approaches verification from the other direction. It relies on no hardness assumption. It asks whether the physical behavior of the responding device matches a specific chip that was measured earlier. This makes it usable on today's processors with a few seconds of machine time. It also means the method offers no cryptographic guarantee, and Section 7 describes what follows from that.

## 3. How the method works

### What a quantum job returns

A few terms are needed first. A **qubit** is the basic element of a quantum processor. In the machines we used, it is a small superconducting circuit held near absolute zero. A **circuit** is a program: a sequence of operations (called gates) applied to qubits, ending in a measurement that reads each qubit as 0 or 1. Because quantum measurement is random, a single run of a circuit tells you little. Each circuit is run hundreds or thousands of times, and each run is called a **shot**. The result of a job is a table of **counts**: how many shots produced each pattern of zeros and ones.

Providers retune their processors every few hours, a process called **calibration**, and publish the results: how long each qubit holds its state, how often its measurement is wrong, and how accurate its gates are. Anyone can download these figures, which means anyone can build a simulator that imitates the published behavior of a given chip.

### Measuring what is not published

The method depends on the fact that a chip has more physical properties than the provider publishes. We use three.

- **The ZZ rate of a pair of qubits.** Neighboring qubits on a chip influence each other slightly even when idle. The frequency of one shifts by a few kilohertz depending on the state of the other. The size of this shift is set by the geometry of the chip when it is fabricated, and it differs from pair to pair.
- **The detuning of a qubit.** This is a small offset between the qubit's true frequency and the frequency the control electronics assume.
- **The over-rotation of a gate.** A gate that should rotate the qubit's state by a quarter turn rotates it by slightly more or less.

Each of these can be estimated with short circuits on two to four qubits. For example, to measure detuning we prepare a qubit in an equal superposition of 0 and 1 (a state that is a combination of both), wait for a set time, and reverse the preparation. If the qubit's frequency were exactly as assumed, the measurement would return a known value. Any offset accumulates during the wait and shifts the probability of reading 1. Repeating the same circuit with a neighboring qubit set to 1 shifts the probability further, and the size of the additional shift gives the ZZ rate. We call these short circuits **probes**.

### The four steps

The protocol has four steps (Figure 1).

![Figure 1. The four steps of the protocol. The verifier is the user or an agent acting for the user. The provider sees every circuit and returns every result, but does not see the verifier's fingerprint or signing key.](figures/protocol.png)

**Enrollment.** We run probes across the chip and fit the three kinds of parameter for each group of qubits, with an uncertainty for every estimate. The result is a **fingerprint** of the processor. On the IBM processors we tested, enrollment took 20 to 24 seconds of processor time and produced estimates for 25 to 33 groups of qubits per device.

**Challenge.** To test a job later, we generate a new set of probes. The choice of qubits, waiting times, and settings is derived from a **nonce**, a random value that is generated on the verifier's machine and used only once. Because the provider cannot predict the nonce, it cannot prepare answers in advance, and a recording of the answers to an earlier challenge will not fit a new one.

**Verification.** The provider runs the challenge circuits and returns counts. We then ask how probable those counts are under each of several explanations, which we call hypotheses:

- the enrolled processor answered,
- an ideal simulator with no noise answered,
- a simulator built from the published calibration answered,
- a randomly chosen processor of the same model answered, or
- one of the other processors we have enrolled answered.

For each alternative, we compute the ratio between the probability of the data under the enrolled hypothesis and its probability under that alternative. This is a likelihood ratio, the standard measure of how strongly data favors one explanation over another. We report it in **decibans**, which are ten times the base-10 logarithm of the ratio. An evidence value of 10 decibans means the data is 10 times more probable under the enrolled processor. A value of 30 means 1,000 times. A negative value favors the alternative. The figure we report for a job is the smallest value across all alternatives, so that a job is judged by the alternative it is hardest to distinguish from.

**Verdict.** The decision rule is fixed in advance:

| Verdict | Rule |
|---|---|
| ACCEPT | Evidence of at least +30 decibans against every alternative, and the data is statistically consistent with the fingerprint |
| REJECT | Evidence of −20 decibans or lower against some alternative |
| INCONCLUSIVE | Anything between |
| STALE | The enrollment was too old for the challenge to reach the accept threshold |

The verdict is written into a certificate together with the evidence against each alternative, the age of the enrollment, and a list of the things the certificate does not establish. The certificate carries a digital signature, which lets anyone holding the verifier's public key confirm that it has not been altered.

### What an ACCEPT means

To state it plainly: an ACCEPT means that the answers to one set of probe circuits were at least 1,000 times more probable under the enrolled fingerprint than under each listed alternative. If the responder really were one of those alternatives, the chance of it reaching the accept threshold is at most 1 in 1,000. This bound holds for the alternatives as we modeled them. It says nothing about a responder that behaves differently from all of them, and Section 7 describes responders of exactly that kind.

## 4. How we evaluated it: the SPE loop

When a system is being developed and measured by the same people, it is easy to explain any result after the fact. A surprising number becomes "about what we expected" once it is known. We used a process designed to prevent this, which we call the SPE loop, for Specify, Predict, Evaluate. Every experiment in this work was one round of the loop (Figure 2).

![Figure 2. One round of the SPE loop, with the record each step leaves behind.](figures/spe.png)

A round has four steps.

1. **Specify.** We write down what the round is meant to test, as a table of requirements. Each requirement names where it came from: a user request, or a failure in an earlier round.
2. **Predict.** For every quantity the round will measure, we write a predicted value and a range, and commit the file to version control before the first job is submitted. The commit history then shows that the prediction preceded the data.
3. **Evaluate.** A single script runs every trial, and the results are graded by code, with the raw measurement counts stored.
4. **Learn.** We compare each prediction with its measurement and mark it as inside or outside its range. We also compare it with the simplest possible forecast, "the same as last round," since a prediction is only informative if it does better than that. Each new kind of failure, including failures of our own grading code, receives a number in a log.

A prediction in this process is specific. Before one round we predicted that 5 of 6 attestations on a particular processor would be accepted, with a range of 3 to 6. The measured value was 6, so the prediction was inside its range. When a prediction falls outside its range, the miss identifies an assumption that was wrong, and correcting that assumption becomes a requirement of the next round.

The work reported here took 17 rounds. Across them, 134 of 175 scored predictions fell inside their stated ranges (Figure 3). The rounds with the lowest scores were the most useful. Round 7, where 8 of 14 predictions held, is the round that exposed the failure described in Section 6.

![Figure 3. The share of predictions that fell inside their stated range in each of the 17 rounds. Labels give the count for each round.](figures/predictions.png)

Storing the raw counts had a practical benefit. Once a job has run on a processor, its data can be re-examined under a revised verifier at no further cost in machine time. Seven of the 17 rounds were re-analyses of stored jobs. This allowed each proposed change to the verifier to be tested against real data before any new job was submitted.

## 5. Results on simulated devices

We first tested the method on simulated processors. Each one combined IBM's published noise model for a real chip with unpublished parameters that we drew at random and kept from the verifier's code. The numbers of trials are small, and nothing in this section is a measurement of hardware.

Under these conditions, the enrolled device was accepted in 12 of 12 trials with a median evidence of +151 decibans. An ideal simulator, a simulator built from the published calibration, a different chip of the same model, and a replay of an earlier answer were each accepted in 0 of 12 trials.

We also ran a control. When we set the unpublished parameters of the simulated chip to zero, so that it had nothing to distinguish it from its published description, the enrolled device was accepted in 0 of 12 trials. This shows that the evidence comes from the unpublished parameters and from nothing else.

## 6. Results on quantum hardware

We then ran the protocol on three IBM processors of the Heron family, each with 156 qubits: `ibm_fez`, `ibm_marrakesh`, and `ibm_kingston`. Heron is the processor family on which the 2026 materials simulations described in Section 1 were run [6, 11], so these are devices of the kind whose outputs are now being offered as evidence of quantum advantage.

### The first version rejected genuine processors

The code developed against simulators ran on hardware without modification. With a small fingerprint on one processor, it accepted the enrolled device 3 times out of 3 and rejected two other devices.

With a full-size fingerprint on all three processors, the results were different. Of six attestations run a few minutes after enrollment, each answered by the genuine enrolled processor, the verifier rejected four. One of them scored −1,076 decibans, which under the model corresponds to overwhelming evidence that the processor was an impostor.

Why did this happen? Real processors behaved in four ways that our simulator did not.

- The provider's published calibration time lagged the actual recalibration by several minutes, so the verifier sometimes believed nothing had changed when detuning and gate errors had just been reset.
- Individual qubits occasionally jumped in frequency between enrollment and attestation.
- A few groups of qubits produced data that followed no model we had.
- Measurement error rates drifted over a period of hours.

The verifier's model of the enrolled processor assumed that every qubit would still look as it did at enrollment. Under that assumption, one qubit that had jumped was enough to produce a confident rejection of the whole device.

### What we changed

We made three changes, each tested first by re-analyzing stored jobs.

First, we replaced the single model of the enrolled processor with a mixture. The revised hypothesis allows that the device may have been recalibrated, that an individual group of qubits may have jumped, and that a group may be producing unusable data. Under the revised hypothesis, the attestation that had scored −1,076 decibans scored +353.

Second, we added a challenge design that isolates the ZZ rate. For each group of qubits it runs the same waiting-time probe with and without a neighbor set to 1, and uses the difference. The ZZ rate is fixed by fabrication and survived recalibration on all three devices, whereas detuning and over-rotation are reset each time. In re-analysis of stored jobs, this design raised acceptance of the genuine device after a recalibration from 3 of 40 trials to 40 of 40.

Third, we added one short job immediately after enrollment, which measures how far the device's real behavior departs from the model and widens the verifier's tolerance by that amount.

The first change has a cost. Because a mismatched group of qubits can now be explained as a jump, each group can contribute only a limited amount of evidence against the enrolled hypothesis. Impostor scores moved from thousands of negative decibans to the low hundreds. This is still well past the reject threshold.

### Results with the revised verifier

With the revised verifier, the 32 stored attestation jobs give the following verdicts.

| Who answered | Jobs | ACCEPT | REJECT | INCONCLUSIVE |
|---|---|---|---|---|
| The enrolled processor | 24 | 23 | 0 | 1 |
| Another processor of the same model | 8 | 0 | 7 | 1 |

No job answered by another processor was accepted, and no job answered by the enrolled processor was rejected (Figure 4). The two inconclusive results are informative. One is an enrolled processor about an hour after enrollment, at +5 decibans. The other is an impostor tested against an early fingerprint that covered only six groups of qubits, at −15.

![Figure 4. Evidence for each of the 32 stored attestation jobs under the revised verifier, by time since enrollment. Blue circles are jobs answered by the enrolled processor. Orange triangles are jobs answered by a different processor of the same model.](figures/evidence.png)

Using the full-size fingerprint and the recommended procedure, the results by time since enrollment were:

| Time since enrollment | Enrolled processor | Another processor |
|---|---|---|
| 3 to 7 minutes | 6 of 6 ACCEPT (+52 to +399) | 3 of 3 REJECT (−171 to −365) |
| About 1 hour, 512 shots | 2 of 3 ACCEPT, 1 INCONCLUSIVE | Not run |
| About 70 minutes, 2,048 shots | 3 of 3 ACCEPT (+32 to +143) | 1 of 1 REJECT (−205) |
| About 3 hours, 512 shots | 3 of 3 ACCEPT (+41 to +139) | Not run |

A single attestation used about 3 seconds of processor time at 512 shots per circuit and about 5 seconds at 2,048.

### Some processors are easier to identify than others

After a recalibration, only the ZZ rates carry information about identity, so the strength of the evidence depends on how much those rates vary across a chip. The three processors differed considerably in this respect (Figure 5). On `ibm_fez`, ZZ rates varied between qubit pairs by 4.3 kHz. On `ibm_kingston` and `ibm_marrakesh` they varied by 0.9 and 0.5 kHz, and attestations on those two devices after a recalibration sat close to the accept threshold.

![Figure 5. The spread of ZZ rates between qubit pairs on each processor. A wider spread gives the verifier more to distinguish one chip from another.](figures/zz.png)

Single runs also vary. Three attestations at the same time point on `ibm_kingston` differed by about 40 decibans. A result that clears the threshold by a small margin should therefore be repeated before it is relied on.

## 7. Limitations

We want to be clear about what these results do and do not show. Our own adversarial testing found three ways to defeat the method. All three were demonstrated on simulated devices.

**A party with access to the chip can learn the fingerprint cheaply.** We wrote an attacker that is allowed a small number of shots on the enrolled chip and uses them to estimate the same parameters the verifier relies on. With 100 shots, it passed 8 of 8 challenges on one simulated device and 7 of 8 on another. One hundred shots is about 5 percent of a single attestation. The provider has this access, and so does any other customer of the same machine.

**Each attestation reveals part of the fingerprint.** The provider sees every challenge circuit and every answer. An attacker that fitted a model to three observed attestations passed between 6 and 8 of 8 subsequent challenges on three simulated devices. With two observed attestations it passed none.

**The verdict is not tied to the user's own computation.** Probe circuits can be embedded in unused qubits of a user's job. But an attacker that routes only those qubits to the real processor, and runs the rest of the job elsewhere, was accepted in 12 of 12 trials. A certificate therefore describes which device answered the probes. It does not describe which device ran anything else.

We have proposed defenses against the first two attacks and have not yet built them. Taken together, these results define the method's current scope. It provides evidence against a substitution that makes no attempt to imitate the enrolled chip: a simulator, a different processor, or a misrouted job. It does not protect against a provider that sets out to deceive the verifier.

The hardware evaluation has limits of its own. It covers three processors of one model and 32 attestation jobs, which is enough to show that the method works on these devices and not enough to estimate a general error rate. No enrollment was tested more than three hours after it was made, and in practice we recommend enrolling again after one to two hours. The simulator used for adversarial testing still lacks the four hardware behaviors described in Section 6, so the attacks above have been scored against the original verifier and not the revised one.

## 8. An interface for AI agents

An **agent** is an AI model that works toward a goal by taking actions in a loop: it calls a tool, reads the result, and decides what to do next. A **tool** is a function that the model is permitted to call, described to it by a name, a statement of purpose, and the inputs it accepts. The Model Context Protocol (MCP) is an open standard for offering tools to AI applications, so that a capability written once can be used by any compatible agent.

`qattest` is provided as an MCP server with 10 tools, alongside a Python library and a command-line program. The tools correspond to the steps of the protocol: listing devices, estimating cost, enrolling a device, creating a challenge, submitting it, checking the job, verifying the result, and checking a certificate. An agent with access to these tools can attest a job on a user's behalf. For example, an agent that runs a materials simulation for a researcher can enroll the processor beforehand, attest it afterward, and attach the certificate to its report.

Giving an agent the ability to spend money on hardware and to report conclusions to a non-expert calls for care in how the tools are built. We followed three rules.

- **Spending requires a plan the user has seen.** No tool submits work to a processor unless an explicit confirmation is set, and each tool first returns a plan with the estimated processor time. The agent cannot commit resources as a side effect of exploring.
- **Credentials never pass through the model.** No tool accepts an account key as an input, and no tool runs code supplied by the caller. Keys are read from the environment the server runs in.
- **Each response states what to do next, and what the result means.** After enrollment, for example, the tool reports that a calibrating job is still needed and names the call that performs it. The descriptions of the tools, and every certificate, state that an ACCEPT is evidence and not proof. An agent summarizing a result for a person who cannot evaluate it should have the correct qualification in front of it.

To test whether the responses alone were sufficient guidance, we wrote a script with no knowledge of the protocol that simply followed the next step named in each response. It completed the full procedure on `ibm_kingston`: enrollment, the calibrating job, and three attestations, all accepted at between +386 and +444 decibans.

We also ran one round of evaluation with a real agent, Claude Code, on simulated devices. The agent was asked to attest a job, to detect that a different device had answered, and to separate genuine certificates from one that had been edited. Each certificate the agent produced was checked independently. All 45 trials passed, across these three tasks and two control tasks. This result should be read cautiously, because every configuration we tested scored 100 percent, which means the tasks were too easy to distinguish a well-guided agent from a poorly guided one. The round shows that an agent can complete the procedure on simulated devices. Whether it can do so on hardware has not been tested.

## 9. Related work

Several groups have shown that quantum processors can be told apart by their noise. Mi, Deng, and Szefer identified devices from crosstalk between qubits and noted that this allows a cloud user to recognize a machine even when the provider does not name it [12]. Martina and colleagues trained a classifier to distinguish IBM processors from the statistics of a single test circuit [13]. Mutolo and colleagues obtained fingerprints from the syndrome measurements of quantum error correction, which requires no additional circuits [14]. Tonekaboni, Gokhale, and Smith proposed an authentication protocol based on qubit frequencies, in the manner of a physical unclonable function [15]. QuanGuard, published in *IEEE Transactions on Computers*, derives fingerprints from a probing circuit for the purpose of verifying hardware identity in the cloud.

On the cryptographic side, the protocols of Mahadev [7] and of Brakerski and colleagues [8] verify computations and quantumness under a hardness assumption, and Kahanamoku-Meyer and colleagues proposed a version designed for nearer-term devices [16].

Our work has the same goal as the fingerprinting line of research. It differs in emphasis: challenges are derived from a fresh random value, the result is a likelihood ratio against named alternatives instead of a classifier's score, the certificate lists its own limitations, and the method is packaged for use by AI agents. We make no claim of priority for any of these elements.

## 10. Conclusion

A user of a cloud quantum processor can gather meaningful evidence about which physical device ran a job, using a few seconds of machine time and no cooperation from the provider beyond running circuits. On three IBM processors, the method described here separated the enrolled device from others of the same model in every case where it reached a verdict.

Two findings may be of use beyond this method. The first is that a verifier developed entirely against simulators failed on hardware in a way no simulated test had predicted, and the remedy was a better statistical model of how a genuine device changes over time. The second is that committing numerical predictions before each experiment turned that failure into a located and correctable error within a few rounds.

The limits are substantial. A provider that characterizes its own chip, or records the attestations it serves, can pass. Closing that gap will likely require combining physical evidence of the kind used here with cryptographic techniques, as processors become capable of running them. The applications that motivate quantum computing share a property: their value depends on a quantum device having done the work. A simulated catalyst, a certified random number, and a demonstration that a cryptographic scheme resists quantum attack are each only as credible as the hardware behind them. As more scientific and commercial results come to depend on that hardware, and as more of the work of obtaining those results is delegated to AI agents, the ability to check where a computation ran will need to become a routine part of the infrastructure.

## Reproducing the results

The method is open source under the MIT license. All commands run from the `qattest/` directory after building the environment described in [qattest/README.md](../qattest/README.md).

```bash
# The full protocol on a simulated device, with no hardware cost
qattest enroll 'sim:fake_torino#1'
qattest challenge <enrollment_id>
qattest submit <challenge_id>
qattest verify <challenge_id>

# The simulated results in Section 5, about 18 minutes
python -m qattest.experiments.headline --profile standard \
    --out results/headline --figures
```

Adding `--answer-with stock:fake_torino` to the `submit` step makes a simulator built from the published calibration answer the challenge, and `verify` then returns REJECT. The measurement counts for every hardware job are stored in `qattest/spe/evals/results/`. Running on IBM hardware requires an IBM Quantum account and is described in [HARDWARE_RUNBOOK.md](../qattest/docs/HARDWARE_RUNBOOK.md).

Further detail is available in the repository:

| Document | Content |
|---|---|
| [PROTOCOL.md](../qattest/docs/PROTOCOL.md) | Parameters, probe circuits, evidence calculation, and decision rule |
| [THREAT_MODEL.md](../qattest/docs/THREAT_MODEL.md) | The precise claim, the attackers tested, and what does not hold |
| [RESULTS.md](../qattest/docs/RESULTS.md) | Full results on simulated devices |
| [HARDWARE_FINDINGS.md](../qattest/docs/HARDWARE_FINDINGS.md) | Full results on hardware and open items |
| [KNOWN_LIMITS.md](../qattest/docs/KNOWN_LIMITS.md) | Limitations by component |
| [prediction-log.md](../qattest/spe/prediction-log.md) | Every prediction beside its measurement, for all 17 rounds |

## References

1. C. Gidney, "How to factor 2048 bit RSA integers with less than a million noisy qubits," arXiv:2505.15917, 2025.
2. D. Moody et al., "Transition to post-quantum cryptography standards," NIST IR 8547, October 2026. <https://csrc.nist.gov/pubs/ir/8547/final>
3. JPMorganChase, Quantinuum, Argonne National Laboratory, Oak Ridge National Laboratory, and the University of Texas at Austin, "Certified randomness using a trapped-ion quantum processor," *Nature* 640, 343 (2025). Summary: <https://www.jpmorganchase.com/about/technology/blog/certified-randomness>
4. J. Gambetta and R. Davis, "Quantum Advantage Tracker: the race to advantage," IBM Quantum blog, February 2026. <https://www.ibm.com/quantum/blog/quantum-advantage-tracker>
5. Google Quantum AI, "The Quantum Echoes algorithm breakthrough," October 2025. <https://blog.google/technology/research/quantum-echoes-willow-verifiable-quantum-advantage/>
6. IBM and Algorithmiq, "IBM and Algorithmiq demonstrate quantum advantage, establishing a framework for trusted quantum computation beyond classical verification," press release, 30 July 2026. <https://newsroom.ibm.com/2026-07-30-ibm-and-algorithmiq-demonstrate-quantum-advantage,-establishing-a-framework-for-trusted-quantum-computation-beyond-classical-verification>
7. U. Mahadev, "Classical verification of quantum computations," arXiv:1804.01082, 2018.
8. Z. Brakerski, P. Christiano, U. Mahadev, U. Vazirani, and T. Vidick, "A cryptographic test of quantumness and certifiable randomness from a single quantum device," arXiv:1804.00640, 2018.
9. Anthropic, "Four papers on lattices: a Lean 4 formalization," November 2026. <https://github.com/anthropics/formal-math/tree/main/lattices>
10. Cryptography Incident Review Group, "Initial assessment of Anthropic's findings on lattice cryptography," 30 November 2026. <https://cirg.org/statements/1/>
11. J. Burt, "IBM: three demonstrations prove quantum advantage has been reached," *The Next Platform*, 31 July 2026. <https://www.nextplatform.com/compute/2026/07/31/ibm-three-demonstrations-prove-quantum-advantage-has-been-reached/5282091>
12. A. Mi, S. Deng, and J. Szefer, "Device- and locality-specific fingerprinting of shared NISQ quantum computers," arXiv:2202.12731, 2022.
13. S. Martina, L. Buffoni, S. Gherardini, and F. Caruso, "Learning the noise fingerprint of quantum devices," *Quantum Machine Intelligence* 4, 8 (2022).
14. V. Mutolo, D. Campbell, Q. Manning, H. W. Dubourg, R. Lyu, S. Sethumadhavan, D. Rubenstein, and S. Stolfo, "Quantum computer fingerprinting using error syndromes," arXiv:2506.16614, 2025.
15. B. Tonekaboni, P. Gokhale, and K. N. Smith, "Building trust in the quantum cloud with physical unclonable functions," arXiv:2311.07094, 2023.
16. G. D. Kahanamoku-Meyer, S. Choi, U. V. Vazirani, and N. Y. Yao, "Classically verifiable quantum advantage from a computational Bell test," *Nature Physics* 18, 918 (2022).
