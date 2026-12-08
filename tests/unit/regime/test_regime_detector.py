"""Rule-based regime detector (M2b). Snapshots are built directly so every input is explicit."""

import random
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from aate.config import FeaturesConfig, RegimeConfig
from aate.domain import Candle, OrderBook, OrderBookLevel, Pair, Timeframe
from aate.features import FeatureName, FeatureSnapshot, MissingFeature, MissingReason
from aate.features import MultiTimeframeFeatures as MTF
from aate.features.models import _GROUP_FIELDS
from aate.regime import (
    ReasonCode,
    Regime,
    RegimeReason,
    RegimeResult,
    detect_regime,
    detect_regime_from_candles,
)

BTC = Pair.parse("btc_idr")
ETH = Pair.parse("eth_idr")
T = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)  # decision time == close of the newest 15m candle
D = Decimal
M15, H1, H4 = Timeframe.M15, Timeframe.H1, Timeframe.H4

CFG = RegimeConfig.model_validate(
    {
        "abnormal_volume_ratio": 5,
        "abnormal_jump_atr": 4,
        "abnormal_spread_bps": 100,
        "abnormal_spread_multiple": 3,
        "max_spread_age_seconds": 10,
        "high_vol_percentile": 90,
        "high_vol_atr_pct": "0.02",
        "trend_adx_min": 25,
        "range_adx_max": 20,
    }
)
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
PRICE = D(1_000_000)
ATR_BEFORE = D(10)


# ------------------------------------------------------------------ builders


def snap(tf: Timeframe, *, drop: tuple[FeatureName, ...] = (), **over: object) -> FeatureSnapshot:
    values: dict[str, object] = {
        "ema_fast": D(110), "ema_slow": D(100), "atr": D(10), "atr_pct": D("0.001"),
        "adx": D(30), "plus_di": D(30), "minus_di": D(10), "rsi": D(55), "vwap": D(100),
        "volume_ratio": D(1), "obv_flow_ratio": D("0.1"), "atr_pct_percentile": D(50),
        "ema_fast_distance_atr": D(1), "ema_slow_distance_atr": D(1), "vwap_distance_atr": D(1),
    }  # fmt: skip
    values.update(over)
    for name in drop:
        for field in _GROUP_FIELDS[name]:
            values[field] = None
    missing = tuple(
        MissingFeature(name=n, reason=MissingReason.INSUFFICIENT_HISTORY, have=1, need=9)
        for n in drop
    )
    return FeatureSnapshot(
        pair=BTC, timeframe=tf, as_of=T, last_open_time=T - tf.duration, last_close_time=T,
        candles_used=50, close=PRICE, missing=missing, **values,
    )  # fmt: skip


def feats(s15: FeatureSnapshot | None = None, s1h: object = None, s4h: object = None) -> MTF:
    s15 = s15 or snap(M15)
    s1h = s1h or snap(H1)
    s4h = s4h or snap(H4)
    return MTF(pair=BTC, decision_time=T, snapshots={M15: s15, H1: s1h, H4: s4h})  # type: ignore[dict-item]


def c15(true_range: Decimal = ATR_BEFORE) -> tuple[list[Candle], FeatureSnapshot]:
    """Two contiguous 15m candles whose newest true range is ``true_range`` and a 15m snapshot
    whose Wilder ATR is consistent with them (prior ATR = ATR_BEFORE, period 4)."""
    prev = Candle(
        pair=BTC, timeframe=M15, open_time=T - 2 * M15.duration, open=PRICE, high=PRICE + 1,
        low=PRICE - 1, close=PRICE, volume=D(10),
    )  # fmt: skip
    last = Candle(
        pair=BTC, timeframe=M15, open_time=T - M15.duration, open=PRICE, high=PRICE,
        low=PRICE - true_range, close=PRICE, volume=D(10),
    )  # fmt: skip
    atr = (ATR_BEFORE * 3 + true_range) / 4
    return [prev, last], snap(M15, atr=atr)


def book(
    bid: int = 1_000_000, ask: int = 1_000_500, *, age: float = 0, pair: Pair = BTC
) -> OrderBook:
    return OrderBook(
        pair=pair,
        bids=(OrderBookLevel(price=D(bid), volume=D(1)),),
        asks=(OrderBookLevel(price=D(ask), volume=D(1)),),
        fetched_at=T - timedelta(seconds=age),
    )


