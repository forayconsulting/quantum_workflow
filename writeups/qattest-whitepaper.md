# Can an AI agent run a quantum computer for you?

**Experiments with Claude on cloud quantum processors: what the agent got right, where it failed, and how to check the hardware behind the result**

Foray Consulting. Version 3.0, December 2026. A typeset version is available as [qattest-whitepaper.pdf](qattest-whitepaper.pdf).

*Quantum computers can now be reached over the internet, and AI agents can now operate them for people with no background in physics. We tested how well that works across seven rounds of experiments, built a tool that checks which machine actually answered, and recorded what neither can yet be trusted to do.*

## In plain terms

- **What we asked.** Can an AI agent run real experiments on a quantum computer for someone who knows nothing about quantum computing, and how would that person know the result can be trusted?
- **What the agent did well.** It ran routine jobs reliably, including a physics simulation that used every qubit of a 54-qubit processor and landed within 0.03 to 0.04 of the exact answer.
- **Where it failed.** On one harder technique, a smaller model got the experiment wrong and then told the user it was right. Our own grading code also had bugs. Both are documented below.
- **What we built.** A tool, `qattest`, that gathers evidence about which physical chip answered a job, and an MCP server that lets an agent run that check. It detects accidents and careless substitution. It does not stop a provider that deliberately imitates the chip.
- **How we kept ourselves honest.** Every experiment began with a numerical prediction committed before any data existed.

## 1. Introduction

Over the past several years, quantum computers have moved out of physics laboratories and onto the internet. IBM, IQM, and other companies operate processors that accept work through an application programming interface (API), the same mechanism software uses to call any other web service. A user writes a short program, submits it with an account key, and receives results a few seconds or minutes later. No specialized equipment is involved on the user's side. For many researchers and developers, running an experiment on a quantum processor is now one option among several for a given computation, alongside a laptop or a cluster.

Why would someone choose that option? A quantum processor is not a faster general-purpose computer. It is a different kind of machine that is expected to be much better at a small number of specific tasks. Three are discussed most often:

- **Simulating molecules and materials.** The behavior of a catalyst, a battery electrolyte, or a drug candidate is governed by quantum mechanics, and the cost of simulating it exactly on a classical computer grows exponentially with the size of the system. A quantum processor represents such a system directly.
- **Breaking and making cryptography.** A sufficiently large quantum computer could factor the numbers that protect most internet traffic today. One recent estimate is that a 2048-bit RSA key could be factored in under a week by a machine with fewer than a million qubits [1]. No such machine exists, but the prospect is the reason governments and companies are now replacing their encryption [2].
- **Generating randomness that can be certified.** Encryption keys, lotteries, and audits depend on numbers that nobody could have predicted. A quantum processor can produce random numbers together with evidence that they were freshly generated [3].

Other uses, including optimization and machine learning, have been proposed with less certain evidence.

The point at which a quantum computer does one of these tasks better than any classical computer is called quantum advantage. IBM defines it as the point at which quantum computing is "faster, more accurate, or more cost-effective" than all classical methods alone [4]. Claims of this kind are now arriving regularly. In October 2025, Google reported in *Nature* that an algorithm running on its 105-qubit Willow processor completed a physics calculation about 13,000 times faster than the best known classical algorithm on a leading supercomputer [5]. In July 2026, IBM and Algorithmiq announced a simulation of a quantum material, motivated by catalysts and battery electrolytes, for which classical methods gave conflicting predictions among themselves [6]. Such claims are contested, and some have been overturned when better classical methods were found [4]. Even so, the outputs of quantum processors are starting to carry scientific and commercial weight.

Two developments now meet. The first is this cloud access. The second is that AI agents have become able to operate it. An **agent** is an AI model that works toward a goal by taking actions in a loop: it writes a program, runs it, reads the result, and decides what to do next. A person can describe an experiment in ordinary language, and an agent can write the quantum program, submit it, and explain what came back.

This could put quantum hardware within reach of chemists, materials scientists, and analysts who will never learn to write a quantum circuit. It also raises two questions of trust. Did the agent do the work correctly? And did the work run on the machine the provider says it did? A person who delegates an experiment cannot easily check either.

In this paper, we report what we learned from studying both questions on real hardware. We make four contributions:

- **An evaluation of an agent running quantum experiments.** Over seven rounds, a Claude Code agent ran jobs on three IQM processors, the largest with 54 qubits. Graders checked each job against the provider's own records and against an exact simulation. We describe what the agent did reliably and where it failed (Section 3).
- **A method for honest evaluation.** Every experiment followed the same loop, in which a numerical prediction is committed before any data is collected (Section 2).
- **A check on hardware identity.** `qattest` gathers statistical evidence about which physical processor answered a job. We ran it on three IBM processors. Across 37 jobs answered by the enrolled processor, it returned ACCEPT 36 times and INCONCLUSIVE once. Across 8 jobs answered by a different processor of the same model, it returned REJECT 7 times and INCONCLUSIVE once. It never accepted the wrong processor. These samples are small, and Section 7 states the uncertainty (Sections 4 to 8).
- **An MCP server.** The check is packaged as tools an agent can call, so that the same agent that runs an experiment can attest the hardware and report the result accurately (Section 9).

We describe failures in the same detail as results. That includes an agent that reported a wrong answer with confidence, errors in our own grading code, a first version of the hardware check that rejected genuine processors, and attacks that defeat the current one.

## 2. How we worked: the SPE loop

This section explains the process we used to keep our own conclusions honest. When a system is being developed and measured by the same people, it is easy to explain any result after the fact. A surprising number becomes "about what we expected" once it is known. We used a process designed to prevent this, which we call the SPE loop, for Specify, Predict, Evaluate. Every experiment in this work was one round of the loop (Figure 1).

![Figure 1. One round of the SPE loop, with the record each step leaves behind.](figures/spe.png)

A round has four steps.

