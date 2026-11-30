# qattest: known limits

What the implementation does not do, does only approximately, or has not been checked against real
hardware. Deviations from the build contract are in `docs/PROTOCOL.md`, "Contract changes".
Figures are measurements on the simulated device (`fake_torino` unless stated) and are not bounds.

## What a certificate covers

* Identity evidence is a Bayes factor against the listed alternatives only (ideal, public-calibration
  noise model, population, other enrolled devices of the same layout). A responder who knows the
  hidden parameters is not excluded.
* All evidence so far comes from a simulated device with synthetic hidden parameters. The forward
  model, the discrepancy calibration and the drift rates have not been validated on hardware.
* `binding_db` does not enter the verdict. An L2 (`correlated`) certificate can be ACCEPT while
  the L2 correlation is not established: at the defaults (tau_b = 1 us, 512 shots) `binding_db` is
  typically near or below 10 dB (measured 10.8 dB with verdict ACCEPT). The certificate states this
  in its limitations. Gating ACCEPT on `binding_db`, or larger L2 defaults, was considered and not
  implemented.
* The L2 window changes the payload results: relaxation over the window (7.7 % at tau_b = 4 us on a
  qubit with T1 = 50 us) and joint flips of payload and spectator bits at the pair's `roc`
  (total variation 3.3e-3 for a payload in |0>, roc = 0.0034).
* `verify_certificate` accepts usable thresholds that are not the protocol defaults (30 / -20 dB).
  It states them in the detail of the `verdict_consistency` check, and the certificate carries them
  in its limitations; the relying party has to decide whether to accept them.
* `bool(VerificationResult)` requires a passed `trusted_key` check; `.ok` does not.

## Evidence

* The false-accept bound holds for data distributed as the modelled likelihood, averaged over
  the alternative's prior (`tests/evidence/test_evidence_bound_real.py` checks every built
  alternative, `ideal` and `other:<id>` included, with the real families). It is not a per-device
  bound: per fixed device drawn from `population` the mean Bayes factor ranged from 0.79 to 1.34
  (audit, 500 repeats each, 8 devices; no exceedance of 10 dB). The headline far-bound table
  covers only A1 against `public` and A2 against `population`.
* The model-error likelihood is a beta-binomial with rho = s^2 / (p (1 - p)) capped at 0.5 and p
  clipped to 1e-6. It cannot represent additive model error near p = 0 or 1. With additive error
  of sd disc (the generator used before contract change 16), P(k >= 1 | n = 64, p = 0) was 0.06
  while the likelihood gives 5e-6, and identity_db['ideal'] exceeded 30 dB 6 to 30 times more
  often than the bound. If real model error is additive, the bound does not hold for the `ideal`
  alternative. In those runs `public` bounded min_db, so no verdict-level false accept was seen.
* The goodness-of-fit p-value has a heavier lower tail than nominal. Honest draws at model level
  (16 to 128 shots, three configurations, 13,200 draws): 6 below 1e-4 with the Pearson III null
  (contract change 17), 13 with the earlier two-moment approximation, 1.3 expected. On a true
  simulated honest device (before the change) 5 of 7,200 trials fell below 1e-4. Each such run
  turns ACCEPT into INCONCLUSIVE. Not measured at production size (256 shots, 2 x 6: 0/200).
* The goodness-of-fit test is one-sided: answers with less spread than shot noise (expected counts)
  pass it. The red-team attackers used this.
* Where the claimed stamp switches the enrolled hypothesis (sharp or reset), the responder chooses
  after seeing its data; the bound is then 2 x 10^(-accept_db/10). Measured best-of-two mean Bayes
  factor: 1.20 against `public`, 1.27 against `population`.

* `Challenge.expected_db` is too high after a recalibration, also when the new public calibration
  is passed (measured 45.0 and 34.4 dB expected, against 20.7 and 22.3 dB obtained). Such
  challenges are not flagged stale and end INCONCLUSIVE. The stale flag is therefore a hint for
  re-enrollment that can be missing; it never turns a result into ACCEPT.
* Statistics of one probe computed from the same shots are treated as independent binomials. For
  readout they are disjoint multinomial cells, so the neglected covariance is second order in the
  cell probabilities.
