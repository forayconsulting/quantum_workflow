"""Verifier-side forward model: closed-form probabilities of probe outcomes given parameters.

Nothing in this package may import `qattest.sim` or `qattest.providers.sim` (PROTOCOL.md firewall).
"""
from . import forward, params, readout

__all__ = ["forward", "params", "readout"]
