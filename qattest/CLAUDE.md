# CLAUDE.md

Guidance for Claude Code when working in this repository.

## What is here

| Path | Content | State |
|---|---|---|
| `src/qattest/` | Quantum hardware attestation: enroll a device's hidden parameters, issue nonce-derived challenges, judge answers, sign certificates. CLI `qattest`, MCP server `qattest-mcp` | Maintained. Tested on simulated devices and on 3 IBM Heron devices (`docs/HARDWARE_FINDINGS.md`) |
| `tests/` | Test suite for `qattest` (about 830 tests, about 18 minutes on 4 CPUs) | Maintained |
| `docs/` | `PROTOCOL.md` (build contract), `THREAT_MODEL.md`, `KNOWN_LIMITS.md`, `RESULTS.md`, `HARDWARE_RUNBOOK.md`, `HANDOFF.md`, `PRIOR_ART.md` | Maintained |
| `results/headline/` | Output of the headline evaluation | Generated; regenerate, do not edit |
| `experiments/probe_candidates/` | Probe families from the tournament that were not adopted | Reference |
| `experiments/redteam/` | Attacker modules that pass the current protocol, with measured accept rates | Reference; rerun with `qattest redteam score` |
| `experiments/hardware/stock_control.py` | Runs a challenge on `AerSimulator.from_backend` and writes a counts file for `qattest verify --counts` | Tested with `fake_torino` only |

## Commands

Run these from `qattest/`. The environment is `.venv-qattest` at the repository root.

```bash
uv venv --python 3.12 ../.venv-qattest && uv pip install --python ../.venv-qattest -e ".[dev]"
../.venv-qattest/bin/python -m pytest -q                      # full suite
../.venv-qattest/bin/python -m pytest tests/e2e -q            # CLI and MCP end to end, about 4 minutes
../.venv-qattest/bin/ruff check src tests
../.venv-qattest/bin/mypy src/qattest
../.venv-qattest/bin/python -m qattest.experiments.headline --profile standard --out results/headline --figures
```

`ruff format` is not used.

## Rules for changes

- Nothing submits to IBM without `--confirm` / `confirm=True`. A plan with estimated QPU seconds
  is shown first. Never set confirm on the user's behalf without them having seen that plan.
- No token parameter anywhere and no credential storage. Credentials come from the Qiskit saved
  account or `QISKIT_IBM_TOKEN` / `QISKIT_IBM_INSTANCE`.
- Verifier-side modules never import `qattest.sim`. `tests/test_firewall.py` enforces this. The
  simulator defines the hidden truth; the model must be written from `docs/PROTOCOL.md`.
- No MCP tool executes a module path or code supplied by the caller. Attackers and probe files are
  scored through the CLI only.
- A certificate from a simulated device carries `provider: "simulated"` in the signed body.
- Evidence is computed by deterministic quadrature, not Monte Carlo.
- A change to `docs/PROTOCOL.md` semantics is recorded in its "Contract changes" section.
- Documentation states only what `results/headline/` or a named test shows. Simulated results are
  labelled as simulated.

## Architecture

- Contracts: `types.py`, `interfaces.py`, `canonical.py`, `drbg.py`, `timing.py`, `program.py`.
- Model and probes: `model/`, `probes/` (default families ramsey, amplify, readout; optional
  patchwide via `QATTEST_EXTRA_FAMILIES=patchwide`), `topology.py`, `challenge.py`.
- Protocol: `enroll.py`, `evidence.py`, `drift.py`, `binding.py`, `protocol.py`, `cost.py`.
- Trust: `keys.py`, `registry.py`, `certificate.py`. State lives in `QATTEST_HOME` (default
  `~/.qattest`).
- Providers: `providers/sim.py` (`sim:<fake_backend>#<seed>`, `stock:`, `ideal:`),
  `providers/ibm.py` (SamplerV2, no transpilation, twirling and dynamical decoupling off).
- Truth side: `sim/` (fake-backend noise plus seeded hidden physics).
- Evaluation: `adversary/`, `experiments/`.
- Interface: `cli.py`, `mcp_server.py`. `.mcp.json` and the skills in `.claude/skills/` are at the repository root.
