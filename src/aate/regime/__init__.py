"""Rule-based regime detector (M2b)."""

from aate.regime.detector import (
    DECISION_TIMEFRAME,
    REQUIRED_TIMEFRAMES,
    detect_regime,
    detect_regime_from_candles,
)
from aate.regime.models import ReasonCode, Regime, RegimeReason, RegimeResult

__all__ = [
    "DECISION_TIMEFRAME",
    "REQUIRED_TIMEFRAMES",
    "ReasonCode",
    "Regime",
    "RegimeReason",
    "RegimeResult",
    "detect_regime",
    "detect_regime_from_candles",
]
