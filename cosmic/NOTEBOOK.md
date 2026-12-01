# Cosmic ray exploration notebook

The question: when a particle hits a public IBM chip, does anything show up in data that an ordinary account can get?

Rules: keep every raw shot, scramble-test every pattern, and treat anything found while exploring as a lead until a fresh job confirms it. Each entry states what I expected before the job ran.

Budget approved on 2026-11-30: up to 120 QPU seconds, 15 seconds per job. Spend is tracked in `cosmic/ledger.jsonl`.

## 2026-11-30, entry 1: free reads (0 QPU)

- `service.usage()`: 378 of 600 seconds used, 222 remain. The window end time equals the time of the call, so the 28-day window is rolling.
- ibm_fez live configuration: `max_shots` 100,000. `rep_delay_range` 0 to 2 ms. Measure 1.66 microseconds. Reset 1.68 microseconds. Instructions include `measure_2` and `measure_reset`.
- IBM still serves per-shot data for all 57 jobs from 2026-11-29. They are saved in `cosmic/raw/` (gitignored) with a SHA-256 each.
- The result metadata has one `ChunkSpan` per job with a start and stop time. It gives no per-shot time.

## 2026-11-30, entry 2: time structure in the stored shots (0 QPU)

Expectation before looking: little or nothing. Those jobs had 512 to 2,048 shots, and each job interleaves 4 to 79 circuits, so two neighbouring shots of one circuit are at least about 1 ms apart.

What I did: for each of 924 circuit results, I standardised each qubit's bits and summed across qubits to get one number per shot. Independent qubits give variance 1.

What I saw:
- Variance of the per-shot sum: median 1.001, 5th to 95th percentile 0.91 to 1.10. Qubits look independent within a shot.
- Lag-1 autocorrelation of the per-shot sum: median 0.004. The spread (0.07) matches what 512 shots give by chance (0.044 to 0.07).
- Largest single-shot deviation: 5.96 sigma among about 600,000 shots, on a circuit with 15 usable qubits. With that many shots and discrete sums on few qubits, I do not read this as an event.
- Per-qubit lag-1, median over circuits: +0.003. It is small and positive on all three chips. It could be slow drift or nothing. Not tested further.

Reading: no sign of time structure here, and this data could not have shown a short event anyway. I still do not know whether shot order is time order.

Next: the two small live tests.

## 2026-11-30, entry 3: two small live tests on ibm_fez

**K1, shot order.** One circuit: X on all 156 qubits, then measure. `init_qubits=False`, `rep_delay` 20 microseconds, 20,000 shots.
Expectation, written before the job: if the chip really skips the reset and returns shots in time order, each qubit flips every shot and its bits alternate, so the lag-1 correlation is strongly negative (about -0.8). If every shot reads 1, the option was ignored. If the bits look random at 50 percent, the option worked and the order is scrambled. I do not know which will happen. Estimate 4 s.

**K2, sampling inside one shot.** One circuit: 50 rounds of measure-then-X on all 156 qubits, 1,000 shots, default reset between shots.
Expectation: bits alternate 0, 1, 0, 1 within each shot if mid-circuit measurement on all qubits at once is allowed this many times. IBM warns the measurement buffer can overflow, so this may be rejected. Estimate 3 s.

### What happened (entry 3)

Jobs `dc76oothdvas73bti7sg` (K1) and `dc76opuq4uuc73acmoe0` (K2). Each billed 3 s. Picture: `fig/k1_k2_first_look.png`.

**K1.**
- The chip honoured `init_qubits=False`. Each qubit's bits alternate 1, 0, 1, 0 from shot to shot.
- Lag-1 correlation per qubit: median -0.80 (5th to 95th percentile -0.87 to -0.64). Lag-2 is +0.67. A shuffled copy gives 0.
- So **shot order in the result is time order**, at least in this mode. The alternation is a built-in clock check: any job run this way proves its own ordering.
- A qubit fails to flip in about 11 percent of shots (median flip rate 0.891, worst qubit 0.46). A qubit that was read as 1 and then decays during the gap ends up at 1 again after the X, so a failed flip is mostly a decay during the gap, plus readout error. This mode is a continuous decay monitor on all 156 qubits with no extra gates.
- The one chunk lasted 1.49 s for 20,000 shots. Shot time alone should be about 0.44 s. Either each shot takes about 75 microseconds or the chunk carries about 1 s of fixed time. Unknown until a longer job.

