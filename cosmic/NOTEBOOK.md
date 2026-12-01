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

## 2026-12-01, entry 6: do the switches on neighbouring qubits line up? (0 QPU)

Data: the two stares already saved. Method: for each qubit, find sharp edges where the failed-flip rate over the next 100 ms differs from the previous 100 ms by more than 6 standard errors, and place each edge to the nearest few milliseconds. Then count pairs of edges on different qubits that fall within 5 ms and within 20 ms of each other, for all pairs and for pairs within 2 hops. Compare with copies where each qubit's edge times are shifted by a random amount.

Expectation, written before looking: the 200 ms block test saw no clustering, so I expect counts near the shifted-copy counts. If radiation moves several defects at once, neighbour pairs would show an excess at the 5 ms scale.

### What happened (entry 6)

Edge times are in `edges_s1_s2.json`.

- The edge finder marks 910 edges on 101 qubits in the first stare and 1,104 edges on 87 qubits in the second. A few qubits switch 40 to 60 times in 10 s (14, 64, 51, 127, 1, 113). The median step is 0.06 to 0.08 in failure rate.
- Pairs of edges within 5 ms on neighbouring qubits: 7 real against 6.1 expected in the first stare, and 3 against 5.6 in the second. No excess.
- Within 20 ms and within 2 hops, the first stare has 72 against 55.8 expected (1.5 percent of shifted copies reach 72). The second stare has 63 against 62.4. I ran 12 such comparisons, so one at 1.5 percent is what chance gives. The second stare does not repeat it.
- Reading: switches on different qubits do not line up beyond chance in this data.
- One specific thing: qubits 106 and 108 switched at the same instant three times in the second stare (4.883, 5.006, 5.874 s). They sit on either side of qubit 107. A shared defect or something on 107 would do that. Lead, not chased yet.

## 2026-12-01, entry 7: the same two-sensor stare on ibm_kingston

Question: is the lively single-qubit switching particular to ibm_fez? ibm_kingston measures more slowly (2.2 microseconds), so the shot period will be a little longer.

Expectation, written before the job: the no-reset clock check works the same way. I expect switching here too, since nothing about it looked special to one chip, but I do not know how much. No expectation about anything collective. Estimate 14 s.

### What happened (entry 7)

Job `dc77585hdvas73btis80` on ibm_kingston, billed 13 s. Total so far 43 s of 120. Pictures: `fig/s3_kingston.png`, `fig/common_mode_spectra.png`.

- The clock check works on ibm_kingston too (lag-1 of -0.85 on X qubits, -0.74 on frequency sensors). Shot period 29.5 microseconds.
- ibm_kingston is quieter than ibm_fez. Failed-flip rate is 8 percent on X qubits and 13.5 percent on frequency sensors. Steps above 0.05 between 200 ms blocks: 181, against 361 on ibm_fez.
- Windows with many hot qubits: the largest is 8 at 5 ms against 9 in shifted copies. At 20 ms there are 5 windows with 5 or more hot qubits against 1.4 expected, and at 100 ms 3 against 0.55. Those windows are driven by the same few qubits (11, 16, 76, 87) that are hot very often by themselves, and their hot qubits are not close together. I do not read this as an event.

**A lead I did not expect: far-apart qubits that move together.** I binned each qubit's failed-flip rate at 5 ms, dropped the first second of each job, removed each qubit's slow trend with a 0.5 s running median, and correlated every pair.

| Job | Pairs with correlation above 0.15 | In shifted copies | Of those, more than 4 hops apart | In shifted copies |
|---|---|---|---|---|
| fez S1 | 84 | 1.6 | 74 | 1.4 |
| fez S2 | 95 | 9.4 | 80 | 8.5 |
| kingston S3 | 67 | 3.8 | 52 | 3.4 |

- Some links are strong: kingston 145 and 147 at 0.48 (2 hops), kingston 110 and 122 at 0.46 (10 hops), fez 112 and 123 at 0.39 (11 hops).
- Some are negative: kingston 110 and 111 at -0.40.
- Some qubits link to several others: fez 112 with 123, 120, 122 and 90.
- This is a standing pattern in each job. It does not look like a one-time hit. Guesses I have not tested: shared readout or control hardware, or one defect seen by two qubits at similar frequencies. IBM does not publish qubit frequencies or line assignments for this chip.
- There is also a weak chip-wide common movement (random half of the chip against the other half: +0.04 on fez S2 and +0.06 on kingston, against 0.00 in shifted copies), and lines near 8.8 and 17.5 Hz in both fez stares and 27.4 Hz on kingston. Not tested against shifted copies yet.

**To confirm the pair lead:** repeat the plain X stare on ibm_fez and test, with the list fixed first, whether the S1 pairs above 0.15 keep their sign.

## 2026-12-01, entry 8: the movie, and a confirming run for the linked pairs

**Movie.** `cosmic/chipcam/` is an animated replay of the three stares in 5 ms frames, drawn on the chip layout. Published privately at https://claude.ai/artifact/9J5pjEamD9h7kB1NggRcJT.

**Confirming run.** This is the first test in this notebook that is fixed before the data exists.

- The list: `pair_list_s1.json` holds the 84 pairs from fez stare S1 whose fast failed-flip rates correlate above 0.15 in size, with their signs. The recipe is `pairs.py` (5 ms bins, first second dropped, 0.5 s running median removed).
- The job: the same plain X stare on ibm_fez, 4 copies of 100,000 shots, no reset, 20 microsecond delay.
- The test: compute the same correlation for those 84 pairs in the new job. Count how many keep their sign and how many are again above 0.15 in size. Compare with 84 pairs drawn at random from the other pairs, and with shifted copies.
- What would count as confirmed: at least 60 of 84 keep their sign (chance gives 42, and 60 or more happens by chance less than 1 time in 10,000), and the median size of the 84 is above the 95th percentile of random sets of 84.
- What I expect: I do not know. If the links come from fixed hardware they should repeat. If they come from defects that wander, they may not survive the 40 minutes between the two jobs. A recalibration between the jobs could also change them. Estimate 12 s.

