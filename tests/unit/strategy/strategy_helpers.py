"""Deterministic scenario for the Trend-Pullback tests (mock data only, no network).

15m: 40 rising candles (+10 each), then two pullback candles that close below the fast EMA and
one that closes back above it (the reclaim, closing at ``NOW``). 1h: a zigzag with higher highs
and higher lows.
"""

from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal

from aate.config import FeaturesConfig, ReentryConfig, TrendPullbackConfig
from aate.domain import Candle, Pair, Timeframe
from aate.regime import ReasonCode, Regime, RegimeReason, RegimeResult
from aate.strategy import Decision, ReentryState, evaluate_trend_pullback

BTC = Pair.parse("btc_idr")
ETH = Pair.parse("eth_idr")
M15, H1 = Timeframe.M15, Timeframe.H1
NOW = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)  # close of the reclaim candle
D = Decimal
WINDOW = 60

FCFG = FeaturesConfig.model_validate(
    {
        "ema_fast_period": 3,
        "ema_slow_period": 5,
        "atr_period": 4,
        "adx_period": 4,
        "rsi_period": 4,
        "vwap_window_hours": 4,
        "volume_period": 3,
        "obv_period": 3,
        "swing_left": 2,
        "swing_right": 2,
        "volatility_percentile_lookback": 5,
        "warmup_multiple": 2,
    }
)
REENTRY = ReentryConfig(
    state_db_path=":memory:", stop_out_cooldown_candles=4, abnormal_cooldown_candles=6
)


def tp_config(**over: object) -> TrendPullbackConfig:
    values: dict[str, object] = {
        "impulse_lookback_candles": 20,
        "pullback_max_candles": 8,
        "min_pullback_depth_atr": "1",
        "max_pullback_depth_atr": "4",
        "value_zone_break_atr": "0.5",
        "max_extension_ema_atr": "1",
        "max_extension_vwap_atr": "8",
        "invalidation_buffer_atr": "0.5",
        "setup_valid_candles": 2,
    }
    values.update(over)
    return TrendPullbackConfig.model_validate(values)


# (open, high, low, close)
Bar = tuple[int, int, int, int]
RISE: list[Bar] = [(990 + 10 * i, 1003 + 10 * i, 987 + 10 * i, 1000 + 10 * i) for i in range(40)]
PULLBACK: list[Bar] = [(1390, 1391, 1375, 1378), (1378, 1380, 1365, 1368)]
RECLAIM: Bar = (1368, 1387, 1366, 1385)
BASE_15M: list[Bar] = [*RISE, *PULLBACK, RECLAIM]
ZIGZAG_1H = [100, 110, 120, 130, 120, 110, 125, 140, 150, 140, 130, 145, 160, 170, 160, 150,
             165, 175]  # fmt: skip


def candles(bars: Sequence[Bar], tf: Timeframe, *, end: datetime, pair: Pair = BTC) -> list[Candle]:
    """Contiguous candles; the last one closes at ``end``."""
    first = end - len(bars) * tf.duration
    return [
        Candle(
            pair=pair, timeframe=tf, open_time=first + i * tf.duration, open=D(o), high=D(h),
            low=D(low), close=D(c), volume=D(10),
        )
        for i, (o, h, low, c) in enumerate(bars)
    ]  # fmt: skip


def m15(extra: Sequence[Bar] = (), *, bars: Sequence[Bar] | None = None) -> list[Candle]:
    """The base scenario (reclaim closes at NOW) plus ``extra`` candles after it."""
    base = list(BASE_15M if bars is None else bars)
    return candles([*base, *extra], M15, end=NOW + len(extra) * M15.duration)


def h1(closes: Sequence[int] = ZIGZAG_1H) -> list[Candle]:
    bars: list[Bar] = []
    prev = closes[0]
    for close in closes:
        bars.append((prev, max(prev, close) + 2, min(prev, close) - 2, close))
        prev = close
    return candles(bars, H1, end=NOW)


def regime(
    label: Regime = Regime.TREND_UP, *, at: datetime = NOW, pair: Pair = BTC
) -> RegimeResult:
    blocked = label in (Regime.ABNORMAL, Regime.UNKNOWN)
    return RegimeResult(
        pair=pair,
        decision_time=at,
        candle_close_time=at,
        regime=label,
        uncalibrated_score=None if blocked else D("0.7"),
        reasons=(RegimeReason(code=ReasonCode.TREND_UP_ALIGNED, detail="mock"),),
        persistence_candles=1,
    )


def known_state(**over: object) -> ReentryState:
    values: dict[str, object] = {"pair": BTC, "tracking_since": datetime(2026, 11, 1, tzinfo=UTC)}
    values.update(over)
    return ReentryState.model_validate(values)


_DEFAULT = object()


def evaluate(
    c15: list[Candle] | None = None,
    c1h: list[Candle] | None = None,
    *,
    at: datetime = NOW,
    state: object = _DEFAULT,
    reg: RegimeResult | None = None,
    window: int = WINDOW,
    **config: object,
) -> Decision:
    return evaluate_trend_pullback(
        m15() if c15 is None else c15,
        h1() if c1h is None else c1h,
        reg or regime(at=at),
        known_state() if state is _DEFAULT else state,  # type: ignore[arg-type]
        tp_config(**config),
        REENTRY,
        FCFG,
        pair=BTC,
        decision_time=at,
        window_candles=window,
    )
