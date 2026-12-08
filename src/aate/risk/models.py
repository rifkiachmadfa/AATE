"""Risk Engine input/output models (M3a).

The Risk Engine is the last gate before an order. It receives a ``TradeProposal`` (built from a
strategy ``Setup`` plus a target and live quote data) and answers with an ``ApprovedEntry`` or a
list of rejection reasons. An ``ApprovedEntry`` is the ONLY thing the Execution Manager may turn
into an order. Nothing here talks to the network, and no ML output can reach it.
"""

import hashlib
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Self

from pydantic import BeforeValidator, Field, model_validator

from aate.domain.base import DomainModel
from aate.domain.enums import OrderType, Side
from aate.domain.market import Pair
from aate.domain.types import NonNegDec, PositiveDec, UtcDatetime, to_decimal

SignedDec = Annotated[Decimal, BeforeValidator(to_decimal)]


class RejectCode(StrEnum):
    # state / data
    RECONCILIATION_NOT_CLEAN = "reconciliation_not_clean"
    UNKNOWN_ORDER_STATE = "unknown_order_state"
    DAILY_LOSS_BREAKER = "daily_loss_breaker"
    PROPOSAL_EXPIRED = "proposal_expired"
    PAIR_RULES_MISMATCH = "pair_rules_mismatch"
    # market
    SPREAD_TOO_WIDE = "spread_too_wide"
    SLIPPAGE_TOO_HIGH = "slippage_too_high"
    # portfolio limits
    PAIR_ALREADY_HELD = "pair_already_held"  # no averaging down
    MAX_POSITIONS = "max_positions"
    ENTRIES_HARD_CAP = "entries_hard_cap"
    OPEN_RISK_LIMIT = "open_risk_limit"
    # economics
    INVALID_PRICES = "invalid_prices"  # after rounding to the tick
    NO_NET_REWARD = "no_net_reward"
    NET_RR_TOO_LOW = "net_rr_too_low"
    # sizing
    MIN_ORDER_EXCEEDS_RISK_BUDGET = "min_order_exceeds_risk_budget"
    INSUFFICIENT_FUNDS = "insufficient_funds"


class RejectReason(DomainModel):
    code: RejectCode
    detail: str = Field(min_length=1)


class TradeProposal(DomainModel):
    """A long entry candidate with everything needed to cost it. Prices are NOT yet rounded."""

    pair: Pair
    setup_id: str = Field(min_length=1)
    pullback_id: str = Field(min_length=1)
    strategy_id: str = Field(min_length=1)
    strategy_version: str = Field(min_length=1)
    created_at: UtcDatetime
    expires_at: UtcDatetime
    entry_price: PositiveDec  # planned limit price
    stop_price: PositiveDec  # invalidation level; never widened after entry
    target_price: PositiveDec  # from the exit engine (M6) or a caller-supplied stub
    best_bid: PositiveDec
    best_ask: PositiveDec
    est_entry_slippage_bps: NonNegDec  # adverse, from order-book depth
    est_exit_slippage_bps: NonNegDec

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.expires_at <= self.created_at:
            raise ValueError("expires_at must be after created_at")
        if not self.stop_price < self.entry_price < self.target_price:
            raise ValueError("need stop < entry < target for a long")
        if self.best_bid > self.best_ask:
            raise ValueError("crossed quote: best_bid above best_ask")
        return self


class PositionRisk(DomainModel):
    """Risk already committed: an open position or a pending entry order (loss at its stop,
    net of costs, in quote currency)."""

    pair: Pair
    risk_amount: NonNegDec


class RiskContext(DomainModel):
    """Account and portfolio state at the decision instant, supplied by the caller."""

    now: UtcDatetime
    trading_day: date
    equity: PositiveDec
    start_of_day_equity: PositiveDec
    realized_net_pnl_today: SignedDec  # net of fees
    unrealized_net_pnl_today: SignedDec  # marked to market, net of estimated exit costs
    available_quote: NonNegDec
    open_positions: tuple[PositionRisk, ...] = ()
    entries_today: int = Field(ge=0)
    reconciliation_clean: bool
    unknown_order_count: int = Field(ge=0)


def compute_authorization_id(
    *,
    setup_id: str,
    pair: Pair,
    limit_price: Decimal,
    quantity: Decimal,
    stop_price: Decimal,
    target_price: Decimal,
) -> str:
    raw = "|".join(
        [setup_id, pair.id, str(limit_price), str(quantity), str(stop_price), str(target_price)]
    )
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


class ApprovedEntry(DomainModel):
    """The Risk Engine's authorization to place ONE limit buy. Values are already rounded to
    the exchange tick and lot step. ``authorization_id`` must match the content, so an edited
    approval is refused."""

    authorization_id: str = Field(min_length=1)
    pair: Pair
    setup_id: str = Field(min_length=1)
    pullback_id: str = Field(min_length=1)
    strategy_id: str = Field(min_length=1)
    strategy_version: str = Field(min_length=1)
    approved_at: UtcDatetime
    expires_at: UtcDatetime
    side: Side = Side.BUY
    order_type: OrderType = OrderType.LIMIT
    limit_price: PositiveDec
    quantity: PositiveDec
    stop_price: PositiveDec
    target_price: PositiveDec
    risk_amount: PositiveDec  # loss at the stop, net of costs
    expected_net_reward: PositiveDec
    net_reward_risk: PositiveDec
    cash_required: PositiveDec

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.side is not Side.BUY or self.order_type is not OrderType.LIMIT:
            raise ValueError("an entry approval is a limit buy")
        if self.expires_at <= self.approved_at:
            raise ValueError("expires_at must be after approved_at")
        expected = compute_authorization_id(
            setup_id=self.setup_id,
            pair=self.pair,
            limit_price=self.limit_price,
            quantity=self.quantity,
            stop_price=self.stop_price,
            target_price=self.target_price,
        )
        if self.authorization_id != expected:
            raise ValueError("authorization_id does not match the approved content")
        return self


class RiskDecision(DomainModel):
    """Exactly one of: an approval, or at least one rejection reason. Default is rejection."""

    approved: ApprovedEntry | None = None
    reasons: tuple[RejectReason, ...] = ()

    @model_validator(mode="after")
    def _check(self) -> Self:
        if (self.approved is None) == (not self.reasons):
            raise ValueError("a decision has either an approval or rejection reasons")
        return self

    @property
    def is_approved(self) -> bool:
        return self.approved is not None

    @property
    def codes(self) -> frozenset[RejectCode]:
        return frozenset(r.code for r in self.reasons)
