"""Order lifecycle state machine (M3b). Pure: no network, no persistence.

A ``ManagedOrder`` is an immutable record; every change returns a new object and is checked
against a transition table. Principles (ai/TRADING_SAFETY.md):
- An API success is not proof of a fill: FILLED requires fills that add up to the full quantity.
- A timeout is an unknown outcome (UNKNOWN). An order that was ever sent is never resubmitted;
  it is resolved from the exchange (``apply_exchange_view``) or by reconciliation.
- Fills are de-duplicated by id and can only accumulate; actual fees come from the fills.
Submission itself (M3c/M3e) is not here; there is no way to build an order without an
``ApprovedEntry`` from the Risk Engine.
"""

import hashlib
import re
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Self

from pydantic import Field, model_validator

from aate.domain.base import DomainModel
from aate.domain.enums import OrderStatus, OrderType, Side
from aate.domain.errors import AateError
from aate.domain.market import Pair
from aate.domain.orders import Fill, Order
from aate.domain.types import PositiveDec, UtcDatetime
from aate.risk.models import ApprovedEntry


class OrderState(StrEnum):
    CREATED = "created"  # intent exists, nothing sent
    SUBMIT_SENT = "submit_sent"  # request sent, outcome not yet known
    OPEN = "open"
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"  # terminal
    CANCEL_SENT = "cancel_sent"
    CANCELLED = "cancelled"  # terminal; may carry partial fills
    REJECTED = "rejected"  # terminal; definitive rejection, never any fill
    UNKNOWN = "unknown"  # outcome unclear; blocks new entries until resolved


# Indodax: client order id is alphanumeric plus "_" and "-", at most 36 characters.
CLIENT_ORDER_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,36}")
ENTRY_ID_PREFIX = "aate-"  # 5 + 31 hex characters of the authorization id = 36
EXIT_ID_PREFIX = "aatx-"

TERMINAL_STATES = frozenset({OrderState.FILLED, OrderState.CANCELLED, OrderState.REJECTED})

_S = OrderState
_ALLOWED: dict[OrderState, frozenset[OrderState]] = {
    _S.CREATED: frozenset({_S.SUBMIT_SENT, _S.CANCELLED}),
    _S.SUBMIT_SENT: frozenset(
        {_S.OPEN, _S.PARTIALLY_FILLED, _S.FILLED, _S.CANCELLED, _S.REJECTED, _S.UNKNOWN}
    ),
    _S.OPEN: frozenset({_S.PARTIALLY_FILLED, _S.FILLED, _S.CANCEL_SENT, _S.CANCELLED, _S.UNKNOWN}),
    _S.PARTIALLY_FILLED: frozenset({_S.FILLED, _S.CANCEL_SENT, _S.CANCELLED, _S.UNKNOWN}),
    _S.CANCEL_SENT: frozenset({_S.OPEN, _S.PARTIALLY_FILLED, _S.FILLED, _S.CANCELLED, _S.UNKNOWN}),
    _S.UNKNOWN: frozenset({_S.OPEN, _S.PARTIALLY_FILLED, _S.FILLED, _S.CANCELLED, _S.REJECTED}),
    _S.FILLED: frozenset(),
    _S.CANCELLED: frozenset(),
    _S.REJECTED: frozenset(),
}


def can_transition(old: OrderState, new: OrderState) -> bool:
    """Same state is allowed (fills may update an order without changing its state)."""
    return old is new or new in _ALLOWED[old]


class InvalidOrderTransitionError(AateError):
    """An event is not allowed in the order's current state, or contradicts its records."""


class OrderNotAuthorizedError(AateError):
    """No valid Risk Engine approval backs this order (for example it has expired)."""


