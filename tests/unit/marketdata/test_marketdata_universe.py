from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from conftest import (
    BTC,
    ETH,
    FEES,
    NOW,
    FakeClock,
    FakeSource,
    book,
    good_book,
    levels,
    pair_info,
    ticker,
    universe_config,
)

from aate.domain import (
    DataValidationError,
    ExchangeProtocolError,
    ExchangeRateLimitError,
    ExchangeTimeoutError,
    Pair,
)
from aate.marketdata import RejectReason, UniverseScanner, UniverseSnapshot

SOL = Pair.parse("sol_idr")
DOGE = Pair.parse("doge_idr")


def _scanner(source: FakeSource, clock: FakeClock, **cfg: Any) -> UniverseScanner:
    return UniverseScanner(source, universe_config(**cfg), FEES, clock)


def _setup(source: FakeSource, pair: Pair = BTC, **ticker_kw: Any) -> None:
    source.pairs = [*(source.pairs if isinstance(source.pairs, list) else []), pair_info(pair)]
    source.tickers = [
        *(source.tickers if isinstance(source.tickers, list) else []),
        ticker(pair, **ticker_kw),
    ]
    source.books[pair] = good_book(pair)


def _reasons(snap: UniverseSnapshot) -> dict[str, RejectReason]:
    return {r.pair.id: r.reason for r in snap.rejected}


def test_liquid_pair_is_eligible_with_measurements(source: FakeSource, clock: FakeClock) -> None:
    _setup(source)
    snap = _scanner(source, clock).scan()
    assert snap.complete and snap.rejected == ()
    [entry] = snap.eligible
    assert entry.pair == BTC and snap.is_eligible(BTC) and not snap.is_eligible(ETH)
    assert entry.volume_quote_24h == Decimal("5000000000")
    assert entry.entry_slippage_bps == 0 and entry.exit_slippage_bps == 0
    assert entry.bid_depth_quote >= Decimal("1500000") and entry.ask_depth_quote >= Decimal(
        "1500000"
    )
    # fees (0.30% x2 = 60bp) + spread (~10bp), no slippage
    assert entry.round_trip_cost_bps == Decimal(60) + entry.spread_bps
    assert snap.created_at == NOW


def test_pair_flagged_not_trading_is_rejected_without_requesting_a_book(
    source: FakeSource, clock: FakeClock
) -> None:
    _setup(source)
    source.pairs = [pair_info(BTC, enabled=False)]
    snap = _scanner(source, clock).scan()
    assert _reasons(snap) == {"btc_idr": RejectReason.PAIR_NOT_TRADABLE}
    assert source.book_calls == []


def test_pair_without_fresh_ticker_is_rejected(source: FakeSource, clock: FakeClock) -> None:
    _setup(source)
    source.tickers = []
    snap = _scanner(source, clock).scan()
    assert _reasons(snap) == {"btc_idr": RejectReason.NO_FRESH_TICKER}
    assert source.book_calls == []


def test_invalid_ticker_is_rejected(source: FakeSource, clock: FakeClock) -> None:
    _setup(source, bid="100200", ask="100100")  # crossed
    snap = _scanner(source, clock).scan()
    assert _reasons(snap) == {"btc_idr": RejectReason.INVALID_TICKER}


def test_low_volume_is_rejected_before_any_book_request(
    source: FakeSource, clock: FakeClock
) -> None:
    _setup(source, volume_quote="999999999")
    snap = _scanner(source, clock).scan()
    assert _reasons(snap) == {"btc_idr": RejectReason.LOW_VOLUME}
    assert source.book_calls == []


def test_volume_exactly_at_minimum_passes(source: FakeSource, clock: FakeClock) -> None:
    _setup(source, volume_quote="1000000000")
    assert _scanner(source, clock).scan().is_eligible(BTC)


def test_wide_ticker_spread_is_rejected_before_any_book_request(
    source: FakeSource, clock: FakeClock
) -> None:
    _setup(source, bid="100000", ask="100500")  # ~50bp
    snap = _scanner(source, clock).scan()
    assert _reasons(snap) == {"btc_idr": RejectReason.WIDE_SPREAD}
    assert source.book_calls == []


def test_wide_book_spread_is_rejected_even_if_ticker_looks_fine(
    source: FakeSource, clock: FakeClock
) -> None:
    _setup(source)
    source.books[BTC] = book(levels(("100000", "20")), levels(("100500", "20")))
    snap = _scanner(source, clock).scan()
    assert _reasons(snap) == {"btc_idr": RejectReason.WIDE_SPREAD}


