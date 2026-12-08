"""Reconciler behaviour against a scripted in-memory source (no network)."""

from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from aate.domain import (
    AccountInfo,
    Balance,
    ExchangeAuthError,
    ExchangeClockSkewError,
    ExchangeProtocolError,
    ExchangeTimeoutError,
    Fill,
    FillsSnapshot,
    Order,
    OrderNotFoundError,
    OrdersSnapshot,
    OrderStatus,
    OrderType,
    Pair,
    PermissionNotAllowedError,
    Rejection,
    Side,
)
from aate.reconciliation import (
    Discrepancy,
    DiscrepancyKind,
    ExpectedBalance,
    ExpectedState,
    OrderResolution,
    OrderResolutionOutcome,
    Reconciler,
    ReconciliationReport,
    ReconciliationStatus,
    TrackedOrder,
)

NOW = datetime(2026, 12, 8, 10, 0, 0, tzinfo=UTC)
BTC = Pair.parse("btc_idr")
ETH = Pair.parse("eth_idr")
OID = "btcidr-limit-6423"


class Clock:
    def utcnow(self) -> datetime:
        return NOW


def make_order(**kw: Any) -> Order:
    data: dict[str, Any] = {
        "order_id": OID,
        "client_order_id": "cid-1",
        "pair": BTC,
        "side": Side.BUY,
        "order_type": OrderType.LIMIT,
        "status": OrderStatus.OPEN,
        "price": "117000000",
        "quantity": "0.01",
        "filled_quantity": "0",
        "created_at": NOW,
    }
    data.update(kw)
    return Order(**data)


def make_fill(**kw: Any) -> Fill:
    data: dict[str, Any] = {
        "fill_id": "t1",
        "order_id": OID,
        "pair": BTC,
        "side": Side.BUY,
        "price": "117000000",
        "quantity": "0.01",
        "fee": "468",
        "fee_currency": "idr",
        "timestamp": NOW,
    }
    data.update(kw)
    return Fill(**data)


def make_account(**kw: Any) -> AccountInfo:
    data: dict[str, Any] = {
        "can_trade": True,
        "can_withdraw": False,
        "can_withdraw_fiat": False,
        "balances": (
            Balance(currency="idr", available="900000", hold="100000"),
            Balance(currency="btc", available="0.002"),
        ),
    }
    data.update(kw)
    return AccountInfo(**data)


def tracked(**kw: Any) -> TrackedOrder:
    data: dict[str, Any] = {"pair": BTC, "side": Side.BUY, "quantity": "0.01", "order_id": OID}
    data.update(kw)
    return TrackedOrder(**data)


class FakeSource:
    """Implements PrivateReadSource only. Any other call raises AttributeError, so a test fails
    if the reconciler ever tries to do something other than read."""

    def __init__(self) -> None:
        self.account: Any = make_account()
        self.open_orders: Any = OrdersSnapshot()
        self.orders: dict[str, Any] = {}  # id or client id -> Order | Exception
        self.history: Any = OrdersSnapshot()
        self.trades: dict[str, Any] = {}  # full order id -> FillsSnapshot | Exception
        self.calls: list[str] = []

    @staticmethod
    def _value(value: Any) -> Any:
        if isinstance(value, Exception):
            raise value
        return value

    def get_account(self) -> AccountInfo:
        self.calls.append("account")
        return self._value(self.account)  # type: ignore[no-any-return]

    def get_open_orders(self, pair: Pair | None = None) -> OrdersSnapshot:
        self.calls.append("open_orders")
        return self._value(self.open_orders)  # type: ignore[no-any-return]

    def get_order(
        self, pair: Pair, *, order_id: str | None = None, client_order_id: str | None = None
    ) -> Order:
        self.calls.append("get_order")
        key = order_id or client_order_id or ""
        if key not in self.orders:
            raise OrderNotFoundError("not found")
        return self._value(self.orders[key])  # type: ignore[no-any-return]

    def get_order_history(
        self,
        pair: Pair,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int | None = None,
    ) -> OrdersSnapshot:
        self.calls.append("history")
        return self._value(self.history)  # type: ignore[no-any-return]

    def get_trades(
        self,
        pair: Pair,
        *,
        order_id: str | None = None,
        client_order_id: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int | None = None,
    ) -> FillsSnapshot:
        self.calls.append("trades")
        return self._value(self.trades.get(order_id or "", FillsSnapshot()))  # type: ignore[no-any-return]


