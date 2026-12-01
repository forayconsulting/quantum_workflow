# quantum_workflow

This project asks two simple questions.

1. Can an AI assistant run real quantum experiments for someone who knows nothing about quantum computing?
2. When will a quantum computer first beat an ordinary computer at something useful?

## Start here

[Which quantum computer ran your job?](writeups/which-quantum-computer-ran-your-job.md) is a write-up of the whole project: the agent experiments, the attestation tool, and what neither can claim yet. [Can an AI agent run a quantum computer for you?](writeups/qattest-whitepaper.md) is the longer paper for a general technical audience. It covers the agent experiments, the SPE method, the qattest hardware check and its MCP server, and the limits of each. It is also available as a [typeset PDF](writeups/qattest-whitepaper.pdf).

[Did a 54-qubit quantum computer get the physics right?](spe/knowledge/emerald-magnet-explainer.md) is a plain-language write-up of the latest round. It needs no background in AI tools or quantum computing. The round before it is [Can an AI assistant run materials experiments on a quantum computer?](spe/knowledge/quantum-materials-explainer.md)

## Where this is going

In our view, the first real wins for quantum computers will come from simulating nature, such as new materials and molecules. That is where our recent tests focus.

Next, we plan to:

- Make the experiments bigger and harder
- Put each quantum result next to the best ordinary-computer answer, with the time and cost of each
- Repeat the same tests over time, so the record shows when quantum computers start to win, if they do

## Tools

### qattest: check which quantum computer ran a job

A cloud quantum job returns numbers and a claim about which machine produced them. [qattest](qattest/README.md) tests that claim.

1. It measures small physical details of one chip that are not in the chip's published data. This step is called enrollment.
2. Later it sends fresh random test circuits to the machine. This step is called a challenge.
3. It compares the answers with the enrolled chip, with a simulator, and with other chips of the same kind.
4. It writes a signed certificate with a verdict: ACCEPT, REJECT, INCONCLUSIVE, or STALE.

We ran it on 3 IBM quantum computers on 2026-11-29. In 24 jobs answered by the enrolled chip, it said ACCEPT 23 times and INCONCLUSIVE once. In 8 jobs answered by a different chip, it said REJECT 7 times and INCONCLUSIVE once. It never accepted the wrong chip. An enrollment only stays valid for an hour or two, and the result is evidence. It is not a proof.

qattest is a Python package, a command-line tool, and an MCP server for AI agents. It is MIT licensed. It works with IBM Quantum today. The [whitepaper](writeups/qattest-whitepaper.md) and the [hardware findings](qattest/docs/HARDWARE_FINDINGS.md) list what it can and cannot show.

```bash
uv venv --python 3.12 .venv-qattest && uv pip install --python .venv-qattest -e "./qattest[dev]"
.venv-qattest/bin/qattest enroll 'sim:fake_torino#1'    # free, runs on a simulated chip
```

## Methodology

We use the SPE loop: Specify, Predict, Evaluate. Each pass through the loop is one round.

1. **Specify.** We write down what the round should test. Each requirement says where it came from, such as a user request or a failure from the last round.
2. **Predict.** Before anything runs, we commit a prediction with numbers, such as how often each agent setup will pass each task. From round 2 on, git shows that each prediction came before its run.
3. **Evaluate.** One workflow runs every trial. Several agent setups get the same tasks. Code graders check each result against the quantum computer's own records and a simulation of the submitted circuit. An LLM judge describes how well the agent worked and explained itself, but the code graders decide pass or fail.
4. **Learn.** We compare each prediction with what happened, and with the simple guess "same as last round." We log every new type of failure, including our own grader mistakes. Then we propose changes for the next round and tag the round in git.

## For technical readers

- [spe/README.md](spe/README.md) explains the test setup and each round
- [qattest/spe/README.md](qattest/spe/README.md) is a second, separate set of rounds that tested qattest itself on IBM hardware
- [spe/prediction-log.md](spe/prediction-log.md) shows every guess next to the result
- [spe/failures.md](spe/failures.md) lists every mistake we found, including our own
- `git log --oneline --decorate` shows each round as a series of commits

To check your own connection to IQM:

```bash
cp .env.example .env        # add your own tokens
python3.12 -m venv .venv-iqm
.venv-iqm/bin/pip install "iqm-client[qiskit]==35.0.3" requests python-dotenv
.venv-iqm/bin/python scripts/check_iqm.py
```