def run(
    f: MTF | None = None,
    candles: list[Candle] | None = None,
    ob: OrderBook | None = None,
    *,
    use_book: bool = True,
    **kw: object,
) -> RegimeResult:
    if candles is None:
        candles, s15 = c15()
        f = f or feats(s15)
    f = f or feats()
    return detect_regime(f, candles, ob or (book() if use_book else None), CFG, FCFG, **kw)  # type: ignore[arg-type]


def codes(r: RegimeResult) -> set[ReasonCode]:
    return {x.code for x in r.reasons}


def down(tf: Timeframe, adx: int = 30) -> FeatureSnapshot:
    return snap(tf, adx=D(adx), plus_di=D(10), minus_di=D(30), ema_fast=D(90), ema_slow=D(100))


# ------------------------------------------------------------------ trend / range


def test_trend_up_requires_1h_and_4h_and_score_is_exact() -> None:
    candles, s15 = c15()
    r = run(feats(s15, snap(H1, adx=D(30)), snap(H4, adx=D(40))), candles)
    assert r.regime is Regime.TREND_UP
    assert r.uncalibrated_score == D("0.7000")  # mean(30/50, 40/50)
    assert codes(r) == {ReasonCode.TREND_UP_ALIGNED}
    assert (r.persistence_candles, r.previous_regime) == (1, None)
    assert r.candle_close_time == T


def test_trend_down_and_range() -> None:
    candles, s15 = c15()
    assert run(feats(s15, down(H1), down(H4)), candles).regime is Regime.TREND_DOWN
    rng = lambda tf, adx: snap(tf, adx=D(adx), plus_di=D(15), minus_di=D(15))  # noqa: E731
    r = run(feats(s15, rng(H1, 10), rng(H4, 15)), candles)
    assert r.regime is Regime.RANGE
    assert r.uncalibrated_score == D("0.6875")  # mean(1-10/40, 1-15/40)


@pytest.mark.parametrize(
    ("s1h", "s4h"),
    [
        (snap(H1), snap(H4, adx=D(22))),  # 4h between thresholds
        (snap(H1), down(H4)),  # timeframes disagree
        (snap(H1), snap(H4, adx=D(10))),  # trend vs range
        (snap(H1, ema_fast=D(90)), snap(H4)),  # ADX high but DI and EMA order disagree
    ],
)
def test_mixed_or_in_between_evidence_is_unknown_not_a_trend(
    s1h: FeatureSnapshot, s4h: FeatureSnapshot
) -> None:
    candles, s15 = c15()
    r = run(feats(s15, s1h, s4h), candles)
    assert r.regime is Regime.UNKNOWN and codes(r) == {ReasonCode.AMBIGUOUS}
    assert r.uncalibrated_score is None


def test_15m_direction_is_not_used() -> None:
    candles, s15 = c15()
    s15 = s15.model_copy(update={"adx": D(5), "plus_di": D(1), "minus_di": D(50)})
    assert run(feats(s15), candles).regime is Regime.TREND_UP


# ------------------------------------------------------------------ HIGH_VOLATILITY


@pytest.mark.parametrize(
    ("tf", "over", "code"),
    [
        (M15, {"atr_pct_percentile": D(90)}, ReasonCode.VOLATILITY_PERCENTILE),
        (H1, {"atr_pct_percentile": D(95)}, ReasonCode.VOLATILITY_PERCENTILE),
        (M15, {"atr_pct": D("0.02")}, ReasonCode.VOLATILITY_ATR),
        (H1, {"atr_pct": D("0.03")}, ReasonCode.VOLATILITY_ATR),
    ],
)
def test_high_volatility_beats_trend(
    tf: Timeframe, over: dict[str, Decimal], code: ReasonCode
) -> None:
    candles, s15 = c15()
    s1h = snap(H1, **over) if tf is H1 else snap(H1)
    if tf is M15:
        s15 = s15.model_copy(update=over)
    r = run(feats(s15, s1h), candles)
    assert r.regime is Regime.HIGH_VOLATILITY and code in codes(r)
    assert r.uncalibrated_score is not None


def test_just_below_volatility_thresholds_is_not_high_volatility() -> None:
    candles, s15 = c15()
    s15 = s15.model_copy(update={"atr_pct_percentile": D("89.9"), "atr_pct": D("0.0199")})
    assert run(feats(s15), candles).regime is Regime.TREND_UP


# ------------------------------------------------------------------ ABNORMAL


def test_volume_spike_boundary_and_priority_over_volatility() -> None:
    candles, s15 = c15()
    assert run(feats(s15.model_copy(update={"volume_ratio": D("4.99")})), candles).regime is (
        Regime.TREND_UP
    )
    hot = s15.model_copy(update={"volume_ratio": D(5), "atr_pct_percentile": D(99)})
    r = run(feats(hot), candles)
    assert r.regime is Regime.ABNORMAL and codes(r) == {ReasonCode.VOLUME_SPIKE}
    assert r.uncalibrated_score is None


