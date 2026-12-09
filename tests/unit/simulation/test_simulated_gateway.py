"""M7b: SimulatedGateway behind the REAL ExecutionManager and Reconciler. Mock data only."""

import sys
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "execution"))
from exec_helpers import BTC, CFG, RULES, T0, approval, book, setup  # noqa: E402

from aate.accounting import DailyPnLTracker, DayBoundary, SqliteAccountingStore  # noqa: E402
from aate.config.models import FeeConfig  # noqa: E402
from aate.domain import (  # noqa: E402
    Candle,
    OrderNotFoundError,
    OrderRejectedError,
    OrderStatus,
    Side,
    Timeframe,
)
from aate.execution import (  # noqa: E402
    ExecutionManager,
    OrderLedger,
    OrderState,
    SqliteExecutionStore,
    SubmitStatus,
)
from aate.reconciliation.reconciler import Reconciler  # noqa: E402
from aate.simulation import FaultKind, Op, SimClock, SimulatedGateway, SimulationConfig  # noqa: E402
from aate.strategy import SqliteReentryStateStore  # noqa: E402

FEES = FeeConfig(maker_fee_percent="0.20", taker_fee_percent="0.30")


def make(idr=D(50_000), participation="1", rules=None):
    clock = SimClock(T0)
    sim = SimulatedGateway(
        SimulationConfig(fees=FEES, participation_rate=D(participation)),
        clock,
        {"idr": idr},
        rules,
    )
    reentry = SqliteReentryStateStore(":memory:")
    reentry.initialize(T0 - timedelta(hours=2))
    manager = ExecutionManager(
        sim,
        Reconciler(sim, wall_clock=clock),
        OrderLedger(),
        SqliteExecutionStore(":memory:"),
        reentry,
        CFG,
    )
    return sim, clock, manager


def candle(low, high, volume, at=T0):
    mid = D(low)
    return Candle(
        pair=BTC,
        timeframe=Timeframe.M15,
        open_time=at,
        open=mid,
        high=D(high),
        low=D(low),
        close=D(high),
        volume=D(volume),
    )


def entry(manager):
    res = manager.submit_entry(approval(), setup(), book(), T0)
    assert res.status is SubmitStatus.ACCEPTED and res.order is not None
    return res.order


def close_of(c):
    return c.close_time


def test_entry_partial_then_full_fill_through_real_manager_and_reconciler():
    sim, clock, manager = make(participation="0.5")
    order = entry(manager)  # buy 10 @ 1000, 10,000 IDR held
    assert order.state is OrderState.OPEN and sim.balance("idr") == (D(40_000), D(10_000))
    c1 = candle(990, 1010, 8, T0)  # liquidity 4
    clock.set(close_of(c1))
    sim.on_candle(c1)
    o = manager.refresh(order.client_order_id, clock.utcnow())
    assert o.state is OrderState.PARTIALLY_FILLED and o.filled_quantity == D(4)
    assert all(f.price == D(1000) for f in o.fills)  # no price improvement
    c2 = candle(990, 1010, 20, T0 + timedelta(minutes=15))
    clock.set(close_of(c2))
    sim.on_candle(c2)
    o = manager.refresh(order.client_order_id, clock.utcnow())
    assert o.state is OrderState.FILLED and o.filled_quantity == D(10)
    # buy fee is paid in BASE currency at the configured taker rate (conservative default)
    assert o.fees_by_currency == {"btc": D("0.03")}
    assert sim.balance("btc") == (D("9.97"), D(0)) and sim.balance("idr") == (D(40_000), D(0))


def test_candle_rules_no_lookahead_touch_only_and_unclosed_candle_refused():
    sim, clock, manager = make()
    order = entry(manager)
    early = candle(990, 1010, 100, T0 - timedelta(minutes=15))  # opened before the order existed
    clock.set(early.close_time + timedelta(minutes=1))
    sim.on_candle(early)
    miss = candle(1001, 1010, 100, T0)  # low never reaches 1000
    clock.set(miss.close_time)
    sim.on_candle(miss)
    assert manager.refresh(order.client_order_id, clock.utcnow()).state is OrderState.OPEN
    future = candle(990, 1010, 100, T0 + timedelta(minutes=15))
    with pytest.raises(ValueError):  # clock is still before this candle closes
        sim.on_candle(future)