### What happened (entry 8): the fixed test failed

Job `dc77abdhdvas73btj7ug` on ibm_fez. It waited 91 minutes in the queue and ran at 08:51 UTC, 2 hours after S1. Billed 11 s. Total 54 s of 120. ibm_fez was recalibrated at 06:59 UTC, between the two jobs.

- Of the 84 fixed pairs, 37 kept their sign. The rule needed 60. Chance gives 42.
- 1 of 84 was again above 0.15. The median size was 0.026, the same as random sets of 84 (0.025).
- **The pair list did not repeat. The lead as I wrote it is refuted.**
- The new job has its own linked pairs: 168 above 0.15 against 15.4 in shifted copies. So the effect is back, on different qubits.

## 2026-12-01, entry 9: what the links are made of (0 QPU)

Expectation before looking: none. I wanted to know why links exist in every recording and yet land on different qubits.

What I did: principal components of the fast failed-flip rates, then a spectrum for each qubit in 1 ms bins.

What I saw. Pictures: `fig/s4_links.png`, `fig/line_spectra.png`.

| Recording | Strongest line, 3 to 60 Hz | Qubits with more than 12 times their own median power at that line |
|---|---|---|
| fez S1, 06:46 UTC | 8.77 Hz | 60 |
| fez S2, 06:53 UTC | 8.86 Hz | 69 |
| fez S4, 08:51 UTC | 8.80 Hz | 68 |
| kingston S3, 07:10 UTC | 27.39 Hz | 42 |

- Chance expects 0.04 qubits above that level. Some qubits carry more than 1,000 times their median power at the line (fez 112 in S2, fez 109 in S4, kingston 110).
- ibm_fez also shows the harmonics near 17.5 and 26.2 Hz.
- The first principal component of each fez recording oscillates at 8.8 Hz. Its top qubits are the "hub" qubits of the linked pairs. So the links are qubits following one shared rhythm, some in step and some in opposite step.
- The rhythm is fixed in time and not in shot count. S1 and S2 have different shot periods (24.4 and 29.6 microseconds) and the same frequency in Hz.
- Which qubits follow it changes. The strongest in S1 were 64, 104, 39, 120. In S4 they were 109, 18, 110, 141.

Reading: about 40 percent of the qubits on ibm_fez have a failure rate that rises and falls 8.8 times a second, and ibm_kingston has the same kind of thing at 27.4 Hz. I did not expect a periodic signal at all. I do not know its source. Candidates I have not tested: mechanical vibration of the refrigerator, something periodic in the control electronics, or a periodic task in IBM's software. It is a standing rhythm and does not look like radiation.

Mistake to learn from: the pair test asked whether the same pairs repeat. The better question was what the pairs share.

## 2026-12-01, entry 10: fixed test for the rhythm, and a first look at ibm_marrakesh

The 8.8 Hz line has now appeared in three ibm_fez recordings, but I found it after looking, so it still counts as a lead.

**Test, fixed before the data exists.** Recipe in `lines.py`. Run the plain X stare on ibm_fez once more.
- Confirmed if the strongest line between 3 and 60 Hz falls between 8.6 and 9.0 Hz, and at least 30 qubits have more than 12 times their own median power there.
- Refuted otherwise.

**ibm_marrakesh.** Same plain stare, first look. Expectation: some line between 3 and 60 Hz with tens of qubits, at a frequency I cannot predict. If there is none, the rhythm is not universal.

Estimate 12 s each.

### What happened (entry 10): the rhythm test passed, and ibm_marrakesh has the same line

Jobs `dc78mueq4uuc73acqk3g` (ibm_fez, S5) and `dc78mveq4uuc73acqk70` (ibm_marrakesh, S6). Each billed 11 s. Total 76 s of 120. Both clock checks hold (lag-1 of -0.76 and -0.80).

**Fixed test on ibm_fez: confirmed.** The strongest line between 3 and 60 Hz is at 8.75 Hz, inside the 8.6 to 9.0 window, with 71 qubits above 12 times their own median power. The rule needed 30. This is the first confirmed result in this notebook: a steady rhythm near 8.8 Hz, in my naive time units, modulates the failure rate of about 70 of the 156 qubits on ibm_fez.

**ibm_marrakesh.** Its strongest line is at 8.74 Hz with 14 qubits above 12 times. It is weaker than on ibm_fez and at the same frequency. I did not predict the same frequency.

**The two jobs ran at the same moment.** IBM's timestamps put the ibm_fez shots at 08:56:04.2 to 08:56:14.0 UTC and the ibm_marrakesh shots at 08:56:04.3 to 08:56:14.5. A finer scan puts the line at 8.716 Hz on ibm_fez and 8.720 Hz on ibm_marrakesh. Two different chips showed the same rhythm during the same 10 seconds.

Finer scan of every recording, naive time units:

| Recording | Line (Hz) | Half-power range |
|---|---|---|
| fez S1 06:46 | 8.740 | 8.64 to 8.84 |
| fez S2 06:53 | 8.852 | 8.78 to 8.92 |
| fez S4 08:51 | 8.764 | 8.67 to 8.86 |
| fez S5 08:56 | 8.716 | 8.63 to 8.81 |
| marrakesh S6 08:56 | 8.720 | 8.62 to 8.82 |
| kingston S3 07:10 | 27.432 | 27.36 to 27.50 |

**Mistake: my time axis is stretched.** I have been dividing the chunk duration by the number of shots. The chunk includes fixed time that is not shots. K1 (20,000 shots, 1.492 s) and S1 (400,000 shots, 9.779 s) used the same circuit and settings, so the true shot period is (9.779 - 1.492) / 380,000 = 21.8 microseconds and the fixed part is about 1.06 s. With that correction the ibm_fez line is near 9.8 Hz, and ibm_marrakesh is near 9.7 Hz if its fixed part is the same. The ibm_kingston line moves to about 30 Hz. The exact values are uncertain by a few percent until I measure the fixed part on each chip. The test above was written in naive units and passed in naive units, so the confirmation stands, but every frequency in entries 7 to 10 should be read as about 12 percent low.

