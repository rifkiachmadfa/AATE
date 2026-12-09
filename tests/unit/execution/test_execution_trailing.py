from datetime import timedelta
from decimal import Decimal as D

import pytest
from exec_helpers import BTC, CFG, RULES, T0, Rig, approval, book, fill, found, setup

from aate.domain import OrderStatus, Side
from aate.execution import PositionManager, PositionState, SubmitStatus
from aate.execution.positions import ExitReason, Position
from aate.exits import ExitRules, TimeStopRule, TrailingRule

RULES_BY_PAIR = {"btc_idr": RULES}
BUY_ID, SELL_ID = "btcidr-limit-1", "btcidr-limit-2"
ATR = {"btc_idr": D(10)}
TRAIL = ExitRules(trailing=TrailingRule(activation_r="1", trail_atr="1"))  # 1R = 20, stop = hw - 10


def opened(rig: Rig, rules: ExitRules | None = None) -> PositionManager:
    pm = PositionManager(rig.manager, rig.store, rig.reentry, CFG, exit_rules=rules)
    assert pm.open_entry(approval(), setup(), book(), T0).status is SubmitStatus.ACCEPTED
    rig.resolver.answers[BUY_ID] = found(
        BUY_ID, Side.BUY, OrderStatus.FILLED, "1000", "10", "10", (fill("f1", "10", fee="0.01"),)
    )
    return pm


def tick(pm: PositionManager, bid: str, seconds: int, atr=ATR) -> Position:
    t = T0 + timedelta(seconds=seconds)
    (pos,) = pm.tick({"btc_idr": book(bid=bid, ask=str(int(bid) + 1), at=t)}, RULES_BY_PAIR, t, atr)
    return pos


def test_without_rules_the_stop_never_moves() -> None:
    pm = opened(Rig())
    pos = tick(pm, "1040", 10)
    assert pos.stop_price == D(980) and pos.initial_stop_price == D(980)
    assert pos.high_water == D(1040)  # tracked, but nothing acts on it


def test_trailing_raises_the_stop_and_the_raised_stop_exits() -> None:
    rig = Rig()
    pm = opened(rig, TRAIL)
    assert tick(pm, "1015", 10).stop_price == D(980)  # below 1R: not active yet
    pos = tick(pm, "1030", 20)
    assert pos.stop_price == D(1020) and pos.initial_stop_price == D(980)
    assert len(rig.gateway.submits) == 1  # raising a stop sends nothing
    pos = tick(pm, "1025", 30, atr={"btc_idr": D(100)})  # a lower candidate never lowers it
    assert pos.stop_price == D(1020) and len(rig.gateway.submits) == 1

    t = T0 + timedelta(seconds=40)
    pos = tick(pm, "1015", 40)  # bid at or below the raised stop
    assert pos.exit_reason is ExitReason.TRAILING_STOP
    sell = rig.gateway.submits[1]
    assert sell["side"] is Side.SELL and sell["price"] == D(1004)  # 1015 - 1%, floored to the tick
    fills = (fill("f2", "9.99", Side.SELL, "1004", "5", "idr", SELL_ID, t),)
    rig.resolver.answers[SELL_ID] = found(
        SELL_ID, Side.SELL, OrderStatus.FILLED, "1004", "9.99", "9.99", fills
    )
    pos = tick(pm, "1004", 50)
    assert pos.state is PositionState.CLOSED
    state = rig.reentry.load_state(BTC)
    # exit above the entry price: reported, but not as a stop-out (no stop-out cooldown)
    assert state is not None and state.last_exit_at == t and state.last_stop_out_at is None


def test_trailing_without_atr_fails_closed() -> None:
    pm = opened(Rig(), TRAIL)
    assert tick(pm, "1050", 10, atr={}).stop_price == D(980)


def test_time_stop_sends_a_sell_after_the_configured_candles() -> None:
    rig = Rig()
    pm = opened(rig, ExitRules(time_stop=TimeStopRule(max_candles=4)))
    pos = tick(pm, "1000", 10)  # first time the fill is seen: the clock starts here
    assert pos.opened_at == T0 + timedelta(seconds=10)
    tick(pm, "1000", 10 + 45 * 60)  # 3 candles
    assert len(rig.gateway.submits) == 1
    pos = tick(pm, "1000", 10 + 60 * 60)  # 4 candles
    assert pos.exit_reason is ExitReason.TIME_STOP and len(rig.gateway.submits) == 2


def test_a_stop_can_never_be_lowered() -> None:
    rig = Rig()
    pm = opened(rig, TRAIL)
    pos = tick(pm, "1030", 10)
    with pytest.raises(ValueError, match="lower"):
        pm._put(pos.model_copy(update={"stop_price": D(990)}))  # still above the initial stop
    with pytest.raises(ValueError, match="widened"):
        Position.model_validate({**pos.model_dump(), "stop_price": D(970)})


def test_positions_written_before_m6d_still_load() -> None:
    new = Position.model_validate_json(opened(Rig()).positions()[0].model_dump_json())
    old = {
        k: v
        for k, v in new.model_dump(mode="json").items()
        if k not in ("initial_stop_price", "opened_at", "high_water")
    }
    pos = Position.model_validate(old)
    assert pos.initial_stop_price is None and pos.opened_at is None and pos.high_water is None
    assert pos.stop_price == D(980)
