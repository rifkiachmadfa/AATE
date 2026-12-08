"""Offline chain: real feature engine and regime detector feeding the entry evaluator."""

from strategy_helpers import (
    BTC,
    FCFG,
    H1,
    NOW,
    PULLBACK,
    RECLAIM,
    REENTRY,
    WINDOW,
    Bar,
    D,
    candles,
    m15,
    tp_config,
)

from aate.config import RegimeConfig
from aate.domain import Candle, OrderBook, OrderBookLevel, Timeframe
from aate.regime import Regime, RegimeResult, detect_regime_from_candles
from aate.strategy import Action, EntryEvaluator, SqliteReentryStateStore, WaitCode

REGIME_CFG = RegimeConfig.model_validate(
    {
        "abnormal_volume_ratio": 5,
        "abnormal_jump_atr": 4,
        "abnormal_spread_bps": 100,
        "abnormal_spread_multiple": 3,
        "max_spread_age_seconds": 10,
        "high_vol_percentile": 100,
        "high_vol_atr_pct": "0.5",  # the synthetic prices are small, so ATR/close is large
        "trend_adx_min": 25,
        "range_adx_max": 20,
    }
)


def _calm_pullback_15m() -> list[Candle]:
    """The base scenario with wider impulse candles. The detector calls an expanding-range
    pullback HIGH_VOLATILITY (15m ATR percentile), so here the pullback is calmer than the rise."""
    rise: list[Bar] = [
        (990 + 10 * i, 1012 + 10 * i, 978 + 10 * i, 1000 + 10 * i) for i in range(40)
    ]
    return m15(bars=[*rise, *PULLBACK, RECLAIM])


def _trend(tf: Timeframe) -> list[Candle]:
    """Impulses of four candles up and two down: higher highs and higher lows."""
    bars: list[Bar] = []
    price = 1000
    for i in range(48):
        close = price + (20 if i % 6 < 4 else -15)
        bars.append((price, max(price, close) + 2, min(price, close) - 2, close))
        price = close
    return candles(bars, tf, end=NOW)


def _regime(by_tf: dict[Timeframe, list[Candle]]) -> RegimeResult:
    book = OrderBook(
        pair=BTC,
        bids=(OrderBookLevel(price=D(1384), volume=D(1)),),
        asks=(OrderBookLevel(price=D(1385), volume=D(1)),),
        fetched_at=NOW,
    )
    return detect_regime_from_candles(
        by_tf, book, REGIME_CFG, FCFG, pair=BTC, decision_time=NOW, window_candles=WINDOW
    )


def test_real_regime_to_setup_then_locked_after_use() -> None:
    by_tf = {
        Timeframe.M15: _calm_pullback_15m(),
        H1: _trend(H1),
        Timeframe.H4: _trend(Timeframe.H4),
    }
    result = _regime(by_tf)
    assert result.regime is Regime.TREND_UP, result.reasons

    store = SqliteReentryStateStore(":memory:")
    evaluator = EntryEvaluator(store, tp_config(), REENTRY, FCFG, window_candles=WINDOW)

    def decide() -> object:
        return evaluator.evaluate(
            by_tf[Timeframe.M15], by_tf[H1], result, pair=BTC, decision_time=NOW
        )

    uninitialized = decide()
    assert uninitialized.codes == {WaitCode.REENTRY_STATE_UNKNOWN}  # type: ignore[attr-defined]
    store.initialize(NOW.replace(hour=0))
    decision = decide()
    assert decision.action is Action.SETUP, decision  # type: ignore[attr-defined]
    store.consume_setup(decision.setup, NOW)  # type: ignore[attr-defined]
    assert decide().codes == {WaitCode.SETUP_ALREADY_USED}  # type: ignore[attr-defined]
