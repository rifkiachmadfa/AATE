"""Trend-Pullback long, spot only (M2c): pure functions, no state, no network.

Rules (all must hold, otherwise WAIT with every reason that could be evaluated):
- Regime (1h and 4h, from M2b) is TREND_UP for this pair at this decision instant.
- 1h structure: the last two confirmed swing highs rise, the last two confirmed swing lows rise,
  and the newest 1h close is above the last swing low.
- 15m confirmation: a candle closes above the fast EMA after the previous one closed at or below
  it (the reclaim), no older than ``setup_valid_candles``, and the newest close is still above.
- 15m pullback: from the candle after the impulse high through the reclaim candle. It is bounded
  in length and in depth (ATR). The value zone starts at the fast EMA (entered by definition of
  the reclaim); no close may be far below the slow EMA, and the fast EMA is still above the slow
  one at the reclaim.
- Anti-FOMO: the newest close is not too far above the fast EMA or the VWAP, in ATR units.
- Re-entry guard: state is known; the whole pullback happened after tracking began and after the
  last exit; the pullback was not used before; no stop-out or abnormal cooldown is running.

A rising price is never a signal on its own: without a pullback and a reclaim there is no setup.
Only candles closed at ``decision_time`` are read.
"""

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal, localcontext

from aate.config import FeaturesConfig, ReentryConfig, TrendPullbackConfig
from aate.domain.errors import DataValidationError
from aate.domain.market import Pair
from aate.domain.marketdata import Candle, Timeframe
from aate.features import FeatureName, FeatureSnapshot, closed_candles_at, compute_snapshot
from aate.features import indicators as ind
from aate.features.engine import DECIMAL_PRECISION
from aate.regime import Regime, RegimeResult
from aate.strategy.models import (
    STRATEGY_ID,
    STRATEGY_VERSION,
    Action,
    Decision,
    ReentryState,
    Setup,
    WaitCode,
    WaitReason,
)

_M15 = Timeframe.M15


def evaluate_trend_pullback(
    candles_15m: Sequence[Candle],
    candles_1h: Sequence[Candle],
    regime: RegimeResult,
    state: ReentryState | None,
    config: TrendPullbackConfig,
    reentry_config: ReentryConfig,
    features_config: FeaturesConfig,
    *,
    pair: Pair,
    decision_time: datetime,
    window_candles: int,
) -> Decision:
    """Decide WAIT or one ``Setup`` for ``pair`` at ``decision_time`` (exchange time).

    Market-data problems give WAIT, never an exception. ``ValueError`` means a caller or
    configuration bug (``window_candles`` too small for the setup lifetime).
    """
    span = window_candles - config.setup_valid_candles + 1
    needed = max(
        features_config.min_candles_ema_slow,
        features_config.min_candles_atr,
        config.impulse_lookback_candles + 1,
    )
    if span < needed:
        raise ValueError(f"window_candles={window_candles} cannot hold the setup lookback")

    reasons: list[WaitReason] = []

    if regime.pair != pair or regime.decision_time != decision_time:
        reasons.append(
            _r(WaitCode.REGIME_INPUT_MISMATCH, "regime result is for another pair or instant")
        )
    elif regime.regime is not Regime.TREND_UP:
        reasons.append(_r(WaitCode.REGIME_NOT_TREND_UP, f"regime is {regime.regime.value}"))

    known = state if state is not None and state.pair == pair else None
    if known is None:
        reasons.append(_r(WaitCode.REENTRY_STATE_UNKNOWN, "re-entry state is not known"))
    else:
        _check_cooldowns(known, reentry_config, decision_time, reasons)

    try:
        s15 = compute_snapshot(
            candles_15m, _M15, features_config, as_of=decision_time, window_candles=window_candles
        )
        s1h = compute_snapshot(
            candles_1h,
            Timeframe.H1,
            features_config,
            as_of=decision_time,
            window_candles=window_candles,
        )
    except DataValidationError as exc:
        reasons.append(_r(WaitCode.DATA_INVALID, f"candles rejected: {exc}"))
        return _wait(pair, decision_time, reasons)
    if s15.pair != pair or s1h.pair != pair:
        reasons.append(_r(WaitCode.DATA_INVALID, "candles are for another pair"))
        return _wait(pair, decision_time, reasons)

    _check_structure(s1h, reasons)
    _check_extension(s15, config, reasons)

    window = closed_candles_at(candles_15m, decision_time)[-window_candles:]
    with localcontext() as ctx:
        ctx.prec = DECIMAL_PRECISION
        ctx.rounding = ROUND_HALF_EVEN
        setup = _find_setup(window, s15, config, features_config, pair, span, needed, reasons)

    if setup is not None and known is not None:
        _check_reentry(setup, known, reasons)

    if reasons or setup is None:
        return _wait(pair, decision_time, reasons)
    return Decision(pair=pair, decision_time=decision_time, action=Action.SETUP, setup=setup)


