# Hardware runbook: first sessions on an IBM backend

Nothing in this repository has been run on IBM hardware. This runbook orders the first runs so
that each one answers a question before more QPU time is spent. Estimates of QPU seconds come from
`qattest cost` on the `fake_torino` timing (250 us repetition delay, 2 s assumed job overhead) and
are unverified on the service.

## 0. Setup (no QPU time)

```bash
uv venv --python 3.12 ../.venv-qattest && uv pip install --python ../.venv-qattest -e ".[dev,experiments]"
../.venv-qattest/bin/python -m pytest tests/e2e -q          # about 4 minutes; simulated devices only
```

Credentials, once, in your own shell (qattest takes no token):

```python
from qiskit_ibm_runtime import QiskitRuntimeService
QiskitRuntimeService.save_account(channel="ibm_quantum_platform", token="...", instance="...")
```

or set `QISKIT_IBM_TOKEN` and `QISKIT_IBM_INSTANCE`.

Use a separate home for hardware work: `export QATTEST_HOME=~/.qattest-hw`.

## 1. Simulated walkthrough (no QPU time)

```bash
source ../.venv-qattest/bin/activate                          # or write ../.venv-qattest/bin/qattest
qattest enroll 'sim:fake_torino#1'                 # prints enrollment_id
qattest challenge <enrollment_id>                  # prints challenge_id
qattest submit <challenge_id>
qattest verify <challenge_id>                      # expect ACCEPT, exit code 0
qattest challenge <enrollment_id>
qattest submit <challenge_id> --answer-with stock:fake_torino
qattest verify <challenge_id>                      # expect REJECT, exit code 3
```

If this does not behave as stated, stop and fix that first.

## 2. Plan and cost (network, no QPU time)

```bash
qattest devices --ibm
qattest cost <backend>                             # quick enrollment: about 70 circuits x 1024 shots, est. 21 s
qattest enroll <backend>                           # prints the plan; submits nothing
```

Check the plan: number of circuits, shots and estimated seconds. The plan does not show the
backend's basis gates; check them in your own shell (read only, no job):
`QiskitRuntimeService().backend("<backend>").target.operation_names` should hold sx, x, rz, cz or
ecr, delay, measure. Optional and not built into qattest: qiskit-ibm-runtime 0.52.1 has a
server-side dry run (`SamplerV2.run(pubs, dry_run=True)`) that validates a job and returns a usage
estimate without QPU execution; access to it may be restricted, and its results are random.

`QATTEST_MAX_QPU_SECONDS` refuses an enrollment whose summed estimate over all its jobs exceeds the
limit; every job is checked (ISA, readout, limits) before the first one is sent. It is a
client-side estimate, not a limit the service enforces.

## 3. First enrollment (est. 21 QPU seconds)

```bash
qattest enroll <backend> --confirm                 # exit code 4: jobs submitted
qattest enroll <backend>                           # repeat until exit code 0
```

Questions this run answers:
- Does the service accept the circuits unchanged (explicit delays, no transpilation, twirling and
  dynamical decoupling off)? A rejection about delay alignment is a known open point
  (`KNOWN_LIMITS.md`, IBM provider).
- Does result decoding work against the live service?
- What is `attestability_db`? In the audit, quick enrollments of four simulated devices gave 142
  to 171 dB (a later quick enrollment of `sim:fake_torino#1` gave 177 dB); no result file records
  this figure. A value below 30 means the measured features cannot support an ACCEPT at the
  default shots.
- Which parameter kinds are measurably non-zero? Open the fingerprint file (`fingerprint_path` in
  the output) and compare each estimate with its standard error, per kind: `zz`, `delta`, `eps`,
  `roc`.
- Does the fit report a large discrepancy? That means the model does not describe the device.

Record the actual QPU seconds billed and compare with the estimate. qattest does not report
them for enrollment jobs; read them in your own shell with
`QiskitRuntimeService().job("<job_id>").usage()` (and `.usage_estimation`, the service's own
pre-run estimate). The job ids are in the output of the `--confirm` call.

If the backend is recalibrated after the jobs were submitted, the fit still goes ahead when the
provider reports that every job finished before the new calibration timestamp; otherwise the
enrollment fails and has to be repeated. If the results of finished jobs cannot be decoded, the
pending enrollment is kept and the next call tries again.