def test_price_jump_is_measured_against_the_atr_before_the_spike() -> None:
    # TR = 4 x prior ATR. Against the already-diluted ATR it would be only 2.3x and not fire.
    candles, s15 = c15(D(40))
    assert s15.atr == D("17.5")
    r = run(feats(s15), candles)
    assert r.regime is Regime.ABNORMAL and codes(r) == {ReasonCode.PRICE_JUMP}
    candles, s15 = c15(D("39.99"))
    assert run(feats(s15), candles).regime is Regime.TREND_UP


def test_gap_between_candles_counts_as_jump() -> None:
    candles, s15 = c15(D(10))
    last = candles[1].model_copy(update={"open": PRICE + 60, "high": PRICE + 60, "low": PRICE + 50})
    last = last.model_copy(update={"close": PRICE + 55})
    # TR = |low - prev close| or |high - prev close| = 60 (gap up); keep the snapshot consistent
    s15 = s15.model_copy(update={"atr": (ATR_BEFORE * 3 + 60) / 4, "close": last.close})
    r = run(feats(s15), [candles[0], last])
    assert ReasonCode.PRICE_JUMP in codes(r)


@pytest.mark.parametrize(
    ("ask", "baseline", "expected"),
    [
        (1_011_000, None, {ReasonCode.SPREAD_WIDE}),  # ~109 bps >= 100
        (1_009_900, None, set()),  # ~99 bps
        (1_000_500, None, set()),  # ~5 bps, no baseline
        (1_004_000, D(10), {ReasonCode.SPREAD_WIDENED}),  # ~40 bps >= 3 x 10, below ceiling
        (1_002_000, D(10), set()),  # ~20 bps < 30
        (1_011_000, D(100), {ReasonCode.SPREAD_WIDE}),  # relative check passes, ceiling fires
    ],
)
def test_spread_checks(ask: int, baseline: Decimal | None, expected: set[ReasonCode]) -> None:
    r = run(ob=book(ask=ask), baseline_spread_bps=baseline)
    assert (codes(r) & {ReasonCode.SPREAD_WIDE, ReasonCode.SPREAD_WIDENED}) == expected
    assert (r.regime is Regime.ABNORMAL) == bool(expected)


def test_baseline_spread_must_be_positive() -> None:
    with pytest.raises(ValueError, match="baseline"):
        run(baseline_spread_bps=D(0))


@pytest.mark.parametrize(
    "bad",
    [
        book(bid=1_000_500, ask=1_000_000),  # crossed
        book(pair=ETH),  # other pair
        book(age=-30),  # fetched after the decision instant, beyond tolerance
    ],
)
def test_inconsistent_order_book_is_abnormal(bad: OrderBook) -> None:
    r = run(ob=bad)
    assert r.regime is Regime.ABNORMAL and codes(r) == {ReasonCode.DATA_INCONSISTENT}


def test_inconsistent_candles_are_abnormal() -> None:
    candles, s15 = c15()
    prev, last = candles
    gap = prev.model_copy(update={"open_time": prev.open_time - M15.duration})
    cases = {
        "not contiguous": [gap, last],
        "other pair": [prev, last.model_copy(update={"pair": ETH})],
        "close differs from snapshot": [prev, last.model_copy(update={"close": PRICE - 1})],
        "newest candle is older than the snapshot's": [gap, prev],
    }
    for name, bad in cases.items():
        r = run(feats(s15), bad)
        assert (r.regime, codes(r)) == (Regime.ABNORMAL, {ReasonCode.DATA_INCONSISTENT}), name


def test_forming_candle_is_ignored() -> None:
    candles, s15 = c15()
    forming = candles[1].model_copy(
        update={"open_time": T, "high": PRICE * 2, "low": 1, "volume": D(10_000)}
    )
    assert run(feats(s15), [*candles, forming]).regime is Regime.TREND_UP


# ------------------------------------------------------------------ UNKNOWN and fail-closed order


def test_missing_order_book_or_stale_book_is_unknown() -> None:
    assert codes(run(use_book=False)) == {ReasonCode.ORDER_BOOK_UNAVAILABLE}
    stale = run(ob=book(age=11))
    assert stale.regime is Regime.UNKNOWN and codes(stale) == {ReasonCode.ORDER_BOOK_STALE}
    assert run(ob=book(age=10)).regime is Regime.TREND_UP  # inside tolerance, both directions
    assert run(ob=book(age=-10)).regime is Regime.TREND_UP


