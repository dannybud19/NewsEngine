"""Scoring and alert gates (ARCH 10): the decision table and the gate state machine.

P6a builds the price rows, all gates, the split guard and gate-state rebuild; P6b adds the
news score and news rows to the same ``Decider``.
"""

from newsengine.scoring.candidates import AlertCandidate
from newsengine.scoring.decide import Decider
from newsengine.scoring.gates import AlertGates, GateResult
from newsengine.scoring.split_guard import SplitGuard

__all__ = ["AlertCandidate", "AlertGates", "Decider", "GateResult", "SplitGuard"]
