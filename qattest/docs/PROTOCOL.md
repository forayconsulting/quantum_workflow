# qattest protocol specification

This is the build contract. Code contracts live in `src/qattest/{types,interfaces,program,canonical,drbg,timing}.py`
and are frozen: do not change them without recording the change in "Contract changes" at the bottom.

## 1. Idea

Enrollment measures per-qubit and per-pair parameters of a device that are not in its public calibration.
An attestation derives probe circuits from a fresh nonce, runs them (optionally bound to a user payload),
and computes the Bayes factor of the responses under the enrolled fingerprint against alternatives.

## 2. Parameters (names via `types.pname`)

| name | meaning | unit | class | public? |
|---|---|---|---|---|
| `zz:a-b` | ZZ rate: phase rate on \|11> of coupled pair | rad/s | intrinsic | no |
| `delta:q` | idle detuning (frame error) | rad/s | calibration_epoch | no |
| `eps:q` | `sx` over-rotation; `x` over-rotates by 2*eps | rad | calibration_epoch | no |
| `roc:a-b` | correlated readout: probability that both bits of a coupled pair flip together | prob | intrinsic | no |
| `t1:q`, `t2:q` | relaxation, dephasing | s | fluctuating | yes |
| `e0:q` | P(read 1 \| prepared 0) | prob | fluctuating | yes |
| `e1:q` | P(read 0 \| prepared 1) | prob | fluctuating | yes |
| `sxerr:q` | reported sx gate error | prob | fluctuating | yes |

## 3. Simulated "hidden-truth" device (the stand-in for hardware; `src/qattest/sim/`)

Definition of the physics, which both the truth side and the forward model follow:

* Base noise: `NoiseModel.from_backend(fake_backend, readout_error=False)` from the public snapshot
  (thermal relaxation on gates and delays, depolarising gate error). Verified: relaxation IS applied to
  `Delay` (Ramsey contrast follows exp(-tau/T2)); labelled `UnitaryGate`s receive no noise.
* Hidden idle physics acts **during `Delay` instructions only**: for a delay of length D seconds,
  each qubit gets `rz(delta_q * D)`, and each coupled pair that is simultaneously idle for the overlapping
  time D gets the diagonal phase `exp(i * zz_ab * D)` on |11> (a `cp`). Long delays are sliced (<= 200 ns
  slices) so relaxation and ZZ interleave. A neighbour in |0> the whole time contributes nothing.
* Hidden gate physics: after every `sx` on q an extra `rx(eps_q)`; after every `x` an extra `rx(2*eps_q)`.
* Readout: independent asymmetric flips with the device's TRUE e0/e1 (= public value x lognormal(sigma 0.15),
  seeded), then for each coupled pair (a<b) in ascending order, with probability `roc:a-b` both bits flip.
* `misspec=True` adds physics the verifier does not model: idle physics also during gates, `x` over-rotation
  independent of `sx`, per-shot quasi-static detuning jitter (sigma 2 kHz * 2pi), state-dependent readout crosstalk.
* `lam` scales all hidden parameters (zz, delta, eps, roc, and the e0/e1 perturbation). `lam=0` must make the
  device statistically identical to the stock fake backend simulated with its public noise model.
* Presets (placeholders until real statistics exist), drawn from a seeded RNG keyed by (backend, seed):
  `zz/2pi` lognormal median 8 kHz, sigma 0.6 (cz devices) or median 50 kHz (ecr devices); `delta/2pi` normal
  sigma 15 kHz; `eps` normal sigma 0.01 rad; `roc` lognormal median 0.003, sigma 0.5.
* Drift: `advance(seconds, recalibrate=False)`: Ornstein-Uhlenbeck per parameter, stationary relative sigma
  and correlation time per class: intrinsic (2%, 30 d), calibration_epoch (20%, 12 h), public T1/T2 (15%, 6 h),
  readout (10%, 12 h). `recalibrate=True` redraws delta and eps and changes `PublicCalibration.stamp`.
  The public calibration returned after drift reflects drifted public values with realistic reporting noise.
