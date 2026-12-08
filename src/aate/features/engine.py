"""Feature engine (M2a): pure functions from closed candles to a ``FeatureSnapshot``.

No-look-ahead guarantees
1. Only candles with ``close_time <= as_of`` are used. A candle still forming at ``as_of`` is
   ignored even if it is present in the input, so callers cannot leak it by accident.
2. Higher timeframes follow rule 1 with the SAME ``as_of`` (the 15m decision time): a 4h or 1h
   candle that closes after the decision instant is not used. No grid alignment is assumed;
   closure is derived from each candle's own open time and duration.
3. Swing pivots are reported only once their right-hand confirmation candles have closed.
4. Every indicator is causal (see ``indicators``): appending later candles never changes a
   value that was already computable.

Fail-closed behaviour
- Bad input (mixed pair/timeframe, gap, duplicate, out of order, zero volume) or stale history
  (newest closed candle is a full timeframe or more behind ``as_of``) raises
  ``DataValidationError``. The caller maps that to ABNORMAL/UNKNOWN; it is never repaired.
- Not enough history for a feature (warm-up) leaves it ``None`` and lists it in ``missing``.

Reproducibility: values are computed from at most the newest ``window_candles`` closed candles
(the stored history length), so the result for a given instant does not depend on how much
older data a backtest happens to hold. Arithmetic runs in a pinned Decimal context.
"""

from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from typing import Any

from aate.config import FEATURE_TIMEFRAMES, FeaturesConfig
from aate.domain.errors import DataValidationError
from aate.domain.marketdata import Candle, Timeframe
from aate.exchange.validation import validate_candles
from aate.features import indicators as ind
from aate.features.models import (
    FeatureName,
    FeatureSnapshot,
    MissingFeature,
    MissingReason,
    MultiTimeframeFeatures,
    SwingPoint,
)

DECIMAL_PRECISION = 28


def closed_candles_at(candles: Sequence[Candle], as_of: datetime) -> tuple[Candle, ...]:
    """Candles complete at ``as_of`` (``close_time <= as_of``), input order preserved."""
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ValueError("'as_of' must be timezone-aware")
    return tuple(c for c in candles if c.is_closed(as_of))


def compute_snapshot(
    candles: Sequence[Candle],
    timeframe: Timeframe,
    config: FeaturesConfig,
    *,
    as_of: datetime,
    window_candles: int,
) -> FeatureSnapshot:
    """Features of one pair/timeframe as of ``as_of`` (exchange time). See module docstring."""
    if window_candles < 1:
        raise ValueError("window_candles must be >= 1")
    config.vwap_candles(timeframe)  # a misconfigured window is a config error, not a data error

    closed = closed_candles_at(candles, as_of)
    window = closed[-window_candles:]
    validate_candles(window, timeframe)
    newest = window[-1]
    if as_of - newest.close_time >= timeframe.duration:
        raise DataValidationError(
            f"{newest.pair} {timeframe.value}: newest closed candle opened "
            f"{newest.open_time.isoformat()}, as_of is {as_of.isoformat()}; a more recent "
            "closed candle should exist (stale history)"
        )

    with localcontext() as ctx:
        ctx.prec = DECIMAL_PRECISION
        ctx.rounding = ROUND_HALF_EVEN
        return _build_snapshot(window, timeframe, config, as_of)


def compute_multi_timeframe(
    candles_by_timeframe: Mapping[Timeframe, Sequence[Candle]],
    config: FeaturesConfig,
    *,
    decision_time: datetime,
    window_candles: int,
    timeframes: Sequence[Timeframe] = FEATURE_TIMEFRAMES,
) -> MultiTimeframeFeatures:
    """Snapshots for every requested timeframe at one decision instant.

    Every timeframe in ``timeframes`` must be supplied (a missing one raises: a decision made on
    a partial view of the market is not allowed). Extra timeframes in the mapping are ignored.
    """
    if not timeframes:
        raise ValueError("timeframes must not be empty")
    snapshots: dict[Timeframe, FeatureSnapshot] = {}
    for timeframe in timeframes:
        if timeframe not in candles_by_timeframe:
            raise DataValidationError(f"no candles supplied for {timeframe.value}")
        snapshots[timeframe] = compute_snapshot(
            candles_by_timeframe[timeframe],
            timeframe,
            config,
            as_of=decision_time,
            window_candles=window_candles,
        )
    pairs = {s.pair for s in snapshots.values()}
    if len(pairs) != 1:
        raise DataValidationError("candles of different pairs were supplied")
    return MultiTimeframeFeatures(
        pair=next(iter(pairs)), decision_time=decision_time, snapshots=snapshots
    )


