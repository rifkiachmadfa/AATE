"""Fallback contract shared by all advisory models (M4d).

Rule: any non-OK status yields NO ML contribution (``value is None``) and rule-based
behaviour stays in force. ML can only penalize/veto; it can never raise risk budget, clear a
blocker or widen a stop.
"""

from dataclasses import dataclass
from enum import StrEnum


class ModelStatus(StrEnum):
    OK = "ok"
    UNAVAILABLE = "unavailable"  # no model loaded / inference raised
    STALE = "stale"  # model older than max age
    OOD = "ood"  # input outside training distribution
    INVALID = "invalid"  # schema mismatch, NaN/inf, wrong shape


@dataclass(frozen=True)
class Advice:
    status: ModelStatus
    value: float | None
    model_version: str | None = None
    reason: str = ""

    def __post_init__(self) -> None:
        if (self.status is ModelStatus.OK) != (self.value is not None):
            raise ValueError("value must be set iff status is OK")


def unavailable(reason: str, version: str | None = None) -> Advice:
    return Advice(ModelStatus.UNAVAILABLE, None, version, reason)


@dataclass(frozen=True)
class AnomalyPolicy:
    penalty_start: float = 0.5  # score >= this reduces opportunity score
    block_at: float = 0.8  # score >= this blocks new entries
    block_on_ood: bool = True  # OOD input is itself treated as anomalous (fail-closed)


@dataclass(frozen=True)
class AnomalyDecision:
    blocked: bool
    score_multiplier: float  # in [0, 1]; never > 1
    reason: str


def anomaly_decision(adv: Advice, policy: AnomalyPolicy | None = None) -> AnomalyDecision:
    """Translate anomaly advice into a penalty/blocker. Unavailable/stale/invalid -> neutral
    (rule-only; the rule detector's ABNORMAL gate remains active). OOD -> block."""
    policy = policy or AnomalyPolicy()
    if adv.status is ModelStatus.OOD:
        return AnomalyDecision(policy.block_on_ood, 0.0 if policy.block_on_ood else 1.0, "ood")
    if adv.status is not ModelStatus.OK or adv.value is None:
        return AnomalyDecision(False, 1.0, f"fallback_rule_only:{adv.status.value}")
    s = min(max(adv.value, 0.0), 1.0)
    if s >= policy.block_at:
        return AnomalyDecision(True, 0.0, "anomaly_block")
    if s >= policy.penalty_start:
        span = policy.block_at - policy.penalty_start
        return AnomalyDecision(False, 1.0 - (s - policy.penalty_start) / span, "anomaly_penalty")
    return AnomalyDecision(False, 1.0, "ok")


def apply_score_advice(rule_score: float, adv: Advice, veto_below: float | None = None) -> float:
    """ML may only veto: result is the rule score or 0.0, never higher than the rule score."""
    if adv.status is ModelStatus.OK and adv.value is not None:
        if veto_below is not None and adv.value < veto_below:
            return 0.0
    return rule_score