def test_stale_or_future_book_is_rejected(source: FakeSource, clock: FakeClock) -> None:
    _setup(source)
    source.books[BTC] = good_book(fetched_at=NOW - timedelta(seconds=11))
    assert _reasons(_scanner(source, clock).scan()) == {"btc_idr": RejectReason.BOOK_STALE}
    source.books[BTC] = good_book(fetched_at=NOW + timedelta(seconds=1))
    assert _reasons(_scanner(source, clock).scan()) == {"btc_idr": RejectReason.BOOK_STALE}
    source.books[BTC] = good_book(fetched_at=NOW - timedelta(seconds=10))  # boundary passes
    assert _scanner(source, clock).scan().is_eligible(BTC)


def test_crossed_book_is_rejected_as_invalid(source: FakeSource, clock: FakeClock) -> None:
    _setup(source)
    source.books[BTC] = book(levels(("100200", "20")), levels(("100100", "20")))
    assert _reasons(_scanner(source, clock).scan()) == {"btc_idr": RejectReason.INVALID_BOOK}


def test_one_sided_book_is_rejected_as_invalid(source: FakeSource, clock: FakeClock) -> None:
    _setup(source)
    source.books[BTC] = book(levels(("100000", "20")), ())
    assert _reasons(_scanner(source, clock).scan()) == {"btc_idr": RejectReason.INVALID_BOOK}


def test_reference_order_below_exchange_minimum_is_rejected(
    source: FakeSource, clock: FakeClock
) -> None:
    _setup(source)
    source.pairs = [pair_info(BTC, min_quote="400000")]  # > 300k reference notional
    assert _reasons(_scanner(source, clock).scan()) == {"btc_idr": RejectReason.BELOW_MIN_ORDER}
    source.pairs = [pair_info(BTC, min_base="5")]  # > ~3 BTC the notional buys
    assert _reasons(_scanner(source, clock).scan()) == {"btc_idr": RejectReason.BELOW_MIN_ORDER}


def test_thin_depth_on_either_side_is_rejected(source: FakeSource, clock: FakeClock) -> None:
    _setup(source)
    # bids inside the band hold only 100k IDR; asks are fine
    source.books[BTC] = book(levels(("100000", "1")), levels(("100100", "20"), ("100200", "20")))
    assert _reasons(_scanner(source, clock).scan()) == {"btc_idr": RejectReason.THIN_DEPTH}
    source.books[BTC] = book(levels(("100000", "20"), ("99900", "20")), levels(("100100", "1")))
    assert _reasons(_scanner(source, clock).scan()) == {"btc_idr": RejectReason.THIN_DEPTH}


def test_depth_outside_the_band_does_not_count(source: FakeSource, clock: FakeClock) -> None:
    _setup(source)
    # plenty of volume, but 2% away from mid, outside the 50bp band
    source.books[BTC] = book(
        levels(("100000", "1"), ("98000", "1000")), levels(("100100", "20"), ("100200", "20"))
    )
    assert _reasons(_scanner(source, clock).scan()) == {"btc_idr": RejectReason.THIN_DEPTH}


def test_high_slippage_is_rejected(source: FakeSource, clock: FakeClock) -> None:
    _setup(source)
    # a 300k buy needs 100k at 100100 and 200k at 100500 -> ~26bp (> 20)
    source.books[BTC] = book(
        levels(("100000", "20"), ("99900", "20")),
        levels(("100100", "1"), ("100500", "20")),
    )
    snap = _scanner(source, clock, min_depth_multiple="1").scan()
    assert _reasons(snap) == {"btc_idr": RejectReason.HIGH_SLIPPAGE}


def test_high_exit_slippage_alone_is_rejected(source: FakeSource, clock: FakeClock) -> None:
    _setup(source)
    # asks are deep; a 300k sell needs 100k at 100000 and 200k at 99600 -> ~27bp (> 20)
    source.books[BTC] = book(
        levels(("100000", "1"), ("99600", "20")),
        levels(("100100", "20"), ("100200", "20")),
    )
    snap = _scanner(source, clock, min_depth_multiple="1").scan()
    assert _reasons(snap) == {"btc_idr": RejectReason.HIGH_SLIPPAGE}


def test_slippage_at_limit_passes_and_just_above_fails(
    source: FakeSource, clock: FakeClock
) -> None:
    _setup(source)
    source.books[BTC] = book(
        levels(("100000", "20"), ("99900", "20")),
        levels(("100100", "1"), ("100500", "20")),
    )
    loose = _scanner(source, clock, min_depth_multiple="1", max_slippage_bps="30").scan()
    assert loose.is_eligible(BTC)
    [entry] = loose.eligible
    just_below = entry.entry_slippage_bps - Decimal("0.0001")
    tight = _scanner(source, clock, min_depth_multiple="1", max_slippage_bps=str(just_below)).scan()
    assert _reasons(tight) == {"btc_idr": RejectReason.HIGH_SLIPPAGE}