## 4. Attestation right after enrollment (est. 3 QPU seconds)

```bash
qattest challenge <enrollment_id>
qattest submit <challenge_id>                      # plan
qattest submit <challenge_id> --confirm
qattest verify <challenge_id>                      # exit code 4 while the job is queued
```

Expected if the features are real and stable over minutes: ACCEPT. INCONCLUSIVE means too little
evidence; REJECT with a goodness-of-fit p-value near 0 means the device does not follow the
enrolled model (drift, or model error).

A challenge expires 24 hours after it was issued, counted to the `verify` call, not to when the
job ran. A job that waits in the queue longer than that cannot be verified, and its QPU time is
lost.

## 5. Controls (no extra QPU time for a and b)

a. Published-noise control. Run the circuits of a new challenge on
   `AerSimulator.from_backend(<backend>)` locally and pass the counts to `verify`:

   ```bash
   qattest challenge <enrollment_id>                 # prints challenge_id and circuits_qpy_path
   ../.venv-qattest/bin/python experiments/hardware/stock_control.py <circuits_qpy_path> --backend <backend> --out control.json
   qattest verify <challenge_id> --counts control.json
   ```

   The script reads the backend through the saved account (target and calibration only) and never
   submits a job. Expected: REJECT. If this gives ACCEPT or INCONCLUSIVE, the real chip is not
   distinguishable from its published calibration by these probes. The certificate this writes
   says provider "ibm" with `provider_assumed=true` although the counts came from a simulator
   (`job_metadata.control` in the signed transcript names the simulator): file it as a control,
   never as a hardware attestation. Tested end to end with `fake_torino` and a `sim:` enrollment
   (`tests/e2e/test_e2e_cli.py::test_stock_control_helper_end_to_end`: REJECT).
b. Replay. Passing the counts of step 4 to a new challenge with `--counts` usually ends in an
   error (exit code 2, "does not have N bits", nothing consumed), not a REJECT: every challenge
   picks different patches, so the register widths of two challenges rarely match. qattest has no
   option to issue a challenge with given circuit widths and no helper that maps old results onto
   a new challenge. A REJECT is expected only when the widths fit. The replay attackers A3 and A8
   were measured in simulation (`RESULTS.md`).
c. Other chip. Not supported by qattest as it stands: no qattest command submits given circuits
   to IBM, so this needs hand-written qiskit code that submits outside the `--confirm` gate. The
   challenge circuits have the width of the enrolled backend (133 qubits for ibm_torino); on a
   backend with another qubit count they must be re-embedded onto a qubit-for-qubit isomorphic
   subgraph and submitted unchanged (no transpilation, twirling and dynamical decoupling off, same
   shots and rep_delay). Skip it unless that code is written and reviewed.

Counts file format: the docstring of `verify_result` in `src/qattest/mcp_server.py` (a list of
`{"registers": {name: counts}}` per circuit, or `{"results": [...], "job_id": ..., "job_metadata":
{...}}`). Do not set `backend_reported` to anything other than the enrolled backend; it is refused.

## 6. Stability (est. 3 x 3 + 21 = 30 QPU seconds)

- Attest again after 1 hour, 6 hours and 24 hours against the first enrollment (3 QPU seconds
  each). Record verdict, `min_db` and `gof_pvalue` against age.
- Enroll a second time after a few hours (21 QPU seconds). Compare the two fingerprints parameter by parameter
  against their standard errors. This is the direct measurement of drift per parameter kind and
  the input for the drift constants in `src/qattest/drift.py`.
- Note whether IBM recalibrated the backend in between (calibration timestamp in the public data).

## 7. Only after 3 to 6

Binding to a payload (`qattest challenge --binding circuit --payload-qpy FILE`), the optional
`patchwide` family (`QATTEST_EXTRA_FAMILIES=patchwide`, about twice the enrollment circuits), and
the standard enrollment profile (est. 122 QPU seconds).

## Budget

Steps 3 to 6 as written: 21 (enrollment) + 3 (attestation) + 0 (controls a and b; c is not
supported) + 30 (stability: three attestations and one re-enrollment) = about 54 estimated QPU
seconds. Repeating step 6 three times (each with its own re-enrollment) adds 2 x 30 = 60.
