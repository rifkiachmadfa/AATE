"""M8c: automatic halt triggers. Each trigger latches the persistent halt; judged data cannot
re-trigger after resume."""

from datetime import UTC, datetime
from decimal import Decimal as D

from live_helpers import BTC, _app, paper, pilot

from aate.domain.enums import Side
from aate.domain.orders import Fill
from aate.execution.orders import ManagedOrder, OrderState
from aate.execution.positions import ExitReason, Position, PositionState
from aate.live import HaltController, HaltMonitor, TickHealth
from aate.risk import RiskContext

NOW = datetime(2026, 12, 9, 3, 0, tzinfo=UTC)
OK = TickHealth(False, False, True, False)


def _mon(tmp_path):  # noqa: ANN001, ANN202
    app = _app(pilot=pilot(), paper=paper())
    halt = HaltController(tmp_path)
    return HaltMonitor(app.pilot, app.risk, app.fees, app.paper, halt), halt


def _ctx(realized="0", unrealized="0"):  # noqa: ANN001, ANN202
    return RiskContext(
        now=NOW, trading_day=NOW.date(), equity=D(1_000_000), start_of_day_equity=D(1_000_000),
        realized_net_pnl_today=D(realized), unrealized_net_pnl_today=D(unrealized),
        available_quote=D(500_000), entries_today=0, reconciliation_clean=True,
        unknown_order_count=0,
    )  # fmt: skip


def _ev(mon, health=OK, ctx=None, orders=(), positions=()):  # noqa: ANN001, ANN202
    return mon.evaluate(now=NOW, health=health, context=ctx, orders=orders, positions=positions)


def _order(side, cid, price, qty, fee, fee_cur="idr", state=OrderState.FILLED, fills=True):  # noqa: ANN001, ANN202
    f = Fill(
        fill_id=f"f-{cid}", order_id=f"x-{cid}", pair=BTC, side=side, price=D(price),
        quantity=D(qty), fee=D(fee), fee_currency=fee_cur, timestamp=NOW,
    )  # fmt: skip
    return ManagedOrder(
        client_order_id=cid, authorization_id="a1", pair=BTC, side=side, price=D(price),
        quantity=D(qty), state=state, exchange_order_id=f"x-{cid}", fills=(f,) if fills else (),
        created_at=NOW, updated_at=NOW,
    )  # fmt: skip


def _pos(reason, stop="100", target="200", exits=("e1",)):  # noqa: ANN001, ANN202
    return Position(
        position_id="p1", pair=BTC, entry_client_order_id="b1", created_at=NOW,
        risk_amount=D(1000), stop_price=D(stop), target_price=D(target),
        initial_stop_price=D(stop), state=PositionState.CLOSED, exit_reason=reason,
        exit_client_order_ids=exits,
    )  # fmt: skip


def test_quiet_tick_does_nothing(tmp_path) -> None:
    mon, halt = _mon(tmp_path)
    assert _ev(mon, ctx=_ctx("-1000", "-500")) is None
    assert halt.gate() is None


def test_daily_loss_breaker_halts_at_the_limit(tmp_path) -> None:
    mon, halt = _mon(tmp_path)
    assert _ev(mon, ctx=_ctx("-15000", "-4999")) is None  # 19,999 < 2% of 1,000,000
    assert "daily_loss_breaker" in (_ev(mon, ctx=_ctx("-15000", "-5000")) or "")
    assert halt.status().source == "auto:daily_loss_breaker"


def test_unclean_reconciliation_needs_consecutive_ticks(tmp_path) -> None:
    mon, halt = _mon(tmp_path)
    bad = TickHealth(False, False, False, False)
    assert _ev(mon, bad) is None
    assert _ev(mon, OK) is None  # a clean tick resets the count
    assert _ev(mon, bad) is None
    assert "reconciliation_mismatch" in (_ev(mon, bad) or "")
    assert halt.status().halted


def test_api_errors_and_stale_data_trigger_after_their_limits(tmp_path) -> None:
    mon, _ = _mon(tmp_path)
    assert _ev(mon, TickHealth(True, False, True, False)) is None
    assert "api_errors" in (_ev(mon, TickHealth(False, True, True, False)) or "")
    mon2, _ = _mon(tmp_path / "b")
    assert _ev(mon2, TickHealth(False, False, True, True)) is None
    assert "stale_data" in (_ev(mon2, TickHealth(False, False, True, True)) or "")


def test_fee_above_paper_assumption_plus_tolerance_halts(tmp_path) -> None:
    mon, halt = _mon(tmp_path)
    # the test app has taker fee 0%, tolerance 0.05%: 0.04% passes, 0.06% halts
    assert _ev(mon, orders=[_order(Side.BUY, "b0", 1000, 1, "0.4")]) is None  # 0.04%
    assert "fee_deviation" in (_ev(mon, orders=[_order(Side.BUY, "b1", 1000, 1, "0.6")]) or "")
    assert halt.status().halted
    mon2, _ = _mon(tmp_path / "base")  # fee charged in the base asset is converted at fill price
    assert "fee_deviation" in (
        _ev(mon2, orders=[_order(Side.BUY, "b2", 1000, 1, "0.001", fee_cur="btc")]) or ""
    )  # 0.001 BTC = 1 IDR = 0.1%
    mon3, _ = _mon(tmp_path / "unk")
    assert "unexpected fee currency" in (
        _ev(mon3, orders=[_order(Side.BUY, "b3", 1000, 1, "0", fee_cur="doge")]) or ""
    )


def test_stop_exit_slipping_beyond_paper_plus_tolerance_halts(tmp_path) -> None:
    mon, _ = _mon(tmp_path)
    # stop 100; sold at 99.8 = 20 bps (limit is 10 + 20 = 30 bps): fine
    ok = _order(Side.SELL, "e1", "99.8", 1, 0)
    assert _ev(mon, orders=[ok], positions=[_pos(ExitReason.STOP)]) is None
    mon2, halt = _mon(tmp_path / "b")
    bad = _order(Side.SELL, "e1", "99.5", 1, 0)  # 50 bps
    assert "slippage_deviation" in (
        _ev(mon2, orders=[bad], positions=[_pos(ExitReason.STOP)]) or ""
    )
    assert halt.status().source == "auto:slippage_deviation"


def test_time_stop_exits_and_unfinished_exits_are_not_judged(tmp_path) -> None:
    mon, _ = _mon(tmp_path)
    awful = _order(Side.SELL, "e1", "50", 1, 0)
    assert _ev(mon, orders=[awful], positions=[_pos(ExitReason.TIME_STOP)]) is None
    working = _order(Side.SELL, "e1", "50", 1, 0, state=OrderState.PARTIALLY_FILLED)
    assert _ev(mon, orders=[working], positions=[_pos(ExitReason.STOP)]) is None


def test_only_a_new_halt_is_reported_and_judged_data_cannot_retrigger(tmp_path) -> None:
    mon, halt = _mon(tmp_path)
    bad = _order(Side.BUY, "b1", 1000, 1, "0.6")
    assert _ev(mon, orders=[bad]) is not None
    halt.resume()
    assert _ev(mon, orders=[bad]) is None  # the operator already saw this fill
    assert halt.gate() is None
    assert _ev(mon, ctx=_ctx("-30000")) is not None  # a genuinely new trigger still halts
    assert _ev(mon, ctx=_ctx("-30000")) is None  # already halted: not reported twice
