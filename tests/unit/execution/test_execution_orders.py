from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from aate.domain import Fill, Order, OrderStatus, OrderType, Pair, Side
from aate.execution import (
    DuplicateOrderError,
    InvalidOrderTransitionError,
    ManagedOrder,
    OrderLedger,
    OrderNotAuthorizedError,
    OrderState,
    new_entry_order,
)
from aate.risk import ApprovedEntry, compute_authorization_id

BTC = Pair.parse("btc_idr")
T0 = datetime(2026, 12, 8, 3, 0, tzinfo=UTC)
XID = "btcidr-limit-1"


def approval(setup_id: str = "s1", expires: datetime = T0 + timedelta(minutes=30)) -> ApprovedEntry:
    kw = {
        "setup_id": setup_id,
        "pair": BTC,
        "limit_price": D(1000),
        "quantity": D(10),
        "stop_price": D(980),
        "target_price": D(1050),
    }
    return ApprovedEntry(
        authorization_id=compute_authorization_id(**kw),
        pullback_id="p1",
        strategy_id="trend_pullback",
        strategy_version="1",
        approved_at=T0,
        expires_at=expires,
        risk_amount=D(200),
        expected_net_reward=D(400),
        net_reward_risk=D("2"),
        cash_required=D(10100),
        **kw,
    )


def fill(fid: str, qty: str, fee: str = "1") -> Fill:
    return Fill(
        fill_id=fid,
        order_id=XID,
        pair=BTC,
        side=Side.BUY,
        price=D(1000),
        quantity=D(qty),
        fee=D(fee),
        fee_currency="btc",
        timestamp=T0,
    )


def view(status: OrderStatus, filled: str = "0") -> Order:
    return Order(
        order_id=XID,
        pair=BTC,
        side=Side.BUY,
        order_type=OrderType.LIMIT,
        status=status,
        price=D(1000),
        quantity=D(10),
        filled_quantity=D(filled),
        created_at=T0,
    )


def open_order() -> ManagedOrder:
    return new_entry_order(approval(), T0).submit_sent(T0).acknowledged(XID, T0)


def test_client_id_is_deterministic_and_expired_approval_refused() -> None:
    assert (
        new_entry_order(approval(), T0).client_order_id
        == new_entry_order(approval(), T0).client_order_id
    )
    with pytest.raises(OrderNotAuthorizedError):
        new_entry_order(approval(), T0 + timedelta(hours=1))


def test_partial_then_full_fill_with_actual_fees_and_dedup() -> None:
    o = open_order().with_fills((fill("f1", "4"),), T0)
    assert o.state is OrderState.PARTIALLY_FILLED and o.remaining_quantity == D(6)
    assert o.with_fills((fill("f1", "4"),), T0) == o  # same report again changes nothing
    o = o.with_fills((fill("f1", "4"), fill("f2", "6", fee="2")), T0)
    assert o.state is OrderState.FILLED
    assert o.fees_by_currency == {"btc": D(3)} and o.average_fill_price == D(1000)


def test_overfill_and_changed_fill_are_refused() -> None:
    o = open_order().with_fills((fill("f1", "4"),), T0)
    with pytest.raises(InvalidOrderTransitionError):
        o.with_fills((fill("f2", "7"),), T0)
    with pytest.raises(InvalidOrderTransitionError):
        o.with_fills((fill("f1", "5"),), T0)


def test_timeout_is_unknown_never_resubmittable_and_resolved_only_by_exchange_view() -> None:
    o = new_entry_order(approval(), T0).submit_sent(T0).mark_unknown(T0)
    assert o.state is OrderState.UNKNOWN and not o.may_submit
    with pytest.raises(InvalidOrderTransitionError):
        o.submit_sent(T0)
    assert o.apply_exchange_view(view(OrderStatus.OPEN), T0).state is OrderState.OPEN


def test_exchange_says_filled_but_no_fills_recorded_stays_unknown() -> None:
    o = open_order().apply_exchange_view(view(OrderStatus.FILLED, "10"), T0)
    assert o.state is OrderState.UNKNOWN  # an API report alone is not proof of a fill
    assert o.with_fills((fill("f1", "10"),), T0).state is OrderState.FILLED


def test_cancel_keeps_partial_fills_and_terminal_is_final() -> None:
    o = open_order().with_fills((fill("f1", "4"),), T0).cancel_sent(T0).cancelled(T0)
    assert o.state is OrderState.CANCELLED and o.filled_quantity == D(4)
    with pytest.raises(InvalidOrderTransitionError):
        o.cancel_sent(T0)


def test_rejected_order_cannot_have_fills() -> None:
    o = new_entry_order(approval(), T0).submit_sent(T0).rejected("insufficient balance", T0)
    assert o.state is OrderState.REJECTED and o.is_terminal


def test_ledger_blocks_duplicates_and_reports_unresolved() -> None:
    ledger = OrderLedger()
    first = new_entry_order(approval(), T0)
    ledger.register(first)
    with pytest.raises(DuplicateOrderError):  # same approval
        ledger.register(new_entry_order(approval(), T0))
    with pytest.raises(DuplicateOrderError):  # another approval, same pair still active
        ledger.register(new_entry_order(approval("s2"), T0))
    sent = first.submit_sent(T0)
    ledger.update(sent)
    assert ledger.unresolved() == (sent,)
    ledger.update(sent.rejected("x", T0))
    assert ledger.unresolved() == () and ledger.active() == ()
    ledger.register(new_entry_order(approval("s2"), T0))  # allowed once the first is terminal