def test_marketable_limit_fills_at_its_own_price_with_taker_fee():
    sim, _clock, manager = make()
    sim.set_quote(BTC, D(999), D(1000))
    order = entry(manager)  # buy limit 1000 >= ask 1000 -> immediate
    assert order.state is OrderState.FILLED and order.filled_quantity == D(10)
    assert order.fills[0].price == D(1000)


def test_definitive_rejections_insufficient_balance_and_minimum_order():
    sim, _clock, _m = make(idr=D(500), rules={BTC: RULES})
    with pytest.raises(OrderRejectedError):
        sim.submit_limit(
            pair=BTC, side=Side.BUY, price=D(1000), quantity=D(10), client_order_id="a"
        )
    sim2, _c, _m2 = make(rules={BTC: RULES})
    with pytest.raises(OrderRejectedError):  # 0.00001 BTC is below min_order_base and precision
        sim2.submit_limit(
            pair=BTC, side=Side.BUY, price=D(1000), quantity=D("0.00001"), client_order_id="b"
        )


def test_cancel_releases_hold_and_order_moves_to_history():
    sim, clock, manager = make()
    order = entry(manager)
    manager.cancel(order.client_order_id, clock.utcnow())
    assert sim.balance("idr") == (D(50_000), D(0))
    assert sim.get_order_history(BTC).orders[0].status is OrderStatus.CANCELLED
    assert not sim.get_open_orders(BTC).orders


def test_timeout_after_effect_is_unknown_then_resolved_open_without_resend():
    sim, clock, manager = make()
    sim.inject(Op.SUBMIT, FaultKind.TIMEOUT_AFTER_EFFECT)
    res = manager.submit_entry(approval(), setup(), book(), T0)
    assert res.status is SubmitStatus.UNKNOWN
    assert res.order is not None and res.order.state is OrderState.OPEN  # resolved by lookup
    assert len(sim.get_open_orders(BTC).orders) == 1  # exactly one order, never resent
    again = manager.submit_entry(approval(), setup(), book(), T0)
    assert again.status is SubmitStatus.BLOCKED


def test_timeout_without_effect_stays_unknown_and_blocks_entries():
    sim, _clock, manager = make()
    sim.inject(Op.SUBMIT, FaultKind.TIMEOUT_NO_EFFECT)
    res = manager.submit_entry(approval(), setup(), book(), T0)
    assert res.status is SubmitStatus.UNKNOWN and res.order is not None
    assert res.order.state is OrderState.UNKNOWN  # "not found" is not proof
    assert manager.ledger.unresolved() and not sim.get_open_orders(BTC).orders


def test_rate_limit_on_submit_and_reads_fail_closed():
    sim, _clock, manager = make()
    sim.inject(Op.SUBMIT, FaultKind.RATE_LIMIT)
    assert manager.submit_entry(approval(), setup(), book(), T0).status is SubmitStatus.UNKNOWN
    sim.inject(Op.READ, FaultKind.RATE_LIMIT)
    with pytest.raises(Exception, match="429"):
        sim.get_account()


def test_vanished_order_is_not_found_by_reconciler_but_still_holds_balance():
    sim, clock, manager = make()
    sim.inject(Op.SUBMIT, FaultKind.VANISH)
    order = entry(manager)  # accepted normally
    rec = Reconciler(sim, wall_clock=clock).resolve_order(BTC, order_id=order.exchange_order_id)
    assert rec.outcome.value == "not_found"
    with pytest.raises(OrderNotFoundError):
        sim.get_order(BTC, client_order_id=order.client_order_id)
    assert sim.balance("idr")[1] == D(10_000)  # but it is live and holds funds


def test_invalid_fault_combination_rejected():
    sim, _c, _m = make()
    with pytest.raises(ValueError):
        sim.inject(Op.CANCEL, FaultKind.VANISH)


def test_accounting_tracker_agrees_with_simulated_balances():
    sim, clock, manager = make()
    tracker = DailyPnLTracker(
        SqliteAccountingStore(":memory:"),
        DayBoundary(0),
        FEES,
        exit_slippage_bps=D(0),
        quantity_tolerance=D("0.00000001"),
    )
    tracker.observe(clock.utcnow(), sim.get_account(), {})
    order = entry(manager)
    c = candle(990, 1010, 100)
    clock.set(c.close_time)
    sim.on_candle(c)
    tracker.ingest_fills(sim.get_trades(BTC).fills)
    snap = tracker.observe(clock.utcnow(), sim.get_account(), {BTC: D(1000)}).snapshot
    assert snap is not None  # holdings are explained by fills (net of base fee)
    assert order.client_order_id and snap.realized_net_pnl_today == 0