class FeatureEngine:
    """Thin holder of parameters. It keeps no state; every call is a pure function of its inputs.

    Construction fails if ``window_candles`` cannot satisfy the warm-up of any configured
    timeframe, so an engine that could never produce a complete snapshot cannot exist.
    """

    def __init__(
        self,
        config: FeaturesConfig,
        *,
        window_candles: int,
        timeframes: Sequence[Timeframe] = FEATURE_TIMEFRAMES,
    ) -> None:
        for timeframe in timeframes:
            needed = config.required_candles(timeframe)
            if needed > window_candles:
                raise ValueError(
                    f"features need {needed} {timeframe.value} candles but window is "
                    f"{window_candles}"
                )
        self._config = config
        self._window = window_candles
        self._timeframes = tuple(timeframes)

    def snapshot(
        self, candles: Sequence[Candle], timeframe: Timeframe, *, as_of: datetime
    ) -> FeatureSnapshot:
        return compute_snapshot(
            candles, timeframe, self._config, as_of=as_of, window_candles=self._window
        )

    def multi_timeframe(
        self, candles_by_timeframe: Mapping[Timeframe, Sequence[Candle]], *, decision_time: datetime
    ) -> MultiTimeframeFeatures:
        return compute_multi_timeframe(
            candles_by_timeframe,
            self._config,
            decision_time=decision_time,
            window_candles=self._window,
            timeframes=self._timeframes,
        )


# ---------------------------------------------------------------- internals


