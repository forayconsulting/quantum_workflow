# We went looking for cosmic rays in a cloud quantum computer and found a rhythm

Draft, 2026-12-01. Built from `NOTEBOOK.md`. Every number here traces to a notebook entry.

## Summary

An AI agent with an ordinary IBM Quantum account recorded all 156 qubits of three IBM Heron chips for about 115 seconds in total. It was looking for the mark of a radiation hit: many qubits failing together. It did not find one.

It found something else. On ibm_fez, the rate at which qubits lose their energy rises and falls 9.8 times a second. About a third of the qubits follow this rhythm. Some follow in step and others in opposite step. The rhythm held its place for more than 10 hours. ibm_kingston has a similar rhythm near 29.7 times a second, which is 3 times the ibm_fez value to within 2 percent.

We do not know the cause. Two explanations fit the measured frequencies: the pump cycle of the refrigerator that cools the chip, and mains power.

The whole study used 205 seconds of free machine time in 21 jobs.

## How the recording works

A normal job resets every qubit before each shot. We turned that off.

1. **No reset.** Each shot flips every qubit and measures it. With no reset, a healthy qubit reads 1, 0, 1, 0 from one shot to the next. This pattern only appears if the results come back in time order, so every job proves its own time order.
2. **One job is a continuous recording.** IBM runs copies of a circuit in a job by taking one shot of each in turn. Four copies of 100,000 shots give 400,000 consecutive shots. That is 9 seconds of data at one sample per qubit every 22 microseconds.
3. **A failed flip is a signal.** If a qubit read 1 and then loses its energy before the next flip, it reads 1 again. After reading 1, the median qubit fails to flip 18 percent of the time. After reading 0, it fails 2 percent of the time.
4. **No clock is needed.** The duration IBM reports for a job includes a fixed part that changes by about 0.3 seconds from job to job. We measured frequencies in cycles per shot. Two jobs with a known difference in shot spacing then give the frequency in Hz.

## What we were looking for

Lab groups have reported that a particle hitting a chip makes many qubits lose energy at once, for milliseconds, on chips they controlled directly. IBM reported that an older chip of its own mostly resisted this. Nobody we could find had looked from a customer account.

For each recording we counted how many qubits ran more than 4 robust standard deviations above their own usual failure rate in the same 5 millisecond window. We compared that with copies of the data where each qubit's timeline is shifted by a different random amount. Shifting keeps each qubit's own behaviour and removes anything shared.

**Result.** In about 115 seconds on three chips, no window had more hot qubits than the shifted copies produce, with one marginal exception whose qubits were scattered across the chip.

**Sensitivity.** We added fake hits to real data. A chip-wide rise of 0.10 in failure probability that fades over 25 milliseconds is detected every time. A patch of a few dozen qubits fading over 5 milliseconds is detected 80 percent of the time at 0.20. Events shorter than about 1 millisecond, or on fewer than 8 qubits, are mostly missed.

**Single shots.** Two shots out of 3.2 million stood out. In one, 47 qubits failed where 23.5 were expected. The exact chance of that is about 2 in 10 million per shot. Across all shots, chance predicts 0.88 such shots, and we saw 2. That is consistent with chance.

## What we found

### Single qubits switch between two levels

On all three chips, single qubits jump to a new failure rate, hold it for a tenth of a second to a few seconds, and jump back. The edges are sharp. Switches on neighbouring qubits do not coincide more often than chance (7 coincidences within 5 milliseconds against 6.1 expected in one recording, and 3 against 5.6 in another). This is exploration and has not been tested by a rule fixed in advance.

### A rhythm near 9.8 Hz on ibm_fez

We first noticed that far-apart qubits moved together more often than shifted copies allow. We wrote down the 84 linked pairs and predicted they would repeat. They did not: 37 of 84 kept their sign, where the rule needed 60 and chance gives 42.

Looking at why led to the rhythm. The pairs were qubits following one shared periodic signal.

- **The fixed test.** We wrote the rule before the next recording: the strongest line between 3 and 60 Hz falls in a stated narrow window, with at least 30 qubits carrying more than 12 times their own median power there. The recording showed the line in the window with 71 qubits. Chance expects 0.04 qubits at that level.
- **It is steady.** The line sits at 213.6 cycles per million shots in four recordings spread over more than 10 hours.
- **Its frequency.** Two jobs 25 seconds apart, with shot spacings that differ by 175 microseconds, give 9.80 Hz with an uncertainty of 0.13.

