import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "strategy"))
from strategy_helpers import (  # noqa: E402
    BTC,
    FCFG,
    H1,
    M15,
    NOW,
    REENTRY,
    WINDOW,
    h1,
    m15,
    regime,
    tp_config,
)

from aate.config import ExitConfig  # noqa: E402
from aate.domain import Candle  # noqa: E402
from aate.exits import ExitRules, TargetCosts, TimeStopRule, TrailingRule  # noqa: E402
from aate.exits.replay import (  # noqa: E402
    ExitReason,
    ReplayAssumptions,
    SimTrade,
    run_replay,
    simulate_trade,
)
from aate.exits.report import render_markdown, split_segments, summarize  # noqa: E402

T0 = datetime(2026, 12, 1, tzinfo=UTC)
NO_RULES = ExitRules()
FREE = TargetCosts(taker_fee_percent=0, spread_bps=0, entry_slippage_bps=0, exit_slippage_bps=0)
REAL = TargetCosts(
    taker_fee_percent="0.3", spread_bps=10, entry_slippage_bps=5, exit_slippage_bps=5
)


def bars(*ohlc: tuple[int, int, int, int]) -> list[Candle]:
    return [
        Candle(
            pair=BTC, timeframe=M15, open_time=T0 + i * M15.duration, open=o, high=h, low=low,
            close=c, volume=1,
        )
        for i, (o, h, low, c) in enumerate(ohlc)
    ]  # fmt: skip


def sim(future, rules=NO_RULES, costs=FREE, horizon=8, atr="5"):
    return simulate_trade(
        pair=BTC, setup_id="s", decision_time=T0, entry=D(100), stop=D(90), target=D(120),
        atr=D(atr), future=future, costs=costs, rules=rules, horizon=horizon,
    )  # fmt: skip


def test_unfilled_when_the_limit_is_never_reached() -> None:
    assert sim(bars((105, 108, 101, 104)))[0] == "unfilled"


def test_target_fills_at_the_target_price() -> None:
    status, t = sim(bars((100, 105, 99, 104), (104, 125, 103, 124)))
    assert status == "trade" and t is not None
    assert (t.exit_reason, t.exit_price, t.net_r) == (ExitReason.TARGET, D(120), D(2))


def test_stop_is_assumed_first_when_both_levels_trade_in_one_candle() -> None:
    _, t = sim(bars((100, 105, 99, 104), (104, 125, 89, 100)))
    assert t is not None and (t.exit_reason, t.net_r) == (ExitReason.STOP, D(-1))


def test_gap_below_the_stop_exits_at_the_open() -> None:
    _, t = sim(bars((100, 105, 99, 104), (85, 95, 84, 90)))
    assert t is not None and (t.exit_price, t.net_r) == (D(85), D("-1.5"))


def test_stop_out_is_exactly_minus_one_r_after_costs() -> None:
    _, t = sim(bars((100, 105, 99, 104), (104, 105, 89, 95)), costs=REAL)
    assert t is not None and t.net_r == D(-1)


def test_trailing_raises_after_the_close_and_applies_next_candle() -> None:
    rules = ExitRules(trailing=TrailingRule(activation_r="1", trail_atr="1"))
    # candle 0 reaches 111 (>= 1R): stop becomes 111 - 5 = 106 for candle 1, which trades to 105
    _, t = sim(bars((100, 111, 99, 110), (110, 112, 105, 106)), rules)
    assert t is not None and (t.exit_reason, t.exit_price) == (ExitReason.TRAILING_STOP, D(106))
    assert t.net_r == D("0.6")
    # same prices without the rule: the stop stays at 90, so the trade is still open (unresolved)
    assert sim(bars((100, 111, 99, 110), (110, 112, 105, 106)), horizon=5)[0] == "unresolved"


def test_time_stop_and_timeout_exit_at_the_close() -> None:
    flat = bars((100, 102, 99, 101), (101, 103, 99, 102), (102, 103, 99, 100))
    _, t = sim(flat, ExitRules(time_stop=TimeStopRule(max_candles=2)))
    assert t is not None and (t.exit_reason, t.candles_held, t.exit_price) == (
        ExitReason.TIME_STOP, 2, D(102),
    )  # fmt: skip
    _, t = sim(flat, horizon=3)
    assert t is not None and t.exit_reason is ExitReason.TIMEOUT and t.exit_price == D(100)


