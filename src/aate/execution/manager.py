"""Execution Manager (M3c): the only component that sends or cancels orders.

Flow for an entry (every step fails closed, see ai/TRADING_SAFETY.md):
  authorization + setup match -> no unresolved orders -> fresh live order book -> live ask not
  too far above the setup (anti-FOMO re-check) -> register in the ledger (duplicate guard) ->
  ``consume_setup`` -> persist SUBMIT_SENT -> send -> persist the answer.
- ``consume_setup`` happens BEFORE the send, so a crash or timeout can never allow a second
  order from the same pullback. A refused consumption cancels the unsent order.
- A timeout or any ambiguous answer is UNKNOWN: the order is looked up through the resolver
  (``Reconciler.resolve_order``); "not found" is not proof and never allows a resend.
- Acceptance is not a fill: fills come only from the resolver and are merged into the order.
This module needs no network of its own; the exchange is reached through injected interfaces.
"""

from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Protocol

from aate.config.models import ExecutionConfig
from aate.domain.base import DomainModel
from aate.domain.enums import OrderStatus
from aate.domain.errors import (
    AateError,
    DataValidationError,
    ExchangeAuthError,
    ExchangeClockSkewError,
    ExchangeError,
    OrderRejectedError,
    PermissionNotAllowedError,
)
from aate.domain.market import Pair
from aate.domain.marketdata import OrderBook
from aate.exchange.order_gateway import OrderGateway
from aate.execution.ledger import DuplicateOrderError, OrderLedger
from aate.execution.orders import (
    InvalidOrderTransitionError,
    ManagedOrder,
    OrderNotAuthorizedError,
    OrderState,
    new_entry_order,
)
from aate.logging import get_logger
from aate.reconciliation.models import OrderResolution, OrderResolutionOutcome, TrackedOrder
from aate.risk.models import ApprovedEntry
from aate.strategy.models import Setup, SetupNotUsableError
from aate.strategy.state import ReentryStateStore

_log = get_logger("execution.manager")
_FATAL = (ExchangeAuthError, ExchangeClockSkewError, PermissionNotAllowedError)


class OrderResolver(Protocol):
    """Read-only lookup of one order (``Reconciler`` implements it)."""

    def resolve_order(
        self, pair: Pair, *, order_id: str | None = None, client_order_id: str | None = None
    ) -> OrderResolution: ...


class OrderStore(Protocol):
    def save_order(self, order: ManagedOrder) -> None: ...


class SubmitStatus(StrEnum):
    BLOCKED = "blocked"  # nothing was sent
    ACCEPTED = "accepted"  # the exchange acknowledged the order (not a fill)
    REJECTED = "rejected"  # definitively refused, nothing exists on the exchange
    UNKNOWN = "unknown"  # outcome unclear; entries stay blocked until resolved


class SubmitResult(DomainModel):
    status: SubmitStatus
    order: ManagedOrder | None = None
    reason: str = ""


def _blocked(reason: str, order: ManagedOrder | None = None) -> SubmitResult:
    _log.warning("order blocked: %s", reason)
    return SubmitResult(status=SubmitStatus.BLOCKED, order=order, reason=reason)