* Quadrature issues other than a coarse grid do not stop an ACCEPT. A transcript whose grids are
  coarser than `SAFE_STEP_SIGMAS` is refused. A joint integral without a proper mode, or shared
  weak parameters treated per statistic, is written into the certificate's limitations and the
  verdict stands. These issues are reported for the enrolled hypothesis and for alternatives
  within `ISSUE_MARGIN_DB` (100 dB, a chosen constant) of `min_db` only. Blocking ACCEPT on them
  (`evidence.decide(..., quadrature_ok=False)`) was tried: 1 of 8 honest default attestations (2
  of 6 in the protocol test fixture) carried the issue "an integral over the joint weak parameters
  of 'enrolled' reached no proper mode" at about 155 dB and became INCONCLUSIVE, so it was not
  adopted. The adversary harness and `experiments.probe_score` follow the protocol: a coarse grid
  is refused (harness) or never counted as accepted (probe score).
* A certificate has no machine-readable field for quadrature issues; they are text in
  `limitations`. A field in `types.Evidence` would change the canonical bytes of every
  certificate body.
* `evidence.build_hypotheses` skips only an entry of `others` with the same enrollment id. Another
  enrollment of the same device passed as `others` becomes an alternative nearly identical to
  `enrolled` and keeps `min_db` near 0. `Verifier.others_for` filters by backend name; other callers
  must do the same.
* The forward model assumes one `sx` duration per device; qubits with a different duration (qubit
  115 of fake_torino) are modelled less accurately (amplify up to 5e-3 in the mismatch test).
* Ramsey `tau` is on a 16 dt grid; readout reports at most 2 double-flip statistics per spec.

## Protocol state and registry

* Stored challenges, exposure counters, simulated job records (`<home>/work/jobs`) and stored
  transcripts (`<home>/work/transcripts`) are not signed. Someone who can write to the qattest
  home can alter them; fingerprints, certificates and the attempt log are the signed or chained
  parts. An evaluation run (`--answer-with`) is also recorded in the attempt log with its
  transcript hash: `verify_result` refuses supplied counts for such a challenge and refuses a
  stored transcript that differs from the logged one. A stored transcript of an ordinary
  simulated job has no logged hash and can be replaced unnoticed.
* `Verifier.check_certificate` does not check that the certificate's `issued_at` lies between the
  challenge's `issued_at` and `expires_at`, or that `enrollment_age_s >= 0`. `Registry.mark_used`
  refuses a `now` more than 5 minutes before the challenge's `issued_at` (Python API; the CLI and
  MCP use the wall clock).
* `canonical_bytes` is not injective across types: a string `"f:1.5"` encodes like the float 1.5,
  and `"b:<hex>"` like those bytes. Two transcripts whose free-form `job_metadata` differ only in
  that way share `transcript_sha256`, and `certificate.verify_certificate` reports the hash check
  as passed for either; only `Verifier.check_certificate` with recomputation tells them apart.
  Fixing it changes the canonical bytes of every signed object (schema bump); not done.
* Certificates, transcripts and fingerprints read from files are validated in pydantic's lax
  mode: numeric fields written as JSON strings are coerced, so a rewritten file still verifies.
  Authenticity refers to the parsed values, not to the file bytes (`certificate_sha256` of the file
  is malleable; the verdict is not).
* Simulated device names (`sim:<fake>#<seed>`) and `job_metadata.job.state_id` in simulated
  transcripts and certificates contain the hidden seed, from which the hidden parameters follow.
* Challenge expiry is checked at `verify` time, not at the time the job ran. An IBM job that
  stays queued past the 24-hour TTL cannot be verified, and its QPU time is lost.
* The attempt log is hash-chained, but truncation of its tail is detected only against a saved
  `Registry.log_head()`.
* `Verifier.submit` can be called more than once for an unused challenge, so the same probes can
  run several times while the exposure counters are raised once, at verification. The registry does
  not record submissions. The MCP server keeps one job record per challenge and refuses a second
  submission.
* If the attempt log cannot be written after a provider accepted a job, `Verifier.submit` raises
  `SubmittedNotLogged` with the job handle. The MCP server records the job before passing the
  error on; other callers have to keep the handle themselves.
* A failure of the attempt log during `verify`, after the challenge was marked used, raises the
  log's exception; no certificate is returned and the challenge stays consumed.
