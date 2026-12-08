from decimal import Decimal

import pytest
from conftest import book, good_book, levels

from aate.domain import OrderBook, Side
from aate.marketdata import (
    depth_within_band,
    estimate_fill,
    estimate_round_trip_cost,
    mid_price,
    spread_bps,
)

D = Decimal


def _two_level_book() -> OrderBook:
    return book(
        levels(("99", "10"), ("98", "10")),
        levels(("100", "10"), ("101", "10")),
    )


def test_mid_and_spread() -> None:
    b = _two_level_book()
    assert mid_price(b) == D("99.5")
    assert spread_bps(b) == D(1) / D("99.5") * 10_000


def test_spread_rejects_crossed_and_empty_books() -> None:
    crossed = book(levels(("101", "1")), levels(("100", "1")))
    with pytest.raises(ValueError, match="crossed"):
        spread_bps(crossed)
    one_sided = book(levels(("99", "1")), ())
    with pytest.raises(ValueError, match="empty"):
        spread_bps(one_sided)
    with pytest.raises(ValueError, match="empty"):
        mid_price(one_sided)


def test_depth_counts_only_levels_inside_band() -> None:
    # mid 99.5, band 100bp => [98.505, 100.495]
    b = _two_level_book()
    bids, asks = depth_within_band(b, D(100))
    assert bids == D("99") * 10  # 98 is outside
    assert asks == D("100") * 10  # 101 is outside
    bids_w, asks_w = depth_within_band(b, D(300))
    assert bids_w == 990 + 980 and asks_w == 1000 + 1010


def test_depth_band_must_be_positive() -> None:
    with pytest.raises(ValueError):
        depth_within_band(_two_level_book(), D(0))


def test_buy_inside_first_level_has_zero_slippage() -> None:
    est = estimate_fill(_two_level_book(), Side.BUY, D(500))
    assert est.fully_fillable and est.levels_used == 1
    assert est.average_price == D(100) and est.slippage_bps == 0
    assert est.filled_quote == 500 and est.filled_base == D(5)


def test_buy_walking_two_levels_has_exact_slippage() -> None:
    # 1000 quote buys 10 @100; remaining 500 buys 500/101 @101
    est = estimate_fill(_two_level_book(), Side.BUY, D(1500))
    base = D(10) + D(500) / D(101)
    avg = D(1500) / base
    assert est.fully_fillable and est.levels_used == 2
    assert est.filled_base == base and est.average_price == avg
    assert est.slippage_bps == (avg - 100) / 100 * 10_000
    assert est.slippage_bps > 0


def test_sell_walks_bids_and_slippage_is_non_negative() -> None:
    est = estimate_fill(_two_level_book(), Side.SELL, D(1500))
    base = D(10) + D(510) / D(98)  # 990 at 99, then 510 more at 98
    assert est.fully_fillable and est.levels_used == 2
    assert est.average_price == D(1500) / base
    assert est.slippage_bps == (99 - est.average_price) / 99 * 10_000
    assert est.slippage_bps > 0


def test_unfillable_when_book_is_too_thin_and_never_extrapolates() -> None:
    est = estimate_fill(_two_level_book(), Side.BUY, D(5000))  # book holds 2010
    assert not est.fully_fillable
    assert est.filled_quote == D(2010) and est.requested_quote == 5000
    assert est.levels_used == 2


def test_estimate_fill_input_validation() -> None:
    with pytest.raises(ValueError):
        estimate_fill(_two_level_book(), Side.BUY, D(0))
    with pytest.raises(ValueError, match="empty"):
        estimate_fill(book(levels(("99", "1")), ()), Side.BUY, D(10))


def test_round_trip_cost_components() -> None:
    b = good_book()
    cost = estimate_round_trip_cost(b, D(300_000), fee_percent_per_side=D("0.30"))
    assert cost.fee_bps == D(60)  # 0.30% x 2 legs
    assert cost.spread_bps == spread_bps(b)
    assert cost.entry_slippage_bps == 0 and cost.exit_slippage_bps == 0
    assert cost.total_bps == cost.fee_bps + cost.spread_bps


def test_round_trip_cost_includes_slippage() -> None:
    thin = book(
        levels(("100", "1"), ("90", "1000")),
        levels(("101", "1"), ("120", "1000")),
    )
    cost = estimate_round_trip_cost(thin, D(1000), fee_percent_per_side=D(0))
    assert cost.entry_slippage_bps > 0 and cost.exit_slippage_bps > 0
    assert cost.total_bps == cost.spread_bps + cost.entry_slippage_bps + cost.exit_slippage_bps


def test_round_trip_cost_refuses_unfillable_and_bad_fee() -> None:
    with pytest.raises(ValueError, match="cannot fill"):
        estimate_round_trip_cost(_two_level_book(), D(5000), fee_percent_per_side=D("0.3"))
    with pytest.raises(ValueError):
        estimate_round_trip_cost(_two_level_book(), D(500), fee_percent_per_side=D(-1))
