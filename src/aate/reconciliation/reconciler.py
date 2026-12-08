"""Read-only reconciliation of exchange state against the engine's expected state.

Runs at startup, after a disconnect, and after an ambiguous order outcome (ai/TRADING_SAFETY.md).
It only reads: it never places, amends or cancels an order, and it cannot move funds.

Fail-closed rules:
- Only a CLEAN report allows new entries (``ReconciliationReport.entries_allowed``).
- Any query that fails, any record that cannot be parsed, any truncated result and any
  contradiction in the exchange data yields UNKNOWN, never CLEAN.
- "Order not found" is never read as "order does not exist": the exchange may not expose a fresh
  order yet. It is reported as unknown and must not be used as permission to resubmit.
- Auth, clock-skew and least-privilege violations are not recoverable by retrying; they propagate
  as exceptions so the operator must act (ADR-005: a withdraw-capable key aborts).
"""

from collections import Counter
from collections.abc import Callable
from decimal import Decimal
from typing import TypeVar

from aate.domain.account import AccountInfo
from aate.domain.enums import OrderStatus
from aate.domain.errors import (
    DataValidationError,
    ExchangeAuthError,
    ExchangeClockSkewError,
    ExchangeError,
    OrderNotFoundError,
    PermissionNotAllowedError,
)
from aate.domain.market import Pair
from aate.domain.orders import Fill, Order
from aate.exchange.private_source import PrivateReadSource, assert_no_withdraw_permission
from aate.exchange.timing import SystemWallClock, WallClock
from aate.logging import get_logger
from aate.reconciliation.models import (
    Discrepancy,
    DiscrepancyKind,
    ExpectedState,
    OrderResolution,
    OrderResolutionOutcome,
    ReconciliationReport,
    ReconciliationStatus,
    TrackedOrder,
    status_for,
)

_log = get_logger("reconciliation")

T = TypeVar("T")

_LIVE = frozenset({OrderStatus.OPEN, OrderStatus.PARTIALLY_FILLED})
# Errors that retrying cannot fix; the operator must act, so they are never swallowed.
_FATAL = (ExchangeAuthError, ExchangeClockSkewError, PermissionNotAllowedError)


def _matches(order: Order, order_id: str | None, client_order_id: str | None) -> bool:
    if order_id is not None and order.order_id == order_id:
        return True
    return client_order_id is not None and order.client_order_id == client_order_id