# ---------------------------------------------------------------- context checks


def _check_structure(s1h: FeatureSnapshot, reasons: list[WaitReason]) -> None:
    if not s1h.is_available(FeatureName.SWING):
        reasons.append(_r(WaitCode.FEATURE_MISSING, "1h: swing structure unavailable"))
        return
    highs, lows = s1h.swing_highs, s1h.swing_lows
    if len(highs) < 2 or len(lows) < 2:
        reasons.append(_r(WaitCode.STRUCTURE_UNCONFIRMED, "1h: fewer than two swing highs/lows"))
        return
    if not (highs[-1].price > highs[-2].price and lows[-1].price > lows[-2].price):
        reasons.append(_r(WaitCode.STRUCTURE_UNCONFIRMED, "1h: no higher high and higher low"))
    if s1h.close <= lows[-1].price:
        reasons.append(_r(WaitCode.STRUCTURE_BROKEN, "1h: close at or below the last swing low"))


def _check_extension(
    s15: FeatureSnapshot, config: TrendPullbackConfig, reasons: list[WaitReason]
) -> None:
    for distance, limit, code, name in (
        (
            s15.ema_fast_distance_atr,
            config.max_extension_ema_atr,
            WaitCode.EXTENDED_FROM_EMA,
            "fast EMA",
        ),
        (
            s15.vwap_distance_atr,
            config.max_extension_vwap_atr,
            WaitCode.EXTENDED_FROM_VWAP,
            "VWAP",
        ),
    ):
        if distance is None:
            reasons.append(_r(WaitCode.FEATURE_MISSING, f"15m: distance from {name} unavailable"))
        elif distance > limit:
            reasons.append(_r(code, f"{distance:.4g} ATR above {name} > {limit}"))


# ---------------------------------------------------------------- 15m pattern


@dataclass(frozen=True)
class _Series:
    """Indicators over a fixed-length window ending at the confirmation candle."""

    candles: Sequence[Candle]
    ema_fast: list[Decimal | None]
    ema_slow: list[Decimal | None]
    atr: Decimal


def _find_reclaim(
    window: Sequence[Candle],
    config: TrendPullbackConfig,
    features_config: FeaturesConfig,
    span: int,
    needed: int,
) -> tuple[int, _Series] | None:
    """Newest reclaim within the setup lifetime as ``(age_in_candles, series)``.

    Indicators are computed as of each candidate candle over at most ``span`` candles, so the
    same confirmation gives the same numbers however many candles later it is looked at.
    """
    for age in range(config.setup_valid_candles):
        end = len(window) - age
        sub = window[max(0, end - span) : end]
        if len(sub) < needed:
            return None
        closes = [c.close for c in sub]
        fast = ind.ema_series(closes, features_config.ema_fast_period)
        prev_ema, last_ema = fast[-2], fast[-1]
        if prev_ema is None or last_ema is None:
            return None
        if closes[-1] > last_ema and closes[-2] <= prev_ema:
            slow = ind.ema_series(closes, features_config.ema_slow_period)
            atr = ind.atr_series(
                [c.high for c in sub], [c.low for c in sub], closes, features_config.atr_period
            )
            if atr[-1] is None:
                return None
            return age, _Series(sub, fast, slow, atr[-1])
    return None


