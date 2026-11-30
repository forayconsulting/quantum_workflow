# Probe-family candidates from the tournament

Five agents each wrote one `ProbeFamily` module. An independent judge scored each on simulated
devices the author had not seen (`sim:fake_torino#101`, `#102`, `sim:fake_fez#103`), on a
misspecified device (`#104?misspec=1`) and on the null control (`#105?lam=0`). Only round 1 was
scored; later rounds did not run.

The figures below are unrecorded: the judge's output and the exact commands that produced them
are not in the repository, so they cannot be reproduced from it. `qattest probe score` reports a
different quantity (`expected_db_vs_public_per_probe`).

| Candidate | File | Evidence against "another chip of the same family" | Notes |
|---|---|---|---|
| patchwide | `src/qattest/probes/patchwide.py` | 243 dB per 1000 circuit-shots (built-in ramsey, same procedure: 107) | Adopted as an optional family |
| rxtalk | `readout_xtalk.py` | 12.5 (judge's unit, see below) | Not adopted |
| echo_contrast | `echo_contrast.py` | 11.7 | Not adopted |
| cz_train | `cz_train.py` | 10.5 | Model error 4e-2 on the misspecified device |
| simul | `simultaneous.py` | 9.2 | Model error 3e-2 on the misspecified device |

The judges did not all use the same unit. The patchwide figure is per 1000 circuit-shots, where
one circuit carries a probe on every selected patch. The other four figures appear to be per 1000
probe-shots; on that unit patchwide scores 20.3. The four files here have not been rescored on a
common unit, so the ranking among them is not established.

Simulated devices only. None of this says how the families behave on hardware.

Load a candidate for scoring with `qattest probe score experiments/probe_candidates/<file>`.
