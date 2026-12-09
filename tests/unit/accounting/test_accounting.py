"""M7a: equity / daily PnL / RiskContext. Mock data only."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

from aate.accounting import (
    DailyPnLTracker,
    DayBoundary,
    SqliteAccountingStore,
    build_risk_context,
)
from aate.config.models import FeeConfig
from aate.domain import AccountInfo, Balance, Fill, Pair, Side
from aate.domain.errors import DataValidationError
from aate.execution.positions import RiskInputs
from aate.risk.models import PositionRisk

BTC = Pair.parse("btc_idr")
FEES = FeeConfig(maker_fee_percent="0.20", taker_fee_percent="0.30")
T0 = datetime(2026, 12, 8, 3, 0, tzinfo=UTC)


def tracker(store=None, offset=0, slip="0", tol="0.00000001"):
    return DailyPnLTracker(
        store or SqliteAccountingStore(":memory:"),
        DayBoundary(offset),
        FEES,
        exit_slippage_bps=D(slip),
        quantity_tolerance=D(tol),
    )


def acct(idr, btc=0):
    bal = [Balance(currency="idr", available=idr)]
    if btc:
        bal.append(Balance(currency="btc", available=btc))
    return AccountInfo(
        can_trade=True, can_withdraw=False, can_withdraw_fiat=False, balances=tuple(bal)
    )


def fill(fid, side, price, qty, fee, cur, ts):
    return Fill(
        fill_id=fid,
        order_id="o1",
        pair=BTC,
        side=side,
        price=price,
        quantity=qty,
        fee=fee,
        fee_currency=cur,
        timestamp=ts,
    )


def test_flat_account_baseline_and_context():
    t = tracker()
    snap = t.observe(T0, acct(D(900_000)), {}).snapshot
    assert snap and snap.equity == snap.start_of_day_equity == D(900_000)
    res = build_risk_context(
        t.observe(T0, acct(D(900_000)), {}),
        RiskInputs(
            open_positions=(PositionRisk(pair=BTC, risk_amount=D(10)),),
            entries_today=2,
            unknown_order_count=1,
        ),
        reconciliation_clean=True,
    )
    ctx = res.context
    assert (
        ctx and ctx.entries_today == 2 and ctx.unknown_order_count == 1 and ctx.equity == D(900_000)
    )


def test_realized_net_includes_fees_and_unrealized_uses_bid_less_exit_cost():
    t = tracker()
    t.observe(T0, acct(D(1_000_000)), {})
    # buy 0.01 @ 100m, fee 0.0000300 btc (base) -> net qty 0.00997
    t.ingest_fills([fill("f1", Side.BUY, D(100_000_000), D("0.01"), D("0.00003"), "btc", T0)])
    # holding 0.00997 BTC, cash 0; bid 101m, exit cost 0.30%
    r = t.observe(T0 + timedelta(minutes=5), acct(D(0), D("0.00997")), {BTC: D(101_000_000)})
    s = r.snapshot
    assert s is not None
    cost = D(100_000_000) * D("0.01")  # 1,000,000 paid for 0.00997 net
    value = D("0.00997") * D(101_000_000) * D("0.997")
    assert s.unrealized_net_pnl_today == value - cost
    # sell everything @ 101m, fee 0.3% in IDR
    t.ingest_fills(
        [
            fill(
                "f2",
                Side.SELL,
                D(101_000_000),
                D("0.00997"),
                D("3020"),
                "idr",
                T0 + timedelta(minutes=6),
            )
        ]
    )
    proceeds = D(101_000_000) * D("0.00997") - D(3020)
    s2 = t.observe(T0 + timedelta(minutes=7), acct(proceeds), {}).snapshot
    assert s2 and s2.realized_net_pnl_today == proceeds - cost
    assert s2.unrealized_net_pnl_today == 0


def test_fills_are_idempotent():
    t = tracker()
    t.observe(T0, acct(D(1_000_000)), {})
    f = fill("f1", Side.BUY, D(100_000_000), D("0.01"), D(0), "btc", T0)
    t.ingest_fills([f])
    t.ingest_fills([f])
    assert t.state.books["btc_idr"].quantity == D("0.01")


def test_restart_mid_day_keeps_baseline_and_realized(tmp_path: Path):
    path = tmp_path / "acc.sqlite"
    with SqliteAccountingStore(path) as st:
        t = tracker(st)
        t.observe(T0, acct(D(1_000_000)), {})
        t.ingest_fills([fill("f1", Side.BUY, D(100_000_000), D("0.01"), D(0), "btc", T0)])
        t.ingest_fills([fill("f2", Side.SELL, D(99_000_000), D("0.01"), D(2970), "idr", T0)])
    with SqliteAccountingStore(path) as st2:
        t2 = tracker(st2)
        # a worse equity after restart must not reset the baseline
        s = t2.observe(T0 + timedelta(hours=1), acct(D(980_000)), {}).snapshot
        assert s and s.start_of_day_equity == D(1_000_000)
        assert s.realized_net_pnl_today == D(990_000) - D(2970) - D(1_000_000)


def test_unknown_account_or_missing_bid_blocks():
    t = tracker()
    assert t.observe(T0, None, {}).blocked_reason
    assert t.observe(T0, acct(D(0), D("0.01")), {}).blocked_reason  # held asset, no bid
    assert (
        build_risk_context(
            t.observe(T0, None, {}),
            RiskInputs(open_positions=(), entries_today=0, unknown_order_count=0),
            reconciliation_clean=True,
        ).context
        is None
    )


def test_unexplained_holding_blocks_and_bad_sell_poisons_state():
    t = tracker()
    assert "not explained" in (
        t.observe(T0, acct(D(0), D("0.5")), {BTC: D(1)}).blocked_reason or ""
    )
    t.ingest_fills([fill("f9", Side.SELL, D(100), D("1"), D(0), "idr", T0)])  # never bought
    r = t.observe(T0, acct(D(1_000_000)), {})
    assert r.snapshot is None and "inconsistent" in (r.blocked_reason or "")


def test_day_rollover_with_open_position_resets_realized_and_carries_only_the_change():
    t = tracker(offset=420)  # WIB: day starts 17:00 UTC
    t0 = datetime(2026, 12, 8, 16, 0, tzinfo=UTC)
    t.observe(t0, acct(D(1_000_000)), {})
    t.ingest_fills([fill("f1", Side.BUY, D(100_000_000), D("0.01"), D(0), "btc", t0)])
    bal = acct(D(0), D("0.01"))
    before = t.observe(t0 + timedelta(minutes=30), bal, {BTC: D(98_000_000)}).snapshot
    assert before and before.unrealized_net_pnl_today < 0
    after = t.observe(t0 + timedelta(hours=2), bal, {BTC: D(98_000_000)}).snapshot  # next WIB day
    assert after and after.trading_day != before.trading_day
    assert after.realized_net_pnl_today == 0 and after.unrealized_net_pnl_today == 0
    assert after.start_of_day_equity == after.equity  # baseline = marked-to-bid equity
    worse = t.observe(t0 + timedelta(hours=3), bal, {BTC: D(97_000_000)}).snapshot
    assert worse and worse.unrealized_net_pnl_today == D("0.01") * D(-1_000_000) * D("0.997")


def test_clock_going_backwards_blocks():
    t = tracker()
    t.observe(T0, acct(D(1_000_000)), {})
    assert t.observe(T0 - timedelta(days=1), acct(D(1_000_000)), {}).blocked_reason


def test_foreign_sqlite_file_refused(tmp_path: Path):
    import sqlite3

    p = tmp_path / "x.sqlite"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE t (a)")
    c.commit()
    c.close()
    with pytest.raises(DataValidationError):
        SqliteAccountingStore(p)
