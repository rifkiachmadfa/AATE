"""Exchange-agnostic order SUBMISSION interface (M3c).

Deliberately separate from ``PrivateReadSource`` (read-only, ADR-008): only the Execution Manager
may hold an ``OrderGateway``. Error contract every implementation must keep:
- ``OrderRejectedError``: the exchange definitively did not accept the request.
- ``ExchangeTimeoutError`` (and any other error): the outcome is UNKNOWN; reconcile, never retry.
"""

from typing import Protocol

from aate.domain.base import DomainModel
from aate.domain.enums import OrderType, Side
from aate.domain.market import Pair
from aate.domain.types import NonNegDec, PositiveDec


class SubmitAck(DomainModel):
    """The exchange accepted a request. Acceptance is NOT a fill (``executed_quantity`` may be
    non-zero for an order that crossed the book; the fills themselves come from reconciliation)."""

    exchange_order_id: str
    client_order_id: str
    pair: Pair
    side: Side
    order_type: OrderType
    price: PositiveDec | None
    quantity: PositiveDec
    executed_quantity: NonNegDec


class CancelAck(DomainModel):
    """The exchange processed a cancel request. The final state still comes from the order view."""

    exchange_order_id: str
    client_order_id: str | None
    executed_quantity: NonNegDec


class OrderGateway(Protocol):
    def submit_limit(
        self,
        *,
        pair: Pair,
        side: Side,
        price: PositiveDec,
        quantity: PositiveDec,
        client_order_id: str,
    ) -> SubmitAck: ...

    def cancel_order(self, *, pair: Pair, client_order_id: str) -> CancelAck: ...