**K2.**
- 50 mid-circuit measurements on all 156 qubits inside one shot work. Nothing overflowed. Each shot returned 7,800 bits.
- Within a shot the bits alternate as designed. The flip rate between rounds is 0.943 overall (median qubit 0.968, worst 0.385). That is a 3 to 6 percent error per measure-and-flip round, far more than decay over 1.7 microseconds would give. I did not expect it to be this large. Repeated measurement seems to disturb the qubits.
- The chunk lasted 1.42 s for 1,000 shots, against 0.34 s expected.

**Surprises.** The no-reset mode works and is self-checking. Mid-circuit measurement is noisier than I assumed.

**Mistake.** I estimated 4 s and 3 s, and both billed 3 s. Fine.

## 2026-11-30, entry 4: first long stare on ibm_fez

Circuit: the K1 circuit, `init_qubits=False`, `rep_delay` 20 microseconds. Four identical copies in one job, 100,000 shots each.

Questions: Does a job with several copies interleave them shot by shot, and does the alternation carry across copies? How long is a shot really? What does 5 to 9 seconds of all-qubit data look like?

Expectation, written before the job: if copies interleave, each copy's own bits will look random from shot to shot (4 flips between its samples) while the merged stream alternates. If copies run one after another, each copy alternates by itself. I do not know which. For the background I expect a steady failed-flip rate near 11 percent per qubit with slow wander. I have no expectation about whether any moment shows many qubits misbehaving together. Estimate 12 s.

### What happened (entry 4)

Job `dc76pids2omc738j3jog`, billed 11 s. Total so far 17 s. Pictures: `fig/s1_stare.png`, `fig/s1_zoom_5p8s.png`.

**How the job ran.**
- The four copies were interleaved shot by shot. Each copy alone has lag-1 of +0.46. The merged stream has -0.795, the same as K1. So one job gave 400,000 consecutive shots of all 156 qubits.
- The chunk lasted 9.78 s. That is 24.4 microseconds per shot, so the long chunk time in K1 was fixed overhead of about 1 s.
- Billing: 9.78 s of shots billed as 11 s.

**What the background looks like.**
- After reading 1, a qubit fails to flip 18 percent of the time (median). After reading 0 it fails 2.3 percent of the time. So most failed flips are decays during the gap.
- Six qubits fail more than 25 percent of the time (14, 57, 72, 102, 108, 148).
- Single qubits change their failure rate in steps and hold the new rate for 0.1 to several seconds. The map shows this as horizontal streaks. Qubit 127 rose by 0.31 for about 100 ms near 5.8 s. I did not expect the background to be this lively.
- A plain binomial test is useless here. In every 0.45 s window, 13 to 36 qubits sit more than 4 sigma above their own average and about as many sit below. Each qubit has to be compared with its own history.
- Neighbouring pairs have correlated failures: 32 and 33 (0.042), 26 and 27 (0.042), 89, 90 and 91 (about 0.02). Lead, not chased yet.

**Looking for many qubits at once.** For windows of 5, 20, and 100 ms I counted qubits more than 4 robust sigma above their own median. I compared with copies where each qubit's timeline is shifted by a different random amount.
- The largest count in any window was 6. The shifted copies reach 8.
- Windows with 5 or more hot qubits: 13 real against 10.8 expected at 5 ms. 5 real against 4.3 expected at 20 ms.
- The bump near 5.8 s in the chip-wide average is qubit 127 plus a few unrelated qubits. Its hot qubits are not close together on the chip.
- Reading: in 9.8 s, nothing happened to many qubits at once beyond chance.

