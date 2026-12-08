from datetime import UTC, datetime, timedelta

import pytest

from aate.domain import (
    Candle,
    DataValidationError,
    OrderBook,
    OrderBookLevel,
    Pair,
    PublicTrade,
    Side,
    Ticker,
    Timeframe,
)
from aate.exchange.validation import (
    validate_candles,
    validate_order_book,
    validate_quote_fresh,
    validate_ticker,
    validate_trades,
)

PAIR = Pair.parse("btc_idr")
T0 = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
TF = Timeframe.M15


def _c(i: int, volume: str = "5", pair: Pair = PAIR, tf: Timeframe = TF) -> Candle:
    return Candle(
        pair=pair,
        timeframe=tf,
        open_time=T0 + i * tf.duration,
        open="10",
        high="12",
        low="9",
        close="11",
        volume=volume,
    )


def test_candles_valid() -> None:
    validate_candles([_c(0), _c(1), _c(2)], TF)


def test_candles_empty() -> None:
    with pytest.raises(DataValidationError, match="no candles"):
        validate_candles([], TF)


def test_candles_duplicate() -> None:
    with pytest.raises(DataValidationError, match="duplicate"):
        validate_candles([_c(0), _c(0)], TF)


def test_candles_reversed() -> None:
    with pytest.raises(DataValidationError, match="out of order"):
        validate_candles([_c(1), _c(0)], TF)


def test_candles_gap() -> None:
    with pytest.raises(DataValidationError, match="gap"):
        validate_candles([_c(0), _c(2)], TF)


def test_candles_zero_volume_rejected_by_default_but_can_be_allowed() -> None:
    with pytest.raises(DataValidationError, match="zero volume"):
        validate_candles([_c(0), _c(1, volume="0")], TF)
    validate_candles([_c(0), _c(1, volume="0")], TF, allow_zero_volume=True)


def test_candles_mixed_pair_and_timeframe() -> None:
    with pytest.raises(DataValidationError, match="mixed pairs"):
        validate_candles([_c(0), _c(1, pair=Pair.parse("eth_idr"))], TF)
    with pytest.raises(DataValidationError, match="timeframe"):
        validate_candles([_c(0, tf=Timeframe.H1)], TF)


def _book(bids: list[str], asks: list[str]) -> OrderBook:
    return OrderBook(
        pair=PAIR,
        bids=tuple(OrderBookLevel(price=p, volume="1") for p in bids),
        asks=tuple(OrderBookLevel(price=p, volume="1") for p in asks),
        fetched_at=T0,
    )


def test_order_book_valid() -> None:
    validate_order_book(_book(["10", "9"], ["11", "12"]))


@pytest.mark.parametrize(
    "bids,asks,match",
    [
        (["10"], ["10"], "crossed"),
        (["11"], ["10"], "crossed"),
        ([], ["10"], "empty"),
        (["10"], [], "empty"),
        (["9", "10"], ["11"], "out of order"),
        (["10"], ["12", "11"], "out of order"),
        (["10", "10"], ["11"], "duplicate"),
        (["10"], ["11", "11"], "duplicate"),
    ],
)
def test_order_book_invalid(bids: list[str], asks: list[str], match: str) -> None:
    with pytest.raises(DataValidationError, match=match):
        validate_order_book(_book(bids, asks))


def _ticker(**o: str) -> Ticker:
    data = {
        "high": "20",
        "low": "10",
        "last": "15",
        "bid": "14",
        "ask": "16",
        "volume_base": "1",
        "volume_quote": "100",
    }
    data.update(o)
    return Ticker(pair=PAIR, server_time=T0, **data)  # type: ignore[arg-type]


def test_ticker_valid() -> None:
    validate_ticker(_ticker())


@pytest.mark.parametrize(
    "o,match",
    [
        ({"bid": "16", "ask": "16"}, "crossed"),
        ({"bid": "17"}, "crossed"),
        ({"low": "30"}, "above high"),
        ({"last": "25"}, "outside"),
        ({"volume_base": "0"}, "zero 24h volume"),
        ({"volume_quote": "0"}, "zero 24h volume"),
    ],
)
def test_ticker_invalid(o: dict[str, str], match: str) -> None:
    with pytest.raises(DataValidationError, match=match):
        validate_ticker(_ticker(**o))


def test_quote_freshness() -> None:
    age = timedelta(seconds=15)
    validate_quote_fresh(_ticker(), now=T0 + timedelta(seconds=15), max_age=age)
    with pytest.raises(DataValidationError, match="stale"):
        validate_quote_fresh(_ticker(), now=T0 + timedelta(seconds=16), max_age=age)


def test_quote_from_the_future_fails_closed() -> None:
    with pytest.raises(DataValidationError, match="stale"):
        validate_quote_fresh(
            _ticker(), now=T0 - timedelta(seconds=60), max_age=timedelta(seconds=15)
        )


def test_quote_freshness_requires_aware_now() -> None:
    with pytest.raises(ValueError):
        validate_quote_fresh(_ticker(), now=datetime(2026, 12, 8), max_age=timedelta(seconds=1))


def _t(tid: str, offset: int) -> PublicTrade:
    return PublicTrade(
        pair=PAIR,
        trade_id=tid,
        time=T0 + timedelta(seconds=offset),
        price="1",
        amount="1",
        side=Side.BUY,
    )


def test_trades_empty_and_monotonic_either_direction_are_valid() -> None:
    validate_trades([])
    validate_trades([_t("1", 0), _t("2", 5), _t("3", 5)])
    validate_trades([_t("3", 5), _t("2", 5), _t("1", 0)])


def test_trades_duplicate_id() -> None:
    with pytest.raises(DataValidationError, match="duplicate trade id"):
        validate_trades([_t("1", 0), _t("1", 1)])


def test_trades_mixed_direction() -> None:
    with pytest.raises(DataValidationError, match="monotonic"):
        validate_trades([_t("1", 0), _t("2", 10), _t("3", 5)])
