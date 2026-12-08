"""Result models of the rule-based regime detector (M2b)."""

from decimal import Decimal
from enum import StrEnum
from typing import Annotated

from pydantic import BeforeValidator, Field, model_validator

from aate.domain.base import DomainModel
from aate.domain.market import Pair
from aate.domain.types import UtcDatetime, to_decimal


class Regime(StrEnum):
    TREND_UP = "TREND_UP"
    TREND_DOWN = "TREND_DOWN"
    RANGE = "RANGE"
    HIGH_VOLATILITY = "HIGH_VOLATILITY"
    ABNORMAL = "ABNORMAL"
    UNKNOWN = "UNKNOWN"


class ReasonCode(StrEnum):
    # ABNORMAL
    VOLUME_SPIKE = "volume_spike"
    PRICE_JUMP = "price_jump"
    SPREAD_WIDE = "spread_wide"  # absolute ceiling exceeded
    SPREAD_WIDENED = "spread_widened"  # multiple of the supplied baseline exceeded
    DATA_INCONSISTENT = "data_inconsistent"
    # UNKNOWN
    TIMEFRAME_MISSING = "timeframe_missing"
    FEATURE_MISSING = "feature_missing"  # warm-up not reached or input not computable
    ORDER_BOOK_UNAVAILABLE = "order_book_unavailable"
    ORDER_BOOK_STALE = "order_book_stale"
    AMBIGUOUS = "ambiguous"  # data complete, but no trend/range rule matched
    # HIGH_VOLATILITY
    VOLATILITY_PERCENTILE = "volatility_percentile"
    VOLATILITY_ATR = "volatility_atr"
    # TREND_UP / TREND_DOWN / RANGE
    TREND_UP_ALIGNED = "trend_up_aligned"
    TREND_DOWN_ALIGNED = "trend_down_aligned"
    RANGE_ALIGNED = "range_aligned"


class RegimeReason(DomainModel):
    code: ReasonCode
    detail: str = Field(min_length=1)


UnitScore = Annotated[Decimal, BeforeValidator(to_decimal), Field(ge=0, le=1)]


class RegimeResult(DomainModel):
    """Regime label for one pair at one decision instant.

    ``uncalibrated_score`` is a HEURISTIC strength of the rule evidence in [0, 1]. It is NOT a
    probability and must not be read as one: nothing has been calibrated against outcomes.
    Calibrated probabilities arrive in M4 (AI/ML) as a separate, versioned output. The Selector
    (M5) may threshold this score as a rough filter only. It is ``None`` for ABNORMAL and
    UNKNOWN, which block entries regardless of any score.

    ``persistence_candles`` counts consecutive 15m decision candles, including this one, on which
    this label was produced (>= 1). Continuity is only claimed when the previous result is
    exactly one 15m candle older (see ``detect_regime``); otherwise it restarts at 1.
    ``previous_regime`` is the label this run replaced (None when there is no history), so
    ``persistence_candles == 1`` with a previous label is a transition.

    Hysteresis, cooldown and strategy switching are NOT decided here (Strategy Selector, M5).
    """

    pair: Pair
    decision_time: UtcDatetime
    candle_close_time: UtcDatetime  # close of the newest closed 15m candle (the decision clock)
    regime: Regime
    uncalibrated_score: UnitScore | None = None
    reasons: tuple[RegimeReason, ...] = Field(min_length=1)
    persistence_candles: int = Field(ge=1)
    previous_regime: Regime | None = None

    @model_validator(mode="after")
    def _check(self) -> "RegimeResult":
        if self.regime in (Regime.ABNORMAL, Regime.UNKNOWN) and self.uncalibrated_score is not None:
            raise ValueError(f"{self.regime.value} carries no score")
        if self.regime not in (Regime.ABNORMAL, Regime.UNKNOWN) and self.uncalibrated_score is None:
            raise ValueError(f"{self.regime.value} requires a score")
        return self


__all__ = ["ReasonCode", "Regime", "RegimeReason", "RegimeResult"]