class ManagedOrder(DomainModel):
    client_order_id: str = Field(min_length=1)
    authorization_id: str = Field(min_length=1)
    pair: Pair
    side: Side
    order_type: OrderType = OrderType.LIMIT
    price: PositiveDec
    quantity: PositiveDec
    state: OrderState = OrderState.CREATED
    exchange_order_id: str | None = Field(default=None, min_length=1)
    fills: tuple[Fill, ...] = ()
    reject_reason: str | None = None
    created_at: UtcDatetime
    updated_at: UtcDatetime

    @model_validator(mode="after")
    def _check(self) -> Self:
        if not CLIENT_ORDER_ID_RE.fullmatch(self.client_order_id):
            raise ValueError("client order id must be 1-36 characters of A-Z a-z 0-9 _ -")
        ids = [f.fill_id for f in self.fills]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate fill id")
        if self.filled_quantity > self.quantity:
            raise ValueError("fills exceed the order quantity")
        if self.fills and self.exchange_order_id is None:
            raise ValueError("fills require an exchange order id")
        for f in self.fills:
            if f.order_id != self.exchange_order_id or f.pair != self.pair or f.side != self.side:
                raise ValueError(f"fill {f.fill_id} does not belong to this order")
        if self.state is OrderState.REJECTED and self.fills:
            raise ValueError("a rejected order cannot have fills")
        if self.state is OrderState.FILLED and self.filled_quantity != self.quantity:
            raise ValueError("FILLED requires fills that add up to the full quantity")
        if self.state is OrderState.PARTIALLY_FILLED and not self.fills:
            raise ValueError("PARTIALLY_FILLED requires fills")
        if self.state in (OrderState.OPEN, OrderState.CANCEL_SENT, OrderState.PARTIALLY_FILLED):
            if self.exchange_order_id is None:
                raise ValueError(f"{self.state.value} requires an exchange order id")
        if self.updated_at < self.created_at:
            raise ValueError("updated_at is earlier than created_at")
        return self

    # --- derived values -----------------------------------------------------------------
    @property
    def filled_quantity(self) -> Decimal:
        return sum((f.quantity for f in self.fills), Decimal(0))

    @property
    def remaining_quantity(self) -> Decimal:
        return self.quantity - self.filled_quantity

    @property
    def average_fill_price(self) -> Decimal | None:
        qty = self.filled_quantity
        if qty == 0:
            return None
        return sum((f.notional for f in self.fills), Decimal(0)) / qty

    @property
    def fees_by_currency(self) -> dict[str, Decimal]:
        """Actual fees paid, taken from the fills (never estimated)."""
        totals: dict[str, Decimal] = defaultdict(Decimal)
        for f in self.fills:
            totals[f.fee_currency] += f.fee
        return dict(totals)

    @property
    def is_terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    @property
    def may_submit(self) -> bool:
        """True only before anything was sent. After a send, even a timed-out one, never again."""
        return self.state is OrderState.CREATED

    # --- events -------------------------------------------------------------------------
    def _next(self, state: OrderState, now: datetime, **changes: object) -> Self:
        if not can_transition(self.state, state):
            raise InvalidOrderTransitionError(
                f"{self.client_order_id}: {self.state.value} -> {state.value} is not allowed"
            )
        return type(self)(**{**dict(self), "state": state, "updated_at": now, **changes})

    def submit_sent(self, now: datetime) -> Self:
        return self._next(OrderState.SUBMIT_SENT, now)

    def mark_unknown(self, now: datetime) -> Self:
        """Timeout or ambiguous outcome of a submit or cancel."""
        return self._next(OrderState.UNKNOWN, now)

    def acknowledged(self, exchange_order_id: str, now: datetime) -> Self:
        if self.state not in (OrderState.SUBMIT_SENT, OrderState.UNKNOWN):
            raise InvalidOrderTransitionError(f"{self.client_order_id}: cannot acknowledge now")
        self._same_exchange_id(exchange_order_id)
        return self._next(OrderState.OPEN, now, exchange_order_id=exchange_order_id)

    def rejected(self, reason: str, now: datetime) -> Self:
        """Definitive rejection only; a timeout is ``mark_unknown``."""
        return self._next(OrderState.REJECTED, now, reject_reason=reason)

    def cancel_sent(self, now: datetime) -> Self:
        return self._next(OrderState.CANCEL_SENT, now)

    def cancelled(self, now: datetime) -> Self:
        """Partial fills already recorded are kept."""
        return self._next(OrderState.CANCELLED, now)

    def with_fills(self, fills: tuple[Fill, ...], now: datetime) -> Self:
        """Merge fills. Known fill ids must be identical; the total can only grow."""
        if self.is_terminal and self.state is not OrderState.CANCELLED:
            raise InvalidOrderTransitionError(
                f"{self.client_order_id}: order is {self.state.value}"
            )
        known = {f.fill_id: f for f in self.fills}
        merged = list(self.fills)
        for f in fills:
            old = known.get(f.fill_id)
            if old is None:
                known[f.fill_id] = f
                merged.append(f)
            elif old != f:
                raise InvalidOrderTransitionError(f"fill {f.fill_id} changed between reports")
        if len(merged) == len(self.fills):
            return self
        total = sum((f.quantity for f in merged), Decimal(0))
        if total > self.quantity:
            raise InvalidOrderTransitionError(f"{self.client_order_id}: fills exceed quantity")
        if self.state is OrderState.CANCELLED:
            return self._next(OrderState.CANCELLED, now, fills=tuple(merged))
        if total == self.quantity:
            state = OrderState.FILLED
        elif self.state in (OrderState.CANCEL_SENT, OrderState.UNKNOWN):
            state = self.state
        else:
            state = OrderState.PARTIALLY_FILLED
        return self._next(state, now, fills=tuple(merged))

    def apply_exchange_view(self, view: Order, now: datetime) -> Self:
        """Align with the exchange's report of this order. Anything that cannot be confirmed by
        recorded fills becomes UNKNOWN (fail closed) rather than being believed."""
        if view.pair != self.pair or view.side != self.side or view.quantity != self.quantity:
            raise InvalidOrderTransitionError(f"{self.client_order_id}: exchange view differs")
        if view.price is not None and view.price != self.price:
            raise InvalidOrderTransitionError(f"{self.client_order_id}: price differs")
        self._same_exchange_id(view.order_id)
        have = self.filled_quantity
        status = view.status
        if status is OrderStatus.OPEN and have == 0 == view.filled_quantity:
            target = OrderState.OPEN
        elif status is OrderStatus.PARTIALLY_FILLED and have == view.filled_quantity > 0:
            target = OrderState.PARTIALLY_FILLED
        elif status is OrderStatus.FILLED and have == self.quantity:
            target = OrderState.FILLED
        elif status is OrderStatus.CANCELLED and have == view.filled_quantity:
            target = OrderState.CANCELLED
        elif status is OrderStatus.REJECTED and have == 0 == view.filled_quantity:
            target = OrderState.REJECTED
        else:
            target = OrderState.UNKNOWN  # unknown status, or fills not (yet) matching the view
        if target is self.state:
            return self
        if self.state is OrderState.CANCEL_SENT and target is OrderState.OPEN:
            return self._next(OrderState.OPEN, now, exchange_order_id=view.order_id)
        if target is OrderState.UNKNOWN and self.state in (
            OrderState.CREATED,
            OrderState.SUBMIT_SENT,
        ):
            return self._next(OrderState.UNKNOWN, now, exchange_order_id=view.order_id)
        reason = {"reject_reason": "rejected by exchange"} if target is OrderState.REJECTED else {}
        return self._next(target, now, exchange_order_id=view.order_id, **reason)

    def _same_exchange_id(self, exchange_order_id: str) -> None:
        if self.exchange_order_id is not None and self.exchange_order_id != exchange_order_id:
            raise InvalidOrderTransitionError(f"{self.client_order_id}: exchange id changed")