def _find_setup(
    window: Sequence[Candle],
    s15: FeatureSnapshot,
    config: TrendPullbackConfig,
    features_config: FeaturesConfig,
    pair: Pair,
    span: int,
    needed: int,
    reasons: list[WaitReason],
) -> Setup | None:
    """The setup of the newest valid confirmation, or None after appending why not."""
    if s15.ema_fast is None or len(window) < needed:
        reasons.append(_r(WaitCode.FEATURE_MISSING, "15m: not enough history for the pattern"))
        return None
    if s15.close <= s15.ema_fast:
        reasons.append(_r(WaitCode.CONFIRMATION_MISSING, "15m close is not above the fast EMA"))
        return None
    found = _find_reclaim(window, config, features_config, span, needed)
    if found is None:
        reasons.append(
            _r(
                WaitCode.CONFIRMATION_STALE,
                f"no reclaim of the fast EMA in the last {config.setup_valid_candles} candles",
            )
        )
        return None
    age, series = found
    sub, atr = series.candles, series.atr
    if atr <= 0:
        reasons.append(_r(WaitCode.FEATURE_MISSING, "15m: ATR is zero"))
        return None

    last = len(sub) - 1
    first = last - config.impulse_lookback_candles
    impulse_high = max(c.high for c in sub[first:last])
    # First candle that reached the high: a later equal high does not make a "new" pullback.
    peak = next(i for i in range(first, last) if sub[i].high == impulse_high)
    pullback = range(peak + 1, last + 1)
    low = min(sub[i].low for i in pullback)
    depth = (impulse_high - low) / atr
    found_problems = len(reasons)

    if len(pullback) > config.pullback_max_candles:
        reasons.append(
            _r(
                WaitCode.PULLBACK_TOO_LONG,
                f"{len(pullback)} candles since the high > {config.pullback_max_candles}",
            )
        )
    if depth < config.min_pullback_depth_atr:
        reasons.append(
            _r(
                WaitCode.PULLBACK_TOO_SHALLOW,
                f"depth {depth:.4g} ATR < {config.min_pullback_depth_atr}",
            )
        )
    if depth > config.max_pullback_depth_atr:
        reasons.append(
            _r(
                WaitCode.PULLBACK_TOO_DEEP,
                f"depth {depth:.4g} ATR > {config.max_pullback_depth_atr}",
            )
        )

    # Upper edge of the value zone is the fast EMA itself: the reclaim already requires a close
    # at or below it. Only the lower edge needs a check.
    for i in pullback:
        slow = series.ema_slow[i]
        if slow is None:
            reasons.append(_r(WaitCode.FEATURE_MISSING, "15m: EMA unavailable in the pullback"))
            return None
        if sub[i].close < slow - config.value_zone_break_atr * atr:
            reasons.append(
                _r(WaitCode.VALUE_ZONE_BROKEN, "a close fell too far below the slow EMA")
            )
            break
    fast_now, slow_now = series.ema_fast[last], series.ema_slow[last]
    if fast_now is None or slow_now is None or fast_now <= slow_now:
        reasons.append(_r(WaitCode.TREND_15M_BROKEN, "15m fast EMA is not above the slow EMA"))

    invalidation = low - config.invalidation_buffer_atr * atr
    if invalidation <= 0:
        reasons.append(_r(WaitCode.PULLBACK_TOO_DEEP, "invalidation price is not positive"))
    elif any(c.low <= invalidation for c in window[len(window) - age :]):
        reasons.append(
            _r(WaitCode.INVALIDATION_BREACHED, "price traded to invalidation after confirmation")
        )

    if len(reasons) > found_problems:
        return None
    confirmation = sub[last]
    anchor = sub[peak]
    pullback_id = _digest(STRATEGY_ID, pair.id, anchor.open_time.isoformat())
    return Setup(
        setup_id=_digest(pullback_id, STRATEGY_VERSION, confirmation.open_time.isoformat()),
        pullback_id=pullback_id,
        pair=pair,
        created_at=confirmation.close_time,
        expires_at=confirmation.close_time
        + timedelta(seconds=_M15.duration.total_seconds() * config.setup_valid_candles),
        pullback_started_at=sub[peak + 1].open_time,
        impulse_high=impulse_high,
        pullback_low=low,
        confirmation_close=confirmation.close,
        invalidation_price=invalidation,
        atr=atr,
        pullback_depth_atr=depth,
    )


# ---------------------------------------------------------------- re-entry guard


def _check_cooldowns(
    state: ReentryState,
    config: ReentryConfig,
    decision_time: datetime,
    reasons: list[WaitReason],
) -> None:
    for event, candles, code in (
        (state.last_stop_out_at, config.stop_out_cooldown_candles, WaitCode.COOLDOWN_STOP_OUT),
        (state.last_abnormal_at, config.abnormal_cooldown_candles, WaitCode.COOLDOWN_ABNORMAL),
    ):
        if event is None:
            continue
        until = event + candles * _M15.duration
        if decision_time < until:
            reasons.append(_r(code, f"cooldown until {until.isoformat()}"))


def _check_reentry(setup: Setup, state: ReentryState, reasons: list[WaitReason]) -> None:
    started = setup.pullback_started_at
    if started < state.tracking_since:
        reasons.append(
            _r(
                WaitCode.PULLBACK_BEFORE_TRACKING,
                f"pullback started before tracking began {state.tracking_since.isoformat()}",
            )
        )
    if state.last_exit_at is not None and started < state.last_exit_at:
        reasons.append(
            _r(
                WaitCode.PULLBACK_BEFORE_LAST_EXIT,
                f"pullback started before the last exit {state.last_exit_at.isoformat()}",
            )
        )
    if setup.pullback_id in state.consumed_pullback_ids:
        reasons.append(_r(WaitCode.SETUP_ALREADY_USED, "this pullback was already used"))


# ---------------------------------------------------------------- helpers


def _digest(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:32]


def _r(code: WaitCode, detail: str) -> WaitReason:
    return WaitReason(code=code, detail=detail)


def _wait(pair: Pair, decision_time: datetime, reasons: Sequence[WaitReason]) -> Decision:
    return Decision(pair=pair, decision_time=decision_time, reasons=tuple(reasons))


__all__ = ["evaluate_trend_pullback"]
