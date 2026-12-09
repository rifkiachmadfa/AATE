"""Result and input models of the exit engine (M6a target, M6b rules).

Nothing here sends an order or changes a stop in the Position Manager. A ``TargetPlan`` is a
PRE-FILTER: the Risk Engine recomputes net reward:risk after tick rounding and stays the last
gate. The stop of a plan is always the setup's invalidation price; it is never widened.
"""

from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Self

from pydantic import BeforeValidator, Field, model_validator

from aate.domain.base import DomainModel
from aate.domain.market import Pair
from aate.domain.types import NonNegDec, PositiveDec, to_decimal

PercentOfOne = Annotated[Decimal, BeforeValidator(to_decimal), Field(ge=0, lt=100)]


class CandidateKind(StrEnum):
    STRUCTURE = "structure"  # nearest resistance above entry, minus an ATR buffer
    VOLATILITY = "volatility"  # entry + k * 1h ATR
    R_MULTIPLE = "r_multiple"  # cheapest price that still meets the net R:R floor (reference)


class TargetCandidate(DomainModel):
    kind: CandidateKind
    price: PositiveDec | None  # None: the candidate does not exist for this setup
    note: str = Field(min_length=1)


class TargetCosts(DomainModel):
    """Cost inputs, mirroring the Risk Engine model: taker fee on both legs, entry slippage,
    and an exit that fills below its price by the exit slippage plus half the spread."""

    taker_fee_percent: PercentOfOne
    spread_bps: NonNegDec
    entry_slippage_bps: NonNegDec
    exit_slippage_bps: NonNegDec

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.exit_slippage_bps + self.spread_bps / 2 >= 10_000:
            raise ValueError("exit costs would consume the whole price")
        return self


class TargetCode(StrEnum):
    INPUT_MISMATCH = "input_mismatch"  # snapshot pair/timeframe does not fit the setup
    FEATURE_MISSING = "feature_missing"  # 1h ATR or swing data unavailable
    INVALID_PRICES = "invalid_prices"  # stop >= entry (after tick rounding)
    STRUCTURE_NO_ROOM = "structure_no_room"  # resistance too close to leave a target
    NO_NET_REWARD = "no_net_reward"  # target does not even cover costs
    NET_RR_TOO_LOW = "net_rr_too_low"  # conservative target misses the net R:R floor


class TargetReason(DomainModel):
    code: TargetCode
    detail: str = Field(min_length=1)


class TargetPlan(DomainModel):
    pair: Pair
    setup_id: str = Field(min_length=1)
    entry_price: PositiveDec
    stop_price: PositiveDec  # the setup's invalidation price, unchanged
    target_price: PositiveDec
    source: CandidateKind  # which candidate set the target (the lower of structure/volatility)
    candidates: tuple[TargetCandidate, ...]
    net_reward_risk: PositiveDec
    required_net_reward_risk: PositiveDec

    @model_validator(mode="after")
    def _check(self) -> Self:
        if not self.stop_price < self.entry_price < self.target_price:
            raise ValueError("need stop < entry < target for a long")
        if self.net_reward_risk < self.required_net_reward_risk:
            raise ValueError("a plan must meet its net reward:risk floor")
        return self


class TargetResult(DomainModel):
    """Exactly one of: a plan, or at least one rejection reason. Default is rejection."""

    plan: TargetPlan | None = None
    reasons: tuple[TargetReason, ...] = ()

    @model_validator(mode="after")
    def _check(self) -> Self:
        if (self.plan is None) == (not self.reasons):
            raise ValueError("a result has either a plan or rejection reasons")
        return self

    @property
    def codes(self) -> frozenset[TargetCode]:
        return frozenset(r.code for r in self.reasons)


# --- M6b: open-position exit rules ---------------------------------------------------------


class OpenPositionView(DomainModel):
    """What the rules need to know about one open long. Built by the caller from the ledger
    and candles; ``high_water`` is the highest traded price since the entry fill."""

    entry_price: PositiveDec  # average fill price
    initial_stop: PositiveDec
    current_stop: PositiveDec
    high_water: PositiveDec
    candles_held: int = Field(ge=0)
    atr: NonNegDec | None = None  # current 15m ATR; None or 0 disables trailing for this call

    @model_validator(mode="after")
    def _check(self) -> Self:
        if not self.initial_stop < self.entry_price:
            raise ValueError("initial_stop must be below entry_price")
        if self.current_stop < self.initial_stop:
            raise ValueError("current_stop is below initial_stop: a stop was widened")
        if self.high_water < self.entry_price:
            raise ValueError("high_water cannot be below the entry fill")
        return self


class TrailingRule(DomainModel):
    activation_r: PositiveDec
    trail_atr: PositiveDec


class TimeStopRule(DomainModel):
    max_candles: int = Field(gt=0)


class ExitRules(DomainModel):
    """Active rules. ``None`` means the rule is off, which is the default."""

    trailing: TrailingRule | None = None
    time_stop: TimeStopRule | None = None


class ExitRuleCode(StrEnum):
    TRAILING_RAISED = "trailing_raised"
    TRAILING_NOT_ACTIVE = "trailing_not_active"  # profit has not reached activation_r yet
    TRAILING_NO_RAISE = "trailing_no_raise"  # candidate would not be above the current stop
    TRAILING_ATR_MISSING = "trailing_atr_missing"  # fail closed: stop stays where it is
    TIME_STOP = "time_stop"


class ExitRuleResult(DomainModel):
    """``new_stop`` is None or strictly above the current stop. ``time_exit`` is a signal for
    the Position Manager to close at market-ish limit; this module places nothing."""

    new_stop: PositiveDec | None = None
    time_exit: bool = False
    codes: tuple[ExitRuleCode, ...] = ()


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
]