def _build_snapshot(
    window: Sequence[Candle], timeframe: Timeframe, cfg: FeaturesConfig, as_of: datetime
) -> FeatureSnapshot:
    n = len(window)
    highs = [c.high for c in window]
    lows = [c.low for c in window]
    closes = [c.close for c in window]
    volumes = [c.volume for c in window]
    close = closes[-1]

    values: dict[str, Any] = {}
    missing: list[MissingFeature] = []

    def short(name: FeatureName, need: int) -> bool:
        if n >= need:
            return False
        missing.append(
            MissingFeature(name=name, reason=MissingReason.INSUFFICIENT_HISTORY, have=n, need=need)
        )
        return True

    def unavailable(name: FeatureName, reason: MissingReason) -> None:
        missing.append(MissingFeature(name=name, reason=reason))

    # EMAs
    if not short(FeatureName.EMA_FAST, cfg.min_candles_ema_fast):
        values["ema_fast"] = _last(ind.ema_series(closes, cfg.ema_fast_period))
    if not short(FeatureName.EMA_SLOW, cfg.min_candles_ema_slow):
        values["ema_slow"] = _last(ind.ema_series(closes, cfg.ema_slow_period))

    # ATR and the ATR-relative series it feeds
    atr_values: list[Decimal | None] = []
    if not short(FeatureName.ATR, cfg.min_candles_atr):
        atr_values = ind.atr_series(highs, lows, closes, cfg.atr_period)
        atr = _last(atr_values)
        values["atr"] = atr
        values["atr_pct"] = atr / close

    # ADX / DI
    if not short(FeatureName.ADX, cfg.min_candles_adx):
        adx = ind.adx_series(highs, lows, closes, cfg.adx_period)
        values["adx"] = _last(adx.adx)
        values["plus_di"] = _last(adx.plus_di)
        values["minus_di"] = _last(adx.minus_di)

    # RSI
    if not short(FeatureName.RSI, cfg.min_candles_rsi):
        values["rsi"] = _last(ind.rsi_series(closes, cfg.rsi_period))

    # Rolling VWAP (window length depends on the timeframe)
    vwap_n = cfg.vwap_candles(timeframe)
    if not short(FeatureName.VWAP, vwap_n):
        vwap = ind.rolling_vwap(highs, lows, closes, volumes, vwap_n)
        if vwap is None:
            unavailable(FeatureName.VWAP, MissingReason.ZERO_DENOMINATOR)
        else:
            values["vwap"] = vwap

    # Volume ratio and OBV flow
    if not short(FeatureName.VOLUME_RATIO, cfg.min_candles_volume_ratio):
        ratio = ind.volume_ratio(volumes, cfg.volume_period)
        if ratio is None:
            unavailable(FeatureName.VOLUME_RATIO, MissingReason.ZERO_DENOMINATOR)
        else:
            values["volume_ratio"] = ratio
    if not short(FeatureName.OBV_FLOW, cfg.min_candles_obv):
        flow = ind.obv_flow_ratio(closes, volumes, cfg.obv_period)
        if flow is None:
            unavailable(FeatureName.OBV_FLOW, MissingReason.ZERO_DENOMINATOR)
        else:
            values["obv_flow_ratio"] = flow

    # Volatility percentile: rank of the newest ATR/close among the trailing window
    if not short(FeatureName.VOLATILITY_PERCENTILE, cfg.min_candles_volatility_percentile):
        lookback = cfg.volatility_percentile_lookback
        atr_pct_window = [
            atr_value / close_value
            for atr_value, close_value in zip(
                atr_values[-lookback:], closes[-lookback:], strict=True
            )
            if atr_value is not None
        ]
        # Warm-up guarantees every ATR in the window exists (see min_candles_*); a shorter list
        # would mean a bug, so fail loudly instead of ranking a partial window.
        if len(atr_pct_window) != lookback:
            raise AssertionError("volatility window contains unavailable ATR values")
        values["atr_pct_percentile"] = ind.percentile_rank(atr_pct_window, atr_pct_window[-1])

    # Distances from EMA / VWAP in ATR units
    atr_now = values.get("atr")
    for name, field, reference in (
        (FeatureName.EMA_FAST_DISTANCE, "ema_fast_distance_atr", values.get("ema_fast")),
        (FeatureName.EMA_SLOW_DISTANCE, "ema_slow_distance_atr", values.get("ema_slow")),
        (FeatureName.VWAP_DISTANCE, "vwap_distance_atr", values.get("vwap")),
    ):
        if reference is None or atr_now is None:
            unavailable(name, MissingReason.DEPENDENCY_MISSING)
        elif atr_now == 0:
            unavailable(name, MissingReason.ZERO_DENOMINATOR)
        else:
            values[field] = (close - reference) / atr_now

    # Swing pivots (known only after the right-hand candles closed)
    swing_highs: tuple[SwingPoint, ...] = ()
    swing_lows: tuple[SwingPoint, ...] = ()
    if not short(FeatureName.SWING, cfg.min_candles_swing):
        high_idx, low_idx = ind.swing_pivot_indices(highs, lows, cfg.swing_left, cfg.swing_right)
        swing_highs = _points(window, high_idx, highs, cfg.swing_right)
        swing_lows = _points(window, low_idx, lows, cfg.swing_right)

    newest = window[-1]
    return FeatureSnapshot(
        pair=newest.pair,
        timeframe=timeframe,
        as_of=as_of,
        last_open_time=newest.open_time,
        last_close_time=newest.close_time,
        candles_used=n,
        close=close,
        swing_highs=swing_highs,
        swing_lows=swing_lows,
        missing=tuple(missing),
        **values,
    )


def _last(series: Sequence[Decimal | None]) -> Decimal:
    value = series[-1]
    if value is None:
        # Warm-up checks make this unreachable; refuse to continue rather than invent a value.
        raise AssertionError("indicator unavailable despite satisfied warm-up")
    return value


def _points(
    window: Sequence[Candle], indices: Sequence[int], prices: Sequence[Decimal], right: int
) -> tuple[SwingPoint, ...]:
    return tuple(
        SwingPoint(
            open_time=window[i].open_time,
            price=prices[i],
            confirmed_at=window[i + right].close_time,
        )
        for i in indices
    )