* Performance (measured): simulating a 133-qubit circuit object costs ~2.4 s of pure overhead per circuit.
  The compiler MUST remap each connected component of active qubits to a compact circuit (<= 10 qubits) with
  a compact noise description, compute exact probabilities once (`save_probabilities`, density matrix), cache by
  (device state id, circuit hash), and sample shots with numpy. `save_probabilities([q0,q1,..])` is
  little-endian in list order (verified).
* API: `HiddenTruthDevice(backend_name, seed, lam=1.0, misspec=False)` with `.public_calibration()`,
  `.run(circuits, shots, rng) -> list[CircuitResult]` (fills `registers` and `joint`), `.exact(circuit)`,
  `.advance(...)`, `.truth() -> dict[str,float]` (tests and evaluation harness only), `.state_id`.
  `providers/sim.py`: `SimProvider` implementing `DeviceProvider`; device names `sim:<fake_backend>#<seed>`
  with optional `?lam=..&misspec=1`; also `stock:<fake_backend>` = public-noise-only simulator (attacker A1)
  and `ideal:<fake_backend>` (attacker A0).

**Firewall:** `qattest.model`, `qattest.probes`, `qattest.evidence`, `qattest.enroll`, `qattest.challenge`,
`qattest.protocol`, `qattest.binding`, `qattest.drift` must never import `qattest.sim` or `qattest.providers.sim`.
The verifier only ever sees a `DeviceProvider`.

## 4. Patches and probes

A patch is a target qubit t plus its coupled neighbours. Qubits with public readout error > 0.08, missing
T1/T2, or T2 < 20 us are excluded. Patches in one circuit must be disjoint and no qubit of one patch may be
coupled to a qubit of another (so hidden ZZ never links patches). All probes use `program.PatchProgram`.

1. **`ramsey`** (strong: `delta:t`, optionally `zz:t-j`). Optional `x` on one neighbour j; `sx` on t; delay tau
   on the whole patch; `rz(phi)`; `sx`; measure patch. Settings: `tau_dt`, `phi`, `excite` (j or null).
   With gamma = 1/T1_j, z = zz, K = exp(-(gamma - i z) tau) + gamma (1 - exp(-(gamma - i z) tau)) / (gamma - i z)
   (K = 1 if no neighbour excited): P(t=1) = 1/2 [1 + exp(-tau/T2_t) Re(exp(i (phi + delta tau)) K)], before
   gate-noise and readout corrections, which the model must include. Sign conventions must be checked
   against the truth device, not assumed. Challenge ranges: tau in [0.5, 20] us on the dt grid, phi in
   2*pi/16 steps.
2. **`amplify`** (strong: `eps:t`). `sx` applied 2n+1 times, n in 2..10. P1 = 1/2 + 1/2 (-1)^n D_n sin((2n+1) eps)
   with D_n from public gate error and T1/T2.
3. **`readout`** (strong: `roc` of pairs in the patch; weak: e0/e1). Prepare a nonce-chosen bit pattern with
   `x` gates, measure. Statistics: per-qubit flip counts, per coupled-pair double-flip counts.
4. Further families may be registered through `probes/registry.py` (`register(family)`, `get(name)`, `all()`).

Statistic = binomial (k, n) with predicted probability p(params). `predict` must broadcast over numpy arrays.
Target accuracy: forward model within 2e-3 (absolute probability) of the truth device's exact probabilities
with `misspec=False`. Report the achieved accuracy per family; residual model error is absorbed by the
per-family `discrepancy` sigma calibrated at enrollment.

## 5. Enrollment (`enroll.py`)

Per patch: ramsey on a non-uniform tau grid (8 values) x 2 phases x (no neighbour + each neighbour);
amplify at 5 values of n; 4 readout patterns. Profiles: `quick` (about 12 patches), `standard` (all
non-conflicting patches by colour class). Fit by periodogram initialisation + `scipy.optimize.least_squares`,
covariance (J^T W J)^-1. Population (mean, var) per kind by empirical Bayes across patches. A held-out
self-attestation in the same session sets `discrepancy[family]` so standardised residuals have unit variance,
and sets `attestability_db`. Also stores the device's measured e0/e1/t1/t2 as fluctuating-class estimates.

