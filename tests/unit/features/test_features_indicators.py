"""Indicator maths against hand-computed values and published references, plus causality."""

from decimal import Decimal

import pytest

from aate.features import indicators as ind

D = Decimal


def decs(*values: str | int) -> list[Decimal]:
    return [D(str(v)) for v in values]


def approx(value: Decimal | None, expected: str, places: int = 6) -> bool:
    assert value is not None
    return abs(value - D(expected)) <= D(1).scaleb(-places)


# ------------------------------------------------------------------ EMA


def test_ema_seed_and_recursion() -> None:
    out = ind.ema_series(decs(10, 11, 12, 13, 14), 3)
    assert out[:2] == [None, None]
    assert out[2] == D(11)  # SMA seed
    assert out[3] == D(12)  # 11 + 0.5 * (13 - 11)
    assert out[4] == D(13)


def test_ema_of_constant_series_is_constant() -> None:
    out = ind.ema_series(decs(*[7] * 12), 5)
    assert all(v == D(7) for v in out[4:])


def test_ema_shorter_than_period_is_all_none() -> None:
    assert ind.ema_series(decs(1, 2), 3) == [None, None]


# ------------------------------------------------------------------ ATR / true range


def test_true_range_uses_previous_close() -> None:
    # gap up: previous close 9, next candle entirely above it
    tr = ind.true_range_series(decs(10, 15), decs(8, 14), decs(9, 14))
    assert tr == [None, D(6)]  # max(1, |15-9|, |14-9|)


def test_atr_wilder_hand_computed() -> None:
    highs, lows, closes = decs(10, 11, 12, 14), decs(8, 9, 10, 11), decs(9, 10, 11, 13)
    out = ind.atr_series(highs, lows, closes, 2)
    assert out[:2] == [None, None]
    assert out[2] == D(2)  # mean(TR1=2, TR2=2)
    assert out[3] == D("2.5")  # (2 * 1 + TR3=3) / 2


def test_atr_needs_period_plus_one_candles() -> None:
    out = ind.atr_series(decs(10, 11), decs(8, 9), decs(9, 10), 2)
    assert out == [None, None]


# ------------------------------------------------------------------ RSI


def test_rsi_hand_computed() -> None:
    out = ind.rsi_series(decs(10, 11, 10, 12), 2)
    assert out[:2] == [None, None]
    assert out[2] == D(50)
    assert approx(out[3], "83.333333", places=5)  # avg gain 1.25, avg loss 0.25 -> RS 5


def test_rsi_extremes_and_flat() -> None:
    assert ind.rsi_series(decs(1, 2, 3, 4), 3)[3] == D(100)
    assert ind.rsi_series(decs(4, 3, 2, 1), 3)[3] == D(0)
    assert ind.rsi_series(decs(5, 5, 5, 5), 3)[3] == D(50)


def test_rsi_matches_published_wilder_example() -> None:
    # StockCharts ChartSchool RSI worked example: first RSI(14) is 70.53, the next is 66.32.
    closes = decs(
        "44.3389", "44.0902", "44.1497", "43.6124", "44.3278", "44.8264", "45.0955",
        "45.4245", "45.8433", "46.0826", "45.8931", "46.0328", "45.6140", "46.2820",
        "46.2820", "46.0028",
    )  # fmt: skip
    out = ind.rsi_series(closes, 14)
    assert approx(out[14], "70.53", places=1)
    assert approx(out[15], "66.32", places=1)
    assert out[13] is None


# ------------------------------------------------------------------ ADX


_ADX_HIGHS = decs(10, 12, 13, 13, 15)
_ADX_LOWS = decs(8, 9, 10, 9, 11)
_ADX_CLOSES = decs(9, 11, 12, 10, 14)


def test_adx_hand_computed() -> None:
    out = ind.adx_series(_ADX_HIGHS, _ADX_LOWS, _ADX_CLOSES, 2)
    assert out.adx[:3] == [None, None, None]
    assert out.plus_di[:2] == [None, None]
    assert out.plus_di[2] == D(50) and out.minus_di[2] == D(0)  # DX = 100
    assert approx(out.plus_di[3], "21.428571") and approx(out.minus_di[3], "14.285714")
    assert approx(out.adx[3], "60")  # mean(DX=100, DX=20)
    assert approx(out.adx[4], "64.615385")  # (60 + 69.2307692) / 2


def test_adx_pure_uptrend_is_100() -> None:
    n = 12
    highs = decs(*[10 + 2 * i for i in range(n)])
    lows = decs(*[9 + 2 * i for i in range(n)])
    closes = decs(*[9.5 + 2 * i for i in range(n)])
    out = ind.adx_series(highs, lows, closes, 3)
    assert out.adx[-1] == D(100)
    assert out.minus_di[-1] == D(0)


def test_adx_flat_market_is_zero_not_an_error() -> None:
    flat = decs(*[5] * 10)
    out = ind.adx_series(flat, flat, flat, 3)
    assert out.adx[-1] == D(0) and out.plus_di[-1] == D(0)


# ------------------------------------------------------------------ VWAP / volume / OBV


def test_rolling_vwap_uses_only_last_window() -> None:
    highs, lows, closes = decs(100, 12, 14), decs(0, 8, 10), decs(50, 10, 12)
    volumes = decs(1000, 1, 3)
    # typical prices: 50, 10, 12 ; window 2 -> (10*1 + 12*3) / 4
    assert ind.rolling_vwap(highs, lows, closes, volumes, 2) == D("11.5")