**What I can and cannot say.**
- Confirmed: ibm_fez has a persistent periodic modulation of qubit failure rates, seen in 4 recordings over 2 hours, the last one under a test fixed in advance.
- Seen once each: the same line on ibm_marrakesh at the same moment, and a line about 3 times higher on ibm_kingston.
- Not known: the source. A shared frequency on two chips points to something outside the chips, such as shared equipment, the building, or software common to both systems. Nothing here tests that yet.
- Not known: whether the two chips are in step. Ten seconds is too short to tell, because any two lines at the same frequency look locked over that span.

**Leads.**
1. Pin down the real frequency. One short and one long job per chip gives the fixed time and the true shot period.
2. Record ibm_fez and ibm_marrakesh together for longer, in several jobs, and test whether the line drifts the same way on both.
3. Check whether which qubits follow the rhythm depends on sensor type, position, or the qubit's published T1.
4. The radiation question is still open. Total watch time is now about 53 seconds across three chips with no collective event.

## 2026-12-01, entry 11: who follows the rhythm (0 QPU), and three jobs to learn what it is

The user extended the budget on 2026-12-01. I set the session limit to 190 s, which leaves about 30 s on the account. The per-job cap stays at 15 s.

**Free analysis first.** For each recording I split failed flips by what the qubit read just before.

- The rhythm is in failures after reading 1. Among followers, the line carries 30 to 42 times the nearby power in those failures and only 2 to 6 times in failures after reading 0. So it looks like decay during the gap, or something that acts like it.
- For the strongest qubits the swing is large. On ibm_fez qubit 112 the failure rate after reading 1 moves between 0.25 and 0.60 within one cycle.
- Followers are spread over the whole chip. Every block of rows has some.
- Followers have the same average failure rate and the same published T1 as the rest.
- In the two-sensor recordings, 16 of 64 frequency sensors follow and 38 of 92 decay sensors follow.
- The follower set does not hold over hours. S1 against S4 share 15 qubits where chance gives 15. S4 against S5, 4 minutes apart, share 31 where chance gives 21.

**Three jobs on ibm_fez, each built to separate two explanations.** Expectations written before the jobs.

- **A, tilted frequency sensors.** 64 qubits get sx, a 5 microsecond wait, a quarter-turn phase, sx. Half get the phase one way and half the other way. This makes the flip chance 50 percent and linear in frequency. If qubit frequencies swing with the rhythm, most tilted sensors should show the line, and the two halves should be in opposite step. If the rhythm is only in decay, they should show little. I do not know which.
- **B, long gap.** The plain stare with a 200 microsecond delay between shots, 50,000 shots. If the rhythm is a change in how fast qubits decay, it stays at the same frequency in Hz and the swing grows, because there is more time to decay. If it is tied to the count of shots, the frequency in Hz drops about 10 times.
- **C, reset every shot.** Qubits are reset, flipped, left for 40 microseconds, and measured. This drops the no-reset trick. If the line is still there, the trick is not causing it.

Also: one 20,000-shot job each on ibm_marrakesh and ibm_kingston to measure the fixed time in a job and get true frequencies, and a plain stare on ibm_kingston to compare like with like. Estimates: A 13, B 14, C 15, short jobs 3 each, kingston stare 12.

### What happened (entry 11)

Six jobs, all on 2026-12-01 near 17:05 UTC. Billed 3 + 3 + 11 + 13 + 12 + 15 = 57 s. Total 133 s of 190. Picture: `fig/entry11_spectra.png`.

| Job | Id | Chip | Billed |
|---|---|---|---|
| Short timing job | `dc7fsg5hdvas73bu2l6g` | ibm_marrakesh | 3 |
| Short timing job | `dc7fshinj2vs73doe3r0` | ibm_kingston | 3 |
| S8 plain stare | `dc7fsiqnj2vs73doe3t0` | ibm_kingston | 11 |
| A tilted sensors | `dc7fsk5hdvas73bu2lb0` | ibm_fez | 13 |
| B long gap | `dc7fsl6q4uuc73ad6p2g` | ibm_fez | 12 |
| C reset each shot | `dc7fsmanj2vs73doe430` | ibm_fez | 15 |

**True timing.** The fixed time per job is 1.06 s on ibm_fez, 1.14 s on ibm_marrakesh, and 0.97 s on ibm_kingston. True shot periods for the plain stare are 21.8, 22.8, and 22.5 microseconds. All frequencies below use true time.

**The line, in true time.**

| Recording | Strongest line | Qubits above 12 times |
|---|---|---|
| fez S5 plain | 9.81 Hz | 67 |
| fez A | 9.76 Hz | 50 |
| fez B long gap | 9.75 Hz | 61 |
| fez C reset each shot | 9.71 Hz | 73 |
| marrakesh S6 plain | 9.84 Hz | 14 |
| kingston S8 plain | 29.44 Hz | 20 |

- ibm_fez also has lines at 19.5, 29.3, and 38.9 Hz. Those are 2, 3, and 4 times 9.75.
- The ibm_kingston line at 29.44 Hz sits at 3 times the ibm_fez line. So all three chips fit one base rhythm near 9.8 Hz, with ibm_kingston showing mainly the third multiple. I did not expect that.
- Every recording also has a weaker line between 1.2 and 1.4 Hz. My trend removal distorts that range, so the value is rough.

**B, long gap.** Expectation was: same Hz and a bigger swing if decay speed is changing, or 10 times lower Hz if it is tied to shot count. Result: 9.75 Hz, unchanged. For qubits that follow in both B and a short-gap job, the swing is 3.2 to 3.4 times larger with the 202 microsecond gap. A change in decay speed predicts roughly 2.7 times for a typical qubit. A readout effect predicts 1.

**C, reset each shot.** Expectation was: if the line survives, my no-reset trick is not the cause. Result: 9.71 Hz with 73 qubits. The line survives.

