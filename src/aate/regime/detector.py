"""Rule-based regime detector (M2b): pure functions, no state, no network.

Priority (first match wins): ABNORMAL > UNKNOWN > HIGH_VOLATILITY > trend / range.

1. ABNORMAL (hard triggers, all reported): volume spike and price jump on the newest closed 15m
   candle, spread too wide (absolute, and relative to a caller-supplied baseline), or
   inconsistent data (a rejected candle window, a crossed order book, mismatched pair or time).
   A trigger that can be evaluated and fires wins even if other inputs are missing.
2. UNKNOWN: any input needed to rule out ABNORMAL or to classify is unavailable (warm-up,
   missing timeframe, no or stale order book). Nothing is guessed or filled.
3. HIGH_VOLATILITY: ATR/close percentile or absolute level on the 15m or 1h snapshot.
4. Trend / range from ADX, DI and EMA order on BOTH 1h and 4h. 15m is not used for direction, so
   a pullback cannot flip the regime. Mixed or in-between evidence is UNKNOWN (``AMBIGUOUS``).

Not here: hysteresis, cooldown and strategy choice (Selector, M5); calibrated probabilities (M4).
The score is an uncalibrated heuristic, see ``RegimeResult``.
"""

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from decimal import Decimal

from aate.config import FeaturesConfig, RegimeConfig
from aate.domain.errors import DataValidationError
from aate.domain.market import Pair
from aate.domain.marketdata import Candle, OrderBook, Timeframe
from aate.features import (
    FeatureName,
    FeatureSnapshot,
    MultiTimeframeFeatures,
    closed_candles_at,
    compute_multi_timeframe,
)
from aate.marketdata.liquidity import spread_bps
from aate.regime.models import ReasonCode, Regime, RegimeReason, RegimeResult

DECISION_TIMEFRAME = Timeframe.M15
REQUIRED_TIMEFRAMES = (Timeframe.M15, Timeframe.H1, Timeframe.H4)

_ZERO = Decimal(0)
_ONE = Decimal(1)
_TWO = Decimal(2)
_SCORE_STEP = Decimal("0.0001")

# Features each timeframe must provide.
_NEEDED: dict[Timeframe, tuple[FeatureName, ...]] = {
    Timeframe.M15: (
        FeatureName.VOLUME_RATIO,
        FeatureName.ATR,
        FeatureName.VOLATILITY_PERCENTILE,
    ),
    Timeframe.H1: (
        FeatureName.ADX,
        FeatureName.EMA_FAST,
        FeatureName.EMA_SLOW,
        FeatureName.ATR,
        FeatureName.VOLATILITY_PERCENTILE,
    ),
    Timeframe.H4: (FeatureName.ADX, FeatureName.EMA_FAST, FeatureName.EMA_SLOW),
}


