"""No-look-ahead properties of the feature engine, single and multi timeframe.

Each test would fail if the engine used a candle that was not closed at the decision instant,
or reported a swing pivot before its right-hand confirmation candles had closed.
"""

from datetime import timedelta

import pytest
from feature_helpers import ETH, GRID_START, aggregate, make_candle, random_walk, small_config

from aate.domain import Candle, Timeframe
from aate.domain.errors import DataValidationError
from aate.features import (
    FeatureEngine,
    FeatureSnapshot,
    compute_multi_timeframe,
    compute_snapshot,
)

CFG = small_config()
TF = Timeframe.M15
WINDOW = 120
CANDLES = random_walk(90, seed=21)


def at(candles: list[Candle], count: int, **kw) -> FeatureSnapshot:  # type: ignore[no-untyped-def]
    return compute_snapshot(
        candles, TF, CFG, as_of=candles[count - 1].close_time, window_candles=WINDOW, **kw
    )


def poison(candles: list[Candle], keep: int) -> list[Candle]:
    """Replace every candle after the first ``keep`` with extreme, valid-looking values."""
    out = list(candles[:keep])
    for c in candles[keep:]:
        out.append(
            make_candle(c.open_time, o=c.open, h=c.open * 50, low=1, c=c.open * 40, v=999_999)
        )
    return out


@pytest.mark.parametrize("keep", range(1, 91))
def test_future_candles_in_the_input_never_change_the_result(keep: int) -> None:
    """Result at instant T computed from [first T candles] == from the full list == from a list
    whose future part was replaced by garbage. Holds at every instant, including warm-up."""
    as_of = CANDLES[keep - 1].close_time
    truncated = compute_snapshot(CANDLES[:keep], TF, CFG, as_of=as_of, window_candles=WINDOW)
    full = compute_snapshot(CANDLES, TF, CFG, as_of=as_of, window_candles=WINDOW)
    garbage = compute_snapshot(poison(CANDLES, keep), TF, CFG, as_of=as_of, window_candles=WINDOW)
    assert truncated == full == garbage


def test_forming_candle_is_ignored_mid_candle() -> None:
    k = 50
    boundary = at(CANDLES, k)
    for offset in (timedelta(seconds=1), timedelta(minutes=7), timedelta(minutes=14, seconds=59)):
        mid = compute_snapshot(
            CANDLES, TF, CFG, as_of=CANDLES[k - 1].close_time + offset, window_candles=WINDOW
        )
        # candle k (index k) is forming: it must not appear anywhere
        assert mid.last_open_time == CANDLES[k - 1].open_time
        assert mid.model_copy(update={"as_of": boundary.as_of}) == boundary


def test_candle_becomes_visible_exactly_at_its_close_time() -> None:
    k = 50
    forming = CANDLES[k]  # index k, closes at close_time
    just_before = compute_snapshot(
        CANDLES,
        TF,
        CFG,
        as_of=forming.close_time - timedelta(microseconds=1),
        window_candles=WINDOW,
    )
    exactly = compute_snapshot(CANDLES, TF, CFG, as_of=forming.close_time, window_candles=WINDOW)
    assert just_before.last_open_time == CANDLES[k - 1].open_time
    assert exactly.last_open_time == forming.open_time
    assert exactly.close == forming.close


def _peak_series() -> tuple[list[Candle], int]:
    """Flat-ish series with one unmistakable swing high and swing low."""
    rows = []
    n = 30
    peak, trough = 15, 24
    for i in range(n):
        base = 1000
        high = base + 5
        low = base - 5
        if i == peak:
            high = base + 400
        if i == trough:
            low = base - 400
        rows.append(
            make_candle(GRID_START + i * TF.duration, o=base, h=high, low=low, c=base, v=10)
        )
    return rows, peak


def test_swing_pivot_not_reported_before_right_side_closes() -> None:
    candles, peak = _peak_series()
    right = CFG.swing_right
    # as_of at the close of candle (peak + right - 1): one candle short of confirmation
    early = compute_snapshot(
        candles, TF, CFG, as_of=candles[peak + right - 1].close_time, window_candles=WINDOW
    )
    assert all(p.open_time != candles[peak].open_time for p in early.swing_highs)
    # one candle later the pivot is confirmed, and its confirmation time is that very instant
    ready = compute_snapshot(
        candles, TF, CFG, as_of=candles[peak + right].close_time, window_candles=WINDOW
    )
    pivot = next(p for p in ready.swing_highs if p.open_time == candles[peak].open_time)
    assert pivot.confirmed_at == candles[peak + right].close_time == ready.as_of


def test_swing_pivot_confirmed_at_never_after_as_of_at_any_instant() -> None:
    for k in range(1, len(CANDLES) + 1):
        s = at(CANDLES, k)
        for p in (*s.swing_highs, *s.swing_lows):
            assert p.confirmed_at <= s.as_of