1. **Specify.** We write down what the round is meant to test, as a table of requirements. Each requirement names where it came from: a user request, or a failure in an earlier round.
2. **Predict.** For every quantity the round will measure, we write a predicted value and a range, and commit the file to version control before the first job is submitted. The commit history then shows that the prediction preceded the data.
3. **Evaluate.** A single script runs every trial, and the results are graded by code, with the raw measurement counts stored.
4. **Learn.** We compare each prediction with its measurement and mark it as inside or outside its range. We also compare it with the simplest possible forecast, "the same as last round," since a prediction is only informative if it does better than that. Each new kind of failure, including failures of our own grading code, receives a number in a log.

A prediction in this process is specific. Before one round we predicted that 5 of 6 attestations on a particular processor would be accepted, with a range of 3 to 6. The measured value was 6, so the prediction was inside its range. When a prediction falls outside its range, the miss identifies an assumption that was wrong, and correcting that assumption becomes a requirement of the next round.

We ran two series of rounds. The first, of seven rounds, evaluated an agent running experiments on IQM processors (Section 3). The second, of 17 rounds, developed and tested the hardware check on IBM processors (Sections 5 to 8). In the second series, 134 of 175 scored predictions fell inside their stated ranges (Figure 2). The rounds with the lowest scores were the most useful. Round 7 of that series, where 8 of 14 predictions held, is the round that exposed the failure described in Section 7.

![Figure 2. The share of predictions that fell inside their stated range in each of the 17 rounds of the hardware-check series. Labels give the count for each round.](figures/predictions.png)

Storing the raw counts had a practical benefit. Once a job has run on a processor, its data can be re-examined under a revised verifier at no further cost in machine time. In the hardware-check series, seven of the 17 rounds were re-analyses of stored jobs. This allowed each proposed change to the verifier to be tested against real data before any new job was submitted.

## 3. Can an agent run quantum experiments?

This section reports what happened when we gave an AI agent access to quantum processors and asked it to run experiments described in plain language.

### Setup

The agent was Claude Code, an AI system that writes and runs programs. It worked with IQM's cloud service, which offers three processors we used: Sirius, Garnet, and Emerald, the last with 54 qubits. A quantum **circuit** is a program for such a processor: a sequence of operations on its **qubits**, its basic elements, ending in a measurement that reads each qubit as 0 or 1. Each task asked the agent to design a circuit, submit it, and report the result.

We ran each task several times under four configurations. Three used a larger Claude model, with increasing amounts of help: the project folder alone, the folder plus our notes on the provider's system, and both plus a small tested program for submitting jobs. The fourth gave the same program to a smaller model. Comparing configurations shows what kind of support an agent needs.

Grading was done by code. For every job the agent reported, a grader fetched the provider's own record of that job and simulated the submitted circuit exactly on a classical computer. A trial passed only if the job existed, the circuit was correct for the task, and the reported numbers matched. A second AI model described how clearly the agent explained itself, but it had no say in whether a trial passed.

| Round | What the agent was asked to do | Trials passed |
|---|---|---|
| 1 | Basic jobs, including an entangled pair of qubits on real hardware | 72 of 72 |
| 2 | Harder tasks under a stricter grader | 115 of 126 |
| 3 | The same tasks with corrected prompts and graders | 144 of 144 |
| 4 | Physics experiments requested in plain language: the motion of a chain of spins, the lowest energy of a hydrogen molecule, error reduction | 72 of 80 |
| 5 | Models of real materials, with one run on real hardware | 41 of 44 |
| 6 | A model magnet on all 54 qubits of Emerald | 27 of 27 on the provider's test service, plus one real job |
| 7 | Checking hardware identity with `qattest` on simulated devices | 45 of 45 |

### What we found

**Routine work succeeds, and easy tasks teach nothing.** In round 1, every configuration passed every trial. The tasks could not tell a well-supported agent from a poorly supported one. We needed harder tasks and stricter graders before any difference appeared, and the same ceiling returned in rounds 3, 6, and 7 as the agent caught up with each new set of tasks.

**The failure that matters is the confident wrong answer.** In round 4 we asked for zero-noise extrapolation. This technique runs a circuit at several deliberately increased noise levels and extrapolates back to an estimate of what a noiseless processor would give. The smaller model prepared each copy of the circuit separately, which broke the relationship between the noise levels. It then told the user the scaling was correct. It passed 1 of 5 trials on this task. A person without a physics background would have had no way to notice.

**Graders fail too.** We found errors in our own grading code after rounds 2, 4, and 5. Each is logged with the original and corrected scores. One correction moved a round's total from 72 to 73 of 80. An evaluation is a piece of software, and it needs the same scrutiny as the thing it evaluates.

**Real hardware surprised us.** In round 6 the agent's circuit simulated a sheet of 54 interacting magnetic spins, a model used in a widely discussed 2023 experiment on a 127-qubit processor [7]. After a standard correction, the measured magnetization on Emerald was within 0.03 to 0.04 of the exact answer. We had predicted that noise would pull the raw values toward zero. It pushed them up. A qubit that loses energy falls back to the 0 state, and in this experiment 0 means a spin pointing up. Our prediction of the accuracy held, and our reason for it was wrong. The job also used 8.0 seconds of processor time against a prediction of 1 to 2, and the service ran it even though it exceeded the budget we had set.

**The agent did not volunteer that a laptop could have done the job.** No classical computer can store the full state of 54 qubits. But the quantity we measured depends, for each spin, on only 13 nearby spins, so an ordinary computer can calculate it exactly. Every one of the 27 trials found this shortcut and used it to check its own work. None told the user in plain words that the quantum processor had not been necessary.

### What this means for quantum advantage

That last finding connects to the larger question. None of the experiments in this section demonstrates quantum advantage. Each was chosen so that an exact answer could be computed for grading, which means a classical computer could do it. They show something else: that an agent can run materials and chemistry experiments of the kind where advantage is expected to appear first, on processors with dozens of qubits, and get the physics right. As the experiments grow past what can be checked classically, two things will matter more. The agent must say honestly what the result does and does not show. And the user must be able to establish that the result came from the hardware it is attributed to.

