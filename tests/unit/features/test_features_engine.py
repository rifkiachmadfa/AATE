"""Feature engine: warm-up, fail-closed input handling, determinism."""

import re
from datetime import timedelta
from decimal import Decimal, localcontext
from pathlib import Path

import pytest
from feature_helpers import (
    BTC,
    ETH,
    GRID_START,
    close_time_of,
    make_candle,
    random_walk,
    small_config,
)

from aate.domain import Timeframe
from aate.domain.errors import DataValidationError
from aate.features import (
    FeatureEngine,
    FeatureName,
    FeatureSnapshot,
    MissingReason,
    compute_snapshot,
)
from aate.features import indicators as ind

TF = Timeframe.M15
CFG = small_config()
WINDOW = 200
N = 80
CANDLES = random_walk(N, seed=3)


def snap(count: int, candles=CANDLES, tf: Timeframe = TF, **kw) -> FeatureSnapshot:  # type: ignore[no-untyped-def]
    return compute_snapshot(
        candles[:count], tf, CFG, as_of=candles[count - 1].close_time, window_candles=WINDOW, **kw
    )


# ------------------------------------------------------------------ warm-up


@pytest.mark.parametrize(
    ("group", "need"),
    [
        (FeatureName.EMA_FAST, 6),
        (FeatureName.EMA_SLOW, 10),
        (FeatureName.ATR, 9),
        (FeatureName.RSI, 9),
        (FeatureName.ADX, 12),
        (FeatureName.VOLUME_RATIO, 4),
        (FeatureName.OBV_FLOW, 4),
        (FeatureName.SWING, 5),
        (FeatureName.VOLATILITY_PERCENTILE, 13),
        (FeatureName.VWAP, 16),
    ],
)
def test_feature_unavailable_until_exact_warmup(group: FeatureName, need: int) -> None:
    before = snap(need - 1)
    entry = next(m for m in before.missing if m.name == group)
    assert entry.reason is MissingReason.INSUFFICIENT_HISTORY
    assert (entry.have, entry.need) == (need - 1, need)
    assert not before.is_available(group)
    assert snap(need).is_available(group)


def test_warmup_requirements_match_config_properties() -> None:
    assert CFG.min_candles_ema_fast == 6 and CFG.min_candles_ema_slow == 10
    assert CFG.min_candles_atr == 9 and CFG.min_candles_rsi == 9
    assert CFG.min_candles_adx == 12 and CFG.min_candles_swing == 5
    assert CFG.min_candles_volatility_percentile == 13
    assert CFG.vwap_candles(Timeframe.M15) == 16
    assert CFG.vwap_candles(Timeframe.H1) == 4
    assert CFG.vwap_candles(Timeframe.H4) == 1
    assert CFG.required_candles(TF) == 16


def test_missing_features_are_none_never_filled() -> None:
    s = snap(1)
    for field in (
        "ema_fast", "ema_slow", "atr", "atr_pct", "adx", "plus_di", "minus_di", "rsi", "vwap",
        "volume_ratio", "obv_flow_ratio", "atr_pct_percentile", "ema_fast_distance_atr",
        "ema_slow_distance_atr", "vwap_distance_atr",
    ):  # fmt: skip
        assert getattr(s, field) is None, field
    assert s.swing_highs == () and s.swing_lows == ()
    assert not s.is_complete
    assert s.candles_used == 1


def test_distance_features_wait_for_both_dependencies() -> None:
    # ema_fast needs 6, atr needs 9: the distance needs both.
    early = snap(8)
    entry = next(m for m in early.missing if m.name is FeatureName.EMA_FAST_DISTANCE)
    assert entry.reason is MissingReason.DEPENDENCY_MISSING
    assert early.ema_fast is not None and early.atr is None
    assert snap(9).ema_fast_distance_atr is not None
    # ema_slow needs 10: distance available from 10, not 9.
    assert snap(9).ema_slow_distance_atr is None
    assert snap(10).ema_slow_distance_atr is not None
    # vwap needs 16
    assert snap(15).vwap_distance_atr is None and snap(16).vwap_distance_atr is not None