**A, tilted sensors.** Expectation was: if qubit frequencies swing, most tilted sensors follow and the two tilts are in opposite step. Result: 3 to 8 of 64 tilted sensors follow, against 40 to 42 of 92 plain decay sensors in the same job. The tilted sensors are read out the same way as the others and give a 50 percent answer whatever the qubit's state was before, so they are blind to decay and still see readout. They do not carry the line. So the rhythm is not in readout, and qubit frequencies are not swinging by an amount this sensor can see (my estimate of its floor is a few hundred Hz).

**In step or opposite step.** Among followers, phases cluster at two opposite values (two-sided alignment 0.81 to 0.93, where 0 is random). One shared signal drives them, and each qubit responds with its own sign.

**Reading.** On all three chips, the lifetime of a large share of qubits rises and falls with one shared rhythm near 9.8 Hz. It is in how fast the qubit loses energy. It is not in the readout and not in my method.

**A guess, not tested.** Defects in the chip material are known to shift with mechanical strain, and a qubit's lifetime depends on how close a defect sits to it in frequency. A vibration would then raise the lifetime of some qubits and lower it for others, which matches the two opposite signs and the changing set of followers. The refrigerators that cool these chips use a pump cycle usually quoted near 1.4 Hz, and 7 times 1.4 is 9.8. The weak line near 1.2 to 1.4 Hz fits that, loosely. I have not read a source for the pump frequency in this session, and IBM publishes nothing about these machines that would confirm it.

**Status against the rules.** Confirmed by a fixed test: the line on ibm_fez (entry 10). Seen in exploration only: everything in this entry, including the shared base rhythm across chips, the decay-not-readout reading, and the strain guess.

**Radiation question.** Watch time is now about 95 seconds across three chips. I have not rerun the collective-event search on the six new recordings.

## 2026-12-01, entry 12: collective-event search with the rhythm removed (0 QPU)

Method: for each recording, 5 ms bins per qubit. Remove a 0.5 s running median. Fit and subtract sine and cosine terms at the recording's line and its first 4 multiples, per qubit. Then count qubits more than 4 robust sigma above zero per window, and compare with copies where each qubit's timeline is shifted by a random amount. Also look at single shots: the number of failed flips per shot against shifted copies.

Expectation, written before looking: removing the rhythm should lower the shifted-copy counts a little and make any real collective moment stand out more. I still have no expectation about whether one exists.

### What happened (entry 12)

Searched 9 long recordings, 87 s in total, plus the 3 short ones for the single-shot test.

**Windows of 5 ms, rhythm removed.**
- No recording has a window with more hot qubits than the shifted copies reach, except one. On ibm_kingston S8 at 8.586 s, 8 qubits were hot together (0, 3, 5, 40, 49, 55, 62, 111). Shifted copies expect 0.04 such windows in that recording, so about 0.1 across all nine. The 8 qubits are not close together on the chip (mean distance 11.6 hops, random sets give 12.6).
- Reading: one marginal window, no spatial cluster. I am not treating it as a candidate.

**Single shots.** For each shot I counted failed flips and compared with what each qubit's own rate in the surrounding 20 ms predicts, given what it read just before. The standardised count has a spread of 1.00 in every recording, so the prediction is well calibrated.
- Two shots stand out. ibm_fez S4 at 0.0325 s: 47 failed flips where 23.5 were expected. ibm_fez S1 at 7.337 s: 41 where 19.2 were expected. In the first, 39 of the 47 had read 1 just before, and the 47 are spread over every row of the chip.
- The exact chance of each, from the exact distribution for those qubit rates, is about 2 in 10 million per shot.
- Across 3.2 million shots, chance alone predicts 0.88 shots this extreme. I saw 2. Seeing 2 or more happens about 22 percent of the time when 0.88 are expected.
- Reading: consistent with chance. When I first saw 47 against 22 I thought it might be a brief chip-wide loss, the kind IBM's lab paper mentions. The count across all shots says it does not need that explanation. A longer watch would settle whether such shots come more often than chance allows.

**Mistake.** My first tail estimate for that shot used a simulation of 400,000 draws and reported zero, which only shows the chance is below a few in a million. The exact calculation was the right tool.

**Radiation question after 87 s on three chips:** no collective event beyond chance, in 5 ms windows or in single shots.

## 2026-12-01, entry 13: fixed test of the shared base rhythm

Claim from exploration: all three chips carry lines at whole multiples of one base frequency near 9.8 Hz.

**Test, fixed before the data exists.** One plain X stare on each chip, submitted together. Recipe: `lines.line_scan` with true shot periods (fixed job time 1.056 s for ibm_fez, 1.136 s for ibm_marrakesh, 0.967 s for ibm_kingston).
- Base b is the strongest line on ibm_fez between 9.4 and 10.2 Hz.
- Confirmed if the strongest line between 3 and 60 Hz on ibm_marrakesh and on ibm_kingston each falls within 0.15 Hz of 1, 2, 3 or 4 times b.
- For one chip, the allowed windows cover about 1.2 Hz of a 57 Hz range, so chance gives about 2 percent per chip.
- Refuted if either chip's strongest line falls outside those windows.

Expectation: ibm_kingston at 3 times b again, ibm_marrakesh at b. The ibm_marrakesh line was weak last time, so it is the one most likely to fail. Estimate 12 s each.

## 2026-12-01, entry 14: what is already known (0 QPU)

A research agent searched the web and read the sources below. I have not read them myself. Each item says how much of the source the agent read.