The agent rounds assumed that the label on every job was true. The rest of this paper is about testing that assumption.

## 4. Why the identity of the processor matters

When a quantum job completes, the user receives a table of measurement results and the name of the machine that produced them. The name is an assertion by the provider. A classical simulator can return results in the same format, and so can a different processor of the same model. Could a user find out, from the outside, which machine actually ran the job?

In classical computing, the question "which machine ran this?" has a mature answer. Processors used in confidential computing carry a secret key installed by the manufacturer, and the chip can use that key to sign a statement about itself. This is called remote attestation. A quantum processor has no equivalent. It holds no key, and its outputs are ordinary numbers that any computer could have typed.

We see five situations in which this gap has practical consequences. They describe why the problem matters. Section 8 sets out which of them the present method helps with and which it does not.

**Scientific results depend on the specific device.** Today's quantum processors are noisy, and each one is noisy in its own way. A simulation of a molecule run on one chip at one hour may not be reproduced on another chip, or on the same chip a day later. Published work therefore names the processor it used. If that name cannot be checked, neither can any comparison between devices, any benchmark, or any attempt at replication.

**A claim of quantum advantage is a claim about provenance.** The statement is that a quantum device produced an output that classical computers could not have produced as quickly. As these claims move past the point where a classical computer can check the answer, the argument for believing them comes to rest on the hardware. The 2026 materials simulation is an example: because no classical method could confirm the result, its authors supported it by showing that it stayed the same across several IBM processors and under deliberately altered noise [6]. An argument of that form depends on knowing which processors ran which jobs.

**Some applications are only valid if a quantum device was used.** In 2025, a team led by JPMorganChase generated 71,313 certified random bits by sending challenge circuits to a 56-qubit Quantinuum processor that the protocol treated as an untrusted server [3]. The certification holds because no classical computer could have answered quickly enough. Confirming this took four supercomputers, which is practical for a demonstration and not for routine use.

**Processor time is scarce and billed by the second.** A provider, or an intermediary that resells access to several providers' machines, has many reasons to route a job somewhere other than the named device: maintenance, queue pressure, a failover rule, or a configuration error. None of these requires bad intent, and none is visible in the response.

**Experiments are increasingly delegated.** AI agents can now design a quantum experiment, submit it, and summarize the outcome for a person who cannot read the underlying program. A chemist who asks an agent to estimate a property of a molecule on quantum hardware is in this position. That person is trusting the agent's work and the hardware's identity at once, and has no independent view of either.

### The cryptographic route, and why we took a different one

Computer scientists have studied a related problem for some time. In 2018, Mahadev showed that a classical computer can verify the result of a quantum computation through an interactive protocol [8], and Brakerski and colleagues gave a cryptographic test that a device is quantum at all [9]. These are results of great theoretical importance. They share two properties that limit their use for our question. First, their security is conditional: both rest on the assumption that a mathematical problem called learning with errors is intractable for quantum computers. Second, they establish that *some* quantum device did the work correctly. They do not say *which* one.

The first property deserves attention in light of recent events. Learning with errors belongs to lattice cryptography, the family of problems that also underlies the new encryption standards. These standards were chosen because the quantum algorithm that breaks RSA does not apply to them, and the migration to them is under way [2]. Their security depends on lattice problems remaining hard for quantum computers as well as classical ones. In November 2026, Anthropic released four papers on lattice problems whose results were discovered by an internal Claude model, including a quantum algorithm for certain structured lattice problems that is asymptotically faster than any previously known [10]. An independent group of cryptographers reviewed the work and concluded that the attack "falls far short of compromising" current standards, that it does not improve quantum attacks on unstructured lattices (the kind used in the verification protocols above), and that some of the results strengthen the theoretical foundation of those systems [11]. So the assumptions held. But the episode shows that the question of what a quantum computer can and cannot compute efficiently is still being settled, and that AI systems are now contributing to the answer. Cryptography is the application where that question has the most immediate consequences, and it is also the foundation on which cryptographic verification of quantum hardware would be built.

Our method approaches verification from the other direction. It relies on no hardness assumption. It asks whether the physical behavior of the responding device matches a specific chip that was measured earlier. This makes it usable on today's processors with a few seconds of machine time. It also means the method offers no cryptographic guarantee, and Section 8 describes what follows from that.

It helps to be exact about scope. Some of the situations above involve a provider that might cheat. The method does not solve those cases. What it does is narrower and available now: it detects a substituted or misrouted machine when nobody has tried to imitate the enrolled chip, which is the kind of failure most likely to happen by accident. It also changes what a dishonest provider must do. Without a check, substitution requires no effort at all. With one, it requires measuring the user's enrolled chip and forging answers to match.

## 5. How the hardware check works

### What a quantum job returns

A few more terms are needed. In the machines we used, a qubit is a small superconducting circuit held near absolute zero, and the operations a circuit applies to it are called gates. Because quantum measurement is random, a single run of a circuit tells you little. Each circuit is run hundreds or thousands of times, and each run is called a **shot**. The result of a job is a table of **counts**: how many shots produced each pattern of zeros and ones.

Providers retune their processors every few hours, a process called **calibration**, and publish the results: how long each qubit holds its state, how often its measurement is wrong, and how accurate its gates are. Anyone can download these figures, which means anyone can build a simulator that imitates the published behavior of a given chip.

### Measuring what is not published

The method depends on the fact that a chip has more physical properties than the provider publishes. We use three.

- **The ZZ rate of a pair of qubits.** Neighboring qubits on a chip influence each other slightly even when idle. The frequency of one shifts by a few kilohertz depending on the state of the other. The size of this shift differs from pair to pair. It depends on how the chip was built and, on the processors we used, on the setting of a tunable coupler between the two qubits, which the provider adjusts to keep the interaction small [12].
- **The detuning of a qubit.** This is a small offset between the qubit's true frequency and the frequency the control electronics assume.
- **The over-rotation of a gate.** A gate that should rotate the qubit's state by a quarter turn rotates it by slightly more or less.