* A non-finite `now` is rejected with ValueError before anything is consumed.
* Simulated job ids (`sim-000001`, ...) are unique only within one `SimProvider` instance and are
  deterministic per provider, because the enrollment id is derived from them. The MCP server stores
  job records per challenge; `job_status(job_id=...)` refuses an id that matches several records.

## Simulated device (`qattest.sim`)

* `sim:` devices with lam > 0 reject circuits whose measured or jointly idle coupled qubits form
  a block of more than 10 qubits. `stock:`, `ideal:` and lam = 0 devices only limit gate-connected
  blocks.
* lam = 0 agrees with the full-width Aer `NoiseModel.from_backend` reference to about 1e-8 on
  arbitrary circuits and 1e-15 on the fixed test circuits. The residue is attributed to Aer's
  execution of `QuantumError`s with many terms.
* `advance(0)` without recalibration does nothing. Any advance with seconds > 0 redraws the
  reporting noise of the public calibration under an unchanged stamp.
* `misspec` devices cost about 8 times more per new circuit.
* `canonical.circuit_hash` does not distinguish custom or unitary gates that share a name and
  printed parameters; only the simulator's cache compensates.
* Delay slices are 200 ns, relaxation before the ZZ phase in every slice. This order is the source
  of the largest forward-model error (Ramsey with an excited neighbour, up to 1.7e-3 against the
  continuous-time kernel). Symmetric slices (half relaxation, phase, half relaxation) were tried in
  the integration pass: the model then agreed with the truth device to 8.4e-5 (ramsey), 7.8e-5
  (amplify) and 6.5e-5 (readout) on fake_torino seed 7, and the sim and model tests passed. The
  change was not kept, because it alters every seeded simulation result and
  `tests/adversary/test_adversary_headline.py::test_quick_profile_honest_device_and_controls`
  then fails: one of its two honest answers scores 13.7 dB (INCONCLUSIVE) where both were
  accepted. At that challenge size (2 circuits x 6 patches x 256 shots) 11 of 72 honest answers on
  three devices stayed below 30 dB with symmetric slices, and 5 of 24 at 128 shots with the
  current order, so the test's expectation depends on the seed. Adopting symmetric slices needs
  a decision on that test.
* The adversary harness writes a scenario's `lam` into the device name with full float precision
  (`sim.hidden.format_float`, the spelling of the provider's canonical name).
* The verifier's drift prior (`drift.py`: intrinsic 0.02 / 30 d, calibration 0.2 / 12 h), its
  stability grouping and its population fallback (`model.params.default_population`) equal the
  simulator's generating values (`sim/hidden.py`). Both are copied from the PROTOCOL.md presets,
  not imported. No scenario perturbs the simulator's drift rates or presets (the `misspec`
  scenario does not), so the drift results are the well-specified case.

## Adversary harness and isolation

* In-process attackers (the reference attackers A0 to A8, and any in-process `AttackerSpec`) get
  `ctx.oracle = MeteredOracle`, which holds the hidden-truth device as `_device`. They do not use
  it by convention; only module attackers run by `score_attacker_module` are isolated (separate
  process, proxy oracle).
* `qattest redteam score --engine builtin` runs the module in the scoring process. Its public
  calibration now carries only the fake backend name, but the attacker can still reach the
  provider (oracle closure, `sys.argv`, interpreter objects); the report says `isolated: false`.
  `--engine auto` no longer falls back to it.
* `tests/test_firewall.py` scans the 8 verifier packages named in PROTOCOL.md for static imports
  of `qattest.sim`. It does not scan the other verifier-path modules (certificate, registry, cost,
  topology, program, canonical, types, timing, keys, drbg, interfaces, providers.base,
  providers.ibm), does not detect string-based dynamic imports, and does not cover a verifier
  calling non-protocol methods of the provider object it is handed. The audit found none of these
  in use.

## IBM provider (`qattest.providers.ibm`)

* Tested only in local mode (`SamplerV2(mode=FakeTorino())`) and with stubbed jobs. Nothing has
  been submitted to the IBM service.
* Decoding of a job's stored inputs follows the client source of qiskit-ibm-runtime 0.52.1 and is
  unverified against a live service. When the circuits of a foreign job cannot be read or fail
  `validate_readout`, `result` raises `ResultUnavailable`; `Verifier.fetch_transcript` reports it
  as `ProtocolError`, enrollment as `EnrollmentError`.
