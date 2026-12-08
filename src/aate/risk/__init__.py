"""Risk Engine (M3a): the last gate before any order. Pure; never touches the exchange."""

from aate.risk.breaker import DailyLossBreaker
from aate.risk.engine import RiskEngine
from aate.risk.models import (
    ApprovedEntry,
    PositionRisk,
    RejectCode,
    RejectReason,
    RiskContext,
    RiskDecision,
    TradeProposal,
    compute_authorization_id,
)

__all__ = [
    "ApprovedEntry",
    "DailyLossBreaker",
    "PositionRisk",
    "RejectCode",
    "RejectReason",
    "RiskContext",
    "RiskDecision",
    "RiskEngine",
    "TradeProposal",
    "compute_authorization_id",
]