class Reconciler:
    def __init__(
        self,
        source: PrivateReadSource,
        *,
        wall_clock: WallClock | None = None,
        balance_tolerance: Decimal = Decimal(0),
    ) -> None:
        if balance_tolerance < 0:
            raise ValueError("balance_tolerance must not be negative")
        self._source = source
        self._wall: WallClock = wall_clock if wall_clock is not None else SystemWallClock()
        self._tolerance = balance_tolerance

    # ------------------------------------------------------------ public API

    def reconcile(self, expected: ExpectedState) -> ReconciliationReport:
        found: list[Discrepancy] = []
        open_orders: list[Order] = []
        closed_orders: list[Order] = []
        fills: list[Fill] = []

        account = self._guard("account", self._source.get_account, found)
        if account is not None:
            assert_no_withdraw_permission(account)  # raises; never downgraded to a discrepancy
            self._check_balances(account, expected, found)

        snapshot = self._guard("open_orders", self._source.get_open_orders, found)
        if snapshot is not None:
            for rejection in snapshot.rejected:
                found.append(
                    Discrepancy(
                        kind=DiscrepancyKind.UNPARSEABLE_RECORD,
                        key=rejection.key,
                        detail=f"open order record rejected: {rejection.reason}",
                    )
                )
            open_orders = list(snapshot.orders)
            used = self._match_open_orders(expected, open_orders, found, fills)
            for index, tracked in enumerate(expected.orders):
                if index not in used:
                    self._resolve_missing(tracked, found, closed_orders, fills)

        discrepancies = tuple(found)
        report = ReconciliationReport(
            status=status_for(discrepancies),
            checked_at=self._wall.utcnow(),
            discrepancies=discrepancies,
            account=account,
            open_orders=tuple(open_orders),
            closed_orders=tuple(closed_orders),
            fills=tuple(fills),
        )
        self._log_report(report)
        return report

    def resolve_order(
        self, pair: Pair, *, order_id: str | None = None, client_order_id: str | None = None
    ) -> OrderResolution:
        """Find out what happened to one order, e.g. after a submit timeout. Read-only."""
        if order_id is None and client_order_id is None:
            raise ValueError("order_id or client_order_id is required")
        try:
            order = self._locate(pair, order_id, client_order_id)
            if order is None:
                return OrderResolution(
                    outcome=OrderResolutionOutcome.NOT_FOUND,
                    detail="not visible in get-order, open orders, history (not proof of absence)",
                )
            problems: list[Discrepancy] = []
            fills = self._fills_for(order, problems)
        except _FATAL:
            raise
        except (ExchangeError, DataValidationError) as exc:
            return OrderResolution(
                outcome=OrderResolutionOutcome.UNKNOWN, detail=f"{type(exc).__name__}: {exc}"
            )
        if problems:
            return OrderResolution(
                outcome=OrderResolutionOutcome.UNKNOWN,
                detail="; ".join(p.detail for p in problems),
            )
        return OrderResolution(outcome=OrderResolutionOutcome.FOUND, order=order, fills=fills)

    # ------------------------------------------------------------ helpers

    def _guard(self, key: str, call: Callable[[], T], found: list[Discrepancy]) -> T | None:
        try:
            return call()
        except _FATAL:
            raise
        except (ExchangeError, DataValidationError) as exc:
            found.append(
                Discrepancy(
                    kind=DiscrepancyKind.FETCH_FAILED,
                    key=key,
                    detail=f"{type(exc).__name__}: {exc}",
                )
            )
            return None

    def _check_balances(
        self, account: AccountInfo, expected: ExpectedState, found: list[Discrepancy]
    ) -> None:
        for want in expected.balances:
            balance = account.balance_of(want.currency)
            total = balance.total if balance is not None else Decimal(0)
            if abs(total - want.total) > self._tolerance:
                found.append(
                    Discrepancy(
                        kind=DiscrepancyKind.BALANCE_MISMATCH,
                        key=want.currency,
                        detail=f"exchange total {total}, expected {want.total}",
                    )
                )

    def _compare(self, tracked: TrackedOrder, order: Order, found: list[Discrepancy]) -> None:
        key = order.order_id
        if (order.pair, order.side, order.quantity) != (
            tracked.pair,
            tracked.side,
            tracked.quantity,
        ):
            found.append(
                Discrepancy(
                    kind=DiscrepancyKind.ORDER_ATTRIBUTE_MISMATCH,
                    key=key,
                    detail=(
                        f"exchange {order.pair} {order.side} qty {order.quantity}; "
                        f"expected {tracked.pair} {tracked.side} qty {tracked.quantity}"
                    ),
                )
            )
        if order.filled_quantity != tracked.filled_quantity:
            found.append(
                Discrepancy(
                    kind=DiscrepancyKind.FILLED_QUANTITY_MISMATCH,
                    key=key,
                    detail=(
                        f"exchange filled {order.filled_quantity}, "
                        f"expected {tracked.filled_quantity}"
                    ),
                )
            )

    def _match_open_orders(
        self,
        expected: ExpectedState,
        open_orders: list[Order],
        found: list[Discrepancy],
        fills: list[Fill],
    ) -> set[int]:
        used: set[int] = set()
        for order in open_orders:
            index = next(
                (
                    i
                    for i, t in enumerate(expected.orders)
                    if i not in used and _matches(order, t.order_id, t.client_order_id)
                ),
                None,
            )
            if index is None:
                found.append(
                    Discrepancy(
                        kind=DiscrepancyKind.UNEXPECTED_OPEN_ORDER,
                        key=order.order_id,
                        detail=f"{order.pair} {order.side} qty {order.quantity} is not tracked",
                    )
                )
                continue
            used.add(index)
            if order.status is OrderStatus.UNKNOWN:
                found.append(
                    Discrepancy(
                        kind=DiscrepancyKind.UNKNOWN_ORDER_STATUS,
                        key=order.order_id,
                        detail="exchange reported an unrecognised order status",
                    )
                )
            elif order.status not in _LIVE:
                found.append(
                    Discrepancy(
                        kind=DiscrepancyKind.ORDER_STATE_CONFLICT,
                        key=order.order_id,
                        detail=f"listed as open but status is {order.status}",
                    )
                )
            self._compare(expected.orders[index], order, found)
            fills.extend(self._fills_for(order, found))
        return used

    def _fills_for(self, order: Order, found: list[Discrepancy]) -> tuple[Fill, ...]:
        """Fills of one order, cross-checked against the order's own executed quantity."""
        snapshot = self._guard(
            order.order_id,
            lambda: self._source.get_trades(order.pair, order_id=order.order_id),
            found,
        )
        if snapshot is None:
            return ()
        key = order.order_id
        if snapshot.rejected:
            found.append(
                Discrepancy(
                    kind=DiscrepancyKind.UNPARSEABLE_RECORD,
                    key=key,
                    detail=f"{len(snapshot.rejected)} trade record(s) rejected",
                )
            )
        if snapshot.truncated:
            found.append(
                Discrepancy(
                    kind=DiscrepancyKind.INCOMPLETE_DATA,
                    key=key,
                    detail="trade list reached the page limit; fills may be missing",
                )
            )
        stray = [f for f in snapshot.fills if f.order_id != key or f.side != order.side]
        total = sum((f.quantity for f in snapshot.fills), Decimal(0))
        if stray or total != order.filled_quantity:
            found.append(
                Discrepancy(
                    kind=DiscrepancyKind.FILLS_INCONSISTENT,
                    key=key,
                    detail=(
                        f"fills sum to {total} but order reports executed "
                        f"{order.filled_quantity}; {len(stray)} fill(s) do not belong to it"
                    ),
                )
            )
        return snapshot.fills

    def _locate(
        self, pair: Pair, order_id: str | None, client_order_id: str | None
    ) -> Order | None:
        """Find an order via get-order, then open orders, then history. None if nowhere.

        Raises on any failure or on data that prevents a conclusion (rejected records, truncated
        history), so that "not found" is only returned when the searches were complete.
        """
        try:
            if order_id is not None:
                return self._source.get_order(pair, order_id=order_id)
            return self._source.get_order(pair, client_order_id=client_order_id)
        except OrderNotFoundError:
            pass
        open_snapshot = self._source.get_open_orders(pair)
        for order in open_snapshot.orders:
            if _matches(order, order_id, client_order_id):
                return order
        history = self._source.get_order_history(pair)
        for order in history.orders:
            if _matches(order, order_id, client_order_id):
                return order
        if open_snapshot.rejected or history.rejected:
            raise DataValidationError("unparseable order records; cannot conclude absence")
        if history.truncated:
            raise DataValidationError("order history is truncated; cannot conclude absence")
        return None

    def _resolve_missing(
        self,
        tracked: TrackedOrder,
        found: list[Discrepancy],
        closed_orders: list[Order],
        fills: list[Fill],
    ) -> None:
        """A tracked order is absent from the open list: find out what became of it."""
        key = tracked.order_id or tracked.client_order_id or "<unknown>"
        order = self._guard(
            key,
            lambda: self._locate(tracked.pair, tracked.order_id, tracked.client_order_id),
            found,
        )
        if order is None:
            if not any(d.key == key and d.kind is DiscrepancyKind.FETCH_FAILED for d in found):
                found.append(
                    Discrepancy(
                        kind=DiscrepancyKind.ORDER_NOT_FOUND,
                        key=key,
                        detail="tracked order not visible on the exchange (not proof of absence)",
                    )
                )
            return
        if order.status is OrderStatus.UNKNOWN:
            found.append(
                Discrepancy(
                    kind=DiscrepancyKind.UNKNOWN_ORDER_STATUS,
                    key=key,
                    detail="exchange reported an unrecognised order status",
                )
            )
            return
        if order.status in _LIVE:
            found.append(
                Discrepancy(
                    kind=DiscrepancyKind.ORDER_STATE_CONFLICT,
                    key=key,
                    detail=f"order is {order.status} but absent from the open-orders list",
                )
            )
            return
        closed_orders.append(order)
        found.append(
            Discrepancy(
                kind=DiscrepancyKind.EXPECTED_ORDER_CLOSED,
                key=key,
                detail=(
                    f"order is {order.status} on the exchange, executed {order.filled_quantity} "
                    f"(engine expected it open with {tracked.filled_quantity})"
                ),
            )
        )
        self._compare(tracked, order, found)
        fills.extend(self._fills_for(order, found))

    def _log_report(self, report: ReconciliationReport) -> None:
        counts = dict(Counter(d.kind.value for d in report.discrepancies))
        level = _log.info if report.status is ReconciliationStatus.CLEAN else _log.warning
        level(
            "reconciliation %s",
            report.status.value,
            extra={
                "entries_allowed": report.entries_allowed,
                "discrepancies": counts,
                "open_orders": len(report.open_orders),
            },
        )