- **Refrigerator pump frequency.** Two papers give about 1.4 Hz for the pulse tube coolers in the refrigerators they used: Kono et al., Nature Communications 15, 3950 (2024), arXiv 2305.02591 (full text read), and Binney et al., arXiv 2603.16494 (full text read through a fetch summary).
- **Vibration is known to disturb qubits.** Kono et al. saw bit-flip errors cluster at one phase of the pump cycle. They report the decay rate as only "moderately perturbed" and do not report a periodic change in lifetime. Binney et al. separate radiation events from pump-cycle events and report the latter "occur at the PT frequency".
- **Strain moves defects.** Grabovskij et al., Science 338, 232 (2012), bent a chip and watched defect frequencies follow (known from citations only).
- **What the agent did not find.** No source names a mechanical line near 9 to 10 Hz or 29 Hz. No paper reports qubit lifetime rising and falling at a multiple of the pump frequency. No report of any of this measured from a cloud customer account. These are search results and are not proof that nothing exists.
- **Which refrigerators hold these three chips** is not public as far as the agent could find.
- **The agent's skeptical view:** the mechanism would be expected, given the papers above. What may be new is seeing it from a customer account, on production chips, as a slow periodic change in lifetime with two opposite signs, at the same multiple on more than one machine. It is not new physics unless the link to defects is shown directly.

**One free check from that report: is the main line a whole multiple of a lower one?** I scanned for a base frequency between 1.30 and 1.50 Hz whose multiples best match the lines.

| Recording | Best base | Multiples that stand above 3 times the floor |
|---|---|---|
| fez C | 1.389 Hz | 1, 7, 14, 21 |
| fez S5 | 1.395 Hz | 1, 2, 7, 14, 21 |
| fez B | 1.394 Hz | 1, 7, 14, 21 |
| marrakesh S6 | 1.399 Hz | 1, 7 |
| kingston S8 | no clear base | only one line, near 29.4 Hz |

- On ibm_fez the lines are the 7th, 14th, and 21st multiples of about 1.39 Hz, with a weak line at the base itself (3 to 5 times the floor).
- Caution: the scan is pulled toward 1/7 of the strong line whatever the truth is. The only independent support is the weak line at the base, and it is weak.
- 29.44 Hz on ibm_kingston is 21 times 1.402 Hz.
- Mains power divided by 6 would give exactly 10.00 Hz. The lines sit at 9.71 to 9.84 Hz, about 2 to 3 percent lower. My time axis was wrong once already, so I would not rule mains out on that margin alone.

**Where the guess stands.** A pump cycle near 1.39 to 1.40 Hz whose 7th multiple is boosted by some resonance fits everything seen so far. Nothing here proves it. A direct test would be a recording long enough to see the base line clearly and to show the 7 to 1 ratio to within 0.01 Hz.

### What happened (entry 13): the cross-chip test failed as written

Jobs `dc7g20ls2omc738jjobg` (ibm_fez), `dc7g21inj2vs73doeb1g` (ibm_marrakesh), `dc7g22dhdvas73bu2s9g` (ibm_kingston). Each billed 11 s. Total 166 s of 190.

**Result by the fixed rule.**
- Base b on ibm_fez came out at 9.472 Hz.
- ibm_marrakesh: strongest line at 3.08 Hz. Outside every window. FAIL.
- ibm_kingston: strongest line at 29.76 Hz, which is 1.35 Hz from 3 times b. FAIL.
- **The claim of a shared base rhythm across the three chips is not confirmed.**

**Why the numbers moved: my clock is not good enough.** The ibm_fez job's chunk lasted 10.08 s this time against 9.78 s for the same job earlier. The fixed time inside a job changes from job to job by about 0.3 s, so any frequency I compute from chunk durations can be off by 3 percent. That also means part of the 9.71 to 9.84 Hz scatter I reported earlier was clock error.

**A measurement with no clock.** I located the line in cycles per shot, using only the shot index.

| ibm_fez recording | Line, cycles per million shots |
|---|---|
| S1, 06:46 UTC | 213.60 |
| S4, 08:51 UTC | 213.60 |
| S5, 08:56 UTC | 213.73 |
| T13, about 17:10 UTC | 213.60 |

- The line sits at the same place to within the resolution (2.8) across more than 10 hours. It is far steadier than my clock made it look.
- Jobs A and B ran 25 seconds apart with shot spacings that differ by a known 175 microseconds. Solving the two for the unknowns gives 1.73 microseconds of extra time per shot (uncertainty 0.34) and a line at 9.80 Hz (uncertainty 0.13). The extra time matches the 1.66 microsecond measurement, which is a good sign. With that value the plain stares give 9.83 Hz.
- ibm_kingston: 663.0 cycles per million shots in both S8 and T13. If its extra time per shot is its measurement time plus the same small remainder, that is 29.80 Hz, which is 3.03 times the ibm_fez line. I cannot measure the ibm_kingston extra time without a second job at another spacing, so the ratio is uncertain by a few percent.
- ibm_marrakesh: the line seen in S6 (223.7 cycles per million shots, about 9.83 Hz, weak) is absent in T13. Its strongest feature this time is low-frequency drift near 3 Hz.

**What I can say now.**
- Confirmed twice by fixed test and once more here: ibm_fez carries a steady line near 9.8 Hz.
- ibm_kingston carries a steady line near 29.8 Hz, seen in all three of its recordings.
- ibm_marrakesh showed a weak line near 9.8 Hz once and not the second time.
- Whether the ibm_kingston line is exactly 3 times the ibm_fez line is open. So is whether the true ibm_fez value is 9.8 or 10.0 Hz. Mains power divided by 6 is 10.00, and the clock-free estimate is 9.80 with an uncertainty of 0.13, so mains is about 1.5 standard errors away and is not ruled out.

**Mistakes.**
- I wrote the test in clock units after already learning the clock was unreliable once. The test should have been in cycles per shot.
- I reported the scatter between recordings as if it were real.

**What would settle the open points.** One more job per chip at a second shot spacing gives each chip's extra time per shot and so a clock-free frequency. That is about 12 s each on ibm_kingston and ibm_fez.

## 2026-12-01, entry 15: a clock-free frequency for ibm_kingston

The user approved about 12 more seconds on 2026-12-01.

**Job.** The plain X stare on ibm_kingston with a 200 microsecond delay between shots, 4 copies of 12,500 shots, no reset. Same shape as job B on ibm_fez.

