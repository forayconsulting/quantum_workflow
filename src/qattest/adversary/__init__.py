"""Adversarial evaluation of qattest: reference attackers, the trial harness and its metrics.

This package is evaluation code. It uses the simulated truth device (`qattest.sim`) and is
outside the verifier firewall of docs/PROTOCOL.md section 3; nothing on the verifier side
imports it.
"""
from . import attackers, harness, metrics
from .harness import AttackerSpec, Scenario, TrialSet, run_trials, score_attacker_module

__all__ = [
    "AttackerSpec",
    "Scenario",
    "TrialSet",
    "attackers",
    "harness",
    "metrics",
    "run_trials",
    "score_attacker_module",
]
