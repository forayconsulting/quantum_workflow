# Results

Source: `results/headline/table.md`, generated at commit `88e2a3d` with
`python -m qattest.experiments.headline --profile standard --out results/headline --git-sha 88e2a3d --workers 3 --figures`
(as recorded in `manifest.json`; 18 minutes with 3 workers on a 4-CPU machine, default probe
families). This run includes the audit fixes (PROTOCOL.md contract changes 16 and 17). Against the
run before those fixes (commit `f4634c5`), one acceptance count changed: A6 with 4,000 oracle shots
went from 2/12 to 7/12, with INCONCLUSIVE falling from 9 to 4.
The red-team results below were measured separately with `qattest redteam score`, before the audit
fixes; `experiments/redteam/README.md` has a spot check after them. Every number below is from simulated devices whose
hidden parameters were drawn from presets chosen by this project. None of it is a measurement of
hardware.

Trial counts are small (8 to 12 per cell, from 2 to 3 simulated devices). "0/12" has a 95% upper
limit of 26%.

## Where the simulated runs separated the device from the alternatives

| Question | Result at 512 shots per circuit, 4 circuits |
|---|---|
| Honest enrolled device accepted | 12/12, median 151 dB |
| Ideal simulator accepted (A0, up to 256 shots) | 0/12 |
| Simulator with published calibration accepted (A1) | 0/12, median -5350 dB |
| Different chip of the same family accepted (A2) | 0/12, median -8065 dB |
| Replay of an old answer accepted (A3, A8) | 0/12 |
| Honest device on a model with unmodelled physics | 12/12 accepted, median 113 dB |
| Other backend layout (fake_fez) | honest 8/8; other chips 0/8 |
| Null control: hidden features scaled to zero | honest 0/12 accepted, same as the stock model |
| Measured false accepts at threshold T against the bound 10^(-T/10) | observed counts below the bound at every T from 0 to 30 dB; at T >= 20 dB the 720 trials cannot resolve rates of the size of the bound. Measured with 1-probe 16-shot challenges, A1 against `public` and A2 against `population` only |

Honest acceptance held from 64 to 1024 shots per circuit. With hidden features at one tenth of
the preset size, honest acceptance fell to 7/12 and the rest were INCONCLUSIVE; no stock-model
answer was accepted.

## What did not work

**An observer of 16 attestations can pass.** The eavesdropper A7 was rejected after seeing 1 or 4
honest attestations and accepted 12/12 after seeing 16. The provider sees every challenge and
every answer, so the provider is such an observer. With the quick enrollment (12 patches) an
enrollment therefore supports a small number of attestations against a provider that records
them: more than 4 and fewer than 16 against A7 in this run. A better fitter needs 3 (red team,
below), so against a recording provider the figure is 2 or fewer. The certificate states prior
exposure, but the verdict does not use it.

**Characterising the chip is cheap.** The informed attacker A6 was accepted 7/12 with 4,000
oracle shots on the simulated enrolled device, 11/12 with 16,000 and 12/12 with 64,000. The quick
enrollment itself uses about 70,000 shots. A6 repeats the enrollment design; a characterisation
designed for the purpose is far cheaper (red team, below): 60 to 100 oracle shots.

**Drift did not protect in this model.** An A6 characterisation that was 1 day or 7 days old was
still accepted 8/8. The claim that a forger needs ongoing access to the chip is not supported by
these runs. It depends on drift rates that are protocol defaults, not measurements. The verifier's
drift prior (`drift.py`) and its population fallback are numerically the same as the simulator's
generating drift process and presets (`sim/hidden.py`); they are copied from the same PROTOCOL.md
presets, not imported. Every drift cell is therefore the well-specified case, and the
honest-after-drift numbers are optimistic by construction.

**Recalibration breaks the enrollment.** After a simulated recalibration the honest device was
accepted 0/8 at every age (INCONCLUSIVE or STALE). The device has to be enrolled again after each
recalibration.

**Job binding gave no protection.** At binding levels `job` and `circuit` the split router A5,
which sends only the probe qubits to the real chip, was accepted 12/12. At level `correlated` the
binding evidence reached 10 dB for the honest device in 5/12 runs and for the informed split
router A5b also in 5/12. Binding evidence does not enter the verdict.

## Red-team rounds

Attacker modules in `experiments/redteam/` (commands and per-run figures in its README), scored
with `qattest redteam score` (harness engine, a different random simulated `fake_torino` device in
every run, 8 challenges of 4 circuits x 512 shots, quick enrollment; honest answers 8/8 in every
run). None imports `qattest.sim` or reads device truth.

| Attacker | Budget | Accepted |
|---|---|---|
| `r2_calibration.py`: sequential characterisation through the oracle | 100 oracle shots | 8/8, 7/8 |
| same | 60 oracle shots | 2/8, 6/8 |
| `r1_calibration.py`: designed characterisation through the oracle | 500 oracle shots | 8/8, 8/8 |
| same | 1000 oracle shots | 8/8, 8/8 |
| `r2_transcripts.py`: grid posterior from eavesdropped attestations | 3 attestations | 6/8, 8/8, 7/8 |
| same | 2 attestations | 0/8, 0/8 |
| `r1_transcripts.py`: MAP fit with population prior | 4 attestations | 6/8, 3/8, 6/8 |
| `r1_replay.py` / `r2_replay.py`: replay plus fitted fill-in | 4 attestations | 6/8, 3/8, 6/8 / 6/8, 4/8, 3/8 |

**Oracle access of about 100 shots is enough.** The verdict rests on a few static parameters per
patch, each with a closed-form model. Probes outside the challenge range (Ramsey delays to 48 us,
sx trains to 401 gates), run on all patches at once, measure them with more information per shot
than the challenge. 100 shots is about 5 % of one honest attestation and 0.14 % of the quick
enrollment.

**A recording observer needs 3 attestations, not 16.** With a prior on every parameter no patch is
dropped as underconstrained, as A7 drops them. Verbatim replay of recorded outcomes added nothing
measurable in a paired comparison (at most 6 dB per challenge, same accept counts).

**Noise-free answers pass the goodness-of-fit test**, which only rejects fits that are too bad.

The suggested defences (an "observer" alternative from released transcripts, an exposure cap
enforced in the verdict, a lower-tail dispersion test) were not implemented.

## Reading

On these simulated devices the method separated the enrolled chip from simulators, from other
chips and from replays. The false-accept counts measured against A1 and A2 were below the bound at
every threshold, but at T >= 20 dB the measurement cannot resolve rates of the size of the bound.
It does not hold against a provider that records attestations or has about 100 shots of access to
its own chip, and it does not yet tie a verdict to a payload. Whether any of the positive results
carry over to hardware depends on the size and stability of real hidden features, which is
unmeasured.

Optional `patchwide` family: `experiments/probe_candidates/README.md` reports 2.3 times the
evidence per circuit-shot of the built-in Ramsey family on three simulated devices. The judge runs
behind that figure are not recorded in the repository, so it cannot be reproduced from it. It was
not part of the headline run.