**Test, fixed before the data exists, in cycles per shot.**
- Find the strongest line between 5,400 and 6,600 cycles per million shots. It must stand at least 5 times above the floor, or the test is void.
- Call that value L200. The existing value at the 20 microsecond delay is L20 = 663.0.
- Solve for the extra time per shot: c = (20 x L200 - 200 x L20) / (L20 - L200), in microseconds. If c falls outside 1.5 to 3.5, my timing model is wrong and the test is void.
- The ibm_kingston frequency is L20 / (20 + c). The ibm_fez frequency from jobs A and B is 9.80 Hz.
- An exact triple is supported if the ratio is between 2.94 and 3.06. It is refuted if the ratio is outside that range.
- The range is wide because the ibm_fez value carries a 1.3 percent uncertainty. This test cannot tell 3.00 from 3.03.

Expectation: c near 2.2 to 2.5 and a ratio near 3.0. If c comes out near 2.25, the ratio will be 3.03 and the triple stays in doubt. Estimate 14 s.

### What happened (entry 15)

Job `dc7g87lhdvas73bu37l0` on ibm_kingston, billed 12 s. Total 178 s of 190.

- The line at the 200 microsecond delay is at 6,011 cycles per million shots, 28.6 times above the floor. The test is valid.
- Extra time per shot: c = 2.32 microseconds. That is inside the allowed range and close to the 2.18 microsecond measurement on this chip.
- ibm_kingston line: 29.71 Hz. Moving L200 by half the resolution either way gives 29.65 to 29.77.
- Ratio to the ibm_fez line: 3.03.
- **By the fixed rule the exact triple is supported**, because 3.03 is inside 2.94 to 3.06. As I wrote beforehand, this test cannot tell 3.00 from 3.03. Most of the uncertainty is in the ibm_fez value (9.80, give or take 0.13).
- The no-reset clock check is weaker at this long delay (lag-1 of -0.43), as expected, because qubits decay more between shots.

**Clock-free values now.**

| Chip | Line | Divided by 7 or 21 |
|---|---|---|
| ibm_fez | 9.80 Hz (give or take 0.13) | 1.400 Hz |
| ibm_kingston | 29.71 Hz (give or take 0.06 from resolution) | 1.415 Hz |

- Both are close to the 1.4 Hz that two papers quote for the refrigerator pump cycle, at the 7th and 21st multiple.
- Both are also near simple fractions of 60 Hz mains: 10.00 and 30.00. ibm_fez is 1.5 standard errors below 10.00. ibm_kingston is about 1 percent below 30.00, which is several times its resolution error, though I have not included every source of error in that figure.
- I cannot choose between the pump and mains from this data. A recording about 10 times longer at one shot spacing, plus a second spacing, would give each line to about 0.1 percent.

**Collective-event search on the three T13 recordings (0 QPU).** No window exceeds its shifted copies. Largest single-shot values are 4.8, 5.6, and 5.3 standard units, in line with the earlier recordings. Total searched is now about 115 s on three chips, with no collective event beyond chance.

## Summary of the exploration so far (2026-11-30 to 2026-12-01)

Spend: 178 QPU seconds in 18 jobs. (An earlier version of this line said 20. The ledger has 18.)

**Confirmed by tests fixed in advance.**
- ibm_fez carries a steady periodic line near 9.8 Hz in qubit failure rates (entry 10).
- The ibm_kingston line is within 2 percent of 3 times the ibm_fez line (entry 15, a weak test).

**Refuted by tests fixed in advance.**
- The specific linked pairs of qubits do not persist over 2 hours (entry 8).
- ibm_marrakesh does not reliably show a line at a multiple of the ibm_fez line (entry 13).

**Seen in exploration, not yet under a fixed test.**
- The line is in how fast qubits lose energy. It is not in readout, it survives resetting every shot, and its swing grows with the gap between shots.
- Followers respond with one of two opposite signs. The set of followers changes over hours.
- The ibm_fez line stays at the same place in cycles per shot for more than 10 hours.
- Single qubits switch between two levels with sharp edges, on all three chips.

**Not seen.**
- Any moment where many qubits changed together beyond chance, in about 115 s of recordings. That is the radiation question, and the answer so far is no.

**Methods that worked and cost nothing extra.**
- Turning off reset makes every job prove its own time order.
- Copies of one circuit in a job interleave shot by shot, so one job is a continuous recording.
- Two jobs with different shot spacing give a frequency without trusting any clock.

## 2026-12-01, entry 16: two theses from the user, tested first on data we already have (0 QPU)

The user asked to push toward two theses.
1. **Reweighting.** Once the cycle is measured in a job, shots can be weighted or selected by where they fall in the cycle, and results improve.
2. **Fingerprint or provenance.** The rhythm identifies the machine that ran a job.

**Thesis 1, offline version.** The stare circuit stands in for a user circuit. Its error is a failed flip. For each recording: use the first half to find the line and fit each qubit's sine wave. Then, on the second half only, predict each shot's phase by running the fitted wave forward, keep the half of the shots where the fit says that qubit fails less, and compare the failure rate with all shots. Nothing from the second half is used to choose.

Expectation, written before looking: a small gain on the typical follower (a few percent of its error rate) and a large one on a few strong followers. No gain on non-followers. I do not know whether the phase holds well enough across 4 seconds for the forward prediction to work.

**Thesis 2, offline version.** Cut the recordings into short pieces. For each piece, measure power at the ibm_fez line (213.6 cycles per million shots) and at the ibm_kingston line (663.0), and label the piece by which is stronger, if either stands out. Count how often the label is right against piece length.

Expectation: a few seconds are enough to tell ibm_fez from ibm_kingston. ibm_marrakesh will mostly come out as "no line".

### What happened (entry 16)

**Thesis 1, offline. The fitted cycle predicts which later shots are better.**