@pytest.fixture
def source() -> FakeSource:
    return FakeSource()


@pytest.fixture
def reconcile(source: FakeSource) -> Callable[..., ReconciliationReport]:
    def run(expected: ExpectedState | None = None, **kw: Any) -> ReconciliationReport:
        return Reconciler(source, wall_clock=Clock(), **kw).reconcile(expected or ExpectedState())

    return run


def kinds(report: ReconciliationReport) -> set[DiscrepancyKind]:
    return {d.kind for d in report.discrepancies}


def snap(*orders: Order, **kw: Any) -> OrdersSnapshot:
    return OrdersSnapshot(orders=orders, **kw)


def fills(*items: Fill, **kw: Any) -> FillsSnapshot:
    return FillsSnapshot(fills=items, **kw)


# ------------------------------------------------------------ clean


def test_fresh_start_with_nothing_open_is_clean(reconcile: Callable[..., Any]) -> None:
    report = reconcile()
    assert report.status is ReconciliationStatus.CLEAN and report.entries_allowed
    assert report.account is not None and report.discrepancies == ()
    assert report.checked_at == NOW


def test_tracked_order_matching_the_exchange_is_clean(
    source: FakeSource, reconcile: Callable[..., Any]
) -> None:
    order = make_order(status=OrderStatus.PARTIALLY_FILLED, filled_quantity="0.004")
    source.open_orders = snap(order)
    source.trades[OID] = fills(make_fill(quantity="0.004"))
    report = reconcile(ExpectedState(orders=(tracked(filled_quantity="0.004"),)))
    assert report.status is ReconciliationStatus.CLEAN and report.entries_allowed
    assert report.open_orders == (order,) and len(report.fills) == 1


def test_matching_by_client_order_id_only(
    source: FakeSource, reconcile: Callable[..., Any]
) -> None:
    source.open_orders = snap(make_order())
    report = reconcile(ExpectedState(orders=(tracked(order_id=None, client_order_id="cid-1"),)))
    assert report.status is ReconciliationStatus.CLEAN


def test_matching_balances_are_clean(reconcile: Callable[..., Any]) -> None:
    expected = ExpectedState(
        balances=(
            ExpectedBalance(currency="idr", total="1000000"),
            ExpectedBalance(currency="btc", total="0.002"),
        )
    )
    assert reconcile(expected).status is ReconciliationStatus.CLEAN


# ------------------------------------------------------------ known mismatches (MISMATCH)


def test_unexpected_open_order_blocks_entries(
    source: FakeSource, reconcile: Callable[..., Any]
) -> None:
    source.open_orders = snap(make_order())
    report = reconcile()
    assert report.status is ReconciliationStatus.MISMATCH and not report.entries_allowed
    assert kinds(report) == {DiscrepancyKind.UNEXPECTED_OPEN_ORDER}


def test_second_exchange_order_for_one_tracked_order_is_unexpected(
    source: FakeSource, reconcile: Callable[..., Any]
) -> None:
    source.open_orders = snap(
        make_order(), make_order(order_id="btcidr-limit-9", client_order_id="cid-1")
    )
    report = reconcile(ExpectedState(orders=(tracked(),)))
    assert DiscrepancyKind.UNEXPECTED_OPEN_ORDER in kinds(report) and not report.entries_allowed


def test_filled_quantity_mismatch(source: FakeSource, reconcile: Callable[..., Any]) -> None:
    source.open_orders = snap(
        make_order(status=OrderStatus.PARTIALLY_FILLED, filled_quantity="0.005")
    )
    source.trades[OID] = fills(make_fill(quantity="0.005"))
    report = reconcile(ExpectedState(orders=(tracked(filled_quantity="0.002"),)))
    assert kinds(report) == {DiscrepancyKind.FILLED_QUANTITY_MISMATCH}
    assert report.status is ReconciliationStatus.MISMATCH


