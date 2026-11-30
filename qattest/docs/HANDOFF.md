# Handoff

Written at the end of the cloud build session, for the session that continues on a machine with
IBM credentials. Branch `ccr-bcc32b63-5jdby2`.

## State

- `qattest` is built: package, CLI, MCP server, test suite passing, ruff and mypy clean.
- Everything was run on simulated devices. The cloud session had no IBM credentials. No circuit
  has been submitted to IBM. The IBM provider was tested in local mode
  (`SamplerV2(mode=FakeTorino())`) and with stubbed jobs.
- Results: `docs/RESULTS.md`. Read "What did not work" first.

## Not done

| Planned | State |
|---|---|
| Probe tournament rounds 2 and 3 | Not run (usage limit). Round 2 candidate files were written but not scored and are not in the repository |
| Common-unit rescoring of the four rejected candidates | Not done |
| Open-ended red-team rounds | Two rounds run. Six successful attackers (`experiments/redteam/`), recorded as limits in `THREAT_MODEL.md` and `RESULTS.md`; no defence implemented |
| Independent audit (evidence calibration, non-circularity, certificate handling, wording, hardware path) | Run. Major findings fixed (see `PROTOCOL.md` contract changes 16 and 17); the rest are in `KNOWN_LIMITS.md` |
| Reading QuanGuard and arXiv 2311.07094 | Not done; novelty is unconfirmed (`PRIOR_ART.md`) |

## The question hardware has to answer

The simulated hidden parameters came from presets: ZZ median 8 kHz, idle detuning sd 15 kHz, sx
over-rotation sd 0.01 rad, correlated readout median 0.003. Real values on Heron devices are not
known here. In 12 simulated trials with all hidden parameters scaled by 0.1, 5 were INCONCLUSIVE
and 7 ACCEPT. If the device has strong effects the model lacks, expect REJECT with a
goodness-of-fit p-value near 0 for the honest device.

Measure, in this order (`HARDWARE_RUNBOOK.md` has the commands and QPU estimates, about 54
seconds for one pass):

1. Does the service accept the circuits unchanged, and does result decoding work?
2. Feature sizes per kind against their standard errors, and `attestability_db`.
3. Does an attestation minutes after enrollment give ACCEPT?
4. Is the chip distinguishable from `AerSimulator.from_backend` of itself? This is the main
   control: `experiments/hardware/stock_control.py` runs a challenge's QPY circuits on that
   simulator (locally, reading the backend through the saved account, no job submission) and
   writes the counts file for `qattest verify --counts`. Tested with `fake_torino` only.
5. Repeatability: two enrollments hours apart, compared parameter by parameter.
6. Verdict against enrollment age, and what an IBM recalibration does.

## Parts most likely to break on first contact

- Delay alignment on backends whose pulse alignment is not 1.
- Decoding stored job inputs from the live service (`providers/ibm.py`); written from the client
  source of qiskit-ibm-runtime 0.52.1.
- The cost estimate's 2 s job overhead is a placeholder.
- Drift constants in `drift.py` are defaults.
- Public calibration fields missing or unusual for some qubits (fake_torino already has a qubit
  with 17% readout error).

## Wording to revise once hardware data exists

- README "Status" paragraph and results table: add a hardware row or state that hardware gave
  INCONCLUSIVE.
- `THREAT_MODEL.md` item 8 and `RESULTS.md` "Reading".
- `RESULTS.md` statement on drift: replace with measured drift.
- Certificates and tool descriptions already separate `simulated` from `ibm`; keep that.

## Design work suggested by the simulated results

1. Exposure: make the verdict use prior exposure, and enroll many more patches than one challenge
   probes, so that a recording provider has seen few of the parameters a new challenge uses.
   A7 passed after 16 observed attestations of a 12-patch enrollment; the red-team attacker
   `r2_transcripts.py` after 3. A general form, suggested by the red team: an "observer"
   alternative, the population prior updated by the verifier's own fit to all released
   transcripts of the enrollment, added to the minimum over alternatives.
2. Characterisation cost: about 100 oracle shots let a designed characterisation pass
   (`r2_calibration.py`). Raising that cost needs evidence that is not a function of a few
   static parameters per patch; no change of challenge settings can do it.
3. Binding: it does not hold in any level. Either redesign it or remove the option and say that
   the tool attests device identity for the probe circuits only.
4. Recalibration: detect it from the public calibration timestamp and ask for re-enrollment
   instead of returning INCONCLUSIVE.
5. Decide whether `patchwide` becomes a default family after seeing which features hardware has.

## Safety properties to keep

No submission without `--confirm`; no token parameters; verifier code never imports
`qattest.sim`; no MCP tool runs caller-supplied code; simulated certificates say so in the signed
body.