| Recording | Followers found in first half | Error on all later shots | Error on the kept half | Median cut per follower | Followers that improved |
|---|---|---|---|---|---|
| fez S5, gap 22 us | 43 | 0.150 | 0.137 | 6.3% | 41 of 43 |
| fez T13, gap 22 us | 32 | 0.138 | 0.129 | 6.1% | 28 of 32 |
| fez C, reset each shot | 47 | 0.313 | 0.300 | 3.4% | 44 of 47 |
| fez B, gap 202 us | 25 | 0.620 | 0.595 | 3.7% | 24 of 25 |
| kingston T13 | 35 | 0.134 | 0.123 | 6.6% | 35 of 35 |

- The wave fitted on the first 4 seconds still predicts the phase over the next 4 seconds.
- The best single qubits improve by 20 to 33 percent.
- Non-followers improve by about 1 percent, which is the size of effect a weak unseen follower would give.
- A group of followers with the same sign can share one kept set: 17 to 28 qubits, 5 to 7.5 percent fewer errors among them.
- The cost is half the shots. Across the whole chip the mean error drops about 3 percent.
- Reading: the effect is real and small. It is exploration, since I chose the method after seeing the data, although the selection itself used only the first half.

**Thesis 2, offline. Two seconds of data name the chip.**

| Piece length | fez pieces labelled fez | kingston pieces labelled kingston | marrakesh pieces labelled "no line" |
|---|---|---|---|
| about 1 s | 6 of 32 | 15 of 16 | 16 of 16 |
| about 2 s | 16 of 16 | 8 of 8 | 8 of 8 |
| about 3 s | 8 of 8 | 4 of 4 | 4 of 4 |

- The label uses the line position in cycles per shot: 213.6 for ibm_fez and 663.0 for ibm_kingston. No piece was given the wrong chip at 2 seconds or more.
- This covers three chips on one day. ibm_marrakesh is told apart only by having no line.
- **Mistake:** my control used time-shifted copies and all 12 still showed a line. Shifting a qubit's timeline keeps that qubit's own rhythm, so it is the wrong control here. The right controls are shuffled shots and a simulator, and neither has any line by construction.
- **Limit:** the line is one number. A provider who knows it can add it to simulated data. Which qubits follow changes over hours and is not published, so a checker has nothing to compare the followers against unless it measures them at the same time.
- Reading: as a fingerprint the line is cheap and catches a simulator or a sibling chip that was not adapted. It does not stop a provider who adapts. That is the same limit qattest already has.

**An idea this opens for provenance.** Copies of circuits in one job interleave shot by shot. A probe circuit and a user's circuit in the same job therefore sample the same cycle at alternating instants. If the user's results carry the rhythm at the phase the probe shows, the two ran on the same machine at the same time. The entry below tests the first half of that: whether a probe's phase predicts a different circuit's errors.

## 2026-12-01, entry 17: live test of reweighting on a different circuit

**Job on ibm_fez, one submission, two circuits interleaved shot by shot, 70,000 shots each, reset on.**
- **Probe:** X on every qubit, wait 40 microseconds, measure. Error is reading 0.
- **Payload:** entangled pairs on a set of non-overlapping neighbouring pairs, held for 20 microseconds, then measured. Error is the two qubits disagreeing.

**Test, fixed before the data exists.**
1. Use only the first 35,000 probe shots. Find the strongest line between 800 and 1,600 cycles per million shot pairs. Fit each qubit's wave. A qubit is a follower if its fitted amplitude is more than 6 times its standard error.
2. A pair is "followed" if at least one of its qubits is a follower. The pair's predicted wave is the sum of its two qubits' fitted waves.
3. On the last 35,000 payload shots only, keep the shots where the pair's predicted wave is negative. Compare the disagreement rate on kept shots with the rate on all of those 35,000.
- **Confirmed** if there are at least 10 followed pairs, the mean disagreement rate over them is lower on kept shots, and at least 70 percent of them improve. Chance gives 50 percent.
- **Refuted** if fewer than 70 percent improve or the mean is not lower.
- **Void** if no line is found at least 5 times above the floor, or fewer than 10 pairs are followed.

Expectation: a cut of 2 to 6 percent in the disagreement rate on followed pairs. The payload has gates and a shorter hold than the probe, so the effect may be smaller than offline. Estimate 11 s. That takes the session to 189 of 190.

### What happened (entry 17): the live test is void

Job `dc7geq2nj2vs73dof3a0` on ibm_fez, billed 10 s. Total 188 s of 190. 64 pairs. Layout in `s17_layout.json`.

**By the fixed rule the test is void.**
- The strongest line in the first half of the probe is only 1.9 times the floor. The rule needed 5.
- Only 3 qubits pass as followers, so only 3 pairs are followed. The rule needed 10.
- For the record, those 3 pairs: disagreement 0.2294 on all later shots and 0.2270 on kept shots, with 2 of 3 improved. That says nothing.
- The 61 pairs with no follower: 0.2013 against 0.2014, with 30 of 61 improved. The selection does nothing where there is no follower, as it should.
- **Thesis 1 has not been tested live.** The offline result in entry 16 is still exploration.

**What I looked at afterwards (exploration).**
- The job took about 158 microseconds per shot pair. I had estimated 118. A 9.8 Hz line would sit near 1,545 cycles per million pairs.
- Using the whole job, the probe has no line there. Its strongest features are 3.1 to 3.4 times the floor at 523, 1,311, and 3,447.
- The payload has no line at all, in pair disagreement or in single-qubit readings.
- Job C used the same probe circuit by itself and showed the line at 36 times the floor with 73 followers.

**Two mistakes.**
- I did not work out the power beforehand. This job gives each qubit 35,000 probe shots in the first half. A typical follower swings by about 0.013, and with 35,000 shots the standard error on a swing is about 0.0035. So a typical follower reaches about 4 standard errors, below my cut of 6. The design could not have found many followers.
- That does not explain everything. Fewer shots should lower the summed line strength from 36 to roughly 14. It came out below 3.5. So the rhythm was much weaker in this job, or my shot index stopped being an even clock.

**Guesses for why the line is missing, none tested.**
1. Shots in a mixed job are not evenly spaced in time. The 40 microseconds per pair that I cannot account for might come in lumps. An uneven clock smears a narrow line.
2. Running two-qubit gates on 128 qubits every other shot changes the chip's state in a way that removes the rhythm. That would be interesting by itself.
3. The rhythm was simply weak at that moment. It was present in every earlier ibm_fez recording over 10 hours, so this seems the least likely.

