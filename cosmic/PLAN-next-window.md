# Plan for the next budget window (about 2026-12-27)

378 QPU seconds return around 2026-12-27. Read `service.usage()` first. This plan now lists about 310 seconds of work, so questions 3 to 5 are the ones to drop if the budget is short.

The loop stays the same: one question, an expectation written first, the smallest job, look at raw data, write what happened. Anything below can be dropped or reordered if an earlier step surprises us.

## One decision needed first

The per-job cap is 15 seconds. A long continuous recording needs one job of about 60 seconds. A job can hold many copies of one circuit, so this is one submission. I will ask before raising the cap.

## Questions, in order

### 0. Do two-qubit gates switch the rhythm off? (about 60 s, now the first question)

Added 2026-12-01 after notebook entries 17 and 18.

- **What we saw:** a probe interleaved with a quiet partner shows the line at 6.9 times the floor. A probe interleaved with 64 entangled pairs showed 1.8 times, earlier in the same hour.
- **Job:** alternate the two kinds of job back to back, three times each: probe plus quiet partner, probe plus gate partner. Use 180,000 shots per circuit so a typical follower reaches 6 standard errors.
- **Test to fix before the jobs, in cycles per shot pair:** take the line position from each job's own arithmetic (probe shot length from a probe-alone job, plus the partner's length). State the strength cut and the count that would confirm or refute, before the data exists.
- **Why it comes first:** if gates remove the rhythm, reweighting only matters for idle-heavy jobs, and a probe cannot tie a gate-heavy user job to a machine. Both theses depend on the answer.
- **Follow-ups if it holds:** vary how many pairs run gates (8, 32, 64) and see whether the line fades in proportion. Run gates only on one half of the chip and see whether the other half keeps its rhythm.

### 1. Pump or mains? (about 150 s)

- **Job:** one plain stare of about 60 seconds on ibm_fez and one on ibm_kingston, at the 20 microsecond delay. Then one 12 second job on each at the 200 microsecond delay, run right after.
- **Why long:** frequency resolution goes from about 0.1 Hz to about 0.02 Hz, and the peak can be placed to about 0.1 percent.
- **Test to fix before the jobs, in cycles per shot:** compute each chip's line in Hz from the two spacings. Mains predicts 10.000 and 30.000 Hz. A pump near 1.4 Hz predicts a value near 9.8 that need not be the same on both chips. State the windows before the data exists.
- **Second test from the same data:** is there a line at exactly one seventh of the ibm_fez line, and at one twenty-first of the ibm_kingston line? A 60 second recording resolves 1.4 Hz well. The pump predicts yes. Mains predicts no.
- **Third look, free:** mains frequency wanders by a few hundredths of a percent over minutes. A pump has its own drift. Track the line in 10 second slices and see how it moves.

### 2. Does the radiation watch change with 4 times more data? (0 extra)

The two 60 second recordings add 120 seconds to the 115 already searched. Run the same search with the rhythm removed. Count single shots above 5.5 standard units against the exact chance count. So far that is 2 seen against 0.88 expected.

### 3. Are the two chips in step? (about 25 s)

- **Job:** ibm_fez and ibm_kingston stares submitted together, twice.
- **Question:** if both lines come from mains, the ibm_kingston phase should hold a fixed relation to 3 times the ibm_fez phase within each pair of jobs. Separate pumps would not.
- **Caution:** this needs the two jobs to overlap in time and needs IBM's chunk timestamps to be good to a few milliseconds. Check that first on the free data from 2026-12-01 08:56 UTC, where two jobs did overlap.

### 4. Is it defects? (about 40 s)

- **Idea:** if the rhythm comes from defects moving in and out of tune with a qubit, a qubit that sits right on a defect should swing at twice the rhythm, because it detunes on both halves of the cycle. Look for followers whose strongest line is the second multiple. This is free on the long recordings.
- **Job:** a stare where qubit frequencies are nudged with a continuous off-resonant drive is not available without pulse access. An alternative is to repeat the long-gap job at three delays and check that the swing scales as a change in decay rate for each follower.

### 5. Open slots (about 35 s)

Left for whatever the first four turn up. Candidates: ibm_marrakesh again, to see whether its line comes and goes. A night recording against a day recording. The switching qubits, with exact edge times on a 60 second recording.

## Free work that does not wait for the budget

- Check the overlap timing idea in question 3 on existing data.
- Look for second-multiple followers in existing recordings (question 4).
- Read the two papers the research agent summarised (arXiv 2305.02591 and arXiv 2603.16494) in full, and correct the draft if they say something different.
- Get one outside reader to try to break the fixed-test results from the raw files.
