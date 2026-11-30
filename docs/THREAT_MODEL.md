# Threat model

## Claim

A certificate with verdict ACCEPT says: the answers to this challenge's probe circuits are at
least 30 decibans more probable under the enrolled fingerprint than under each listed alternative,
and they pass a goodness-of-fit test against the enrolled fingerprint. For data distributed exactly
as the modelled likelihood of one of those alternatives (beta-binomial model error included), and
averaged over that alternative's prior (devices drawn from the population, public parameters with
their staleness variance), the chance of reaching 30 dB against it is at most 10^-3 (Markov bound
on a likelihood ratio). It is not a per-device bound: for some fixed devices drawn from the
population the mean Bayes factor was 1.34, above 1 (audit, 500 repeats per device). Where the
claimed calibration stamp can switch the enrolled hypothesis, the responder picks the better of
two after seeing its data, and the bound is 2 x 10^-3.

That is a statistical statement about a model. It is not a proof of where a job ran. The
attackers below that passed did not break this bound: they are not distributed as any listed
alternative.

## Parties

- Verifier: runs qattest, holds the signing key and the fingerprint. Trusted.
- Provider: runs the circuits. Not trusted after enrollment.
- Enrollment session: trusted. If the provider substituted another machine during enrollment, the
  fingerprint describes that machine.

## Attackers evaluated (simulation)

| Id | Attacker | Knows |
|---|---|---|
| A0 | Ideal simulator | Circuits |
| A1 | Simulator with the published calibration | Circuits, public calibration |
| A2 | A different chip of the same family | Circuits |
| A2b | A chip of another backend of the same size (fake_fez) | Circuits |
| A3 | Replay of an earlier honest answer | One recorded transcript |
| A4 | The enrolled chip after drift | (honest device, old enrollment) |
| A5 | Split routing: probes to the real chip, payload elsewhere | Circuits |
| A5b | Split routing that also resamples spectator bits | Circuits, the binding scheme |
| A6 | Own characterisation of the real chip with a shot budget | Metered access to the chip |
| A7 | Eavesdropper who saw M honest attestations | Those transcripts |
| A8 | Replay of the nearest recorded circuit | Recorded transcripts |
| R-cal | Red team: designed characterisation through the oracle (`experiments/redteam/r1_calibration.py`, `r2_calibration.py`) | Public calibration, 60 to 1000 oracle shots |
| R-obs | Red team: fit to eavesdropped attestations with a population prior; answers from the fit, with or without shot noise (`r1_transcripts.py`, `r2_transcripts.py`, `r1_replay.py`, `r2_replay.py`) | 3 or 4 transcripts and their public plans |

Measured rates are in `RESULTS.md` and `experiments/redteam/README.md`. Module attackers run in a
separate process with a metered oracle and never receive the hidden device parameters. That
separation holds only there: the in-process reference attackers (A0 to A8) could reach the device
through the oracle object (`MeteredOracle._device`) and do not by convention, and `qattest redteam
score --engine builtin` runs a module in the scoring process without isolation (its report says
so; `auto` never falls back to it).

## What does not hold

1. Probes use at most 4 qubits and can be simulated classically. Anyone who characterises the chip
   as well as the verifier can pass. In simulation A6 passed 11/12 with 16,000 oracle shots on the
   simulated enrolled device, and a characterisation 7 days old still passed. Drift did not raise
   the attacker's cost in these runs. A characterisation designed for the purpose is far cheaper
   than A6, which repeats the enrollment design: the red-team attacker `r2_calibration.py`
   (sequential design, Ramsey delays and sx trains beyond the challenge range, all patches in
   parallel) passed 8/8 and 7/8 with 100 oracle shots and 2/8 and 6/8 with 60, on two simulated
   devices; `r1_calibration.py` passed 8/8 on two devices with 500 shots. That is less than one
   honest attestation (2,048 shots). Against anyone with this much access to the chip, which
   includes the provider and any user of the device, an ACCEPT does not exclude a simulator built
   from the measurements.
2. Binding does not protect the payload. The split router A5 was accepted at levels `job` and
   `circuit`; at level `correlated` the binding evidence did not separate the honest device from
   the informed split router A5b.
3. The payload's results are not shown to be unmodified.
4. Job id and backend name are recorded as claimed by the provider.
5. Each attestation reveals the probed parameters to anyone who sees the transcript, and the
   provider always does. In simulation an observer of 16 attestations of a quick enrollment
   passed 12/12 (A7); A7 after 4 did not. Better fitters need fewer: the red-team attacker
   `r2_transcripts.py` passed 6/8, 8/8 and 7/8 after 3 observed attestations (three simulated
   devices), and `r1_transcripts.py` and `r1_replay.py` passed 3/8 to 6/8 after 4. After 2,
   `r2_transcripts.py` passed 0/8 in two scored runs and 0 to 5 of 8 on 12 development devices.
   Replaying recorded outcomes verbatim added nothing measurable; the fit carries the attack. The
   certificate states prior exposure; the verdict does not use it. Against a recording provider
   an enrollment of the quick profile did not reliably survive 2 attestations in these runs.
6. The goodness-of-fit test is one-sided. It blocks answers that fit too badly, not answers with
   less than shot noise. The red-team attackers `r1_transcripts.py`, `r2_transcripts.py`,
   `r2_calibration.py` and `r2_replay.py` answered with expected counts (no sampling noise) and
   passed it; the others sampled their answers and passed as well.
7. A recalibration of the device invalidates the enrollment: the honest device was then accepted
   0/8.
8. The signature covers parsed values. Floats are covered to 12 significant digits. Strings that
   look like the canonical encoding of a float or bytes (`"f:1.5"`, `"b:00"`) encode like that
   float or bytes, so two transcripts with such job metadata share a hash (KNOWN_LIMITS.md).
9. Simulated device names (`sim:<fake>#<seed>`) and the job metadata of simulated certificates
   contain the hidden seed, from which the hidden parameters follow. In the CLI and MCP flows
   the simulated truth is therefore not secret; only the adversary harness, which mixes a random
   secret into the seed, tests forgers fairly.
10. All of the above is tested on simulated devices whose hidden parameters were drawn from
    presets chosen by this project. On hardware the features may be smaller, less stable or of a
    different kind. The design response is INCONCLUSIVE, not ACCEPT, when evidence is weak, and an
    attestability figure at enrollment. Whether that response is adequate on hardware is untested.

More detail per module: `KNOWN_LIMITS.md`.

## Status of adversarial testing

The built-in attacker suite above has been run. Two open-ended red-team rounds (agents writing new
attackers against `qattest redteam score`) found the attacks R-cal and R-obs
(`experiments/redteam/`). An audit of evidence calibration, non-circularity, certificate handling,
wording and the hardware path was run; its findings are fixed or listed in `KNOWN_LIMITS.md`.
Defences suggested by the red team (an "observer" alternative built from the released transcripts,
an exposure cap enforced in the verdict, a lower-tail dispersion test) were not implemented.