class ExecutionManager:
    def __init__(
        self,
        gateway: OrderGateway,
        resolver: OrderResolver,
        ledger: OrderLedger,
        store: OrderStore,
        reentry: ReentryStateStore,
        config: ExecutionConfig,
    ) -> None:
        self._gateway = gateway
        self._resolver = resolver
        self._ledger = ledger
        self._store = store
        self._reentry = reentry
        self._cfg = config

    @property
    def ledger(self) -> OrderLedger:
        return self._ledger

    # ------------------------------------------------------------ entry

    def check_entry(
        self, approved: ApprovedEntry, setup: Setup, book: OrderBook, now: datetime
    ) -> str | None:
        """Reason to block the entry, or None. Pure."""
        if not self._cfg.live_orders_enabled:
            return "live orders are disabled (execution.live_orders_enabled)"
        if now >= approved.expires_at:
            return "the approval has expired"
        if (
            approved.setup_id != setup.setup_id
            or approved.pullback_id != setup.pullback_id
            or approved.pair != setup.pair
            or book.pair != approved.pair
        ):
            return "approval, setup and order book do not belong together"
        if self._ledger.unresolved():
            return "an order with an unknown outcome exists; reconcile first"
        age = (now - book.fetched_at).total_seconds()
        if age < 0 or Decimal(str(age)) > self._cfg.max_book_age_seconds:
            return "order book is stale or from the future"
        ask = book.best_ask
        if ask is None:
            return "order book has no ask"
        drift = ask.price - setup.confirmation_close
        if drift > self._cfg.max_ask_drift_atr * setup.atr:
            return "live ask is too far above the setup (price extension)"
        return None

    def submit_entry(
        self, approved: ApprovedEntry, setup: Setup, book: OrderBook, now: datetime
    ) -> SubmitResult:
        reason = self.check_entry(approved, setup, book, now)
        if reason is not None:
            return _blocked(reason)
        try:
            order = new_entry_order(approved, now)
            self._ledger.register(order)
        except (OrderNotAuthorizedError, DuplicateOrderError) as exc:
            return _blocked(str(exc))
        try:
            self._reentry.consume_setup(setup, now)
        except (SetupNotUsableError, DataValidationError) as exc:
            order = order.cancelled(now)  # never sent, so a clean terminal state
            self._ledger.update(order)
            self._record(order)
            return _blocked(f"setup could not be consumed: {exc}", order)
        return self._send(order, now)

    def submit_exit(self, order: ManagedOrder, now: datetime) -> SubmitResult:
        """Send a protective/closing SELL built by the Position Manager. Not gated by the entry
        checks (an open position must always be protectable), only by the master switch."""
        if not self._cfg.live_orders_enabled:
            return _blocked("live orders are disabled (execution.live_orders_enabled)")
        try:
            self._ledger.register(order)
        except DuplicateOrderError as exc:
            return _blocked(str(exc))
        return self._send(order, now)

    # ------------------------------------------------------------ send / cancel

    def _send(self, order: ManagedOrder, now: datetime) -> SubmitResult:
        self._store.save_order(order)  # the CREATED intent is on disk before SUBMIT_SENT
        order = order.submit_sent(now)
        self._record(order)  # persisted BEFORE the network call
        try:
            ack = self._gateway.submit_limit(
                pair=order.pair,
                side=order.side,
                price=order.price,
                quantity=order.quantity,
                client_order_id=order.client_order_id,
            )
        except OrderRejectedError as exc:
            order = order.rejected(str(exc), now)
            self._record(order)
            return SubmitResult(status=SubmitStatus.REJECTED, order=order, reason=str(exc))
        except (ExchangeError, DataValidationError, ValueError) as exc:
            order = order.mark_unknown(now)
            self._record(order)
            _log.error("submit outcome unknown for %s: %s", order.client_order_id, exc)
            if isinstance(exc, _FATAL):
                raise
            order = self.refresh(order.client_order_id, now)
            return SubmitResult(status=SubmitStatus.UNKNOWN, order=order, reason=str(exc))
        order = order.acknowledged(ack.exchange_order_id, now)
        self._record(order)
        if ack.executed_quantity > 0:
            order = self.refresh(order.client_order_id, now)
        return SubmitResult(status=SubmitStatus.ACCEPTED, order=order)

    def cancel(self, client_order_id: str, now: datetime) -> ManagedOrder:
        order = self._ledger.get(client_order_id)
        if order.state not in (OrderState.OPEN, OrderState.PARTIALLY_FILLED):
            return self.refresh(client_order_id, now)
        order = order.cancel_sent(now)
        self._record(order)
        try:
            self._gateway.cancel_order(pair=order.pair, client_order_id=order.client_order_id)
        except (ExchangeError, DataValidationError, ValueError) as exc:
            order = order.mark_unknown(now)
            self._record(order)
            _log.error("cancel outcome unknown for %s: %s", order.client_order_id, exc)
            if isinstance(exc, _FATAL):
                raise
        return self.refresh(client_order_id, now)

    def cancel_timed_out(self, now: datetime) -> tuple[ManagedOrder, ...]:
        """Cancel resting orders older than ``order_timeout_seconds``."""
        limit = timedelta(seconds=float(self._cfg.order_timeout_seconds))
        out = []
        for order in self._ledger.active():
            if (
                order.state in (OrderState.OPEN, OrderState.PARTIALLY_FILLED)
                and now - order.created_at >= limit
            ):
                out.append(self.cancel(order.client_order_id, now))
        return tuple(out)

    # ------------------------------------------------------------ reconciliation

    def refresh(self, client_order_id: str, now: datetime) -> ManagedOrder:
        """Align one order with what the exchange reports. Anything not provable stays
        UNKNOWN (or unchanged); an order is never resent from here."""
        order = self._ledger.get(client_order_id)
        if order.is_terminal or order.state is OrderState.CREATED:
            return order
        if order.exchange_order_id is not None:
            resolution = self._resolver.resolve_order(order.pair, order_id=order.exchange_order_id)
        else:
            resolution = self._resolver.resolve_order(order.pair, client_order_id=client_order_id)
        if resolution.outcome is not OrderResolutionOutcome.FOUND:
            if order.state in (OrderState.SUBMIT_SENT, OrderState.CANCEL_SENT):
                order = order.mark_unknown(now)
                self._record(order)
            return order
        try:
            updated = self._apply(order, resolution, now)
        except (InvalidOrderTransitionError, AateError) as exc:
            _log.error("exchange view of %s is inconsistent: %s", client_order_id, exc)
            if order.state in (OrderState.SUBMIT_SENT, OrderState.CANCEL_SENT, OrderState.OPEN):
                order = order.mark_unknown(now)
                self._record(order)
            return order
        self._record(updated)
        return updated

    def refresh_active(self, now: datetime) -> tuple[ManagedOrder, ...]:
        return tuple(self.refresh(o.client_order_id, now) for o in self._ledger.active())

    @staticmethod
    def _apply(order: ManagedOrder, resolution: OrderResolution, now: datetime) -> ManagedOrder:
        view = resolution.order
        assert view is not None
        if view.status is OrderStatus.REJECTED and not resolution.fills:
            if order.state is OrderState.UNKNOWN or order.state is OrderState.SUBMIT_SENT:
                return order.rejected("rejected by exchange", now)
        if order.exchange_order_id is None:
            order = order.acknowledged(view.order_id, now)
        if resolution.fills:
            order = order.with_fills(resolution.fills, now)
        return order.apply_exchange_view(view, now)

    def _record(self, order: ManagedOrder) -> None:
        self._ledger.update(order)
        self._store.save_order(order)

    def tracked_orders(self) -> tuple[TrackedOrder, ...]:
        """Active orders as the Reconciler's ``ExpectedState.orders`` (so a persisted, recovered
        ledger can reach a CLEAN report instead of every exchange order being 'unexpected')."""
        return tuple(
            TrackedOrder(
                pair=o.pair,
                side=o.side,
                quantity=o.quantity,
                filled_quantity=o.filled_quantity,
                order_id=o.exchange_order_id,
                client_order_id=o.client_order_id,
            )
            for o in self._ledger.active()
        )