def detect_regime(
    features: MultiTimeframeFeatures,
    recent_15m: Sequence[Candle],
    order_book: OrderBook | None,
    config: RegimeConfig,
    features_config: FeaturesConfig,
    *,
    baseline_spread_bps: Decimal | None = None,
    previous: RegimeResult | None = None,
) -> RegimeResult:
    """Label the regime of ``features.pair`` at ``features.decision_time``.

    ``recent_15m``: the pair's 15m candles (at least the newest two closed ones; later ones that
    are still forming are ignored). ``order_book``: a fresh book for the spread checks (spread
    comes from M1's ``spread_bps``); None makes the result UNKNOWN. ``baseline_spread_bps``: the
    pair's normal spread if the caller has one (M1 does not persist it yet); without it only the
    absolute spread ceiling applies. ``previous``: the preceding result of the same pair, used
    only for the persistence counter. Raises ``ValueError`` for caller bugs (wrong pair, time
    going backwards, non-positive baseline), never for market data problems.
    """
    if baseline_spread_bps is not None and baseline_spread_bps <= 0:
        raise ValueError("baseline_spread_bps must be positive")
    decision_time = features.decision_time
    snaps = {tf: features.snapshots.get(tf) for tf in REQUIRED_TIMEFRAMES}
    snap15 = snaps[Timeframe.M15]
    close_time = snap15.last_close_time if snap15 is not None else decision_time

    abnormal: list[RegimeReason] = []
    unknown: list[RegimeReason] = []

    # --- completeness of the snapshots
    for tf, snap in snaps.items():
        if snap is None:
            unknown.append(_r(ReasonCode.TIMEFRAME_MISSING, f"no {tf.value} snapshot"))
            continue
        absent = [n.value for n in _NEEDED[tf] if not snap.is_available(n)]
        if absent:
            unknown.append(
                _r(ReasonCode.FEATURE_MISSING, f"{tf.value}: unavailable {', '.join(absent)}")
            )

    # --- ABNORMAL triggers on the newest 15m candle
    if snap15 is not None:
        _check_candles(snap15, recent_15m, features_config, config, abnormal, unknown)
    # --- spread
    _check_spread(order_book, features, config, baseline_spread_bps, abnormal, unknown)

    if abnormal:
        return _result(features, close_time, Regime.ABNORMAL, None, abnormal, previous)
    if unknown:
        return _result(features, close_time, Regime.UNKNOWN, None, unknown, previous)

    s15, s1h, s4h = (snaps[tf] for tf in REQUIRED_TIMEFRAMES)
    assert s15 is not None and s1h is not None and s4h is not None  # unknown list was empty

    # --- HIGH_VOLATILITY
    vol_reasons, vol_score = _high_volatility(s15, s1h, config)
    if vol_reasons:
        return _result(
            features, close_time, Regime.HIGH_VOLATILITY, vol_score, vol_reasons, previous
        )

    # --- trend / range
    state_1h, note_1h = _trend_state(s1h, config)
    state_4h, note_4h = _trend_state(s4h, config)
    detail = f"1h {note_1h}; 4h {note_4h}"
    if state_1h == state_4h == "UP":
        score = _mean(_trend_strength(s, config) for s in (s1h, s4h))
        reasons = [_r(ReasonCode.TREND_UP_ALIGNED, detail)]
        return _result(features, close_time, Regime.TREND_UP, score, reasons, previous)
    if state_1h == state_4h == "DOWN":
        score = _mean(_trend_strength(s, config) for s in (s1h, s4h))
        reasons = [_r(ReasonCode.TREND_DOWN_ALIGNED, detail)]
        return _result(features, close_time, Regime.TREND_DOWN, score, reasons, previous)
    if state_1h == state_4h == "RANGE":
        score = _mean(_range_strength(s, config) for s in (s1h, s4h))
        reasons = [_r(ReasonCode.RANGE_ALIGNED, detail)]
        return _result(features, close_time, Regime.RANGE, score, reasons, previous)
    reasons = [_r(ReasonCode.AMBIGUOUS, detail)]
    return _result(features, close_time, Regime.UNKNOWN, None, reasons, previous)