* Delays are not checked against `pulse_alignment` on backends where it is not 1 (16 dt on
  Eagle-class backends). `program.assemble` does not align delays. If the service rejects unaligned
  delays, the alignment has to be added there and `validate_isa` can then enforce it. On the three
  fake backends every generated delay already meets the constraints (fake_sherbrooke: 8,598
  enrollment delays, none misaligned, minimum 256 dt), because the gate durations happen to fit,
  not by construction. Padding uses the median sx duration; fake_torino has one qubit with
  sx = 16 dt against the median 8 dt.
* The per-job circuit limit (300) is a qattest choice; `configuration.max_experiments` is not an
  accurate backend limit in qiskit-ibm-runtime 0.52.1. A service rejection for size is not
  distinguished from other submission errors.
* `max_qpu_seconds` is compared with the summed estimate of all jobs of an enrollment before the
  first one is sent (`IBMProvider.precheck_jobs`). `sampler.options.max_execution_time` is not
  set, so the service enforces no limit, and the jobs of one enrollment are not run in a `Batch`.
* Recalibration during enrollment: if the calibration stamp changed between submission and the
  fit, the fit goes ahead only when the provider reports a finish time (`metrics.timestamps.
  finished`) for every job and all of them precede the new stamp. Two recalibrations in that
  interval are not detected (the jobs may have run under the intermediate one). The run window is
  not stored in the fingerprint.
* A hardware enrollment fitted in a later process passes the circuit hashes recorded at
  submission to `result`, but not the register names; if the job inputs cannot be decoded, `joint`
  follows the register order of the result payload. A decode failure keeps the pending enrollment
  for another try instead of dropping it.
* In local mode with `seed_simulator`, identical circuits in one job get identical shot samples
  (simulated runs and tests only).
* qiskit-ibm-runtime 0.52.1 has a server-side dry run (`SamplerV2.run(..., dry_run=True)`) that
  could check acceptance and usage before QPU time is spent; qattest does not use it.
* `DEFAULT_OVERHEAD_S` (2.0 s per job) in the cost estimate is a placeholder, not a measurement.
* `job_metadata` has no `tags_reported` entry; `job.tags` is not read. An earlier note said it
  returns the account's instance identifier; the 0.52.1 client source does not show that (service
  jobs return the tags sent or stored, local jobs have no `tags`). Unchecked on the live service.
* The dependency is pinned to `qiskit-ibm-runtime>=0.52.1,<0.53`, the version the provider was
  written against.
* `shots` and the number of circuits must be integers in `cost.estimate_cost`,
  `estimate_cost_for_circuits`, `IBMProvider.submit` and `IBMProvider.estimate` (TypeError for
  floats, strings and bool). The MCP tools validate `shots` before calling.
* `validate_readout` requires that the classical registers, in the order added, list the clbits in
  clbit order. Circuits whose registers are built from explicit bit lists in another order are
  refused.
* Job metadata stored in a transcript is reduced to plain JSON: numpy scalars become numbers,
  values of other types are stored as their `str`, and metadata holding NaN is left out.

## MCP server and CLI

* The first `uv run qattest-mcp` (the command in `.mcp.json`) writes `uv.lock` (about 950 kB) into
  the repository root and reinstalls the editable package. `uv.lock` is in `.gitignore`.
* `Registry.home_pubkey`, `load_fingerprint`, `save_fingerprint` and `list_fingerprints(backend)`
  raise `RegistryError` when the home key file exists but cannot be used; `Registry.read_log`
  raises `IntegrityError` on a corrupt line. The tools report both as tool errors.
* The notes of an attacker module run by the adversary suite are untrusted. The harness stores its
  own figures under `prepare_oracle_shots`, `isolation` and `notes_error`, and the module's report
  under `module_notes`. Neither the CLI nor the server displays `module_notes`.
* `confirm` of `enroll_device` and `submit_challenge` is a strict boolean in the MCP tools:
  "yes", 1 or "on" are refused instead of being coerced to True.
* No MCP tool takes a token or runs code supplied by the caller. Credentials are read by
  qiskit-ibm-runtime from its saved account or from `QISKIT_IBM_TOKEN` / `QISKIT_IBM_INSTANCE`.