def test_rolling_vwap_short_history_or_no_volume_is_none() -> None:
    assert ind.rolling_vwap(decs(1), decs(1), decs(1), decs(1), 2) is None
    assert ind.rolling_vwap(decs(1, 1), decs(1, 1), decs(1, 1), decs(0, 0), 2) is None


def test_volume_ratio_excludes_newest_candle_from_baseline() -> None:
    assert ind.volume_ratio(decs(10, 10, 10, 30), 3) == D(3)
    assert ind.volume_ratio(decs(10, 10, 30), 3) is None  # needs period + 1 candles
    assert ind.volume_ratio(decs(0, 0, 0, 5), 3) is None  # zero baseline


def test_obv_flow_ratio_hand_computed_and_bounded() -> None:
    closes = decs(10, 11, 10, 10, 12)
    volumes = decs(1, 2, 3, 4, 5)
    # last 4 candles: up(2) down(3) flat(4) up(5) -> (2 - 3 + 5) / 14
    assert ind.obv_flow_ratio(closes, volumes, 4) == D(4) / D(14)
    assert ind.obv_flow_ratio(decs(1, 2, 3), decs(1, 1, 1), 2) == D(1)
    assert ind.obv_flow_ratio(decs(3, 2, 1), decs(1, 1, 1), 2) == D(-1)
    assert ind.obv_flow_ratio(decs(1, 2), decs(1, 1), 2) is None


def test_obv_flow_ratio_does_not_depend_on_older_candles() -> None:
    closes = decs(5, 9, 1, 10, 11, 10, 10, 12)
    volumes = decs(900, 700, 500, 1, 2, 3, 4, 5)
    assert ind.obv_flow_ratio(closes, volumes, 4) == ind.obv_flow_ratio(
        closes[-5:], volumes[-5:], 4
    )


# ------------------------------------------------------------------ swing pivots


def test_swing_high_is_known_only_after_right_candles() -> None:
    highs = decs(1, 2, 5, 3, 2, 1)
    lows = decs(0, 1, 4, 2, 1, 0)
    # pivot at index 2 needs candles up to index 4
    assert ind.swing_pivot_indices(highs[:4], lows[:4], 2, 2) == ([], [])
    assert ind.swing_pivot_indices(highs[:5], lows[:5], 2, 2)[0] == [2]
    assert ind.swing_pivot_indices(highs, lows, 2, 2)[0] == [2]


def test_swing_low_mirror_and_flat_top_yields_single_pivot() -> None:
    highs = decs(9, 8, 7, 8, 9, 9, 9)
    lows = decs(8, 6, 3, 6, 8, 8, 8)
    assert ind.swing_pivot_indices(highs, lows, 2, 2)[1] == [2]
    flat_top = decs(1, 2, 5, 5, 3, 2)
    assert ind.swing_pivot_indices(flat_top, decs(0, 0, 0, 0, 0, 0), 2, 2)[0] == [2]


def test_swing_rejects_non_positive_sides() -> None:
    with pytest.raises(ValueError):
        ind.swing_pivot_indices(decs(1, 2, 3), decs(1, 2, 3), 0, 1)


# ------------------------------------------------------------------ percentile


def test_percentile_rank() -> None:
    window = decs(1, 2, 3, 4, 5)
    assert ind.percentile_rank(window, D(5)) == D(100)
    assert ind.percentile_rank(window, D(1)) == D(20)
    assert ind.percentile_rank(window, D(3)) == D(60)
    with pytest.raises(ValueError):
        ind.percentile_rank([], D(1))


# ------------------------------------------------------------------ causality (no look-ahead)


def _walk(n: int) -> tuple[list[Decimal], list[Decimal], list[Decimal], list[Decimal]]:
    import random

    rng = random.Random(7)
    price = 1000
    highs, lows, closes, volumes = [], [], [], []
    for _ in range(n):
        new = max(10, price + rng.randint(-30, 32))
        highs.append(D(max(price, new) + rng.randint(0, 20)))
        lows.append(D(min(price, new) - rng.randint(0, 20)))
        closes.append(D(new))
        volumes.append(D(rng.randint(1, 50)))
        price = new
    return highs, lows, closes, volumes


def test_series_are_causal_prefix_equal() -> None:
    highs, lows, closes, _ = _walk(60)
    full_ema = ind.ema_series(closes, 7)
    full_atr = ind.atr_series(highs, lows, closes, 5)
    full_rsi = ind.rsi_series(closes, 5)
    full_adx = ind.adx_series(highs, lows, closes, 5)
    for k in range(1, 61):
        assert ind.ema_series(closes[:k], 7) == full_ema[:k]
        assert ind.atr_series(highs[:k], lows[:k], closes[:k], 5) == full_atr[:k]
        assert ind.rsi_series(closes[:k], 5) == full_rsi[:k]
        part = ind.adx_series(highs[:k], lows[:k], closes[:k], 5)
        assert part.adx == full_adx.adx[:k]
        assert part.plus_di == full_adx.plus_di[:k]
        assert part.minus_di == full_adx.minus_di[:k]


def test_pivots_found_on_prefix_are_a_subset_that_never_changes() -> None:
    highs, lows, _, _ = _walk(80)
    full_h, full_l = ind.swing_pivot_indices(highs, lows, 3, 3)
    for k in range(7, 81):
        ph, pl = ind.swing_pivot_indices(highs[:k], lows[:k], 3, 3)
        assert ph == [i for i in full_h if i + 3 <= k - 1]
        assert pl == [i for i in full_l if i + 3 <= k - 1]