def detect_regime_from_candles(
    candles_by_timeframe: Mapping[Timeframe, Sequence[Candle]],
    order_book: OrderBook | None,
    config: RegimeConfig,
    features_config: FeaturesConfig,
    *,
    pair: Pair,
    decision_time: datetime,
    window_candles: int,
    baseline_spread_bps: Decimal | None = None,
    previous: RegimeResult | None = None,
) -> RegimeResult:
    """Compute features, then ``detect_regime``. Candle data the feature engine rejects (gap,
    duplicate, out of order, zero volume, mixed pair/timeframe, stale history) is inconsistent
    data and gives ABNORMAL instead of an exception. A timeframe absent from the mapping gives
    UNKNOWN."""
    absent = [tf for tf in REQUIRED_TIMEFRAMES if tf not in candles_by_timeframe]
    recent = candles_by_timeframe.get(DECISION_TIMEFRAME, ())
    if not absent:
        try:
            features = compute_multi_timeframe(
                candles_by_timeframe,
                features_config,
                decision_time=decision_time,
                window_candles=window_candles,
                timeframes=REQUIRED_TIMEFRAMES,
            )
        except DataValidationError as exc:
            reasons = [_r(ReasonCode.DATA_INCONSISTENT, f"feature input rejected: {exc}")]
            closed = closed_candles_at(recent, decision_time)
            close_time = max((c.close_time for c in closed), default=decision_time)
            return _finish(
                pair, decision_time, close_time, Regime.ABNORMAL, None, reasons, previous
            )
        if features.pair != pair:
            reasons = [_r(ReasonCode.DATA_INCONSISTENT, f"candles are for {features.pair}")]
            return _finish(
                pair,
                decision_time,
                features.get(DECISION_TIMEFRAME).last_close_time,
                Regime.ABNORMAL,
                None,
                reasons,
                previous,
            )
        return detect_regime(
            features,
            recent,
            order_book,
            config,
            features_config,
            baseline_spread_bps=baseline_spread_bps,
            previous=previous,
        )
    reasons = [_r(ReasonCode.TIMEFRAME_MISSING, f"no candles for {tf.value}") for tf in absent]
    closed = closed_candles_at(recent, decision_time)
    close_time = max((c.close_time for c in closed), default=decision_time)
    return _finish(pair, decision_time, close_time, Regime.UNKNOWN, None, reasons, previous)


# ---------------------------------------------------------------- ABNORMAL checks


def _check_candles(
    snap: FeatureSnapshot,
    recent_15m: Sequence[Candle],
    features_config: FeaturesConfig,
    config: RegimeConfig,
    abnormal: list[RegimeReason],
    unknown: list[RegimeReason],
) -> None:
    ratio = snap.volume_ratio
    if ratio is not None and ratio >= config.abnormal_volume_ratio:
        abnormal.append(
            _r(
                ReasonCode.VOLUME_SPIKE,
                f"15m volume ratio {_f(ratio)} >= {_f(config.abnormal_volume_ratio)}",
            )
        )

    closed = closed_candles_at(recent_15m, snap.as_of)
    if len(closed) < 2:
        unknown.append(_r(ReasonCode.FEATURE_MISSING, "need 2 closed 15m candles for jump check"))
        return
    prev_c, last_c = closed[-2], closed[-1]
    problem = _candle_problem(snap, prev_c, last_c)
    if problem is not None:
        abnormal.append(_r(ReasonCode.DATA_INCONSISTENT, problem))
        return

    period = features_config.atr_period
    if snap.atr is None:
        return  # already reported as FEATURE_MISSING by the completeness check
    if period < 2 or snap.candles_used < period + 2:
        unknown.append(
            _r(ReasonCode.FEATURE_MISSING, "ATR before the newest candle is not derivable")
        )
        return
    true_range = max(
        last_c.high - last_c.low, abs(last_c.high - prev_c.close), abs(last_c.low - prev_c.close)
    )
    # Wilder: ATR_t = (ATR_{t-1} * (p - 1) + TR_t) / p  =>  ATR_{t-1} is recovered exactly, so
    # the spike is measured against the ATR that did NOT include it.
    atr_before = (snap.atr * period - true_range) / (period - 1)
    if atr_before <= 0:
        if true_range > 0:
            abnormal.append(_r(ReasonCode.PRICE_JUMP, "15m true range > 0 after zero ATR"))
        return
    jump = true_range / atr_before
    if jump >= config.abnormal_jump_atr:
        abnormal.append(
            _r(
                ReasonCode.PRICE_JUMP,
                f"15m true range {_f(jump)} x prior ATR >= {_f(config.abnormal_jump_atr)}",
            )
        )