def test_trade_without_enough_data_is_unresolved_not_guessed() -> None:
    assert sim(bars((100, 105, 99, 104)), horizon=5)[0] == "unresolved"
    assert sim([])[0] == "unresolved"


def _trade(i: int, r: str, hours: int = 1, reason: ExitReason = ExitReason.TARGET) -> SimTrade:
    t = T0 + timedelta(days=i)
    return SimTrade(
        pair=BTC, setup_id=f"s{i}", decision_time=t, exit_time=t + timedelta(hours=hours),
        entry_price=100, stop_price=90, target_price=120, exit_price=110, exit_reason=reason,
        candles_held=4, net_r=D(r),
    )  # fmt: skip


def test_summary_metrics() -> None:
    m = summarize([_trade(0, "2"), _trade(1, "-1"), _trade(2, "-1"), _trade(3, "1")])
    assert (m.n, m.win_rate, m.mean_r, m.total_r) == (4, D("0.5"), D("0.25"), D(1))
    assert m.profit_factor == D("1.5") and m.max_drawdown_r == D(2)
    assert summarize([]).n == 0 and summarize([_trade(0, "1")]).profit_factor is None


def test_segments_are_chronological_and_purge_straddling_trades() -> None:
    trades = [_trade(0, "1"), _trade(2, "1", hours=30), _trade(4, "1"), _trade(8, "1")]
    segs, purged = split_segments(trades, 3, T0, T0 + timedelta(days=9))
    assert [len(s) for s in segs] == [1, 1, 1] and purged == 1  # day-2 trade ends after segment 1
    with pytest.raises(ValueError):
        split_segments(trades, 0, T0, T0 + timedelta(days=9))


def _replay(extra, exits: dict[str, object] | None = None, min_rr: str = "0.1"):
    cfg = ExitConfig.model_validate(
        {"resistance_buffer_atr": "0.25", "volatility_reach_atr": "1.5", **(exits or {})}
    )
    a = ReplayAssumptions(
        spread_bps=0, entry_slippage_bps=0, exit_slippage_bps=0, horizon_candles=6,
        fixed_target_r=2, window_candles=WINDOW,
    )  # fmt: skip
    candles = {M15: m15(extra), H1: h1(), Timeframe_H4: h1()}
    return run_replay(
        candles, pair=BTC, tp_config=tp_config(), reentry_config=REENTRY, features_config=FCFG,
        exit_config=cfg, taker_fee_percent=D(0), min_net_reward_risk=D(min_rr), assumptions=a,
        regime_fn=lambda t, by_tf: regime(at=t), start=NOW - timedelta(hours=2),
        end=NOW + timedelta(hours=1),
    )  # fmt: skip


Timeframe_H4 = __import__("aate.domain", fromlist=["Timeframe"]).Timeframe.H4
RISE = [(1385, 1395, 1380, 1390), (1390, 1450, 1388, 1445)]  # fills, then runs to 1445


def test_end_to_end_replay_finds_the_setup_once_and_runs_each_variant() -> None:
    r = _replay(RISE)
    assert r.signals == 1  # later confirmations of the same pullback are dropped
    assert [v.name for v in r.variants] == ["fixed_target", "structure"]  # rules not configured
    fixed, structure = r.variants
    assert [t.exit_reason for t in structure.trades] == [ExitReason.TARGET]
    assert abs(structure.trades[0].net_r - D("0.1309")) < D("0.0005")  # (1388.73-1385)/28.53
    assert [t.candles_held for t in fixed.trades] == [2]  # 2R target 1442 needs the 2nd candle
    assert fixed.trades[0].net_r == D(2) or abs(fixed.trades[0].net_r - 2) < D("0.01")


def test_configured_rules_add_variants_and_the_net_floor_filters_setups() -> None:
    exits = {
        "trailing": {"status": "candidate", "activation_r": "0.5", "trail_atr": "1"},
        "time_stop": {"status": "candidate", "max_candles": 3},
    }
    r = _replay(RISE, exits)
    assert [v.name for v in r.variants][-2:] == ["structure_trailing", "structure_trailing_time"]
    strict = _replay(RISE, min_rr="1.5")  # the structure target (0.13R) cannot pay a 1.5 floor
    s = next(v for v in strict.variants if v.name == "structure")
    assert s.trades == () and s.target_rejections == {"net_rr_too_low": 1}
    text = render_markdown(r, start=T0, end=T0 + timedelta(days=1), segments=2, assumptions="test")
    assert "## Funnel" in text and "structure_trailing_time" in text and "Caveats" in text