@pytest.mark.parametrize(
    "override",
    [{"side": Side.SELL}, {"quantity": "0.02"}, {"pair": ETH}],
)
def test_attribute_mismatch(
    override: dict[str, Any], source: FakeSource, reconcile: Callable[..., Any]
) -> None:
    source.open_orders = snap(make_order())
    report = reconcile(ExpectedState(orders=(tracked(**override),)))
    assert DiscrepancyKind.ORDER_ATTRIBUTE_MISMATCH in kinds(report) and not report.entries_allowed


def test_balance_mismatch_and_absent_currency(reconcile: Callable[..., Any]) -> None:
    report = reconcile(
        ExpectedState(
            balances=(
                ExpectedBalance(currency="idr", total="999999"),
                ExpectedBalance(currency="eth", total="1"),  # absent on exchange => total 0
            )
        )
    )
    assert kinds(report) == {DiscrepancyKind.BALANCE_MISMATCH}
    assert {d.key for d in report.discrepancies} == {"idr", "eth"}
    assert not report.entries_allowed


def test_balance_tolerance_is_explicit_and_bounded(reconcile: Callable[..., Any]) -> None:
    expected = ExpectedState(balances=(ExpectedBalance(currency="idr", total="1000001"),))
    assert reconcile(expected).status is ReconciliationStatus.MISMATCH  # strict by default
    assert reconcile(expected, balance_tolerance=Decimal(1)).status is ReconciliationStatus.CLEAN
    assert (
        reconcile(expected, balance_tolerance=Decimal("0.5")).status
        is ReconciliationStatus.MISMATCH
    )
    with pytest.raises(ValueError):
        Reconciler(FakeSource(), balance_tolerance=Decimal(-1))


# ------------------------------------------------------------ tracked order missing from open list


def test_order_filled_while_offline_is_a_mismatch_with_details(
    source: FakeSource, reconcile: Callable[..., Any]
) -> None:
    done = make_order(status=OrderStatus.FILLED, filled_quantity="0.01")
    source.orders[OID] = done
    source.trades[OID] = fills(make_fill())
    report = reconcile(ExpectedState(orders=(tracked(filled_quantity="0.004"),)))
    assert DiscrepancyKind.EXPECTED_ORDER_CLOSED in kinds(report)
    assert report.status is ReconciliationStatus.MISMATCH and not report.entries_allowed
    assert report.closed_orders == (done,) and report.fills == (make_fill(),)


def test_cancelled_offline_with_no_fill(source: FakeSource, reconcile: Callable[..., Any]) -> None:
    source.orders[OID] = make_order(status=OrderStatus.CANCELLED)
    report = reconcile(ExpectedState(orders=(tracked(),)))
    assert kinds(report) == {DiscrepancyKind.EXPECTED_ORDER_CLOSED}
    assert report.closed_orders[0].status is OrderStatus.CANCELLED


def test_missing_order_found_in_history_after_get_order_miss(
    source: FakeSource, reconcile: Callable[..., Any]
) -> None:
    source.history = snap(make_order(status=OrderStatus.CANCELLED))
    report = reconcile(ExpectedState(orders=(tracked(),)))
    assert kinds(report) == {DiscrepancyKind.EXPECTED_ORDER_CLOSED}
    assert "history" in source.calls


def test_order_not_found_anywhere_is_unknown_not_absent(
    source: FakeSource, reconcile: Callable[..., Any]
) -> None:
    report = reconcile(ExpectedState(orders=(tracked(),)))
    assert kinds(report) == {DiscrepancyKind.ORDER_NOT_FOUND}
    assert report.status is ReconciliationStatus.UNKNOWN and not report.entries_allowed