def test_pivot_set_only_grows_and_never_changes_once_known() -> None:
    previous: set[tuple[object, object]] = set()
    for k in range(5, len(CANDLES) + 1):
        s = at(CANDLES, k)
        current = {(p.open_time, p.price) for p in (*s.swing_highs, *s.swing_lows)}
        assert previous <= current  # a known pivot is never retracted or altered
        previous = current


# ------------------------------------------------------------------ multi-timeframe

M15_ALL = random_walk(16 * 12, seed=33)  # 12 four-hour buckets
H1_ALL = aggregate(M15_ALL, Timeframe.H1)
H4_ALL = aggregate(M15_ALL, Timeframe.H4)
MTF_CFG = small_config(
    ema_fast_period=2, ema_slow_period=3, atr_period=2, adx_period=2, rsi_period=2,
    volume_period=2, obv_period=2, swing_left=1, swing_right=1,
    volatility_percentile_lookback=2, warmup_multiple=1, vwap_window_hours=4,
)  # fmt: skip
SETS = {Timeframe.M15: M15_ALL, Timeframe.H1: H1_ALL, Timeframe.H4: H4_ALL}


def _mtf(decision_time, sets=None):  # type: ignore[no-untyped-def]
    return compute_multi_timeframe(
        sets or SETS, MTF_CFG, decision_time=decision_time, window_candles=WINDOW
    )


@pytest.mark.parametrize("k", range(16 * 4, 16 * 12 + 1))
def test_higher_timeframes_use_only_candles_closed_at_the_15m_decision(k: int) -> None:
    decision = M15_ALL[k - 1].close_time  # a 15m decision instant
    result = _mtf(decision)
    for tf, snap in result.snapshots.items():
        assert snap.last_close_time <= decision
        assert decision - snap.last_close_time < tf.duration  # and it is the newest such candle
        assert snap.as_of == decision


def test_open_four_hour_candle_is_invisible_until_it_closes() -> None:
    # decision in the middle of the 4h bucket index 5: that bucket is still forming
    bucket = 5
    mid = M15_ALL[bucket * 16 + 7].close_time
    result = _mtf(mid)
    assert result.get(Timeframe.H4).last_open_time == H4_ALL[bucket - 1].open_time
    # at the very close of the bucket it becomes visible
    done = M15_ALL[bucket * 16 + 15].close_time
    assert _mtf(done).get(Timeframe.H4).last_open_time == H4_ALL[bucket].open_time


def test_mutating_unclosed_higher_timeframe_candles_changes_nothing() -> None:
    bucket = 5
    decision = M15_ALL[bucket * 16 + 7].close_time
    base = _mtf(decision)
    h4_poisoned = H4_ALL[:bucket] + [
        make_candle(
            c.open_time, o=c.open, h=c.open * 90, low=1, c=c.open * 80, v=10**6, tf=c.timeframe
        )
        for c in H4_ALL[bucket:]
    ]
    h1_poisoned = [
        c
        if c.close_time <= decision
        else make_candle(
            c.open_time, o=c.open, h=c.open * 90, low=1, c=c.open * 80, v=10**6, tf=c.timeframe
        )
        for c in H1_ALL
    ]
    again = _mtf(decision, {**SETS, Timeframe.H4: h4_poisoned, Timeframe.H1: h1_poisoned})
    assert again == base


def test_mtf_matches_independent_single_timeframe_calls() -> None:
    decision = M15_ALL[100].close_time
    mtf = _mtf(decision)
    for tf, candles in SETS.items():
        assert mtf.get(tf) == compute_snapshot(
            candles, tf, MTF_CFG, as_of=decision, window_candles=WINDOW
        )


def test_mtf_requires_every_timeframe_no_partial_view() -> None:
    partial = {Timeframe.M15: M15_ALL, Timeframe.H1: H1_ALL}
    with pytest.raises(DataValidationError, match="4h"):
        _mtf(M15_ALL[100].close_time, partial)


def test_mtf_rejects_mixed_pairs() -> None:
    other = aggregate(random_walk(16 * 12, seed=4, pair=ETH), Timeframe.H4)
    with pytest.raises(DataValidationError, match="different pairs"):
        _mtf(M15_ALL[100].close_time, {**SETS, Timeframe.H4: other})


def test_stale_higher_timeframe_fails_closed() -> None:
    # 4h history ends 3 buckets before the decision instant: stale, must not be used silently
    short_h4 = H4_ALL[:5]
    with pytest.raises(DataValidationError, match="stale"):
        _mtf(M15_ALL[16 * 10].close_time, {**SETS, Timeframe.H4: short_h4})


def test_engine_class_multi_timeframe_matches_function() -> None:
    engine = FeatureEngine(MTF_CFG, window_candles=WINDOW)
    decision = M15_ALL[120].close_time
    assert engine.multi_timeframe(SETS, decision_time=decision) == _mtf(decision)
