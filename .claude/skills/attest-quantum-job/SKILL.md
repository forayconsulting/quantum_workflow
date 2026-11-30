---
name: attest-quantum-job
description: Attest that a quantum job ran on a previously enrolled device using the qattest MCP tools or CLI. Use when asked to enroll a backend, attest or verify a job, or check a qattest certificate.
---

# Attest a quantum job

Tools: MCP server `qattest` (`.mcp.json`) or the `qattest` CLI. Same steps in both.

1. `list_devices`. Names starting with `sim:`, `stock:`, `ideal:` are software. Every other name
   is an IBM backend and costs QPU time.
2. `enroll_device(backend)`. For IBM: the first call returns a plan with estimated QPU seconds.
   Show the plan to the user and get their approval before calling again with `confirm=True`.
   Then call again until status is `enrolled`.
3. `create_challenge(enrollment_id)`. Optional: `binding` and a payload circuit.
4. `submit_challenge(challenge_id)`. For IBM: plan first, user approval, then `confirm=True`.
5. `verify_result(challenge_id)`. Read `verdict`, `min_db`, `gof_pvalue` and `limitations`.
6. `verify_certificate(path)` checks a certificate file. `authentic` and `verdict` are separate.

Rules:
- Never pass or ask for a token. Credentials come from the Qiskit saved account or
  `QISKIT_IBM_TOKEN` / `QISKIT_IBM_INSTANCE`, set by the user in their own shell.
- Never set `confirm=True` without the user having seen the plan for that call.
- Report the verdict with its limitations. A certificate whose provider is `simulated` says
  nothing about physical hardware. INCONCLUSIVE and STALE are not failures of the device.
- A challenge is single-use.

Background: `qattest/docs/PROTOCOL.md`, `qattest/docs/THREAT_MODEL.md`, `qattest/docs/HARDWARE_RUNBOOK.md`.
