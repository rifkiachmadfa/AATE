"""Reconciliation models: what the engine EXPECTS, what was found, and the verdict.

The verdict is fail-closed: ``entries_allowed`` is True only for a CLEAN report. Anything else,
including an inability to find out, blocks new entries. Protection of open positions is never
blocked by a report (Position Manager concern, M3).
"""

from decimal import Decimal
from enum import StrEnum
from typing import Self

from pydantic import Field, model_validator

from aate.domain.account import AccountInfo
from aate.domain.base import DomainModel
from aate.domain.enums import Side
from aate.domain.market import Pair
from aate.domain.orders import Fill, Order
from aate.domain.types import NonNegDec, PositiveDec, Symbol, UtcDatetime


class TrackedOrder(DomainModel):
    """An order the engine believes is live (or whose submission outcome is ambiguous).

    ``order_id`` may be unknown for an ambiguous submit (timeout before the exchange answered);
    then ``client_order_id`` is the handle.
    """

    pair: Pair
    side: Side
    quantity: PositiveDec
    filled_quantity: NonNegDec = Decimal(0)
    order_id: str | None = Field(default=None, min_length=1)
    client_order_id: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.order_id is None and self.client_order_id is None:
            raise ValueError("a tracked order needs order_id or client_order_id")
        if self.filled_quantity > self.quantity:
            raise ValueError("filled_quantity exceeds quantity")
        return self


class ExpectedBalance(DomainModel):
    currency: Symbol
    total: NonNegDec  # available + hold


class ExpectedState(DomainModel):
    """Engine-side state to verify. Empty means a fresh start: any open order is unexpected."""

    orders: tuple[TrackedOrder, ...] = ()
    balances: tuple[ExpectedBalance, ...] = ()

    @model_validator(mode="after")
    def _unique(self) -> Self:
        ids = [o.order_id for o in self.orders if o.order_id is not None]
        cids = [o.client_order_id for o in self.orders if o.client_order_id is not None]
        if len(ids) != len(set(ids)) or len(cids) != len(set(cids)):
            raise ValueError("duplicate order id in expected state")
        currencies = [b.currency for b in self.balances]
        if len(currencies) != len(set(currencies)):
            raise ValueError("duplicate currency in expected balances")
        return self


class DiscrepancyKind(StrEnum):
    # Known difference between exchange and engine state (engine state is stale or wrong).
    UNEXPECTED_OPEN_ORDER = "unexpected_open_order"
    EXPECTED_ORDER_CLOSED = "expected_order_closed"
    ORDER_ATTRIBUTE_MISMATCH = "order_attribute_mismatch"
    FILLED_QUANTITY_MISMATCH = "filled_quantity_mismatch"
    BALANCE_MISMATCH = "balance_mismatch"
    # The exchange state could not be established (or contradicts itself).
    ORDER_NOT_FOUND = "order_not_found"
    ORDER_STATE_CONFLICT = "order_state_conflict"
    UNKNOWN_ORDER_STATUS = "unknown_order_status"
    FILLS_INCONSISTENT = "fills_inconsistent"
    UNPARSEABLE_RECORD = "unparseable_record"
    INCOMPLETE_DATA = "incomplete_data"
    FETCH_FAILED = "fetch_failed"


_UNKNOWN_KINDS = frozenset(
    {
        DiscrepancyKind.ORDER_NOT_FOUND,
        DiscrepancyKind.ORDER_STATE_CONFLICT,
        DiscrepancyKind.UNKNOWN_ORDER_STATUS,
        DiscrepancyKind.FILLS_INCONSISTENT,
        DiscrepancyKind.UNPARSEABLE_RECORD,
        DiscrepancyKind.INCOMPLETE_DATA,
        DiscrepancyKind.FETCH_FAILED,
    }
)


class Discrepancy(DomainModel):
    kind: DiscrepancyKind
    key: str
    detail: str


class ReconciliationStatus(StrEnum):
    CLEAN = "clean"
    MISMATCH = "mismatch"  # exchange state is known and differs from the engine's
    UNKNOWN = "unknown"  # exchange state could not be established


def status_for(discrepancies: tuple[Discrepancy, ...]) -> ReconciliationStatus:
    if any(d.kind in _UNKNOWN_KINDS for d in discrepancies):
        return ReconciliationStatus.UNKNOWN
    return ReconciliationStatus.MISMATCH if discrepancies else ReconciliationStatus.CLEAN


class ReconciliationReport(DomainModel):
    status: ReconciliationStatus
    checked_at: UtcDatetime
    discrepancies: tuple[Discrepancy, ...] = ()
    account: AccountInfo | None = None
    open_orders: tuple[Order, ...] = ()
    closed_orders: tuple[Order, ...] = ()  # tracked orders found closed on the exchange
    fills: tuple[Fill, ...] = ()  # fills of tracked/open orders, for the engine to apply

    @model_validator(mode="after")
    def _status_matches(self) -> Self:
        if self.status is not status_for(self.discrepancies):
            raise ValueError("status does not match discrepancies")
        return self

    @property
    def entries_allowed(self) -> bool:
        """New entries are permitted only after a fully clean reconciliation."""
        return self.status is ReconciliationStatus.CLEAN


class OrderResolutionOutcome(StrEnum):
    FOUND = "found"
    # Not seen in get-order, open orders or history. NOT proof the order does not exist: the
    # exchange may not expose a fresh order yet. Never treat this as permission to resubmit.
    NOT_FOUND = "not_found"
    UNKNOWN = "unknown"  # a query failed; nothing can be concluded


class OrderResolution(DomainModel):
    outcome: OrderResolutionOutcome
    order: Order | None = None
    fills: tuple[Fill, ...] = ()
    detail: str = ""

    @model_validator(mode="after")
    def _check(self) -> Self:
        if (self.outcome is OrderResolutionOutcome.FOUND) != (self.order is not None):
            raise ValueError("order must be set exactly when outcome is FOUND")
        return self