**What would separate them.** Run the probe by itself with the same 70,000 shots (does the line come back?), and run the probe interleaved with a do-nothing circuit of the same length (is it the interleaving or the gates?). About 11 s each.

**What this means for the two theses.**
- Reweighting: offline it works and is small (about 6 percent fewer errors on followers for half the shots). Live it is untested, and the first attempt shows the cycle may not be readable in a job that mixes circuits. That is a direct threat to the idea, since a real user job is a mix.
- Provenance: the 2 second fingerprint worked offline on plain stares. The interleaving idea needs the line to survive in a mixed job, and in this one it did not.

## 2026-12-01, entry 18: why was the line missing in the mixed job?

The user approved about 22 more seconds on 2026-12-01. Session limit set to 212.

**Two jobs on ibm_fez, submitted together, reset on, 20 microsecond delay.**
- **J1, probe alone.** X on every qubit, wait 40 microseconds, measure. One circuit, 70,000 shots.
- **J2, probe with a do-nothing partner.** The same probe interleaved shot by shot with a circuit that only waits 20 microseconds and measures. 70,000 shots each. No gates in the partner.

**Readings, fixed before the data exists.** Line strength is the summed per-qubit power over the floor, floor taken from 300 to 5,000 cycles per million.
- J1: the line is "present" if the strongest feature between 600 and 760 cycles per million shots is at least 5 times the floor. Job C put it at 671.
- J2: the line is "present" if the strongest feature between 1,300 and 1,800 cycles per million shot pairs is at least 5 times the floor.

| J1 | J2 | Reading |
|---|---|---|
| present | present | Interleaving is fine. The two-qubit gates in the mixed job removed the line, or the rhythm was weak at that moment |
| present | absent | Interleaving two circuits breaks the even clock or the rhythm |
| absent | absent | The rhythm is weak right now. The mixed job tells us nothing |
| absent | present | Not expected. Would mean I misunderstand something |

Expectation: I lean toward present and absent, because of the 40 unexplained microseconds per pair in the mixed job. I hold that loosely. Estimates 8 s and 11 s.

### What happened (entry 18)

Jobs `dc7gqgeq4uuc73ad86l0` (J1, billed 7 s) and `dc7gqhanj2vs73dofie0` (J2, billed 10 s), both on ibm_fez at 18:09 UTC. Total 205 s of 212. IBM reported 34 s left on the account before these two, so about 17 remain.

**By the fixed readings.**
- J1, probe alone: strongest feature in the window is at 671 cycles per million shots, 7.5 times the floor. PRESENT.
- J2, probe with a do-nothing partner: strongest feature in the window (1,300 to 1,800) is 3.7 times the floor. ABSENT.
- The table reads that as "interleaving breaks the even clock or the rhythm".

**The J2 window was wrong, so that reading is wrong.**
- I set the J2 window from the mixed job's chunk duration, which gave 158 microseconds per shot pair. Chunk durations are not a usable clock. J1's chunk lasted 8.9 s for 4.8 s of shots.
- A clock-free prediction: J1 puts the line at 671.0 cycles per million probe shots. If the line is 9.80 Hz, a probe shot takes 68.5 microseconds. The do-nothing shot is 20 microseconds shorter, about 48.5. A pair takes about 117 microseconds, which puts the line at about 1,147 cycles per million pairs.
- J2 has a feature at 1,147, at 6.9 times the floor, with 25 qubits above 12 times their own nearby power. It was in the list my script printed, outside the window.
- I worked out the 1,147 prediction after seeing that list. The arithmetic uses only J1 and the circuit lengths, but it was not fixed in advance, so this is exploration.
- **Corrected reading: the line is present in J1 and in J2. Interleaving with a second circuit does not remove it.**

**Back to the mixed job from entry 17.** The same arithmetic puts its line at about 1,150. The probe there shows 1.8 times the floor at 1,148, with 3 qubits. So:

| Job | Partner circuit | Line in the probe | Qubits following |
|---|---|---|---|
| J1, 18:09 UTC | none | 7.5 times the floor | not counted the same way |
| J2, 18:09 UTC | waits and measures | 6.9 times | 25 |
| Entry 17, earlier the same hour | entangles 64 pairs with two-qubit gates | 1.8 times | 3 |

- The partner circuits themselves show no line (1.1 to 1.4 times their floor).
- **Lead: when the other half of the shots run two-qubit gates on 128 qubits, the rhythm in the probe mostly goes away.** I did not expect that. It is one job against one job, at different times within the hour, so the rhythm being weak at that moment is not ruled out.
- On these chips a two-qubit gate works by pulsing a coupler between the qubits. If the rhythm lived in the couplers' resting state, pulsing them every 117 microseconds might disturb it. That is a guess with no test behind it.

**Mistakes.**
- Third time the chunk clock has misled me. Every window from now on is set in cycles per shot from a job's own line and from circuit lengths.
- My script printed the answer and my rule looked somewhere else. A fixed rule with a wrong window gives a wrong reading, and I should say so plainly, as above.

**What this means for the two theses.**
- **Reweighting.** The cycle can be read from a probe interleaved in the same job when the rest of the job is quiet. With two-qubit gates running, the rhythm itself seems to shrink. If that holds, gate-heavy jobs have less of this error to remove, and reweighting matters mainly for jobs that idle. The product claim is weaker than it looked offline.
- **Provenance.** The 2 second fingerprint needs a probe-only job or a quiet partner. A probe interleaved with a gate-heavy user circuit would not show the line, so the interleaving idea for tying a user's job to a machine does not work as I described it.
- **New question that matters more than either.** Does running two-qubit gates switch the rhythm off? A clean test is one job with three circuits interleaved (probe, quiet partner, gate partner is not possible in one job since all three share every cycle), so it needs two jobs back to back, several times, alternating which partner is used.
