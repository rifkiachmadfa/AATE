"""Flexible exit engine: target (M6a), trailing and time rules (M6b). Places no orders."""

from aate.exits.models import (
    CandidateKind,
    ExitRuleCode,
    ExitRuleResult,
    ExitRules,
    OpenPositionView,
    TargetCandidate,
    TargetCode,
    TargetCosts,
    TargetPlan,
    TargetReason,
    TargetResult,
    TimeStopRule,
    TrailingRule,
)
from aate.exits.rules import build_exit_rules, evaluate_exit_rules, evaluate_trailing, ratchet_stop
from aate.exits.target import (
    net_reward_risk,
    plan_target,
    realized_unit_pnl,
    required_target,
    unit_risk,
)

__all__ = [
    "CandidateKind",
    "ExitRuleCode",
    "ExitRuleResult",
    "ExitRules",
    "OpenPositionView",
    "TargetCandidate",
    "TargetCode",
    "TargetCosts",
    "TargetPlan",
    "TargetReason",
    "TargetResult",
    "TimeStopRule",
    "TrailingRule",
    "build_exit_rules",
    "evaluate_exit_rules",
    "evaluate_trailing",
    "net_reward_risk",
    "plan_target",
    "ratchet_stop",
    "realized_unit_pnl",
    "required_target",
    "unit_risk",
]
