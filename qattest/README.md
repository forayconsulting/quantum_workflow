# qattest: quantum hardware attestation

A cloud quantum job returns numbers and a claim about which machine produced them. `qattest`
tests that claim. It measures physical parameters of a chip that are not in its published
calibration (enrollment), sends fresh random probe circuits with a later job (challenge), and
reports how strongly the answers favour the enrolled chip over a simulator, the published noise
model or another chip of the same family. The result is a signed certificate with a verdict
(ACCEPT, REJECT, INCONCLUSIVE or STALE), the evidence in decibans and a list of what it does not
cover.

**Status: tested on simulated devices and on 3 IBM devices.** The hardware runs were on ibm_fez,
ibm_marrakesh and ibm_kingston (156-qubit Heron, IBM Open Plan) on 2026-11-29.
They used 378 of 600 free QPU seconds. `docs/HARDWARE_FINDINGS.md` has the full record.

## Results on IBM hardware

32 live attestation jobs are stored with their raw counts. `spe/evals/harness/regrade.py` regrades
them with no QPU time. With the current verifier:

| Who answered the challenge | Jobs | ACCEPT | REJECT | INCONCLUSIVE |
|---|---|---|---|---|
| The enrolled device | 24 | 23 | 0 | 1 |
| Another device of the same family | 8 | 0 | 7 | 1 |

No job answered by another device was accepted. The honest INCONCLUSIVE is ibm_kingston about 1
hour after enrollment, at plus 5 decibans. The other INCONCLUSIVE is an early run against a small
6-patch fingerprint, at minus 15. The honest runs were 2 minutes to 3 hours after enrollment.

What the hardware runs showed:

- An enrollment is short-lived. IBM recalibrated these devices every 1 to 3 hours. Enroll and attest
  within the same hour or two. Nothing was tested beyond 3 hours.
- The `wide` enrollment profile and the `paired` challenge profile are the ones to use on hardware.
  The default challenge profile is unsafe there.
- How strongly a device can be told apart from its siblings depends on the device. ibm_fez has the
  widest margin. ibm_marrakesh and ibm_kingston sit near the accept threshold after a recalibration.
- The results come from 3 devices on one day. They are evidence about those devices and not a
  general false-accept rate.

## Results on simulated devices

From `results/headline/table.md`; discussion in `docs/RESULTS.md`. 8 to 12 trials per cell.

| Responder | Accepted (512 shots x 4 circuits) |
|---|---|
| Enrolled chip | 12/12 |
| Ideal simulator (run at 64 to 256 shots only) | 0/12 at each of those shot counts |
| Published-noise simulator, other chip, replay | 0/12 each |
| Enrolled chip after recalibration | 0/8 (re-enrollment needed) |
| Attacker A6 with 16,000 oracle shots on the simulated enrolled device | 11/12 |
| Observer of 16 earlier attestations (A7) | 12/12 |
| Split router sending only probe qubits to the chip (job binding) | 12/12 |
| Red team: designed characterisation with 100 oracle shots | 8/8 and 7/8 (two devices) |
| Red team: fit to 3 eavesdropped attestations | 6/8, 8/8, 7/8 (three devices) |

The red-team rows are 8 challenges per device, measured separately from the headline run
(`experiments/redteam/`). The first three rows show that, on these simulated devices, the method
separates the enrolled chip from simulators, other chips and replays. The fourth row is a
limit of the current enrollment, the rest are limits of the method in its current form: a
provider that records attestations or has about 100 shots of access to its own chip can pass,
and binding to the user's payload does not hold. It is not a cryptographic proof. See
`docs/THREAT_MODEL.md`.

## Install and try (simulated, free)

Run these from the `qattest/` folder. The environment lives at the repository root as `.venv-qattest`.

```bash
uv venv --python 3.12 ../.venv-qattest && uv pip install --python ../.venv-qattest -e ".[dev]"
source ../.venv-qattest/bin/activate                     # or prefix each command with ../.venv-qattest/bin/
qattest enroll 'sim:fake_torino#1'            # prints enrollment_id
qattest challenge <enrollment_id>             # prints challenge_id
qattest submit <challenge_id>
qattest verify <challenge_id>                 # ACCEPT
qattest cert verify <certificate_path>
```

Impostor: `qattest submit <challenge_id> --answer-with stock:fake_torino`, then `verify` gives
REJECT.

## IBM hardware

Commands that would spend QPU time print a plan with estimated seconds and submit nothing without
`--confirm`. No command takes a token: credentials come from the account saved with
`QiskitRuntimeService.save_account` or from `QISKIT_IBM_TOKEN` / `QISKIT_IBM_INSTANCE`. Follow
`docs/HARDWARE_RUNBOOK.md`.

## For AI agents

`.mcp.json` at the repository root starts the MCP server (`.venv-qattest/bin/qattest-mcp`) with tools `list_devices`,
`estimate_cost`, `enroll_device`, `list_enrollments`, `create_challenge`, `submit_challenge`,
`job_status`, `verify_result`, `verify_certificate`, `run_adversary_suite`. Skills in
`.claude/skills/` at the repository root: `attest-quantum-job`, `redteam-attestation`,
`design-attestation-probes`.

## Documents

| File | Content |
|---|---|
| [`../writeups/qattest-whitepaper.md`](../writeups/qattest-whitepaper.md) | Whitepaper: method, threat model, results and limits in one document |
| `docs/HANDOFF.md` | State of the work and what to do next |
| `docs/HARDWARE_FINDINGS.md` | What happened on real IBM devices, what changed, and what is open |
| `docs/RESULTS.md` | Measured results and their reading |
| `docs/THREAT_MODEL.md` | Claim, attackers, what does not hold |
| `docs/KNOWN_LIMITS.md` | Limits per module |
| `docs/PROTOCOL.md` | Parameters, physics, probes, evidence, decision rule |
| `docs/PRIOR_ART.md` | Related work and what has not been checked |
| `docs/HARDWARE_RUNBOOK.md` | First sessions on an IBM backend |

## Development

```bash
../.venv-qattest/bin/python -m pytest -q        # full suite, about 17 minutes on 4 CPUs
../.venv-qattest/bin/ruff check src tests && ../.venv-qattest/bin/mypy src/qattest
```

## License

MIT. See `LICENSE`.
