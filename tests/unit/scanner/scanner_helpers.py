"""Builders for scanner tests (no network)."""

import tomllib
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from aate.config import FeaturesConfig, ScannerConfig
from aate.domain import Candle, Pair, Timeframe
from aate.features.models import FeatureSnapshot
from aate.scanner import CandleInputs, MarketInputs, ReferenceInputs

NOW = datetime(2026, 12, 8, 10, 7, 30, tzinfo=UTC)
BTC = Pair.parse("btc_idr")
ETH = Pair.parse("eth_idr")
SOL = Pair.parse("sol_idr")
_EXAMPLE = Path(__file__).resolve().parents[3] / "config" / "aate.example.toml"


def scanner_values(**overrides: Any) -> dict[str, Any]:
    raw = tomllib.loads(_EXAMPLE.read_text(encoding="utf-8"), parse_float=Decimal)
    values: dict[str, Any] = dict(raw["scanner"])
    values.update(overrides)
    return values


def scanner_cfg(**overrides: Any) -> ScannerConfig:
    return ScannerConfig.model_validate(scanner_values(**overrides))


def small_features() -> FeaturesConfig:
    return FeaturesConfig.model_validate(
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


def snap(tf: Timeframe = Timeframe.H1, **o: Any) -> FeatureSnapshot:
    """A complete, bullish feature snapshot; override fields to taste."""
    v: dict[str, Any] = {
        "pair": BTC,
        "timeframe": tf,
        "as_of": NOW,
        "last_open_time": NOW - timedelta(hours=2),
        "last_close_time": NOW - timedelta(hours=1),
        "candles_used": 50,
        "close": "110",
        "ema_fast": "108",
        "ema_slow": "100",
        "atr": "2",
        "atr_pct": "0.02",  # 200 bp
        "adx": "30",
        "plus_di": "30",
        "minus_di": "10",
        "rsi": "60",
        "vwap": "107",
        "volume_ratio": "2",
        "obv_flow_ratio": "0.3",
        "atr_pct_percentile": "50",
        "ema_fast_distance_atr": "1",
        "ema_slow_distance_atr": "5",
        "vwap_distance_atr": "1.5",
    }
    v.update(o)
    return FeatureSnapshot.model_validate(v)


def market(**o: Any) -> MarketInputs:
    v: dict[str, Any] = {
        "pair": ETH,
        "last": Decimal(110),
        "spread_bps": Decimal(10),
        "volume_quote_24h": Decimal(5_000_000_000),
        "ret_24h_pct": Decimal(3),
        "ret_7d_pct": Decimal(8),
    }
    v.update(o)
    return MarketInputs(**v)


REF = ReferenceInputs(
    btc_ret_24h_pct=Decimal(1), median_ret_24h_pct=Decimal(0), median_spread_bps=Decimal(10)
)


def candle_inputs(**o: Any) -> CandleInputs:
    v: dict[str, Any] = {
        "f1h": snap(),
        "f4h": snap(Timeframe.H4),
        "ret_1h_pct": Decimal(1),
        "ret_4h_pct": Decimal(2),
        "round_trip_cost_bps": Decimal(40),  # 40/200 = 0.2 of ATR
    }
    v.update(o)
    return CandleInputs(**v)


def grid_candle(pair: Pair, tf: Timeframe, open_time: datetime, base: int) -> Candle:
    """Deterministic rising series; price depends only on the grid index (provider-stable)."""
    step = int(tf.duration.total_seconds())
    n0 = int(NOW.timestamp()) // step
    n = int(open_time.timestamp()) // step
    drift = n - n0  # price stays near ``base`` around NOW
    wiggle = 1 if n % 2 else -1
    close = base + drift * base // 400 + wiggle * (base // 1000)
    return Candle(
        pair=pair,
        timeframe=tf,
        open_time=open_time,
        open=close - base // 500,
        high=close + base // 250,
        low=close - base // 250,
        close=close,
        volume=10 + (n % 3),
    )