def _candle_problem(snap: FeatureSnapshot, prev_c: Candle, last_c: Candle) -> str | None:
    for c in (prev_c, last_c):
        if c.pair != snap.pair or c.timeframe != DECISION_TIMEFRAME:
            return f"15m candles do not match {snap.pair} {DECISION_TIMEFRAME.value}"
    if last_c.close_time != snap.last_close_time:
        return "newest closed 15m candle differs from the feature snapshot's"
    if last_c.open_time - prev_c.open_time != DECISION_TIMEFRAME.duration:
        return "newest two 15m candles are not contiguous"
    if last_c.close != snap.close:
        return "newest 15m close differs from the feature snapshot's"
    return None


def _check_spread(
    book: OrderBook | None,
    features: MultiTimeframeFeatures,
    config: RegimeConfig,
    baseline: Decimal | None,
    abnormal: list[RegimeReason],
    unknown: list[RegimeReason],
) -> None:
    if book is None:
        unknown.append(_r(ReasonCode.ORDER_BOOK_UNAVAILABLE, "no order book supplied"))
        return
    if book.pair != features.pair:
        abnormal.append(_r(ReasonCode.DATA_INCONSISTENT, f"order book is for {book.pair}"))
        return
    # fetched_at is LOCAL time, decision_time is exchange time: the tolerance covers small skew.
    tolerance = timedelta(seconds=float(config.max_spread_age_seconds))
    age = features.decision_time - book.fetched_at
    if age < -tolerance:
        abnormal.append(_r(ReasonCode.DATA_INCONSISTENT, "order book fetched after decision time"))
        return
    if age > tolerance:
        unknown.append(
            _r(ReasonCode.ORDER_BOOK_STALE, f"order book is {age.total_seconds():.1f}s old")
        )
        return
    try:
        spread = spread_bps(book)
    except ValueError as exc:  # empty side or crossed book
        abnormal.append(_r(ReasonCode.DATA_INCONSISTENT, f"order book unusable: {exc}"))
        return
    if spread >= config.abnormal_spread_bps:
        abnormal.append(
            _r(
                ReasonCode.SPREAD_WIDE,
                f"spread {_f(spread)} bps >= {_f(config.abnormal_spread_bps)} bps",
            )
        )
    if baseline is not None and spread >= baseline * config.abnormal_spread_multiple:
        abnormal.append(
            _r(
                ReasonCode.SPREAD_WIDENED,
                f"spread {_f(spread)} bps >= {_f(config.abnormal_spread_multiple)} x "
                f"baseline {_f(baseline)} bps",
            )
        )


# ---------------------------------------------------------------- volatility, trend, range


def _high_volatility(
    s15: FeatureSnapshot, s1h: FeatureSnapshot, config: RegimeConfig
) -> tuple[list[RegimeReason], Decimal]:
    reasons: list[RegimeReason] = []
    parts: list[Decimal] = []
    for snap in (s15, s1h):
        pct, atr_pct = snap.atr_pct_percentile, snap.atr_pct
        assert pct is not None and atr_pct is not None
        tf = snap.timeframe.value
        if pct >= config.high_vol_percentile:
            reasons.append(
                _r(
                    ReasonCode.VOLATILITY_PERCENTILE,
                    f"{tf} ATR/close percentile {_f(pct)} >= {_f(config.high_vol_percentile)}",
                )
            )
        if atr_pct >= config.high_vol_atr_pct:
            reasons.append(
                _r(
                    ReasonCode.VOLATILITY_ATR,
                    f"{tf} ATR/close {_f(atr_pct)} >= {_f(config.high_vol_atr_pct)}",
                )
            )
        parts.append(pct / 100)
        parts.append(atr_pct / (_TWO * config.high_vol_atr_pct))
    return reasons, _unit(max(parts))