@pytest.mark.parametrize(
    ("tf", "name"),
    [
        (M15, FeatureName.VOLUME_RATIO),  # cannot rule out a volume spike
        (M15, FeatureName.VOLATILITY_PERCENTILE),
        (H1, FeatureName.ADX),
        (H1, FeatureName.EMA_SLOW),
        (H4, FeatureName.ADX),
        (H4, FeatureName.EMA_FAST),
    ],
)
def test_missing_required_feature_is_unknown(tf: Timeframe, name: FeatureName) -> None:
    candles, s15 = c15()
    s15 = snap(M15, drop=(name,), atr=s15.atr) if tf is M15 else s15
    s1h = snap(H1, drop=(name,)) if tf is H1 else snap(H1)
    s4h = snap(H4, drop=(name,)) if tf is H4 else snap(H4)
    r = run(feats(s15, s1h, s4h), candles)
    assert r.regime is Regime.UNKNOWN and codes(r) == {ReasonCode.FEATURE_MISSING}
    assert name.value in r.reasons[0].detail


def test_missing_timeframe_is_unknown() -> None:
    candles, s15 = c15()
    f = MTF(pair=BTC, decision_time=T, snapshots={M15: s15, H1: snap(H1)})
    r = run(f, candles)
    assert r.regime is Regime.UNKNOWN and ReasonCode.TIMEFRAME_MISSING in codes(r)


def test_atr_without_enough_history_for_the_prior_value_is_unknown() -> None:
    candles, s15 = c15()
    short = s15.model_copy(update={"candles_used": FCFG.atr_period + 1})  # ATR is the seed
    assert run(feats(short), candles).regime is Regime.UNKNOWN
    assert run(feats(s15.model_copy(update={"candles_used": 6})), candles).regime is Regime.TREND_UP


def test_fewer_than_two_closed_candles_is_unknown() -> None:
    candles, s15 = c15()
    assert run(feats(s15), candles[1:]).regime is Regime.UNKNOWN


def test_abnormal_beats_unknown_and_reports_every_trigger() -> None:
    candles, s15 = c15(D(40))
    s15 = s15.model_copy(update={"volume_ratio": D(9)})
    f = feats(s15, snap(H1, drop=(FeatureName.ADX,)))  # unknown on its own
    r = run(f, candles, book(ask=1_011_000))
    assert r.regime is Regime.ABNORMAL
    assert codes(r) == {ReasonCode.VOLUME_SPIKE, ReasonCode.PRICE_JUMP, ReasonCode.SPREAD_WIDE}


# ------------------------------------------------------------------ persistence


def _prev(regime: Regime, count: int, origin: Regime | None, minutes_before: int) -> RegimeResult:
    """A previous result of the same pair, ``minutes_before`` earlier than the current candle."""
    score = None if regime in (Regime.ABNORMAL, Regime.UNKNOWN) else D("0.5")
    return run().model_copy(
        update={
            "regime": regime,
            "uncalibrated_score": score,
            "persistence_candles": count,
            "previous_regime": origin,
            "candle_close_time": T - timedelta(minutes=minutes_before),
        }
    )


@pytest.mark.parametrize(
    ("prev_regime", "prev_count", "prev_origin", "minutes", "count", "origin"),
    [
        (Regime.TREND_UP, 3, None, 15, 4, None),  # next candle, same label: +1
        (Regime.TREND_UP, 3, Regime.RANGE, 15, 4, Regime.RANGE),  # origin is carried through
        (Regime.TREND_UP, 3, Regime.RANGE, 0, 3, Regime.RANGE),  # same candle re-evaluated
        (Regime.TREND_UP, 3, Regime.RANGE, 30, 1, Regime.RANGE),  # a candle was skipped
        (Regime.TREND_UP, 3, Regime.RANGE, 20, 1, Regime.RANGE),  # off the 15m step: no claim
        (Regime.RANGE, 7, None, 15, 1, Regime.RANGE),  # label changed: restart, origin = old label
        (Regime.ABNORMAL, 2, Regime.TREND_UP, 0, 1, Regime.ABNORMAL),  # change inside one candle
    ],
)
def test_persistence_counter(
    prev_regime: Regime,
    prev_count: int,
    prev_origin: Regime | None,
    minutes: int,
    count: int,
    origin: Regime | None,
) -> None:
    r = run(previous=_prev(prev_regime, prev_count, prev_origin, minutes))
    assert r.regime is Regime.TREND_UP
    assert (r.persistence_candles, r.previous_regime) == (count, origin)