def test_order_live_but_absent_from_open_list_is_a_conflict(
    source: FakeSource, reconcile: Callable[..., Any]
) -> None:
    source.orders[OID] = make_order(status=OrderStatus.OPEN)
    report = reconcile(ExpectedState(orders=(tracked(),)))
    assert kinds(report) == {DiscrepancyKind.ORDER_STATE_CONFLICT}
    assert report.status is ReconciliationStatus.UNKNOWN


def test_missing_order_with_unrecognised_status_is_unknown(
    source: FakeSource, reconcile: Callable[..., Any]
) -> None:
    source.orders[OID] = make_order(status=OrderStatus.UNKNOWN)
    assert kinds(reconcile(ExpectedState(orders=(tracked(),)))) == {
        DiscrepancyKind.UNKNOWN_ORDER_STATUS
    }


def test_absence_cannot_be_concluded_from_truncated_history(
    source: FakeSource, reconcile: Callable[..., Any]
) -> None:
    source.history = snap(truncated=True)
    report = reconcile(ExpectedState(orders=(tracked(),)))
    assert kinds(report) == {DiscrepancyKind.FETCH_FAILED}
    assert report.status is ReconciliationStatus.UNKNOWN


def test_absence_cannot_be_concluded_with_unparseable_records(
    source: FakeSource, reconcile: Callable[..., Any]
) -> None:
    source.history = snap(rejected=(Rejection(key="x", reason="bad"),))
    report = reconcile(ExpectedState(orders=(tracked(),)))
    assert report.status is ReconciliationStatus.UNKNOWN


# ------------------------------------------------------------ unknown state (fail-closed)


def test_unrecognised_status_on_open_order_is_unknown(
    source: FakeSource, reconcile: Callable[..., Any]
) -> None:
    source.open_orders = snap(make_order(status=OrderStatus.UNKNOWN))
    report = reconcile(ExpectedState(orders=(tracked(),)))
    assert DiscrepancyKind.UNKNOWN_ORDER_STATUS in kinds(report)
    assert report.status is ReconciliationStatus.UNKNOWN


def test_terminal_status_inside_open_list_is_a_conflict(
    source: FakeSource, reconcile: Callable[..., Any]
) -> None:
    source.open_orders = snap(make_order(status=OrderStatus.CANCELLED))
    report = reconcile(ExpectedState(orders=(tracked(),)))
    assert DiscrepancyKind.ORDER_STATE_CONFLICT in kinds(report)


def test_unparseable_open_order_record_is_unknown(
    source: FakeSource, reconcile: Callable[..., Any]
) -> None:
    source.open_orders = snap(
        rejected=(Rejection(key="btcusdt-limit-1", reason="not an IDR pair"),)
    )
    report = reconcile()
    assert kinds(report) == {DiscrepancyKind.UNPARSEABLE_RECORD}
    assert report.status is ReconciliationStatus.UNKNOWN and not report.entries_allowed


@pytest.mark.parametrize("error", [ExchangeTimeoutError("t"), ExchangeProtocolError("p")])
def test_failed_open_orders_query_is_unknown(
    error: Exception, source: FakeSource, reconcile: Callable[..., Any]
) -> None:
    source.open_orders = error
    report = reconcile(ExpectedState(orders=(tracked(),)))
    assert kinds(report) == {DiscrepancyKind.FETCH_FAILED}
    assert report.status is ReconciliationStatus.UNKNOWN and not report.entries_allowed
    assert report.account is not None  # what could be learned is still returned


def test_failed_account_query_is_unknown_and_skips_balances(
    source: FakeSource, reconcile: Callable[..., Any]
) -> None:
    source.account = ExchangeTimeoutError("t")
    report = reconcile(ExpectedState(balances=(ExpectedBalance(currency="idr", total="1"),)))
    assert report.status is ReconciliationStatus.UNKNOWN and report.account is None


def test_fills_that_do_not_add_up_are_unknown(
    source: FakeSource, reconcile: Callable[..., Any]
) -> None:
    source.open_orders = snap(
        make_order(status=OrderStatus.PARTIALLY_FILLED, filled_quantity="0.004")
    )
    source.trades[OID] = fills(make_fill(quantity="0.003"))
    report = reconcile(ExpectedState(orders=(tracked(filled_quantity="0.004"),)))
    assert kinds(report) == {DiscrepancyKind.FILLS_INCONSISTENT}
    assert report.status is ReconciliationStatus.UNKNOWN