def _trend_state(snap: FeatureSnapshot, config: RegimeConfig) -> tuple[str, str]:
    adx, plus, minus = snap.adx, snap.plus_di, snap.minus_di
    fast, slow = snap.ema_fast, snap.ema_slow
    assert adx is not None and plus is not None and minus is not None
    assert fast is not None and slow is not None
    if adx >= config.trend_adx_min:
        if plus > minus and fast > slow:
            return "UP", f"UP (ADX {_f(adx)}, +DI>-DI, EMA fast>slow)"
        if minus > plus and fast < slow:
            return "DOWN", f"DOWN (ADX {_f(adx)}, -DI>+DI, EMA fast<slow)"
        return "CONFLICT", f"CONFLICT (ADX {_f(adx)}, DI and EMA order disagree)"
    if adx <= config.range_adx_max:
        return "RANGE", f"RANGE (ADX {_f(adx)} <= {_f(config.range_adx_max)})"
    return "NEUTRAL", f"NEUTRAL (ADX {_f(adx)} between thresholds)"


def _trend_strength(snap: FeatureSnapshot, config: RegimeConfig) -> Decimal:
    assert snap.adx is not None
    return _unit(snap.adx / (_TWO * config.trend_adx_min))  # 0.5 at the threshold, 1 at 2x


def _range_strength(snap: FeatureSnapshot, config: RegimeConfig) -> Decimal:
    assert snap.adx is not None
    return _unit(_ONE - snap.adx / (_TWO * config.range_adx_max))  # 0.5 at the ceiling


# ---------------------------------------------------------------- persistence and helpers


def _persistence(
    pair: Pair,
    close_time: datetime,
    regime: Regime,
    previous: RegimeResult | None,
) -> tuple[int, Regime | None]:
    if previous is None:
        return 1, None
    if previous.pair != pair:
        raise ValueError(f"previous result is for {previous.pair}, not {pair}")
    elapsed = close_time - previous.candle_close_time
    if elapsed < timedelta(0):
        raise ValueError("previous result is newer than this decision (time went backwards)")
    same = previous.regime == regime
    origin = previous.previous_regime if same else previous.regime
    if not same:
        return 1, origin
    if elapsed == timedelta(0):
        return previous.persistence_candles, origin  # same candle re-evaluated
    if elapsed == DECISION_TIMEFRAME.duration:
        return previous.persistence_candles + 1, origin
    return 1, origin  # candles were skipped: continuity is not claimed


def _result(
    features: MultiTimeframeFeatures,
    close_time: datetime,
    regime: Regime,
    score: Decimal | None,
    reasons: Sequence[RegimeReason],
    previous: RegimeResult | None,
) -> RegimeResult:
    return _finish(
        features.pair, features.decision_time, close_time, regime, score, reasons, previous
    )


def _finish(
    pair: Pair,
    decision_time: datetime,
    close_time: datetime,
    regime: Regime,
    score: Decimal | None,
    reasons: Sequence[RegimeReason],
    previous: RegimeResult | None,
) -> RegimeResult:
    count, origin = _persistence(pair, close_time, regime, previous)
    return RegimeResult(
        pair=pair,
        decision_time=decision_time,
        candle_close_time=close_time,
        regime=regime,
        uncalibrated_score=score,
        reasons=tuple(reasons),
        persistence_candles=count,
        previous_regime=origin,
    )


def _r(code: ReasonCode, detail: str) -> RegimeReason:
    return RegimeReason(code=code, detail=detail)


def _unit(value: Decimal) -> Decimal:
    return min(_ONE, max(_ZERO, value)).quantize(_SCORE_STEP)


def _mean(values: Iterable[Decimal]) -> Decimal:
    items = list(values)
    return _unit(sum(items, _ZERO) / len(items))


def _f(value: Decimal) -> str:
    return f"{value:.4g}"


__all__ = [
    "DECISION_TIMEFRAME",
    "REQUIRED_TIMEFRAMES",
    "detect_regime",
    "detect_regime_from_candles",
]