def test_snapshot_complete_after_full_warmup() -> None:
    s = snap(20)
    assert s.is_complete, s.missing
    assert s.candles_used == 20


# ------------------------------------------------------------------ values


def test_snapshot_values_equal_indicator_functions() -> None:
    s = snap(N)
    h, lo = [c.high for c in CANDLES], [c.low for c in CANDLES]
    cl, v = [c.close for c in CANDLES], [c.volume for c in CANDLES]
    assert s.ema_fast == ind.ema_series(cl, 3)[-1]
    assert s.ema_slow == ind.ema_series(cl, 5)[-1]
    assert s.atr == ind.atr_series(h, lo, cl, 4)[-1]
    assert s.rsi == ind.rsi_series(cl, 4)[-1]
    adx = ind.adx_series(h, lo, cl, 4)
    assert (s.adx, s.plus_di, s.minus_di) == (adx.adx[-1], adx.plus_di[-1], adx.minus_di[-1])
    assert s.vwap == ind.rolling_vwap(h, lo, cl, v, 16)
    assert s.volume_ratio == ind.volume_ratio(v, 3)
    assert s.obv_flow_ratio == ind.obv_flow_ratio(cl, v, 3)
    assert s.close == cl[-1]
    assert s.last_open_time == CANDLES[-1].open_time


def test_distances_are_signed_and_in_atr_units() -> None:
    s = snap(N)
    assert s.atr and s.ema_fast and s.vwap and s.ema_slow
    assert s.ema_fast_distance_atr == (s.close - s.ema_fast) / s.atr
    assert s.ema_slow_distance_atr == (s.close - s.ema_slow) / s.atr
    assert s.vwap_distance_atr == (s.close - s.vwap) / s.atr
    assert s.atr_pct == s.atr / s.close


def test_zero_atr_makes_distances_unavailable_not_infinite() -> None:
    flat = [
        make_candle(GRID_START + i * TF.duration, o=100, h=100, low=100, c=100, v=5)
        for i in range(30)
    ]
    s = compute_snapshot(flat, TF, CFG, as_of=flat[-1].close_time, window_candles=WINDOW)
    assert s.atr == 0
    for name in (
        FeatureName.EMA_FAST_DISTANCE,
        FeatureName.EMA_SLOW_DISTANCE,
        FeatureName.VWAP_DISTANCE,
    ):
        assert next(m for m in s.missing if m.name is name).reason is MissingReason.ZERO_DENOMINATOR
    assert s.rsi == 50 and s.adx == 0


def test_volatility_percentile_low_when_volatility_contracting() -> None:
    # Constant close; candle range shrinks every candle -> ATR/close strictly decreasing, so the
    # newest value ranks last among the 5-value window: 1/5 = 20%.
    candles = [
        make_candle(
            GRID_START + i * TF.duration, o=1000, h=1000 + 100 - i, low=1000 - 100 + i, c=1000
        )
        for i in range(40)
    ]
    s = compute_snapshot(candles, TF, CFG, as_of=candles[-1].close_time, window_candles=WINDOW)
    assert s.atr_pct_percentile == Decimal(20)


def test_volatility_percentile_100_when_volatility_expanding() -> None:
    candles = [
        make_candle(
            GRID_START + i * TF.duration, o=1000, h=1000 + 10 + i, low=1000 - 10 - i, c=1000
        )
        for i in range(40)
    ]
    s = compute_snapshot(candles, TF, CFG, as_of=candles[-1].close_time, window_candles=WINDOW)
    assert s.atr_pct_percentile == Decimal(100)