## 6. Challenge (`challenge.py`)

nonce = SHA256(os.urandom(32) || external_entropy || backend || enrollment_id || issued_at). All choices
come from `Drbg(nonce, label)`: which patches, which family per patch per circuit, probe settings, circuit
order. Default profile: 4 probe circuits x up to 10 patches x 512 shots. Pre-compute `expected_db` (expected
identity evidence at the current enrollment age, by simulation from the fingerprint) and set `stale` if it
cannot reach the accept threshold. Challenges are single-use (registry) and expire.

## 7. Evidence and decision (`evidence.py`, `drift.py`)

A hypothesis is a prior (mean, var) over every parameter a statistic depends on:

* `enrolled`: fingerprint estimates, variance = estimate var + drift var(age, class).
* `public`: hidden parameters exactly 0; public parameters at the claimed public calibration with staleness var.
* `ideal`: no noise at all (point hypothesis).
* `population`: hidden parameters ~ fingerprint.population (a random device of the same family).
* `other:<id>`: every other enrolled fingerprint of the same backend family.

Marginal likelihood per target group by deterministic grid quadrature over strong parameters. The grid of
each parameter covers its prior range (+-6 sigma, clipped to the parameter's bounds) and its resolution is
chosen from the Fisher information of the probes that depend on it (capped by `QuadConfig`), so a broad
prior gets as many points as the data can resolve, not a fixed number. Each statistic is beta-binomial:
binomial sampling with over-dispersion from `discrepancy[family]` and from weak parameters that enter
one statistic only (linearised). Weak parameters shared strongly between statistics are integrated jointly
by a Laplace step per grid cell (or per mode box of the grid for large groups).
Never Monte Carlo: an undersampled broad alternative inflates the Bayes factor and breaks the bound.
`identity_db[alt] = 10 log10 P(data|enrolled)/P(data|alt)`; `min_db` = minimum over alternatives.
The approximations and what they do to the bound are listed in the docstring of `evidence.py`.

Decision (`evidence.decide`): ACCEPT if min_db is finite and >= 30 and gof_pvalue >= 1e-4; REJECT if
min_db <= -20, whatever gof_pvalue is; else INCONCLUSIVE; STALE if the challenge was flagged stale and the
result is not ACCEPT. A min_db that is NaN or +infinity is never ACCEPT. `decide(..., quadrature_ok=False)`
turns ACCEPT into INCONCLUSIVE and keeps REJECT. Quadrature issues in the protocol: a transcript whose
grids are coarser than `SAFE_STEP_SIGMAS` Cramer-Rao sd is refused (no certificate); a joint integral
without a proper mode, or strongly shared weak parameters that had to be treated per statistic, is stated
in the certificate's limitations and does not change the verdict (see "Contract changes"). False accepts
against a modelled alternative are bounded by 10^(-accept_db/10) (Markov on the Bayes factor) for data
distributed exactly as that alternative's likelihood (beta-binomial model error included), averaged over
the alternative's prior; it is not a bound for one fixed device. Where the claimed stamp can switch the
enrolled hypothesis between the sharp and the reset one (item 12), the responder picks the better of two
after seeing its data, and the bound is 2 x 10^(-accept_db/10).

Drift variance per class: Var[theta(t) - theta(0)] = 2 sigma_c^2 (1 - exp(-age/tau_c)), sigma_c relative to
the population sd; defaults intrinsic (0.02, 30 d), calibration_epoch (0.2, 12 h), fluctuating (0.15, 6 h).
A changed calibration stamp resets calibration_epoch parameters to the population prior.

## 8. Binding (`binding.py`)

Payload circuits are user circuits already transpiled to the backend (physical qubits, native basis).

* L0 `job`: probe circuits interleaved with payload circuits in nonce order in one job.
* L1 `circuit`: probe patches on spectator qubits (not coupled to any payload qubit) inside every payload
  circuit, aligned to end with the payload's final measurement, measured into register `att`.
* L2 `correlated`: a spectator s coupled to a payload qubit p runs a ramsey window (tau_b <= 1 us by default)
  after p's last gate and before measurement. ZZ commutes with p's Z measurement, so the ZZ interaction
  itself does not change the payload distribution. Two other effects do: p relaxes while it idles over the
  window (about tau_b/T1 per excited qubit; 7.7 % at tau_b = 4 us on a qubit with T1 = 50 us), and
  measuring s next to p flips p's bit together with s's with probability `roc:s-p` (measured total
  variation 3.3e-3 for a payload in |0> with roc = 0.0034). `binding_db` is the Bayes factor of
  P(s | p's measured bit) with phase shift zz*tau_b against the "p idle in |0>" model (see "Contract
  changes" for the exact definition). At the defaults (tau_b = 1 us, 512 shots) binding_db is typically
  near or below 10 dB (measured: 10.8 dB with verdict ACCEPT), which does not establish the correlation;
  the certificate then says so in its limitations. Limits: an attacker who resamples s conditional on
  forged p bits passes; reported, not hidden.

## 9. Trust (`keys.py`, `registry.py`, `certificate.py`)

`QATTEST_HOME` (default `~/.qattest`, overridable by env var and by constructor argument): Ed25519 verifier key
(file mode 0600 set at creation, never chmod-after-write), signed fingerprints, issued challenges (single use),
append-only hash-chained attempt log. Signatures are over `canonical_bytes(body)`. `verify_certificate` checks
the signature, optionally a trusted public key, and optionally recomputes evidence from transcript + fingerprint.

## 10. Verified API facts (qiskit 2.6.2, aer 0.18.4, qiskit-ibm-runtime 0.52.1, mcp 2.3.0, Python 3.13)

* FakeTorino target ops: sx, x, rz, cz, delay, measure, id, reset (+control flow). dt = 4 ns, sx = 8 dt,
  cz = 17 dt, measure = 390 dt. Qubit 0 has readout error 0.167 (bad qubits exist; filter them).
  These numbers are per backend. Measured 2026-11-29: sx is 6, 9 and 8 dt and measure is 415, 671 and 545 dt
  on ibm_fez, ibm_marrakesh and ibm_kingston. `timing_from_target` reads them correctly.
* `backend.properties().qubit_property(q)` has T1, T2, readout_error, prob_meas0_prep1, prob_meas1_prep0.
* `SamplerV2(mode=FakeTorino())` runs locally; `result[i].data.<creg>.get_counts()` and `result[i].join_data()`.
  This holds for compacted circuits only. A full-width 156-qubit probe circuit fails with "a circuit requires
  more memory than max_memory_mb". Aer's matrix product state method runs it.
* `properties().t1(q)` and `.t2(q)` raise `BackendPropertyError` for a qubit with no published value
  (ibm_fez 72, ibm_marrakesh 82, 94 and 130, ibm_kingston 146 on 2026-11-29). The IBM provider leaves such
  values out, and `topology.is_usable` then excludes the qubit.
* Sampler options: `default_shots`, `dynamical_decoupling.enable`, `twirling.enable_gates`,
  `twirling.enable_measure`, `execution.rep_delay`, `environment.job_tags`.
* Credentials: `QiskitRuntimeService()` reads the saved account or `QISKIT_IBM_TOKEN` / `QISKIT_IBM_INSTANCE`.
* MCP: `from mcp.server.mcpserver import MCPServer` (FastMCP no longer exists); `server = MCPServer(name=...)`,
  `@server.tool(...)`, `server.run("stdio")`; sync tools run in a worker thread. Test client:
  `from mcp import Client, StdioServerParameters`. Read the installed package to confirm exact signatures.

## Contract changes

Deviations of the implementation from the sections above and from the frozen code contracts.

Frozen code contracts:

1. `types.Evidence` is unchanged. A field `quadrature_ok` was requested and not added: it changes the
   canonical bytes of every certificate body (`tests/trust/test_trust_canonical.py::test_evidence_golden`),
   and blocking ACCEPT on it would turn honest attestations INCONCLUSIVE (see item 14). Quadrature issues
   are stated in `CertificateBody.limitations` instead.
2. `interfaces.ProbeFamily.weak_params` (comment "public-kind params used"): the built-in families also
   return hidden nuisance parameters there (the `roc` of the target's pairs, `eps`), after the public-kind
   ones, and `evidence.py` handles them. The comment in `interfaces.py` is unchanged.
3. `interfaces.DeviceProvider.submit` has no `confirm`. `IBMProvider.submit` requires `confirm=True`;
   `SimProvider.submit` accepts and ignores it. Callers pass `confirm` only to a `submit` that takes it.
4. `program.assemble` does not align delays to a backend's `pulse_alignment`.
5. `canonical.circuit_hash` does not distinguish custom or unitary gates that share a name and printed
   parameters. Only the simulator's result cache compensates (it keys on the gate matrices as well).
6. Lint and type-check edits without change of behaviour in `types.py`, `interfaces.py`, `program.py`,
   `canonical.py`, `drbg.py`, `timing.py`: `X | None` instead of `Optional[X]`, imports from
   `collections.abc`, `round(x)` instead of `int(round(x))`, one merged condition in `program.assemble`,
   one variable annotation in `canonical.circuit_hash`.

Section 3:

7. Within a delay slice the truth device applies relaxation first and the ZZ phase after it. The
   forward model uses the continuous-time kernel K of section 4.1, so a Ramsey probe with an excited
   neighbour differs from the truth device by up to 1.7e-3 (inside the 2e-3 target).

Section 4:

8. Ramsey `tau` is on a 16 dt grid, not the dt grid of section 4.1.
9. Readout statistics (section 4.3) are exclusive flip patterns, not marginal flip counts: `flip:q`
   counts shots in which q is the only flipped qubit of the patch, `dflip:t-j` shots in which exactly t
   and j are flipped. The statistics of one probe are therefore disjoint cells of one multinomial.
   Fingerprints enrolled with marginal statistics must be re-enrolled (`discrepancy["readout"]` was
   calibrated on the old statistics); expected readout evidence is 10 to 18 % lower in dB than before.
10. A readout spec reports at most 2 double-flip statistics.
11. Patches are selected again for every circuit of a challenge.

Section 7:

12. The enrolled hypothesis and the primary alternatives are built from the public snapshot signed into
    the fingerprint, not from the claimed calibration. A claimed calibration that differs adds the
    `public`, `population` and `other` alternatives a second time; the smaller evidence of each pair is
    reported. The claim's stamp decides the calibration-epoch reset (`protocol.attestation_hypotheses`).
13. The quadrature and the decision rule are as now written in section 7 (grid resolution from Fisher
    information, joint Laplace step for shared weak parameters, beta-binomial likelihood; REJECT
    independent of gof_pvalue; a non-finite min_db is never ACCEPT). The earlier text
    described linearisation only and "about 200 points" for broad priors.
14. `protocol.assess` does not call `decide` with `quadrature_ok=not issues`. Measured on honest default
    attestations of a quick fake_torino enrollment, 1 of 8 (2 of 6 in the protocol test fixture) had the
    issue "an integral over the joint weak parameters of 'enrolled' reached no proper mode" at min_db near
    155 dB; with the switch those would be INCONCLUSIVE. Coarse grids are refused as before; the other
    issues are written into the certificate's limitations.

Section 8:

15. `binding_db` is the minimum of two Bayes factors (bound against "p idle in |0>" and bound against
    "s independent of p"), each summed over the pairs. It does not enter the verdict.

Section 7 (audit, after the headline run):

16. `evidence.simulate_statistics` (used for `expected_db`, stale flags, `attestability_db` and the
    false-accept tests) draws model error from the same beta-binomial the likelihood uses (rho =
    min(disc^2 / (p (1 - p)), 0.5), p clipped to [1e-6, 1 - 1e-6]). It used to add Gaussian error
    p + N(0, disc^2), which near p = 0 gives k >= 1 far more often than the rho-capped beta-binomial
    allows; identity_db['ideal'] then exceeded 30 dB 6 to 30 times more often than the bound
    (`tests/evidence/test_evidence_bound_real.py`). The likelihood is unchanged. Real model error of
    additive form near p = 0 or 1 is not represented by it (KNOWN_LIMITS.md, Evidence).
17. The null distribution of the goodness-of-fit statistic is a Pearson type III (shifted gamma)
    matching mean, variance and third cumulant of the sum of squared residuals (third cumulants from
    the exact predictive pmf), instead of the Satterthwaite scaled chi-square, which matched two
    moments and had a heavy lower tail at small counts. `evidence.GOF_THIRD_MOMENT = False` restores
    the old p-value. Measured honest block rate (gof < 1e-4) at model level, 13,200 draws in three
    configurations (16 to 128 shots): 6 with Pearson III, 13 with Satterthwaite, 1.3 nominal.

## Contract changes from real hardware (2026-11-29)

Made on branch `spe/real-hardware`. Evidence and open items are in `docs/HARDWARE_FINDINGS.md`.

1. **Challenge profile `paired` (section 6).** For every eligible conflict-free patch: one Ramsey delay
   of at least 8 microseconds, one neighbour j and one base phase. Four specs: phases phi and phi + pi/2
   without a neighbour excited, and the same two with j excited. `n_circuits` must be a multiple of 4 and
   `max_patches` is ignored. The phase difference between the two pairs is zz times the delay whatever the
   detuning is. `FAMILY_WEIGHTS` has a `paired` entry so that `Verifier.create_challenge` accepts it.
2. **Enrollment profile `wide` (section 5).** One greedy conflict-free patch set.
3. **The enrolled hypothesis is a mixture for real devices (section 7).** `assess(robust=None)` uses
   `reset_mixture_evidence` when the fingerprint's provider is not "simulated". Groups of probes that
   share no hidden parameter are evaluated separately. With prior 0.5 (0.9 when the stamp changed) the
   whole device was recalibrated and every group's calibration-epoch parameters follow the population
   prior. Otherwise each group keeps its enrolled values, or has jumped with prior 0.1. In every
   hypothesis, the alternatives included, a group follows a flat distribution over its counts with prior
   0.05. Goodness of fit is computed over the groups that are not junk, under the more probable account
   of each, and fails when more than 20 percent of the groups are junk. A changed stamp no longer forces
   a reset by itself. `Assessment` gains `recalibration_inferred`, `groups`, `groups_reset`, `groups_junk`.
4. **Discrepancy from a self-attestation (section 5).** `Verifier.apply_self_attestation` raises
   `discrepancy[family]` to the value that brings the median squared residual of one honest answer to the
   chi-square median. Targets whose median squared residual is over 25 variances are left out.
   `Verifier.self_calibrated(enrollment_id)` reads the log for that step. The MCP results carry it as
   `EnrollResult.needs_calibration`, `EnrollmentSummary.needs_calibration` and
   `ChallengeResult.calibration_pending`, all false for simulated enrollments.
   The step raises `ProtocolError` unless it is the first for the enrollment, the challenge is unused and
   unexpired, the enrollment is at most `SELF_ATTESTATION_MAX_AGE_S` (1800 s) old, no certificate exists
   for the enrollment, and the claimed calibration stamp equals the enrollment's.
   **Alternative `unmodelled` (robust mode only).** `identity_db["unmodelled"]` compares the enrolled
   mixture with "every probe group is flat over its counts". It is minus 13 decibans per group that the
   mixture has to call junk, so an answer of zeros or noise is rejected. The junk allowance of the fit
   test is max(1, 20 percent of the groups).
5. **The MCP tool `create_challenge` has a `profile` argument** with default `auto`: `paired` without a
   payload, `default` with one. Its result has `profile` and `recalibrated_since_enrollment`.

Measured facts that contradict the text above and are not yet changed in code: calibration stamps change
every 1 to 3 hours and are published late (section 7 assumes a 12 hour correlation time), `roc` is not
measurable (section 2), the readout probes give evidence against `population` that is not identity
(section 4), and the section 3 presets are far from hardware.
