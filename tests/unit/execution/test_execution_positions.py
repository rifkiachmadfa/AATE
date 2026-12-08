from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path

from exec_helpers import BTC, CFG, RULES, T0, Rig, approval, book, fill, found, setup

from aate.domain import OrderStatus, Side
from aate.domain.account import AccountInfo, Balance
from aate.execution import (
    ExecutionManager,
    OrderLedger,
    PositionManager,
    PositionState,
    SqliteExecutionStore,
    SubmitStatus,
)

RULES_BY_PAIR = {"btc_idr": RULES}
BUY_ID = "btcidr-limit-1"
SELL_ID = "btcidr-limit-2"


def opened(rig: Rig) -> PositionManager:
    pm = PositionManager(rig.manager, rig.store, rig.reentry, CFG)
    assert pm.open_entry(approval(), setup(), book(), T0).status is SubmitStatus.ACCEPTED
    rig.resolver.answers[BUY_ID] = found(
        BUY_ID, Side.BUY, OrderStatus.FILLED, "1000", "10", "10", (fill("f1", "10", fee="0.01"),)
    )
    return pm


def test_stop_is_enforced_with_a_sell_below_the_bid_and_closes_as_a_stop_out() -> None:
    rig = Rig()
    pm = opened(rig)
    t1 = T0 + timedelta(seconds=10)
    (pos,) = pm.tick({"btc_idr": book(bid="990", at=t1)}, RULES_BY_PAIR, t1)
    assert pos.state is PositionState.OPEN
    assert pm.remaining(pos) == D("9.99")  # base-currency fee is not sellable
    assert len(rig.gateway.submits) == 1  # bid above the stop: nothing to do

    t2 = T0 + timedelta(seconds=20)
    pm.tick({"btc_idr": book(bid="970", ask="971", at=t2)}, RULES_BY_PAIR, t2)
    sell = rig.gateway.submits[1]
    assert sell["side"] is Side.SELL and sell["quantity"] == D("9.99")
    assert sell["price"] == D(960)  # 970 minus 1% buffer, rounded down to the tick

    sell_fills = (fill("f2", "9.99", Side.SELL, "960", "5", "idr", SELL_ID, t2),)
    rig.resolver.answers[SELL_ID] = found(
        SELL_ID, Side.SELL, OrderStatus.FILLED, "960", "9.99", "9.99", sell_fills
    )
    t3 = T0 + timedelta(seconds=30)
    (pos,) = pm.tick({"btc_idr": book(bid="960", at=t3)}, RULES_BY_PAIR, t3)
    assert pos.state is PositionState.CLOSED
    state = rig.reentry.load_state(BTC)
    assert state is not None and state.last_stop_out_at == t2  # re-entry lock was informed


def test_stale_book_triggers_nothing() -> None:
    rig = Rig()
    pm = opened(rig)
    t1 = T0 + timedelta(seconds=60)
    pm.tick({"btc_idr": book(bid="900", at=T0)}, RULES_BY_PAIR, t1)
    assert len(rig.gateway.submits) == 1


def test_risk_inputs_count_open_positions_and_sent_entries_only() -> None:
    rig = Rig()
    pm = opened(rig)
    inputs = pm.risk_inputs(T0.date())
    assert inputs.entries_today == 1 and inputs.open_positions[0].risk_amount == D(200)
    blocked = Rig(cfg=CFG.model_copy(update={"live_orders_enabled": False}))
    pm2 = PositionManager(blocked.manager, blocked.store, blocked.reentry, CFG)
    pm2.open_entry(approval(), setup(), book(), T0)
    assert pm2.risk_inputs(T0.date()).entries_today == 0


def test_restart_recovers_orders_and_positions_and_checks_balances(tmp_path: Path) -> None:
    path = tmp_path / "exec.sqlite"
    rig = Rig(store=SqliteExecutionStore(path))
    pm = opened(rig)
    pm.tick({"btc_idr": book(bid="990", at=T0)}, RULES_BY_PAIR, T0)
    rig.store.close()

    store = SqliteExecutionStore(path)
    fresh = Rig(store=store, reentry=rig.reentry)
    manager = ExecutionManager(
        fresh.gateway, fresh.resolver, OrderLedger(), store, rig.reentry, CFG
    )
    restarted = PositionManager(manager, store, rig.reentry, CFG)

    def account(btc: str) -> AccountInfo:
        return AccountInfo(
            can_trade=True,
            can_withdraw=False,
            can_withdraw_fiat=False,
            balances=(Balance(currency="btc", available=D(btc)),),
        )

    assert restarted.recover(account("9.99"), RULES_BY_PAIR, T0).entries_allowed
    (pos,) = restarted.positions()
    assert pos.state is PositionState.OPEN and restarted.remaining(pos) == D("9.99")
    other = PositionManager(
        ExecutionManager(fresh.gateway, fresh.resolver, OrderLedger(), store, rig.reentry, CFG),
        store,
        rig.reentry,
        CFG,
    )
    report = other.recover(account("1"), RULES_BY_PAIR, T0)
    assert not report.entries_allowed and "below the position" in report.issues[0]
