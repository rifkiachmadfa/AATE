"""Deterministic candle builders and a small-period config for feature tests (no network)."""

import random
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from aate.config import FeaturesConfig
from aate.domain import Candle, Pair, Timeframe

BTC = Pair.parse("btc_idr")
ETH = Pair.parse("eth_idr")
# 4h-aligned reference instant so that 15m, 1h and 4h grids all coincide in tests.
GRID_START = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)


def small_config(**overrides: int) -> FeaturesConfig:
    """Small periods so warm-up thresholds are easy to reason about.

    Needs: ema_fast 6, ema_slow 10, atr 9, rsi 9, adx 12, volume 4, obv 4, swing 5,
    volatility percentile 13, vwap 16 candles on 15m (4 on 1h, 1 on 4h).
    """
    values = {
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
    values.update(overrides)
    return FeaturesConfig.model_validate(values)


def make_candle(
    open_time: datetime,
    *,
    o: str | int,
    h: str | int,
    low: str | int,
    c: str | int,
    v: str | int = 10,
    pair: Pair = BTC,
    tf: Timeframe = Timeframe.M15,
) -> Candle:
    return Candle(
        pair=pair,
        timeframe=tf,
        open_time=open_time,
        open=Decimal(str(o)),
        high=Decimal(str(h)),
        low=Decimal(str(low)),
        close=Decimal(str(c)),
        volume=Decimal(str(v)),
    )


def random_walk(
    n: int,
    *,
    tf: Timeframe = Timeframe.M15,
    start: datetime = GRID_START,
    seed: int = 1,
    pair: Pair = BTC,
    base: int = 1_000_000,
) -> list[Candle]:
    """Contiguous random-walk candles with integer prices (exact Decimal) and varying volume."""
    rng = random.Random(seed)
    out: list[Candle] = []
    price = base
    for i in range(n):
        open_ = price
        close = max(1000, open_ + rng.randint(-5000, 5200))
        high = max(open_, close) + rng.randint(0, 3000)
        low = min(open_, close) - rng.randint(0, 3000)
        out.append(
            make_candle(
                start + i * tf.duration,
                o=open_,
                h=high,
                low=low,
                c=close,
                v=rng.randint(1, 100),
                pair=pair,
                tf=tf,
            )
        )
        price = close
    return out


def close_time_of(candles: list[Candle], count: int) -> datetime:
    """Close time of the ``count``-th candle (1-based)."""
    return candles[count - 1].close_time


def aggregate(candles_15m: list[Candle], tf: Timeframe) -> list[Candle]:
    """Build higher-timeframe candles from 15m candles on the same grid (complete buckets only)."""
    per = int(tf.duration / Timeframe.M15.duration)
    out: list[Candle] = []
    for i in range(0, len(candles_15m) - per + 1, per):
        chunk = candles_15m[i : i + per]
        out.append(
            make_candle(
                chunk[0].open_time,
                o=chunk[0].open,
                h=max(c.high for c in chunk),
                low=min(c.low for c in chunk),
                c=chunk[-1].close,
                v=sum(c.volume for c in chunk),
                pair=chunk[0].pair,
                tf=tf,
            )
        )
    return out


def minutes(n: int) -> timedelta:
    return timedelta(minutes=n)
