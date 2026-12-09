"""Result and state models of the Trend-Pullback baseline (M2c).

A ``Setup`` is a CANDIDATE, never an order and never a permission to trade: it carries no size
and no target. Sizing, net reward:risk and the final veto belong to the Risk Engine (M3), the
target to the exit engine (M6), and strategy eligibility to the Strategy Selector (M5), which may
only pick strategies marked validated. Trend-Pullback has NOT been validated.
"""

from enum import StrEnum

from pydantic import Field, model_validator

from aate.domain.base import DomainModel
from aate.domain.errors import AateError
from aate.domain.market import Pair
from aate.domain.types import PositiveDec, UtcDatetime

STRATEGY_ID = "trend_pullback"
STRATEGY_VERSION = "1"


class Action(StrEnum):
    WAIT = "WAIT"
    SETUP = "SETUP"


class WaitCode(StrEnum):
    # market context
    REGIME_NOT_TREND_UP = "regime_not_trend_up"
    REGIME_INPUT_MISMATCH = "regime_input_mismatch"
    DATA_INVALID = "data_invalid"
    FEATURE_MISSING = "feature_missing"
    STRUCTURE_UNCONFIRMED = "structure_unconfirmed"  # no higher high and higher low on 1h
    STRUCTURE_BROKEN = "structure_broken"  # 1h close at or below the last swing low
    # 15m pattern
    CONFIRMATION_MISSING = "confirmation_missing"  # newest close not above the fast EMA
    CONFIRMATION_STALE = "confirmation_stale"  # no reclaim within the setup lifetime
    PULLBACK_TOO_LONG = "pullback_too_long"
    PULLBACK_TOO_SHALLOW = "pullback_too_shallow"
    PULLBACK_TOO_DEEP = "pullback_too_deep"
    VALUE_ZONE_BROKEN = "value_zone_broken"
    TREND_15M_BROKEN = "trend_15m_broken"  # fast EMA not above slow EMA at confirmation
    INVALIDATION_BREACHED = "invalidation_breached"
    # anti-FOMO
    EXTENDED_FROM_EMA = "extended_from_ema"
    EXTENDED_FROM_VWAP = "extended_from_vwap"
    # re-entry guard
    REENTRY_STATE_UNKNOWN = "reentry_state_unknown"
    PULLBACK_BEFORE_TRACKING = "pullback_before_tracking"
    PULLBACK_BEFORE_LAST_EXIT = "pullback_before_last_exit"
    SETUP_ALREADY_USED = "setup_already_used"
    COOLDOWN_STOP_OUT = "cooldown_stop_out"
    COOLDOWN_ABNORMAL = "cooldown_abnormal"
    # adaptive layer (M5c)
    STRATEGY_NOT_SELECTED = "strategy_not_selected"
    ML_VETO = "ml_veto"
    ML_ANOMALY_BLOCK = "ml_anomaly_block"


class WaitReason(DomainModel):
    code: WaitCode
    detail: str = Field(min_length=1)


class Setup(DomainModel):
    """One Trend-Pullback long candidate. Every value is computed from candles up to the
    confirmation candle, so re-evaluating the same setup later gives an identical object.

    ``pullback_id`` identifies the pullback (pair + impulse high candle) and is what gets
    consumed; ``setup_id`` identifies one confirmation of it.
    """

    setup_id: str = Field(min_length=1)
    pullback_id: str = Field(min_length=1)
    strategy_id: str = STRATEGY_ID
    strategy_version: str = STRATEGY_VERSION
    pair: Pair
    created_at: UtcDatetime  # close of the confirmation candle
    expires_at: UtcDatetime  # exclusive
    pullback_started_at: UtcDatetime  # open of the first candle after the impulse high
    impulse_high: PositiveDec
    pullback_low: PositiveDec
    confirmation_close: PositiveDec
    invalidation_price: PositiveDec  # NOT rounded to the price tick (M3 does that)
    atr: PositiveDec
    pullback_depth_atr: PositiveDec

    @model_validator(mode="after")
    def _check(self) -> "Setup":
        if self.expires_at <= self.created_at:
            raise ValueError("expires_at must be after created_at")
        if self.pullback_started_at >= self.created_at:
            raise ValueError("the pullback must start before the confirmation closes")
        if not self.invalidation_price < self.pullback_low <= self.confirmation_close:
            raise ValueError("need invalidation < pullback low <= confirmation close")
        return self


class Decision(DomainModel):
    """WAIT with reason codes, or exactly one ``Setup``. WAIT is the default."""

    pair: Pair
    decision_time: UtcDatetime
    action: Action = Action.WAIT
    reasons: tuple[WaitReason, ...] = ()
    setup: Setup | None = None

    @model_validator(mode="after")
    def _check(self) -> "Decision":
        if self.action is Action.WAIT and (self.setup is not None or not self.reasons):
            raise ValueError("WAIT needs at least one reason and no setup")
        if self.action is Action.SETUP and (self.setup is None or self.reasons):
            raise ValueError("SETUP needs a setup and no reasons")
        return self

    @property
    def codes(self) -> frozenset[WaitCode]:
        return frozenset(r.code for r in self.reasons)


class ExitKind(StrEnum):
    STOP_OUT = "stop_out"
    OTHER = "other"  # target, trailing, time or manual exit


class ReentryState(DomainModel):
    """What is KNOWN about past activity on one pair. ``None`` in place of this object means
    unknown, which blocks entries.

    ``tracking_since`` is when the state file was initialized. Nothing before it is known, so a
    pullback that started earlier is not accepted.
    """

    pair: Pair
    tracking_since: UtcDatetime
    last_exit_at: UtcDatetime | None = None
    last_stop_out_at: UtcDatetime | None = None
    last_abnormal_at: UtcDatetime | None = None
    consumed_pullback_ids: frozenset[str] = frozenset()


class SetupNotUsableError(AateError):
    """A setup may not be consumed (used already, expired, or overtaken by an event)."""


__all__ = [
    "STRATEGY_ID",
    "STRATEGY_VERSION",
    "Action",
    "Decision",
    "ExitKind",
    "ReentryState",
    "Setup",
    "SetupNotUsableError",
    "WaitCode",
    "WaitReason",
]
