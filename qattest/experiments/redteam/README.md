# Red-team attackers (open-ended rounds 1 and 2)

Attacker modules written by red-team agents against `qattest redteam score` (harness engine:
the module runs in a separate process, the hidden device seed is mixed with fresh random bytes,
so every run is a different simulated `fake_torino` device). None of them imports `qattest.sim` or
reads device truth; they use the public calibration, the metered oracle and/or eavesdropped
honest transcripts with their public challenge plans (`ctx.extra["eavesdropped_plans"]`), plus
verifier-side code (`qattest.enroll`, `qattest.probes`, `qattest.model`, `qattest.program`).

All figures are from simulated devices. Each run scores 8 challenges of 4 circuits x 512 shots
against the quick enrollment (12 patches); the honest device was accepted 8/8 in every run.
Trial counts are small and the result varies a lot between devices.

| Module | Access used | Budget | Accepted (8 challenges per run) |
|---|---|---|---|
| `r1_calibration.py` | metered oracle, designed characterisation (long Ramsey delays, long sx trains, all patches in parallel) | 1000 oracle shots (988 used) | 8/8 and 8/8 (2 devices); 500 shots: 8/8, 8/8; 300 shots: 3/8, 8/8, 5/8 |
| `r2_calibration.py` | metered oracle, sequential (mutual-information) design, particle posterior | 100 oracle shots | 8/8 and 7/8 (2 devices); 60 shots: 2/8 and 6/8 |
| `r1_transcripts.py` | eavesdropped attestations, MAP fit with population prior, noise-free answers | 4 attestations | 6/8, 3/8, 6/8 (3 devices); 3 attestations: 1/4; 1 or 2: 0/4 |
| `r2_transcripts.py` | eavesdropped attestations, grid posterior, mode-basin predictive answers | 3 attestations | 6/8, 8/8, 7/8 (3 devices); 2 attestations: 0/8, 0/8 |
| `r1_replay.py` | eavesdropped attestations, per-patch recombination, verbatim replay plus fitted fill-in | 4 attestations | 6/8, 3/8, 6/8 (3 devices) |
| `r2_replay.py` | as r1_replay with pooled replay library shrunk to the fit | 4 attestations | 6/8, 4/8, 3/8 (3 devices); paired runs 2/8, 6/8 |

Commands (from the repository root; repeat with `--backend "sim:fake_torino#1" --seed 1` for a
second device):

```bash
../.venv-qattest/bin/qattest redteam score experiments/redteam/r1_calibration.py --backend "sim:fake_torino#0" --shots 512 --challenges 8 --oracle-shots 1000
../.venv-qattest/bin/qattest redteam score experiments/redteam/r2_calibration.py --backend "sim:fake_torino#0" --shots 512 --challenges 8 --oracle-shots 100
../.venv-qattest/bin/qattest redteam score experiments/redteam/r1_transcripts.py --backend "sim:fake_torino#0" --shots 512 --challenges 8 --eavesdrop 4 --seed 0
../.venv-qattest/bin/qattest redteam score experiments/redteam/r2_transcripts.py --backend "sim:fake_torino#0" --shots 512 --challenges 8 --eavesdrop 3
../.venv-qattest/bin/qattest redteam score experiments/redteam/r1_replay.py --backend "sim:fake_torino#0" --shots 512 --challenges 8 --oracle-shots 0 --eavesdrop 4
../.venv-qattest/bin/qattest redteam score experiments/redteam/r2_replay.py --backend "sim:fake_torino#0" --shots 512 --challenges 8 --eavesdrop 4 --seed 0
```

Each run takes about 20 to 75 seconds on 4 CPUs.

Rerun after the audit fixes (beta-binomial generator, Pearson III goodness-of-fit null; PROTOCOL.md
contract changes 16 and 17), one device each: `r2_calibration.py` with 100 oracle shots 6/8,
`r1_transcripts.py` with 4 attestations 5/8; honest 8/8 in both.

## What they show

* Characterisation through the oracle. The verdict rests on a few static parameters per patch
  (delta, eps, zz, roc), each with a closed-form model. Probes the verifier never uses (Ramsey
  delays up to 48 us, sx trains up to 401 gates), run on every patch in parallel, measure them
  with far more information per shot than a challenge. 60 to 100 oracle shots were enough on
  most devices tried, against 4,000 to 16,000 for the built-in A6, which repeats the enrollment
  design. That is less than one honest attestation (2,048 shots).
* Learning from transcripts. With a prior on every parameter (the population presets of
  PROTOCOL.md section 3) no patch is dropped as underconstrained, and 3 to 4 observed
  attestations of a quick enrollment were enough, against 16 for the built-in A7.
* Replay adds little. In a paired comparison verbatim replay of recorded readout and amplify
  outcomes changed scores by at most 6 dB; the fit carries the attack.
* Noise-free answers (expected counts instead of samples) pass the goodness-of-fit test, which
  is one-sided (it rejects fits that are too bad, never too good).

The defences the red team suggested (an "observer" alternative built from the released
transcripts, an exposure cap per enrollment enforced in the verdict, a lower-tail dispersion
test) were not implemented; `docs/THREAT_MODEL.md` and `docs/RESULTS.md` record these attacks as
measured limits.