def test_swing_points_carry_confirmation_time() -> None:
    s = snap(N)
    assert s.swing_highs and s.swing_lows
    by_time = {c.open_time: i for i, c in enumerate(CANDLES)}
    for p in (*s.swing_highs, *s.swing_lows):
        i = by_time[p.open_time]
        assert p.confirmed_at == CANDLES[i + CFG.swing_right].close_time
        assert p.confirmed_at <= s.as_of
    assert s.last_swing_high == s.swing_highs[-1]


# ------------------------------------------------------------------ window / determinism


def test_result_does_not_depend_on_history_older_than_window() -> None:
    long_history = random_walk(150, seed=11)
    window = 60
    as_of = long_history[-1].close_time
    full = compute_snapshot(long_history, TF, CFG, as_of=as_of, window_candles=window)
    tail = compute_snapshot(long_history[-window:], TF, CFG, as_of=as_of, window_candles=window)
    assert full == tail
    assert full.candles_used == window


def test_decimal_context_of_caller_does_not_change_result() -> None:
    reference = snap(N)
    with localcontext() as ctx:
        ctx.prec = 5
        assert snap(N) == reference


def test_values_are_decimal_never_float() -> None:
    s = snap(N)
    for name, value in s.model_dump().items():
        assert not isinstance(value, float), name


def test_engine_class_is_stateless_and_matches_function() -> None:
    engine = FeatureEngine(CFG, window_candles=WINDOW)
    a = engine.snapshot(CANDLES, TF, as_of=CANDLES[-1].close_time)
    b = engine.snapshot(CANDLES, TF, as_of=CANDLES[-1].close_time)
    assert a == b == snap(N)


def test_engine_refuses_window_smaller_than_warmup() -> None:
    with pytest.raises(ValueError, match="window"):
        FeatureEngine(CFG, window_candles=10, timeframes=(TF,))


# ------------------------------------------------------------------ fail-closed input


def test_gap_in_history_raises() -> None:
    candles = CANDLES[:30] + CANDLES[31:40]
    with pytest.raises(DataValidationError, match="gap"):
        compute_snapshot(candles, TF, CFG, as_of=candles[-1].close_time, window_candles=WINDOW)


def test_gap_older_than_window_is_not_seen() -> None:
    candles = CANDLES[:10] + CANDLES[11:60]
    s = compute_snapshot(candles, TF, CFG, as_of=candles[-1].close_time, window_candles=30)
    assert s.candles_used == 30


def test_zero_volume_candle_raises() -> None:
    c = list(CANDLES[:20])
    c[10] = make_candle(c[10].open_time, o=100, h=110, low=90, c=105, v=0)
    with pytest.raises(DataValidationError, match="zero volume"):
        compute_snapshot(c, TF, CFG, as_of=c[-1].close_time, window_candles=WINDOW)


def test_out_of_order_and_duplicate_raise() -> None:
    swapped = [CANDLES[0], CANDLES[2], CANDLES[1], *CANDLES[3:12]]
    with pytest.raises(DataValidationError):
        compute_snapshot(swapped, TF, CFG, as_of=CANDLES[11].close_time, window_candles=WINDOW)
    dup = [*CANDLES[:5], CANDLES[4], *CANDLES[5:12]]
    with pytest.raises(DataValidationError, match="duplicate"):
        compute_snapshot(dup, TF, CFG, as_of=CANDLES[11].close_time, window_candles=WINDOW)


def test_mixed_pairs_raise() -> None:
    other = random_walk(3, seed=5, pair=ETH, start=CANDLES[10].open_time)
    mixed = [*CANDLES[:10], *other]
    with pytest.raises(DataValidationError, match="mixed pairs"):
        compute_snapshot(mixed, TF, CFG, as_of=mixed[-1].close_time, window_candles=WINDOW)


def test_wrong_timeframe_raises() -> None:
    with pytest.raises(DataValidationError, match="timeframe"):
        compute_snapshot(
            CANDLES[:20], Timeframe.H1, CFG, as_of=CANDLES[19].close_time, window_candles=WINDOW
        )


