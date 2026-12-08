from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError

from aate.domain import Candle, OrderBook, OrderBookLevel, Pair, Ticker, Timeframe
from aate.exchange.indodax.parsing import TIMEFRAME_PARAM

PAIR = Pair.parse("btc_idr")
T0 = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)


def _candle(**overrides: object) -> Candle:
    data: dict[str, object] = {
        "pair": PAIR,
        "timeframe": Timeframe.M15,
        "open_time": T0,
        "open": "100",
        "high": "110",
        "low": "95",
        "close": "105",
        "volume": "1",
    }
    data.update(overrides)
    return Candle(**data)  # type: ignore[arg-type]


def test_every_timeframe_has_duration_and_exchange_param() -> None:
    for tf in Timeframe:
        assert tf.duration > timedelta(0)
        assert tf in TIMEFRAME_PARAM
    assert Timeframe.H4.duration == timedelta(hours=4)
    assert TIMEFRAME_PARAM[Timeframe.H4] == "240"
    assert TIMEFRAME_PARAM[Timeframe.D1] == "1D"


def test_candle_valid_and_close_time() -> None:
    candle = _candle()
    assert candle.close_time == T0 + timedelta(minutes=15)
    assert not candle.is_closed(T0 + timedelta(minutes=14, seconds=59))
    assert candle.is_closed(T0 + timedelta(minutes=15))


def test_candle_is_closed_requires_aware_datetime() -> None:
    with pytest.raises(ValueError):
        _candle().is_closed(datetime(2026, 12, 8, 11, 0))


@pytest.mark.parametrize(
    "overrides",
    [
        {"low": "120"},  # low above high
        {"open": "200"},  # open outside range
        {"close": "50"},  # close outside range
        {"open": "0"},
        {"high": "-1"},
        {"volume": "-1"},
        {"open_time": datetime(2026, 12, 8, 10, 0)},  # naive
        {"open": 1.5},  # float rejected
    ],
)
def test_candle_rejects_invalid(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        _candle(**overrides)


def test_candle_open_time_normalised_to_utc() -> None:
    from datetime import timezone

    wib = timezone(timedelta(hours=7))
    candle = _candle(open_time=datetime(2026, 12, 8, 17, 0, tzinfo=wib))
    assert candle.open_time == T0
    assert candle.open_time.utcoffset() == timedelta(0)


def test_order_book_best_levels() -> None:
    book = OrderBook(
        pair=PAIR,
        bids=(OrderBookLevel(price="9", volume="1"),),
        asks=(OrderBookLevel(price="10", volume="1"),),
        fetched_at=T0,
    )
    assert book.best_bid is not None and book.best_bid.price == Decimal(9)
    assert book.best_ask is not None and book.best_ask.price == Decimal(10)
    empty = OrderBook(pair=PAIR, bids=(), asks=(), fetched_at=T0)
    assert empty.best_bid is None and empty.best_ask is None


@pytest.mark.parametrize("field", ["price", "volume"])
def test_order_book_level_rejects_zero(field: str) -> None:
    data = {"price": "1", "volume": "1", field: "0"}
    with pytest.raises(ValidationError):
        OrderBookLevel(**data)


def test_ticker_rejects_zero_price_and_naive_time() -> None:
    base = {
        "pair": PAIR,
        "high": "3",
        "low": "1",
        "last": "2",
        "bid": "2",
        "ask": "3",
        "volume_base": "1",
        "volume_quote": "1",
        "server_time": T0,
    }
    Ticker(**base)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        Ticker(**{**base, "last": "0"})  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        Ticker(**{**base, "server_time": datetime(2026, 1, 1)})  # type: ignore[arg-type]