**How big would a hit have to be?** I added fake hits to the real data (extra failures on all qubits within some distance of a random qubit, fading over time) and asked how often "8 or more hot qubits in one 5 ms window" fires.
- Whole chip, fading over 25 ms: seen every time at +0.10 extra failure probability.
- About 20 to 40 qubits, fading over 5 ms: seen 80 percent of the time at +0.20 and always at +0.40.
- Fading over 1 ms: only seen at +0.8 on a large patch.
- Small patches of under 8 qubits cannot fire this test at all.
- Mistake: the "n_qubits" column my script printed used qubit 0, a corner, so it undercounts. The patch sizes above are my reading, not that column.

**Where this leaves the question.** A chip-wide loss of lifetime lasting tens of milliseconds, like the one Google reported on an older chip, would have been obvious. None occurred in 9.8 s. Short or small events are not ruled out. This is one stare on one chip and is a lead, not a result.

## 2026-11-30, entry 5: a stare with two kinds of sensor

Idea: in the no-reset mode, replace X with sx, a 5 microsecond wait, sx. With no frequency error this also flips the qubit every shot. A frequency shift during the wait makes the flip fail. So the same self-clocked trick gives a frequency sensor. The chip's coupling graph splits into two groups where no two qubits in a group are neighbours. One group keeps the plain X. The other gets the wait.

Expectation, written before the job: the frequency sensors fail to flip more often than the X qubits, maybe 15 to 30 percent, from dephasing and from standing frequency errors. A few may sit near 50 percent if their frequency is off by 50 kHz or more. I expect to see single-qubit steps, since frequency jumps were seen on 2026-11-29. I have no expectation about anything collective. Estimate 14 s.

### What happened (entry 5)

Job `dc76sits2omc738j3n4g`, billed 13 s. Total so far 30 s of 120. Picture: `fig/s2_two_sensor.png`. Layout in `s2_layout.json` (64 frequency sensors, 92 decay sensors).

- The clock check still holds with the wait added: lag-1 is -0.76 on the X qubits and -0.60 on the frequency sensors. The shot period is 29.6 microseconds.
- Frequency sensors fail to flip 21 percent of the time (median), against 14 percent for the X qubits. Eight sit above 40 percent (9, 25, 31, 33, 49, 113, 143, 149). Qubit 49 fails 79 percent of the time, so its frequency is far from where the chip thinks it is.
- **Single qubits switch between two levels with sharp edges.** One frequency sensor (41 or its neighbour in the plot order) jumps to a high failure rate at about 0.5 s and drops back at about 1.2 s. Another holds a high level from 2.0 to 3.5 s and again from 4.1 to 4.7 s. Qubit 129 switches many times. A decay sensor near the bottom of the map drops to a low failure rate for about 1.2 s, twice. These look like single defects flipping between two states. I expected steps. I did not expect them to be this clean or this frequent.
- Steps larger than 0.05 between 200 ms blocks: 192 on the 64 frequency sensors and 169 on the 92 decay sensors, in 11.8 s.
- **Do steps on different qubits happen together?** Steps per block boundary: real maximum 11, shifted-copy maximum 17. Variance 3.7 real against 4.8 shifted. No sign that they coincide.
- **Many qubits hot in one window?** Real maximum 4 on either sensor type at 5, 20, and 100 ms. Shifted copies reach 5 or 6. Nothing.

**Where this leaves the question.** Two stares, 21.6 s of all-qubit data on ibm_fez, no moment where many qubits changed together. Single-qubit two-level switching is common and easy to see from a customer account at 25 to 30 microsecond resolution.

**Leads to chase, none confirmed.**
1. The two-level switching. What sets the levels and the dwell times? Is it frequency, lifetime, or both? Does a neighbour ever switch at the same instant if I look at the exact edge times instead of 200 ms blocks?
2. Correlated failures on neighbouring pairs (32 and 33, 26 and 27).
3. Qubit 49 and the other far-off frequency sensors. Are they stable or wandering?
4. Sensitivity to short events is poor at one sample per 25 microseconds with a 12 percent background. The in-shot mode samples faster but adds 3 to 6 percent error per round.

**Things I have not done.** No second chip. No overlap with public radiation data. No fresh confirming job for anything, so nothing here is a result yet.