def entry_client_order_id(approved: ApprovedEntry) -> str:
    return f"{ENTRY_ID_PREFIX}{approved.authorization_id[:31]}"


def new_entry_order(approved: ApprovedEntry, now: datetime) -> ManagedOrder:
    """Create the order intent for a Risk Engine approval. The client order id is derived from
    the approval, so the same approval always yields the same id (idempotent). Its format is not
    verified live; the documented rule (alphanumeric, _ and -, max 36 characters) is enforced."""
    if now >= approved.expires_at:
        raise OrderNotAuthorizedError("the approval has expired")
    return ManagedOrder(
        client_order_id=entry_client_order_id(approved),
        authorization_id=approved.authorization_id,
        pair=approved.pair,
        side=approved.side,
        order_type=approved.order_type,
        price=approved.limit_price,
        quantity=approved.quantity,
        created_at=now,
        updated_at=now,
    )


def new_exit_order(
    *,
    position_id: str,
    sequence: int,
    pair: Pair,
    price: Decimal,
    quantity: Decimal,
    now: datetime,
) -> ManagedOrder:
    """A limit SELL that closes (part of) a position. ``sequence`` numbers the attempts for one
    position, so a retried exit gets a fresh id while the same attempt always gets the same one."""
    authorization_id = f"exit:{position_id}:{sequence}"
    digest = hashlib.sha256(authorization_id.encode()).hexdigest()[:31]
    return ManagedOrder(
        client_order_id=f"{EXIT_ID_PREFIX}{digest}",
        authorization_id=authorization_id,
        pair=pair,
        side=Side.SELL,
        order_type=OrderType.LIMIT,
        price=price,
        quantity=quantity,
        created_at=now,
        updated_at=now,
    )