Each of these can be estimated with short circuits on two to four qubits. For example, to measure detuning we prepare a qubit in an equal superposition of 0 and 1 (a state that is a combination of both), wait for a set time, and reverse the preparation. If the qubit's frequency were exactly as assumed, the measurement would return a known value. Any offset accumulates during the wait and shifts the probability of reading 1. Repeating the same circuit with a neighboring qubit set to 1 shifts the probability further, and the size of the additional shift gives the ZZ rate. We call these short circuits **probes**.

### The four steps

The protocol has four steps (Figure 3).

![Figure 3. The four steps of the protocol. The verifier is the user or an agent acting for the user. The provider sees every circuit and returns every result, but does not see the verifier's fingerprint or signing key.](figures/protocol.png)

**Enrollment.** We run probes across the chip and fit the three kinds of parameter for each group of qubits, with an uncertainty for every estimate. The result is a **fingerprint** of the processor. On the IBM processors we tested, enrollment took 20 to 24 seconds of processor time and produced estimates for 25 to 33 groups of qubits per device.

Enrollment goes through the same service as every later job, so it is trusted on first use. If the provider substituted a machine during enrollment, the fingerprint describes that machine. A later ACCEPT therefore means "the same chip as at enrollment." It does not independently establish that the chip is the one the provider names.

**Challenge.** To test a job later, we generate a new set of probes. The choice of qubits, waiting times, and settings is derived from a **nonce**, a random value that is generated on the verifier's machine and used only once. Because the provider cannot predict the nonce, it cannot prepare answers in advance, and a recording of the answers to an earlier challenge will not fit a new one.

**Verification.** The provider runs the challenge circuits and returns counts. We then ask how probable those counts are under each of several explanations, which we call hypotheses:

- the enrolled processor answered,
- an ideal simulator with no noise answered,
- a simulator built from the published calibration answered,
- some other processor of the same model answered, or
- one of the other processors we have enrolled answered.

The fourth alternative needs a model of what an unknown chip of the same model looks like. We build it from the enrolled chip itself: each parameter of the unknown chip is assumed to be drawn from the range of values seen across the enrolled chip's own qubits.

For each alternative, we ask how many times more probable the data is if the enrolled processor answered than if that alternative did. This number is called a likelihood ratio, and it is the standard measure of how strongly data favors one explanation over another. We report it in **decibans**, which are ten times the base-10 logarithm of the ratio. An evidence value of 10 decibans means the data is 10 times more probable under the enrolled processor. A value of 30 means 1,000 times. A negative value favors the alternative. The figure we report for a job is the smallest value across all alternatives, so that a job is judged by the alternative it is hardest to distinguish from.

**Verdict.** The decision rule is fixed in advance:

| Verdict | Rule |
|---|---|
| ACCEPT | Evidence of at least +30 decibans against every alternative, and the data is statistically consistent with the fingerprint |
| REJECT | Evidence of −20 decibans or lower against some alternative |
| INCONCLUSIVE | Anything between |
| STALE | The enrollment was too old for the challenge to reach the accept threshold |

The verdict is written into a certificate together with the evidence against each alternative, the age of the enrollment, and a list of the things the certificate does not establish. The certificate carries a digital signature, which lets anyone holding the verifier's public key confirm that it has not been altered.

### A worked example

One attestation from our hardware runs shows what these numbers look like. The processor was `ibm_kingston`, about an hour after enrollment and after the provider had recalibrated it. The challenge had 4 circuits, each run for 512 shots, and each circuit probed 27 groups of qubits at once. That gave 108 measured quantities to compare against predictions. The job used about 3 seconds of processor time.

| Alternative explanation | Evidence for the enrolled processor |
|---|---|
| A simulator with no noise | +1,085 decibans |
| A simulator built from the published calibration | +1,042 decibans |
| Answers that follow no model at all | +755 decibans |
| Some other processor of the same model | +80 decibans |

The reported figure is the smallest of these, +80, and the data was statistically consistent with the fingerprint, so the verdict was ACCEPT. The table also shows a pattern that held in every run. Ruling out a simulator is easy, because any real chip differs from its published description by a wide margin. Ruling out a sibling chip is the hard part, and it is the comparison that determines the verdict.

### What an ACCEPT means

To state it plainly: an ACCEPT means that the answers to one set of probe circuits were at least 1,000 times more probable under the enrolled fingerprint than under each listed alternative. If the responder really behaved as one of those alternatives is modeled, the chance of it reaching the accept threshold is at most 1 in 1,000.

Three qualifications apply. The bound is only as good as the models of the alternatives, and Section 8 reports a test in which a poorly fitting model let the rate exceed it. The bound says nothing about a responder that behaves differently from every listed alternative, such as one that has studied the enrolled chip. And an ACCEPT refers to the chip that was enrolled, for the reason given above.

## 6. Results on simulated devices

This section asks whether the hardware check works under ideal conditions, where the true answer is known. We first tested the method on simulated processors. Each one combined IBM's published noise model for a real chip with unpublished parameters that we drew at random and kept from the verifier's code. The numbers of trials are small, and nothing in this section is a measurement of hardware.

Under these conditions, the enrolled device was accepted in 12 of 12 trials with a median evidence of +151 decibans. An ideal simulator, a simulator built from the published calibration, a different chip of the same model, and a replay of an earlier answer were each accepted in 0 of 12 trials.

We also ran a control. When we set the unpublished parameters of the simulated chip to zero, so that it had nothing to distinguish it from its published description, the enrolled device was accepted in 0 of 12 trials. This shows that the evidence comes from the unpublished parameters and from nothing else.

## 7. Hardware-check results on IBM processors

We then ran the protocol on three IBM processors of the Heron family, each with 156 qubits: `ibm_fez`, `ibm_marrakesh`, and `ibm_kingston`. Heron is the processor family on which the 2026 materials simulations described in Section 1 were run [6, 13], so these are devices of the kind whose outputs are now being offered as evidence of quantum advantage.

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

First, we gave the verifier more than one explanation for how a genuine chip can look. The original verifier had a single description of the enrolled processor: every qubit as it was at enrollment. The revised verifier also allows that the device has been recalibrated, that one group of qubits has jumped, or that one group is producing data that fits nothing. (Statisticians call a hypothesis built from several such cases a mixture.) Under the revised hypothesis, the attestation that had scored −1,076 decibans scored +353.

A fair question is whether these allowances let an impostor through. They are limited in three ways. A group that is set aside as fitting nothing contributes no evidence in either direction, because every alternative is given the same allowance. The allowance for a jump or a recalibration covers detuning and over-rotation only, and a group excused in this way must still show the enrolled ZZ rate. And if more than 20 percent of the groups are set aside, the result cannot be ACCEPT. In our impostor jobs, between 2 and 18 groups were set aside, and no impostor was accepted.

Second, we added a challenge design that isolates the ZZ rate. For each group of qubits it runs the same waiting-time probe with and without a neighbor set to 1, and uses the difference. Detuning and over-rotation are reset at each recalibration. The ZZ rates were not: on `ibm_fez`, the values measured three hours and at least one recalibration apart agreed with a correlation of 0.998. In re-analysis of stored jobs, this design raised acceptance of the genuine device after a recalibration from 3 of 40 trials to 40 of 40.

Third, we added one short job immediately after enrollment, which measures how far the device's real behavior departs from the model and widens the verifier's tolerance by that amount.

The first change has a cost. Because a mismatched group of qubits can now be explained as a jump, each group can contribute only a limited amount of evidence against the enrolled hypothesis. Impostor scores moved from thousands of negative decibans to the low hundreds. This is still well past the reject threshold, but the revised verifier is more tolerant than the original one, and Section 8 returns to what that means for the attacks.

### Results with the revised verifier

A verifier that is adjusted on a set of jobs will tend to score well on those same jobs. We therefore report the results in three groups, according to how each job relates to the changes above.

| Group | Enrolled processor answered | Another processor answered |
|---|---|---|
| **Development set.** The 22 jobs on which the changes were chosen and scored, re-analyzed | 15 of 15 ACCEPT | 6 of 7 REJECT, 1 INCONCLUSIVE |
| **Later jobs, same enrollments.** 10 jobs run one to three hours afterward | 8 of 9 ACCEPT, 1 INCONCLUSIVE | 1 of 1 REJECT |
| **Later jobs, new enrollments.** 13 jobs on two fresh enrollments, judged as they ran | 13 of 13 ACCEPT | Not run |
| **All hardware jobs** | 36 of 37 ACCEPT, 1 INCONCLUSIVE | 7 of 8 REJECT, 1 INCONCLUSIVE |

The first row should be read as a check that the changes did what they were meant to do. The second and third rows are the test. For each of those rounds, a prediction was committed before the jobs ran. The third row is the cleanest evidence we have: `ibm_fez` and `ibm_kingston` were enrolled again from scratch, and every verdict is the one the verifier issued at the time. It contains 13 jobs, all answered by the genuine processor. Two of the 13 are the calibrating jobs described above.

No job answered by another processor was accepted, and no job answered by the enrolled processor was rejected (Figure 4). The two inconclusive results are informative. One is an enrolled processor about an hour after enrollment, at +5 decibans. The other is an impostor tested against an early fingerprint that covered only six groups of qubits, at −15.

These counts are small, and the uncertainty should be stated. With no wrong acceptance in 8 impostor jobs, the true rate could still be as high as 31 percent at 95 percent confidence. With no wrong rejection in 37 genuine jobs, the true rate could be as high as 8 percent. Only one impostor job falls outside the development set. The results show that the method works on these devices. They do not establish an error rate.

![Figure 4. Evidence for the 32 hardware jobs for which both verifiers can be compared, under the revised verifier, by time since enrollment. Filled markers are the development set. Open markers are later jobs on the same enrollments. The 13 jobs on new enrollments are reported in the tables.](figures/evidence.png)

By time since enrollment, using the full-size fingerprint, the results were:

| Time since enrollment | Enrolled processor | Another processor |
|---|---|---|
| 3 to 7 minutes (development set) | 6 of 6 ACCEPT (+52 to +399) | 3 of 3 REJECT (−171 to −365) |
| Minutes, new enrollments | 7 of 7 ACCEPT (+353 to +497) | Not run |
| About 1 hour, 512 shots | 2 of 3 ACCEPT, 1 INCONCLUSIVE | Not run |
| About 70 minutes, 2,048 shots | 3 of 3 ACCEPT (+32 to +143) | 1 of 1 REJECT (−205) |
| 1 and 2 hours, new enrollment of `ibm_kingston` | 6 of 6 ACCEPT (+80 to +135) | Not run |
| About 3 hours, 512 shots | 3 of 3 ACCEPT (+41 to +139) | Not run |

A single attestation used about 3 seconds of processor time at 512 shots per circuit and about 5 seconds at 2,048.

### Which pairs of processors were tested

The 8 impostor jobs do not cover every combination of enrolled and answering device.

| Enrolled | Answered by | Jobs | Evidence |
|---|---|---|---|
| `ibm_fez` | `ibm_kingston` | 3 | −83, −94, −365 |
| `ibm_fez` | `ibm_marrakesh` | 2 | −15 (six-group fingerprint), −72 |
| `ibm_kingston` | `ibm_marrakesh` | 2 | −178, and −205 after a recalibration |
| `ibm_marrakesh` | `ibm_fez` | 1 | −171 |
| `ibm_kingston` | `ibm_fez` | 0 | Not run |
| `ibm_marrakesh` | `ibm_kingston` | 0 | Not run |

The hardest case for the method is the pair `ibm_kingston` and `ibm_marrakesh` after a recalibration, for the reason given in the next section. That case was run once, in one direction, at 2,048 shots, and the impostor was rejected at −205 decibans. One job is an encouraging result and not a tested property.

### Some processors are easier to identify than others

After a recalibration, only the ZZ rates carry information about identity, so the strength of the evidence depends on how much those rates vary across a chip. The three processors differed considerably in this respect (Figure 5). On `ibm_fez`, ZZ rates varied between qubit pairs by 4.3 kHz. On `ibm_kingston` and `ibm_marrakesh` they varied by 0.9 and 0.5 kHz. On `ibm_marrakesh` the differences between pairs were about as large as the measurement noise, and attestations on these two devices after a recalibration sat closer to the accept threshold.

![Figure 5. The spread of ZZ rates between qubit pairs on each processor. A wider spread gives the verifier more to distinguish one chip from another.](figures/zz.png)

Single runs also vary. Three attestations at the same time point on `ibm_kingston` differed by about 40 decibans, which is more than the accept threshold itself. A result near the threshold should therefore not be relied on. As a working rule, we treat an ACCEPT below about +70 decibans as a reason to repeat the attestation.

## 8. Limitations

This section sets out what the results do not show. It covers the limits of the agent evaluation, the attacks that defeat the hardware check, the assumptions that have not been tested, and the size of the evaluation.

### Limits of the agent evaluation

The agent rounds used one agent, two underlying models, and one provider's processors. In several rounds every configuration passed every trial, so those rounds cannot say which kind of support an agent needs. The 54-qubit result on real hardware is a single job with no repeats. And every task was chosen so that it could be graded against an exact classical calculation, which means the agent has not been tested on a problem whose answer is unknown.

### Attacks that succeed

Our own adversarial testing found three ways to defeat the method. All three were demonstrated on simulated devices.

**A party with access to the chip can learn the fingerprint cheaply.** We wrote an attacker that is allowed a small number of shots on the enrolled chip and uses them to estimate the same parameters the verifier relies on. With 100 shots, it passed 8 of 8 challenges on one simulated device and 7 of 8 on another. One hundred shots is about 5 percent of a single attestation. The provider has this access, and so does any other customer of the same machine.

**Each attestation reveals part of the fingerprint.** The provider sees every challenge circuit and every answer. An attacker that fitted a model to three observed attestations passed between 6 and 8 of 8 subsequent challenges on three simulated devices. With two observed attestations it passed none. Against a provider that records what it serves, an enrollment is therefore good for about two attestations.

**The verdict is not tied to the user's own computation.** Probe circuits can be embedded in unused qubits of a user's job. But an attacker that routes only those qubits to the real processor, and runs the rest of the job elsewhere, was accepted in 12 of 12 trials. A certificate therefore describes which device answered the probes. It does not describe which device ran anything else. Whether embedded probes would at least catch an honest misrouting of a whole job has not been tested on hardware.

These attacks were scored against the original verifier, on a simulator that lacks the four hardware behaviors described in Section 7. The revised verifier is more tolerant of mismatch than the original, so the success rates above should be read as a lower bound on what an attacker can achieve against it. We have proposed defenses against the first two attacks and have not yet built them.

### What this means for the motivating cases

The party best placed to carry out these attacks is the provider, which is also the party the adversarial cases in Section 4 are concerned with. The method does not make a quantum advantage claim or a certified random number trustworthy against a provider that intends to deceive. It addresses the non-adversarial cases: a job routed to the wrong machine, a failover, a reseller's configuration error, a simulator left in the path. For those, it gives a user a check that did not exist before.

### Assumptions that have not been tested

**The stability of the ZZ rate.** The method relies on ZZ rates staying the same across recalibrations. We observed this over three hours. We did not test it over days. On processors with tunable couplers, the provider can change the residual ZZ rate by changing a coupler setting, and a routine change of that kind would invalidate an enrollment. The method as built also applies only to superconducting processors of this design. Other platforms, including the trapped-ion processor used in the certified randomness experiment, would need different probes.

**The model of an unknown sibling chip.** The alternative "some other processor of the same model" is built from the spread of values on the enrolled chip, described by a single bell-shaped distribution. On `ibm_fez`, a few unusually large ZZ rates made that distribution too wide. In a replay test with an earlier version of the verifier, 5 of 1,200 impostor trials were accepted for this reason, which is above the 1 in 1,000 that the accept threshold is meant to guarantee. A replay with the current verifier rejected 80 of 80 impostor trials, but the underlying model has not been replaced.

**Enrollment.** As described in Section 5, enrollment is trusted on first use.

### The size of the evaluation

The hardware evaluation covers three processors of one model and 45 attestation jobs, of which 8 were answered by an impostor and 1 of those 8 was outside the development set. No enrollment was tested more than three hours after it was made, and in practice we recommend enrolling again after one to two hours. Two of the six possible impostor pairings were not run.

## 9. The MCP server

This section describes the part of the work that most users will touch: a server that lets an AI agent carry out an attestation and explain the result.

### What it is

An agent acts through tools. A **tool** is a function that the model is permitted to call, described to it by a name, a statement of purpose, and the inputs it accepts. The Model Context Protocol (MCP) is an open standard for offering tools to AI applications. A capability written once as an MCP server can be used by any compatible agent, in the same way that a web service written once can be used by any browser.

The `qattest` server offers the protocol as ten tools. A person who has never written a quantum circuit can ask an agent, in ordinary language, to check which machine a job ran on. The agent calls the tools, and the server does the physics and the statistics.

### The tools

| Tool | What it does | Spends processor time |
|---|---|---|
| `list_devices` | Lists the processors and simulated devices available | No |
| `estimate_cost` | Estimates the processor time a step would use | No |
| `enroll_device` | Measures a processor and stores its signed fingerprint | Yes, after confirmation |
| `list_enrollments` | Lists stored fingerprints and their age | No |
| `create_challenge` | Generates a fresh set of probe circuits | No |
| `submit_challenge` | Sends the challenge to the processor | Yes, after confirmation |
| `job_status` | Reports whether a submitted job has finished | No |
| `verify_result` | Weighs the answers and issues a signed certificate | No |
| `verify_certificate` | Checks a certificate's signature and contents | No |
| `run_adversary_suite` | Runs the built-in attackers against a simulated device | No |

### A session, step by step

The following sequence is taken from a recorded run on `ibm_kingston`. It shows how each response tells the agent what to do next.

1. The agent calls `enroll_device`. Nothing is submitted. The response is a plan: "Enrolling ibm_kingston would run 79 circuits x 1024 shots in 1 job(s), about 24 QPU seconds (estimate). Call enroll_device again with confirm=True to submit."
2. After the user approves, the agent calls `enroll_device` with the confirmation set. The job is submitted. The tool does not wait for the queue, so the agent calls it again later to collect the result.
3. The enrollment finishes. The response reports 31 groups of qubits in the fingerprint and sets a field, `needs_calibration`, to true. Its message explains that one calibrating job should be run right away.
4. The agent calls `create_challenge`. The response includes `calibration_pending: true` and names the call that performs the calibration.
5. The agent calls `submit_challenge`, which again returns a plan first ("4 circuits x 512 shots, about 2.6 QPU seconds") and submits only on confirmation.
6. The agent calls `verify_result` with the calibration option. The verdict is ACCEPT at +377 decibans.
7. For each later check, the agent repeats steps 4 to 6 without the calibration option. Three checks in this run returned ACCEPT at +389, +386, and +444 decibans. Each response ends with the instruction "Read `limitations` before relying on this."

The whole session used 36 seconds of processor time.

### What the server can be used for

We see six uses. Some we have demonstrated, and some are proposals.

- **A provenance record for agent-run experiments.** An agent that runs a materials simulation for a researcher can enroll the processor beforehand, attest it afterward, and attach the certificate to its report. The report then carries a record of which chip answered, in a form a third party can check. We have demonstrated the attestation steps on hardware by script and with an agent on simulated devices.
- **A check before an expensive run.** Before committing an hour of processor time, an agent can spend a few seconds confirming that the named machine is the one it measured. This is a proposal. The tools support it today.
- **Detecting a substituted machine.** When a different device answers, the verdict is REJECT. We have demonstrated this on hardware, in the impostor jobs of Section 7, and with an agent on simulated devices.
- **Checking someone else's result.** A collaborator, a reviewer, or a customer who receives a certificate can confirm with `verify_certificate` that it is authentic and unaltered, without access to the processor. In our agent evaluation, the agent correctly separated genuine certificates from an edited one.
- **Monitoring a machine a team depends on.** A scheduled agent can attest a processor at intervals and report when it has been recalibrated or when the evidence weakens. The tools report recalibration through a field, `recalibrated_since_enrollment`. This is a proposal.
- **Teaching and rehearsal.** Every step runs on simulated devices at no cost, including a substituted device and the built-in attackers. A newcomer can see an ACCEPT, a REJECT, and a successful attack before spending anything on hardware.

### How the tools are designed

Giving an agent the ability to spend money on hardware and to report conclusions to a non-expert calls for care in how the tools are built. We followed three rules.

- **Spending requires a plan the user has seen.** No tool submits work to a processor unless an explicit confirmation is set, and each tool first returns a plan with the estimated processor time. The agent cannot commit resources as a side effect of exploring.
- **Credentials never pass through the model.** No tool accepts an account key as an input, and no tool runs code supplied by the caller. Keys are read from the environment the server runs in.
- **Each response states what to do next, and what the result means.** The session above shows the first half of this rule. The second half concerns how results are reported.

### What an agent should say

A person reading an agent's summary may take the word ACCEPT to mean proof. The server is written to make the accurate statement the easy one for the agent to give. The tool descriptions and every certificate carry wording of the following kind, which an agent can pass on directly:

- "The answers to this job's test circuits fit the chip enrolled earlier at least 1,000 times better than each alternative that was considered. This is evidence. It is not a proof."
- "It says which device answered the test circuits. It says nothing about any other job."
- "The enrollment is short-lived. This result should not be relied on for more than an hour or two."

We regard this wording as part of the method. A check whose result is routinely overstated would do more harm than no check.

### How we tested the server

To test whether the responses alone were sufficient guidance, we wrote a script with no knowledge of the protocol that simply followed the next step named in each response. It completed the session described above. An earlier run on `ibm_fez` through the same tool functions was also accepted at each step.

Round 7 of the agent series (Section 3) tested the server with a real agent on simulated devices. The agent was asked to attest a job, to detect that a different device had answered, and to separate genuine certificates from one that had been edited. Each certificate the agent produced was checked independently. All 45 trials passed, across these three tasks and two control tasks. This result should be read cautiously, because every configuration we tested scored 100 percent, which means the tasks were too easy to distinguish a well-guided agent from a poorly guided one. The round shows that an agent can complete the procedure on simulated devices. Whether an agent can do so on hardware has not been tested.

## 10. Related work

Several groups have shown that quantum processors can be told apart by their noise. Mi, Deng, and Szefer identified devices from crosstalk between qubits and noted that this allows a cloud user to recognize a machine even when the provider does not name it [14]. Martina and colleagues trained a classifier to distinguish IBM processors from the statistics of a single test circuit [15]. Mutolo and colleagues obtained fingerprints from the syndrome measurements of quantum error correction, which requires no additional circuits [16]. Tonekaboni, Gokhale, and Smith proposed an authentication protocol based on qubit frequencies, in the manner of a physical unclonable function [17]. QuanGuard, published in *IEEE Transactions on Computers*, derives fingerprints from a probing circuit for the purpose of verifying hardware identity in the cloud.

On the cryptographic side, the protocols of Mahadev [8] and of Brakerski and colleagues [9] verify computations and quantumness under a hardness assumption, and Kahanamoku-Meyer and colleagues proposed a version designed for nearer-term devices [18].

Our hardware check has the same goal as the fingerprinting line of research. It differs in emphasis: challenges are derived from a fresh random value, the result is a likelihood ratio against named alternatives instead of a classifier's score, the certificate lists its own limitations, and the method is packaged for use by AI agents. We make no claim of priority for any of these elements.

## 11. Conclusion

An AI agent can run real experiments on cloud quantum processors for a person who could not run them alone. In our rounds it did so reliably on routine work and got the physics right on a 54-qubit processor. It also produced a wrong answer with full confidence on a harder technique, and it did not volunteer that a classical computer could have done the largest job. Delegating a quantum experiment today therefore needs checks on the agent, and the checks themselves need checking.

It also needs a check on the hardware. A user can gather meaningful evidence about which physical device ran a job, using a few seconds of machine time and no cooperation from the provider beyond running circuits. On three IBM processors, the method described here separated the enrolled device from others of the same model in every case where it reached a verdict, in a small number of jobs. Packaged as an MCP server, the same check can be run by the agent that ran the experiment.

Three findings may be of use beyond this project. Tasks that every configuration passes have stopped measuring anything, and an evaluation needs to get harder as the agent improves. A verifier developed entirely against simulators failed on hardware in a way no simulated test had predicted. And committing numerical predictions before each experiment turned both kinds of failure into located and correctable errors within a few rounds.

The limits are substantial. The hardware check detects accidental and careless substitution. A provider that characterizes its own chip, or records the attestations it serves, can pass. Closing that gap will likely require combining physical evidence of the kind used here with cryptographic techniques, as processors become capable of running them. The applications that motivate quantum computing share a property: their value depends on a quantum device having done the work. A simulated catalyst, a certified random number, and a demonstration that a cryptographic scheme resists quantum attack are each only as credible as the hardware behind them. As more scientific and commercial results come to depend on that hardware, and as more of the work of obtaining those results is delegated to AI agents, the ability to check where a computation ran will need to become a routine part of the infrastructure.

## Reproducing the results

The method is open source under the MIT license. All commands run from the `qattest/` directory after building the environment described in [qattest/README.md](../qattest/README.md).

```bash
# The full protocol on a simulated device, with no hardware cost
qattest enroll 'sim:fake_torino#1'
qattest challenge <enrollment_id>
qattest submit <challenge_id>
qattest verify <challenge_id>

# The simulated results in Section 6, about 18 minutes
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
| [prediction-log.md](../qattest/spe/prediction-log.md) | Every prediction beside its measurement, for the 17 hardware-check rounds |
| [spe/README.md](../spe/README.md) | The agent evaluation: setup, tasks, and each of the seven rounds |
| [spe/failures.md](../spe/failures.md) | Every failure found in the agent rounds, including grader errors |

## References

1. C. Gidney, "How to factor 2048 bit RSA integers with less than a million noisy qubits," arXiv:2505.15917, 2025.
2. D. Moody et al., "Transition to post-quantum cryptography standards," NIST IR 8547, October 2026. <https://csrc.nist.gov/pubs/ir/8547/final>
3. JPMorganChase, Quantinuum, Argonne National Laboratory, Oak Ridge National Laboratory, and the University of Texas at Austin, "Certified randomness using a trapped-ion quantum processor," *Nature* 640, 343 (2025). Summary: <https://www.jpmorganchase.com/about/technology/blog/certified-randomness>
4. J. Gambetta and R. Davis, "Quantum Advantage Tracker: the race to advantage," IBM Quantum blog, February 2026. <https://www.ibm.com/quantum/blog/quantum-advantage-tracker>
5. Google Quantum AI, "The Quantum Echoes algorithm breakthrough," October 2025. <https://blog.google/technology/research/quantum-echoes-willow-verifiable-quantum-advantage/>
6. IBM and Algorithmiq, "IBM and Algorithmiq demonstrate quantum advantage, establishing a framework for trusted quantum computation beyond classical verification," press release, 30 July 2026. <https://newsroom.ibm.com/2026-07-30-ibm-and-algorithmiq-demonstrate-quantum-advantage,-establishing-a-framework-for-trusted-quantum-computation-beyond-classical-verification>
7. Y. Kim et al., "Evidence for the utility of quantum computing before fault tolerance," *Nature* 618, 500 (2023).
8. U. Mahadev, "Classical verification of quantum computations," arXiv:1804.01082, 2018.
9. Z. Brakerski, P. Christiano, U. Mahadev, U. Vazirani, and T. Vidick, "A cryptographic test of quantumness and certifiable randomness from a single quantum device," arXiv:1804.00640, 2018.
10. Anthropic, "Four papers on lattices: a Lean 4 formalization," November 2026. <https://github.com/anthropics/formal-math/tree/main/lattices>
11. Cryptography Incident Review Group, "Initial assessment of Anthropic's findings on lattice cryptography," 30 November 2026. <https://cirg.org/statements/1/>
12. B. Johnson et al., "Heron processors on the utility frontier," APS March Meeting, 2024. <https://research.ibm.com/publications/heron-processors-on-the-utility-frontier>
13. J. Burt, "IBM: three demonstrations prove quantum advantage has been reached," *The Next Platform*, 31 July 2026. <https://www.nextplatform.com/compute/2026/07/31/ibm-three-demonstrations-prove-quantum-advantage-has-been-reached/5282091>
14. A. Mi, S. Deng, and J. Szefer, "Device- and locality-specific fingerprinting of shared NISQ quantum computers," arXiv:2202.12731, 2022.
15. S. Martina, L. Buffoni, S. Gherardini, and F. Caruso, "Learning the noise fingerprint of quantum devices," *Quantum Machine Intelligence* 4, 8 (2022).
16. V. Mutolo, D. Campbell, Q. Manning, H. W. Dubourg, R. Lyu, S. Sethumadhavan, D. Rubenstein, and S. Stolfo, "Quantum computer fingerprinting using error syndromes," arXiv:2506.16614, 2025.
17. B. Tonekaboni, P. Gokhale, and K. N. Smith, "Building trust in the quantum cloud with physical unclonable functions," arXiv:2311.07094, 2023.
18. G. D. Kahanamoku-Meyer, S. Choi, U. V. Vazirani, and N. Y. Yao, "Classically verifiable quantum advantage from a computational Bell test," *Nature Physics* 18, 918 (2022).