def test_fill_not_belonging_to_the_order_is_inconsistent(
    source: FakeSource, reconcile: Callable[..., Any]
) -> None:
    source.open_orders = snap(
        make_order(status=OrderStatus.PARTIALLY_FILLED, filled_quantity="0.004")
    )
    source.trades[OID] = fills(make_fill(quantity="0.004", side=Side.SELL))
    report = reconcile(ExpectedState(orders=(tracked(filled_quantity="0.004"),)))
    assert DiscrepancyKind.FILLS_INCONSISTENT in kinds(report)


def test_fills_appearing_for_an_order_reported_unfilled_are_caught(
    source: FakeSource, reconcile: Callable[..., Any]
) -> None:
    source.open_orders = snap(make_order())  # executed 0
    source.trades[OID] = fills(make_fill(quantity="0.002"))
    report = reconcile(ExpectedState(orders=(tracked(),)))
    assert DiscrepancyKind.FILLS_INCONSISTENT in kinds(report)


def test_truncated_or_unparseable_trades_are_incomplete(
    source: FakeSource, reconcile: Callable[..., Any]
) -> None:
    source.open_orders = snap(make_order())
    source.trades[OID] = fills(truncated=True, rejected=(Rejection(key="t9", reason="bad"),))
    report = reconcile(ExpectedState(orders=(tracked(),)))
    assert {DiscrepancyKind.INCOMPLETE_DATA, DiscrepancyKind.UNPARSEABLE_RECORD} <= kinds(report)
    assert report.status is ReconciliationStatus.UNKNOWN


def test_trades_query_failure_is_unknown(source: FakeSource, reconcile: Callable[..., Any]) -> None:
    source.open_orders = snap(make_order())
    source.trades[OID] = ExchangeTimeoutError("t")
    report = reconcile(ExpectedState(orders=(tracked(),)))
    assert kinds(report) == {DiscrepancyKind.FETCH_FAILED}


def test_unknown_outranks_mismatch(source: FakeSource, reconcile: Callable[..., Any]) -> None:
    source.open_orders = snap(make_order(order_id="btcidr-limit-1"))  # unexpected => mismatch
    report = reconcile(ExpectedState(orders=(tracked(),)))  # tracked one not found => unknown
    assert {DiscrepancyKind.UNEXPECTED_OPEN_ORDER, DiscrepancyKind.ORDER_NOT_FOUND} <= kinds(report)
    assert report.status is ReconciliationStatus.UNKNOWN


# ------------------------------------------------------------ non-recoverable conditions raise


def test_withdraw_permission_aborts(source: FakeSource, reconcile: Callable[..., Any]) -> None:
    source.account = make_account(can_withdraw=True)
    with pytest.raises(PermissionNotAllowedError, match="withdraw"):
        reconcile()


def test_fiat_withdraw_permission_aborts(source: FakeSource, reconcile: Callable[..., Any]) -> None:
    source.account = make_account(can_withdraw_fiat=True)
    with pytest.raises(PermissionNotAllowedError):
        reconcile()


@pytest.mark.parametrize("error", [ExchangeAuthError("a"), ExchangeClockSkewError("c")])
def test_auth_and_clock_errors_propagate(
    error: Exception, source: FakeSource, reconcile: Callable[..., Any]
) -> None:
    source.account = error
    with pytest.raises(type(error)):
        reconcile()
    source.account = make_account()
    source.open_orders = error
    with pytest.raises(type(error)):
        reconcile()


def test_trade_permission_alone_is_allowed(
    source: FakeSource, reconcile: Callable[..., Any]
) -> None:
    source.account = make_account(can_trade=True)
    assert reconcile().status is ReconciliationStatus.CLEAN


# ------------------------------------------------------------ models