def test_book_fetch_failure_isolates_that_pair_only(source: FakeSource, clock: FakeClock) -> None:
    _setup(source, BTC)
    _setup(source, ETH)
    source.books[BTC] = ExchangeTimeoutError("timeout")
    snap = _scanner(source, clock).scan()
    assert [e.pair for e in snap.eligible] == [ETH]
    assert _reasons(snap) == {"btc_idr": RejectReason.BOOK_UNAVAILABLE}
    assert snap.complete


def test_data_validation_error_from_book_fetch_is_isolated(
    source: FakeSource, clock: FakeClock
) -> None:
    _setup(source, BTC)
    _setup(source, ETH)
    source.books[BTC] = DataValidationError("bad level")
    snap = _scanner(source, clock).scan()
    assert [e.pair for e in snap.eligible] == [ETH]
    assert _reasons(snap) == {"btc_idr": RejectReason.BOOK_UNAVAILABLE}


def test_rate_limit_stops_scan_and_marks_remaining_unavailable(
    source: FakeSource, clock: FakeClock
) -> None:
    for pair in (BTC, DOGE, ETH, SOL):  # scan order is alphabetical: btc, doge, eth, sol
        _setup(source, pair)
    source.books[ETH] = ExchangeRateLimitError("429")
    snap = _scanner(source, clock).scan()
    assert not snap.complete
    assert [e.pair for e in snap.eligible] == [BTC, DOGE]
    assert _reasons(snap) == {
        "eth_idr": RejectReason.BOOK_UNAVAILABLE,
        "sol_idr": RejectReason.BOOK_UNAVAILABLE,
    }
    assert source.book_calls == [BTC, DOGE, ETH]  # SOL never requested


def test_rate_limit_keeps_prefilter_reasons_for_remaining_pairs(
    source: FakeSource, clock: FakeClock
) -> None:
    _setup(source, BTC)
    _setup(source, ETH, volume_quote="1")  # would be LOW_VOLUME
    _setup(source, SOL)
    source.books[BTC] = ExchangeRateLimitError("429")
    snap = _scanner(source, clock).scan()
    assert _reasons(snap) == {
        "btc_idr": RejectReason.BOOK_UNAVAILABLE,
        "eth_idr": RejectReason.LOW_VOLUME,
        "sol_idr": RejectReason.BOOK_UNAVAILABLE,
    }


def test_failure_to_list_pairs_or_tickers_raises(source: FakeSource, clock: FakeClock) -> None:
    source.pairs = ExchangeProtocolError("pairs down")
    with pytest.raises(ExchangeProtocolError):
        _scanner(source, clock).scan()
    source.pairs = [pair_info(BTC)]
    source.tickers = ExchangeTimeoutError("tickers down")
    with pytest.raises(ExchangeTimeoutError):
        _scanner(source, clock).scan()


def test_empty_exchange_yields_empty_but_complete_universe(
    source: FakeSource, clock: FakeClock
) -> None:
    snap = _scanner(source, clock).scan()
    assert snap.eligible == () and snap.rejected == () and snap.complete


def test_output_is_sorted_by_pair_and_every_pair_is_accounted_for(
    source: FakeSource, clock: FakeClock
) -> None:
    for pair in (SOL, BTC, ETH, DOGE):
        _setup(source, pair)
    source.books[DOGE] = book(levels(("100000", "1")), levels(("100100", "1")))  # thin
    snap = _scanner(source, clock).scan()
    assert [e.pair.id for e in snap.eligible] == ["btc_idr", "eth_idr", "sol_idr"]
    assert _reasons(snap) == {"doge_idr": RejectReason.THIN_DEPTH}
    assert len(snap.eligible) + len(snap.rejected) == 4


def test_scan_uses_taker_fee_from_config(source: FakeSource, clock: FakeClock) -> None:
    _setup(source)
    [entry] = _scanner(source, clock).scan().eligible
    assert entry.round_trip_cost_bps - entry.spread_bps == FEES.taker_fee_percent * 200


def test_snapshot_freshness(source: FakeSource, clock: FakeClock) -> None:
    _setup(source)
    snap = _scanner(source, clock).scan()
    age = timedelta(seconds=30)
    assert snap.is_fresh(NOW + timedelta(seconds=30), age)
    assert not snap.is_fresh(NOW + timedelta(seconds=31), age)
    assert not snap.is_fresh(NOW - timedelta(seconds=1), age)  # from the future
    with pytest.raises(ValueError):
        snap.is_fresh(NOW.replace(tzinfo=None), age)