The following points come from exploration and are not yet under a fixed test.

- **It is in energy loss.** The line appears in failures after reading 1 and barely appears after reading 0.
- **It is not in the readout.** Sensors built to be blind to energy loss, and read out the same way, do not carry the line: 3 to 8 of 64, against 40 to 42 of 92 ordinary sensors in the same job.
- **It is not caused by turning off reset.** A standard job that resets every shot shows the line with 73 qubits.
- **Its size grows with the gap.** With 202 microseconds between shots in place of about 25, the swing on the same qubits is 3.2 to 3.4 times larger.
- **Two signs.** Followers cluster at two opposite phases. One signal drives them, and each qubit responds up or down.
- **The followers change.** Two recordings 2 hours apart share no more followers than chance. Two recordings 4 minutes apart share 31 where chance gives 21.

### Two follow-up ideas, and a surprise

These are from the last three jobs and are exploration.

- **Selecting shots by cycle phase.** On recordings we already had, we fitted each qubit's cycle on the first half and kept the half of the later shots that the fit called better. Followers had about 6 percent fewer errors (41 of 43 improved in one recording, 35 of 35 in another). The best qubits had 20 to 33 percent fewer. The cost is half the shots.
- **Naming the chip.** Pieces of a recording about 2 seconds long were matched to the right chip 32 times out of 32, using only where the line sits in cycles per shot. A provider who knows the line could add it to fake data, so this catches only an unadapted substitute.
- **The surprise.** A probe circuit interleaved with a quiet second circuit shows the rhythm (6.9 times the floor, 25 qubits). A probe interleaved with 64 entangled pairs showed almost none (1.8 times, 3 qubits). Running two-qubit gates on the chip may switch the rhythm off. It is one comparison, and the two jobs ran at different times within an hour. A live test of shot selection on entangled pairs was void for that reason.

### ibm_kingston and ibm_marrakesh

- ibm_kingston shows a steady line in all four of its recordings. A clock-free measurement gives 29.71 Hz. That is 3.03 times the ibm_fez value. A rule fixed in advance allowed 2.94 to 3.06, so it passed, but that rule cannot tell 3.00 from 3.03.
- ibm_marrakesh showed a weak line near 9.8 Hz in one recording and none in the next. A fixed test that required it failed.

## What might cause it

We have not tested any cause. Two fit the numbers.

- **The refrigerator pump.** Published papers put the pump cycle of this kind of refrigerator near 1.4 Hz and show that it disturbs qubits. The ibm_fez line is 7 times 1.400 Hz and the ibm_kingston line is 21 times 1.415 Hz. Defects in chip material are known to shift under strain, and a qubit's lifetime depends on how close a defect sits to it in frequency. That would explain the two signs and the changing set of followers. We read about these papers through a research agent and have not read them ourselves.
- **Mains power.** 60 Hz divided by 6 is 10.00 and divided by 2 is 30.00. The ibm_fez value is 1.5 standard errors below 10.00. The ibm_kingston value is about 1 percent below 30.00.

A recording 10 times longer, with a second shot spacing, would measure each line to about 0.1 percent and separate the two.

## What this is and is not

- It is a set of measurements anyone with a free account can repeat. The scripts and the notebook are in `cosmic/`.
- It is one day of data on three chips.
- It does not show that radiation never disturbs these chips. It shows that nothing large and long enough to pass our test happened in 115 seconds.
- It does not show new physics. If the pump explanation holds, the mechanism was already expected. What may be new is seeing a periodic change in qubit lifetime from the customer side, on production machines. A web search found no earlier report, and a search is not proof.
- An AI agent chose the experiments, wrote the code, and wrote this draft. A person approved the budget and the direction. Before each job the agent wrote what it expected. Four claims were put to rules fixed in advance. Two passed and two failed, and both failures are reported above. A fifth test was void, and a sixth used a wrong search window. The notebook records both.

## Reproduce it

```bash
# From the repo root, with IBM credentials in .env
set -a && . ./.env && set +a
.venv-qattest/bin/python cosmic/lab.py usage          # free: shows remaining seconds
.venv-qattest/bin/python cosmic/lab.py fetch JOB_ID   # free: saves per-shot data for any past job
```

The circuits are in `cosmic/experiments.py`. The line measurement is in `cosmic/lines.py`. An animated replay is in `cosmic/chipcam/`.