def test_persistence_rejects_time_going_backwards_and_other_pair() -> None:
    with pytest.raises(ValueError, match="backwards"):
        run(previous=_prev(Regime.TREND_UP, 1, None, -15))
    other = _prev(Regime.TREND_UP, 1, None, 15).model_copy(update={"pair": ETH})
    with pytest.raises(ValueError, match="previous result is for"):
        run(previous=other)


# ------------------------------------------------------------------ result model


def test_result_model_enforces_score_rules() -> None:
    base = {
        "pair": BTC, "decision_time": T, "candle_close_time": T, "persistence_candles": 1,
        "reasons": (RegimeReason(code=ReasonCode.AMBIGUOUS, detail="x"),),
    }  # fmt: skip
    with pytest.raises(ValueError, match="no score"):
        RegimeResult(regime=Regime.ABNORMAL, uncalibrated_score=D("0.5"), **base)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="requires a score"):
        RegimeResult(regime=Regime.TREND_UP, **base)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        RegimeResult(regime=Regime.TREND_UP, uncalibrated_score=D("1.1"), **base)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        RegimeResult(regime=Regime.UNKNOWN, **{**base, "reasons": ()})  # type: ignore[arg-type]


# ------------------------------------------------------------------ from candles


def _walk(n: int, seed: int = 3) -> list[Candle]:
    rng = random.Random(seed)
    start = T - n * M15.duration
    out, price = [], 1_000_000
    for i in range(n):
        close = price + rng.randint(-4000, 4400)
        hi, lo = max(price, close) + rng.randint(0, 2000), min(price, close) - rng.randint(0, 2000)
        out.append(
            Candle(pair=BTC, timeframe=M15, open_time=start + i * M15.duration, open=D(price),
                   high=D(hi), low=D(lo), close=D(close), volume=D(rng.randint(10, 100)))
        )  # fmt: skip
        price = close
    return out


def _agg(c15s: list[Candle], tf: Timeframe) -> list[Candle]:
    per = int(tf.duration / M15.duration)
    return [
        Candle(pair=BTC, timeframe=tf, open_time=k[0].open_time, open=k[0].open,
               high=max(c.high for c in k), low=min(c.low for c in k), close=k[-1].close,
               volume=sum((c.volume for c in k), D(0)))
        for k in (c15s[i : i + per] for i in range(0, len(c15s) - per + 1, per))
    ]  # fmt: skip


def _by_tf(n: int = 320) -> dict[Timeframe, list[Candle]]:
    base = _walk(n)
    return {M15: base, H1: _agg(base, H1), H4: _agg(base, H4)}


def test_from_candles_matches_detect_regime_on_the_same_features() -> None:
    from aate.features import compute_multi_timeframe

    data = _by_tf()
    f = compute_multi_timeframe(data, FCFG, decision_time=T, window_candles=500)
    expected = detect_regime(f, data[M15], book(), CFG, FCFG)
    got = detect_regime_from_candles(
        data, book(), CFG, FCFG, pair=BTC, decision_time=T, window_candles=500
    )
    assert got == expected
    assert got.candle_close_time == data[M15][-1].close_time


def test_from_candles_turns_rejected_data_into_abnormal_not_an_exception() -> None:
    data = _by_tf()
    holed = data[M15][:-5] + data[M15][-4:]  # one missing 15m candle
    r = detect_regime_from_candles(
        {**data, M15: holed}, book(), CFG, FCFG, pair=BTC, decision_time=T, window_candles=500
    )
    assert r.regime is Regime.ABNORMAL and codes(r) == {ReasonCode.DATA_INCONSISTENT}
    zero = [*data[M15][:-1], data[M15][-1].model_copy(update={"volume": D(0)})]
    r = detect_regime_from_candles(
        {**data, M15: zero}, book(), CFG, FCFG, pair=BTC, decision_time=T, window_candles=500
    )
    assert r.regime is Regime.ABNORMAL
    stale = detect_regime_from_candles(
        data, book(), CFG, FCFG, pair=BTC, decision_time=T + timedelta(hours=2), window_candles=500
    )
    assert stale.regime is Regime.ABNORMAL


def test_from_candles_missing_timeframe_is_unknown() -> None:
    data = _by_tf()
    del data[H4]
    r = detect_regime_from_candles(
        data, book(), CFG, FCFG, pair=BTC, decision_time=T, window_candles=500
    )
    assert r.regime is Regime.UNKNOWN and codes(r) == {ReasonCode.TIMEFRAME_MISSING}