def test_report_status_must_match_discrepancies() -> None:
    clean_but_has_problem = (
        Discrepancy(kind=DiscrepancyKind.BALANCE_MISMATCH, key="idr", detail="x"),
    )
    with pytest.raises(ValidationError):
        ReconciliationReport(
            status=ReconciliationStatus.CLEAN, checked_at=NOW, discrepancies=clean_but_has_problem
        )
    with pytest.raises(ValidationError):
        ReconciliationReport(status=ReconciliationStatus.MISMATCH, checked_at=NOW)


def test_expected_state_validation() -> None:
    with pytest.raises(ValidationError):
        TrackedOrder(pair=BTC, side=Side.BUY, quantity="1")  # no identifier
    with pytest.raises(ValidationError):
        tracked(filled_quantity="2")  # filled > quantity
    with pytest.raises(ValidationError):
        ExpectedState(orders=(tracked(), tracked()))
    with pytest.raises(ValidationError):
        ExpectedState(balances=(ExpectedBalance(currency="idr", total="1"),) * 2)


def test_reconciler_only_issues_read_queries(
    source: FakeSource, reconcile: Callable[..., Any]
) -> None:
    source.open_orders = snap(make_order())
    source.trades[OID] = fills()
    reconcile(ExpectedState(orders=(tracked(),)))
    assert set(source.calls) <= {"account", "open_orders", "get_order", "history", "trades"}


# ------------------------------------------------------------ resolve_order (ambiguous submit)


def resolver(source: FakeSource) -> Reconciler:
    return Reconciler(source, wall_clock=Clock())


def test_resolve_found_with_consistent_fills(source: FakeSource) -> None:
    order = make_order(status=OrderStatus.FILLED, filled_quantity="0.01")
    source.orders["cid-1"] = order
    source.trades[OID] = fills(make_fill())
    result = resolver(source).resolve_order(BTC, client_order_id="cid-1")
    assert result.outcome is OrderResolutionOutcome.FOUND and result.order == order
    assert result.fills == (make_fill(),)


def test_resolve_found_in_open_orders_when_get_order_misses(source: FakeSource) -> None:
    source.open_orders = snap(make_order())
    result = resolver(source).resolve_order(BTC, client_order_id="cid-1")
    assert result.outcome is OrderResolutionOutcome.FOUND


def test_resolve_not_found_is_not_proof_of_absence(source: FakeSource) -> None:
    result = resolver(source).resolve_order(BTC, client_order_id="cid-1")
    assert result.outcome is OrderResolutionOutcome.NOT_FOUND and result.order is None
    assert "not proof of absence" in result.detail


def test_resolve_query_failure_is_unknown(source: FakeSource) -> None:
    source.open_orders = ExchangeTimeoutError("t")
    result = resolver(source).resolve_order(BTC, client_order_id="cid-1")
    assert (
        result.outcome is OrderResolutionOutcome.UNKNOWN and "ExchangeTimeoutError" in result.detail
    )


def test_resolve_with_inconsistent_fills_is_unknown(source: FakeSource) -> None:
    source.orders["cid-1"] = make_order(status=OrderStatus.FILLED, filled_quantity="0.01")
    source.trades[OID] = fills(make_fill(quantity="0.004"))
    assert (
        resolver(source).resolve_order(BTC, client_order_id="cid-1").outcome
        is OrderResolutionOutcome.UNKNOWN
    )


def test_resolve_propagates_fatal_errors(source: FakeSource) -> None:
    source.orders["cid-1"] = ExchangeAuthError("a")
    with pytest.raises(ExchangeAuthError):
        resolver(source).resolve_order(BTC, client_order_id="cid-1")


def test_resolve_requires_an_identifier(source: FakeSource) -> None:
    with pytest.raises(ValueError):
        resolver(source).resolve_order(BTC)


def test_resolution_model_invariant() -> None:
    with pytest.raises(ValidationError):
        OrderResolution(outcome=OrderResolutionOutcome.FOUND)
    with pytest.raises(ValidationError):
        OrderResolution(outcome=OrderResolutionOutcome.NOT_FOUND, order=make_order())