def test_stale_history_raises() -> None:
    last = CANDLES[29].close_time
    # as_of is a full candle (or more) past the newest closed candle: a candle is missing.
    with pytest.raises(DataValidationError, match="stale"):
        compute_snapshot(CANDLES[:30], TF, CFG, as_of=last + TF.duration, window_candles=WINDOW)
    # still fresh just before that
    compute_snapshot(
        CANDLES[:30],
        TF,
        CFG,
        as_of=last + TF.duration - timedelta(seconds=1),
        window_candles=WINDOW,
    )


def test_no_closed_candle_raises() -> None:
    with pytest.raises(DataValidationError):
        compute_snapshot(CANDLES[:5], TF, CFG, as_of=CANDLES[0].open_time, window_candles=WINDOW)


def test_naive_as_of_is_rejected() -> None:
    with pytest.raises(ValueError, match="timezone"):
        compute_snapshot(
            CANDLES[:20], TF, CFG, as_of=CANDLES[19].close_time.replace(tzinfo=None),
            window_candles=WINDOW,
        )  # fmt: skip


def test_vwap_window_not_whole_for_timeframe_is_a_config_error() -> None:
    cfg = small_config(vwap_window_hours=5)  # 5h is not a whole number of 4h candles
    candles = random_walk(30, tf=Timeframe.H4, seed=2)
    with pytest.raises(ValueError, match="whole number"):
        compute_snapshot(
            candles, Timeframe.H4, cfg, as_of=candles[-1].close_time, window_candles=WINDOW
        )


# ------------------------------------------------------------------ snapshot invariants


def test_snapshot_rejects_value_missing_from_missing_list() -> None:
    good = snap(N)
    data = good.model_dump()
    data["ema_fast"] = None
    with pytest.raises(ValueError, match="not listed as missing"):
        FeatureSnapshot.model_validate(data)


def test_snapshot_rejects_missing_entry_that_has_a_value() -> None:
    early = snap(1)
    data = early.model_dump()
    data["ema_fast"] = Decimal(5)
    with pytest.raises(ValueError, match="listed as missing but has values"):
        FeatureSnapshot.model_validate(data)


def test_snapshot_rejects_future_candle() -> None:
    # one candle: no pivots, so only the as_of/last_close_time invariant can fire
    data = snap(1).model_dump()
    data["as_of"] = data["last_close_time"] - timedelta(seconds=1)
    with pytest.raises(ValueError, match="last_close_time is after as_of"):
        FeatureSnapshot.model_validate(data)


def test_snapshot_rejects_unconfirmed_pivot() -> None:
    s = snap(N)
    data = s.model_dump()
    pivot = data["swing_highs"][0]
    pivot["confirmed_at"] = s.as_of + timedelta(seconds=1)
    with pytest.raises(ValueError, match="not yet confirmed"):
        FeatureSnapshot.model_validate(data)


def test_snapshot_is_frozen() -> None:
    with pytest.raises(ValueError):
        snap(N).close = Decimal(1)  # type: ignore[misc]


# ------------------------------------------------------------------ purity guard


def test_feature_package_is_pure_source_scan() -> None:
    """Static guard: no clock, randomness, network, database or float arithmetic in the package."""
    root = Path(__file__).resolve().parents[3] / "src" / "aate" / "features"
    forbidden = re.compile(
        r"\bfloat\(|\bimport (random|time|httpx|sqlite3|requests|socket)\b|\.now\(|\.utcnow\(|"
        r"datetime\.today|\bopen\("
    )
    for path in root.glob("*.py"):
        text = "\n".join(
            line for line in path.read_text().splitlines() if not line.lstrip().startswith("#")
        )
        assert not forbidden.search(text), f"{path.name} uses a forbidden construct"


def test_btc_constant_used() -> None:
    assert snap(N).pair == BTC
    assert close_time_of(CANDLES, 1) == CANDLES[0].close_time
