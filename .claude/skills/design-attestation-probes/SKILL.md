---
name: design-attestation-probes
description: Design and score a new qattest probe family. Use when asked to improve evidence per shot, add a probe circuit type, or adapt probes to features seen on real hardware.
---

# Design a probe family

1. Read `qattest/docs/PROTOCOL.md` (parameters and physics), `qattest/src/qattest/interfaces.py` (`ProbeFamily`)
   and one existing family, for example `qattest/src/qattest/probes/ramsey.py`. `patchwide.py` is a larger
   example; rejected candidates are in `qattest/experiments/probe_candidates/`.
2. Constraints: at most 4 qubits per patch; native gates and explicit delays; `predict()` is a
   closed-form or small-matrix model and does not import `qattest.sim`; at most 2 strong
   parameters per spec.
3. Score: `qattest probe score FILE.py --backend 'sim:fake_torino#0' --shots 512`. It reports
   forward-model error against the simulated device (target below 2e-3) and expected evidence
   against the public-calibration alternative. Evidence against "another chip of the same family",
   honest goodness of fit and the verdicts come from `python -m qattest.experiments.probe_score`.
4. Check on a device the family was not tuned on, on `?misspec=1` and on `?lam=0` (null control:
   no ACCEPT, evidence against the public model near zero).
5. To ship a family: module in `qattest/src/qattest/probes/`, entry in `OPTIONAL_FAMILIES` in
   `qattest/src/qattest/probes/__init__.py`, accuracy test in `qattest/tests/model/`.

On hardware, start from what the enrollment data shows. A family that models a feature the chip
does not have adds shots and no evidence.
