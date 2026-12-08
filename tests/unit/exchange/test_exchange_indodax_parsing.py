from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from conftest import NOW, NOW_MS, NOW_S

from aate.domain import (
    DataValidationError,
    ExchangeProtocolError,
    Pair,
    Side,
    Timeframe,
)
from aate.exchange.indodax import parsing

BTC = Pair.parse("btc_idr")
Factory = Callable[..., dict[str, Any]]


# ------------------------------------------------------------ time units


def test_server_time_millis() -> None:
    result = parsing.parse_server_time({"timezone": "UTC", "server_time": NOW_MS})
    assert result == NOW


def test_server_time_rejects_seconds_unit_and_bad_timezone_and_float() -> None:
    with pytest.raises(DataValidationError, match="unit range"):
        parsing.parse_server_time({"timezone": "UTC", "server_time": NOW_S})
    with pytest.raises(DataValidationError, match="timezone"):
        parsing.parse_server_time({"timezone": "Asia/Jakarta", "server_time": NOW_MS})
    with pytest.raises(DataValidationError):
        parsing.parse_server_time({"timezone": "UTC", "server_time": 1.5e12})
    with pytest.raises(DataValidationError, match="missing field"):
        parsing.parse_server_time({"timezone": "UTC"})
    with pytest.raises(ExchangeProtocolError):
        parsing.parse_server_time([1, 2])


def test_seconds_parser_rejects_millis_and_fraction() -> None:
    assert parsing.unix_seconds(NOW_S, "x") == NOW
    assert parsing.unix_seconds(str(NOW_S), "x") == NOW
    with pytest.raises(DataValidationError):
        parsing.unix_seconds(NOW_MS, "x")
    with pytest.raises(DataValidationError, match="integer"):
        parsing.unix_seconds(Decimal("1700000000.5"), "x")


def test_millis_preserved() -> None:
    assert parsing.unix_millis(NOW_MS + 123, "x") == NOW + timedelta(milliseconds=123)


# ------------------------------------------------------------ price increments & pairs


def test_price_increments_idr_only_and_rejections() -> None:
    inc, rejected = parsing.parse_price_increments(
        {"increments": {"btc_idr": "1000", "eth_btc": "1", "bad_idr": "0", "x": "1"}}
    )
    assert inc == {BTC: Decimal(1000)}
    assert {r.key for r in rejected} == {"bad_idr", "x"}


def test_price_increments_shape() -> None:
    with pytest.raises(ExchangeProtocolError):
        parsing.parse_price_increments({"nope": {}})


def test_pair_maps_rules_per_official_docs(make_pair: Factory) -> None:
    snap = parsing.parse_pairs([make_pair()], {BTC: Decimal(1000)})
    assert snap.rejected == ()
    info = snap.pairs[0]
    rules = info.rules
    assert info.pair == BTC and info.trading_enabled
    assert (info.exchange_id, info.symbol, info.ticker_id) == ("btcidr", "BTCIDR", "btc_idr")
    # tick comes from price_precision (1000), digits derived from it - NOT from price_round (8)
    assert rules.price_increment == Decimal(1000) and rules.price_precision == 0
    # volume digits come from quantity_increment, NOT volume_precision (0)
    assert rules.volume_precision == 8
    # trade_min_base_currency is IDR value; trade_min_traded_currency is coin amount
    assert rules.min_order_quote == Decimal(50000)
    assert rules.min_order_base == Decimal("0.0001")
    assert rules.meets_minimums(Decimal(1000000), Decimal("0.05"))
    assert not rules.meets_minimums(Decimal(1000), Decimal("0.05"))  # below IDR minimum


def test_pair_small_tick_and_integer_quantity_step(make_pair: Factory) -> None:
    cat = make_pair(
        id="catidr",
        symbol="CATIDR",
        traded_currency="cat",
        ticker_id="cat_idr",
        price_precision=Decimal("0.000001"),
        pricescale=Decimal("0.000001"),
        quantity_increment=1,
        trade_min_base_currency=10000,
        trade_min_traded_currency=Decimal("295787.97917653"),
    )
    cat_pair = Pair.parse("cat_idr")
    info = parsing.parse_pairs([cat], {cat_pair: Decimal("0.000001")}).pairs[0]
    assert info.rules.price_precision == 6 and info.rules.volume_precision == 0


def test_pair_fee_fields_are_informational(make_pair: Factory) -> None:
    entry = make_pair(
        trade_fee_percent_maker=Decimal("0.1"), trade_fee_percent_taker=Decimal("0.2")
    )
    info = parsing.parse_pairs([entry], {BTC: Decimal(1000)}).pairs[0]
    assert info.reported_maker_fee_percent == Decimal("0.1")
    assert info.reported_taker_fee_percent == Decimal("0.2")
    junk = make_pair(trade_fee_percent_maker="abc", trade_fee_percent_taker=-1)
    info = parsing.parse_pairs([junk], {BTC: Decimal(1000)}).pairs[0]
    assert info.reported_maker_fee_percent is None and info.reported_taker_fee_percent is None


@pytest.mark.parametrize(
    "flags", [{"is_maintenance": 1}, {"is_market_suspended": 1}, {"is_maintenance": True}]
)
def test_maintenance_or_suspended_disables_trading(
    make_pair: Factory, flags: dict[str, Any]
) -> None:
    info = parsing.parse_pairs([make_pair(**flags)], {BTC: Decimal(1000)}).pairs[0]
    assert info.trading_enabled is False


def test_flags_zero_keep_trading_enabled_and_bad_flag_rejected(make_pair: Factory) -> None:
    ok = parsing.parse_pairs(
        [make_pair(is_maintenance=0, is_market_suspended=0)], {BTC: Decimal(1000)}
    )
    assert ok.pairs[0].trading_enabled
    bad = parsing.parse_pairs([make_pair(is_maintenance="maybe")], {BTC: Decimal(1000)})
    assert bad.pairs == () and len(bad.rejected) == 1


def test_non_idr_pairs_are_ignored_not_rejected(make_pair: Factory) -> None:
    snap = parsing.parse_pairs([make_pair(base_currency="btc", traded_currency="eth")], {})
    assert snap.pairs == () and snap.rejected == ()


@pytest.mark.parametrize(
    "overrides,match",
    [
        ({"price_precision": 10, "pricescale": 10}, "from /api/price_increments"),  # tick mismatch
        ({"pricescale": 5}, "disagree"),
        ({"ticker_id": "eth_idr"}, "ticker_id"),
        ({"id": "ethidr"}, "does not match"),
        ({"symbol": "ETHIDR"}, "symbol"),
        ({"quantity_increment": "5"}, "quantity_increment"),
        ({"quantity_increment": 10}, "quantity_increment"),
        ({"trade_min_base_currency": 0}, "positive"),
        ({"trade_min_traded_currency": -1}, "positive"),
        ({"trade_min_traded_currency": 0.1}, "float"),
    ],
)
def test_invalid_pair_is_rejected_with_reason(
    make_pair: Factory, overrides: dict[str, Any], match: str
) -> None:
    snap = parsing.parse_pairs([make_pair(**overrides)], {BTC: Decimal(1000)})
    assert snap.pairs == ()
    assert len(snap.rejected) == 1 and match in snap.rejected[0].reason


@pytest.mark.parametrize(
    "missing",
    [
        "id",
        "symbol",
        "ticker_id",
        "price_precision",
        "quantity_increment",
        "trade_min_base_currency",
        "trade_min_traded_currency",
        "traded_currency",
    ],
)
def test_missing_pair_field_is_rejected(make_pair: Factory, missing: str) -> None:
    entry = make_pair()
    del entry[missing]
    snap = parsing.parse_pairs([entry], {BTC: Decimal(1000)})
    assert snap.pairs == () and "missing field" in snap.rejected[0].reason


def test_pair_without_published_increment_is_rejected(make_pair: Factory) -> None:
    snap = parsing.parse_pairs([make_pair()], {})
    assert snap.pairs == () and "price_increments" in snap.rejected[0].reason


def test_duplicate_pair_second_entry_rejected(make_pair: Factory) -> None:
    snap = parsing.parse_pairs([make_pair(), make_pair()], {BTC: Decimal(1000)})
    assert len(snap.pairs) == 1 and "duplicate" in snap.rejected[0].reason


def test_one_bad_pair_does_not_hide_good_ones(make_pair: Factory) -> None:
    eth = make_pair(id="ethidr", symbol="ETHIDR", traded_currency="eth", ticker_id="eth_idr")
    snap = parsing.parse_pairs(
        [make_pair(trade_min_base_currency=0), eth],
        {BTC: Decimal(1000), Pair.parse("eth_idr"): Decimal(1000)},
    )
    assert [p.pair.id for p in snap.pairs] == ["eth_idr"] and len(snap.rejected) == 1


def test_pairs_shape_errors() -> None:
    with pytest.raises(ExchangeProtocolError):
        parsing.parse_pairs({"not": "a list"}, {})
    with pytest.raises(ExchangeProtocolError):
        parsing.parse_pairs(["x"], {})


# ------------------------------------------------------------ tickers


def test_ticker_parses(make_ticker: Factory) -> None:
    t = parsing.parse_ticker({"ticker": make_ticker()}, BTC)
    assert (t.last, t.bid, t.ask) == (
        Decimal(117136000),
        Decimal(116938000),
        Decimal(117136000 + 0),
    )
    assert t.volume_base == Decimal("218.31103295") and t.volume_quote == Decimal(25831203178)
    assert t.server_time == NOW


def test_ticker_uses_vol_keys_of_the_pair(make_ticker: Factory) -> None:
    eth = Pair.parse("eth_idr")
    assert parsing.parse_ticker({"ticker": make_ticker("eth")}, eth).pair == eth
    with pytest.raises(DataValidationError, match="vol_eth"):
        parsing.parse_ticker({"ticker": make_ticker("btc")}, eth)


@pytest.mark.parametrize(
    "overrides,match",
    [
        ({"last": "0"}, "last"),
        ({"buy": "-1"}, "bid"),
        ({"sell": "116938000"}, "crossed"),
        ({"server_time": NOW_MS}, "unit range"),
        ({"high": 1.5}, "float"),
        ({"high": None}, "missing field"),
    ],
)
def test_ticker_invalid(make_ticker: Factory, overrides: dict[str, Any], match: str) -> None:
    with pytest.raises(DataValidationError, match=match):
        parsing.parse_ticker({"ticker": make_ticker(**overrides)}, BTC)


def test_ticker_shape() -> None:
    with pytest.raises(ExchangeProtocolError):
        parsing.parse_ticker({"oops": {}}, BTC)
    with pytest.raises(ExchangeProtocolError):
        parsing.parse_ticker("x", BTC)


def test_all_tickers_idr_only_with_rejections(make_ticker: Factory) -> None:
    data = {
        "tickers": {
            "btc_idr": make_ticker(),
            "eth_idr": make_ticker("eth"),
            "doge_idr": make_ticker("doge", last="0"),
            "eth_btc": make_ticker("eth"),
            "junk": make_ticker(),
        }
    }
    snap = parsing.parse_all_tickers(data)
    assert [t.pair.id for t in snap.tickers] == ["btc_idr", "eth_idr"]
    assert {r.key for r in snap.rejected} == {"doge_idr", "junk"}


def test_all_tickers_shape() -> None:
    with pytest.raises(ExchangeProtocolError):
        parsing.parse_all_tickers({"tickers": []})


def test_summaries(make_ticker: Factory) -> None:
    data = {
        "tickers": {"btc_idr": make_ticker(name="Bitcoin")},
        "prices_24h": {"btcidr": "120002000", "ethbtc": "5", "zeroidr": "0"},
        "prices_7d": {"btcidr": "116001000"},
    }
    s = parsing.parse_summaries(data)
    assert len(s.tickers.tickers) == 1
    assert s.prices_24h == {"btc_idr": Decimal(120002000)}
    assert s.prices_7d == {"btc_idr": Decimal(116001000)}
    assert [r.key for r in s.tickers.rejected] == ["prices_24h:zeroidr"]


@pytest.mark.parametrize("drop", ["tickers", "prices_24h", "prices_7d"])
def test_summaries_missing_section(make_ticker: Factory, drop: str) -> None:
    data: dict[str, Any] = {"tickers": {}, "prices_24h": {}, "prices_7d": {}}
    del data[drop]
    with pytest.raises(ExchangeProtocolError):
        parsing.parse_summaries(data)


# ------------------------------------------------------------ trades


def _trade(trade_id: str, offset: int, **o: Any) -> dict[str, Any]:
    entry = {
        "date": str(NOW_S + offset),
        "price": "511",
        "amount": "1.5",
        "tid": trade_id,
        "type": "sell",
    }
    entry.update(o)
    return entry


def test_trades_normalised_ascending_from_documented_descending_order() -> None:
    trades = parsing.parse_trades(
        [_trade("3", 30), _trade("2", 20, type="buy"), _trade("1", 10)], BTC
    )
    assert [t.trade_id for t in trades] == ["1", "2", "3"]
    assert trades[1].side is Side.BUY
    assert trades[0].time == NOW + timedelta(seconds=10)


def test_trades_empty_is_valid() -> None:
    assert parsing.parse_trades([], BTC) == ()


@pytest.mark.parametrize(
    "overrides,match",
    [
        ({"type": "hold"}, "unknown trade type"),
        ({"price": "0"}, "price"),
        ({"amount": "-1"}, "amount"),
        ({"date": NOW_MS}, "unit range"),
        ({"tid": "  "}, "empty trade id"),
    ],
)
def test_trades_invalid(overrides: dict[str, Any], match: str) -> None:
    with pytest.raises(DataValidationError, match=match):
        parsing.parse_trades([_trade("1", 0, **overrides)], BTC)


def test_trades_duplicate_id_and_shape() -> None:
    with pytest.raises(DataValidationError, match="duplicate"):
        parsing.parse_trades([_trade("1", 0), _trade("1", 5)], BTC)
    with pytest.raises(ExchangeProtocolError):
        parsing.parse_trades({"x": 1}, BTC)
    with pytest.raises(DataValidationError, match="not an object"):
        parsing.parse_trades(["x"], BTC)


# ------------------------------------------------------------ depth


def test_order_book_parses_mixed_types() -> None:
    data = {"buy": [[511, "176.6"], [510, "100"]], "sell": [[512, "1591.2"], [513, "0.88"]]}
    book = parsing.parse_order_book(data, BTC, NOW)
    assert book.bids[0].price == Decimal(511) and book.asks[1].volume == Decimal("0.88")
    assert book.fetched_at == NOW


@pytest.mark.parametrize(
    "data,exc,match",
    [
        ({"buy": [[511, "1"]]}, ExchangeProtocolError, "missing 'sell'"),
        ({"buy": "x", "sell": []}, ExchangeProtocolError, "array"),
        ({"buy": [[511]], "sell": [[512, "1"]]}, DataValidationError, "price, volume"),
        ({"buy": [[511, "0"]], "sell": [[512, "1"]]}, DataValidationError, "volume"),
        ({"buy": [[512, "1"]], "sell": [[511, "1"]]}, DataValidationError, "crossed"),
        ({"buy": [], "sell": [[512, "1"]]}, DataValidationError, "empty"),
        ({"buy": [[1.5, "1"]], "sell": [[512, "1"]]}, DataValidationError, "float"),
    ],
)
def test_order_book_invalid(data: Any, exc: type[Exception], match: str) -> None:
    with pytest.raises(exc, match=match):
        parsing.parse_order_book(data, BTC, NOW)


# ------------------------------------------------------------ candles


def test_candles_parse_decimal_ohlc(make_candle: Factory) -> None:
    candles = parsing.parse_candles([make_candle(0), make_candle(15)], BTC, Timeframe.M15)
    assert candles[0].open == Decimal(100) and candles[0].volume == Decimal("12.5")
    assert candles[1].open_time == NOW + timedelta(minutes=15)
    assert all(c.timeframe is Timeframe.M15 for c in candles)


@pytest.mark.parametrize(
    "data,match",
    [
        ([], "no candles"),
    ],
)
def test_candles_empty(data: list[Any], match: str) -> None:
    with pytest.raises(DataValidationError, match=match):
        parsing.parse_candles(data, BTC, Timeframe.M15)


def test_candles_gap_duplicate_reversed_zero_volume(make_candle: Factory) -> None:
    with pytest.raises(DataValidationError, match="gap"):
        parsing.parse_candles([make_candle(0), make_candle(30)], BTC, Timeframe.M15)
    with pytest.raises(DataValidationError, match="duplicate"):
        parsing.parse_candles([make_candle(0), make_candle(0)], BTC, Timeframe.M15)
    with pytest.raises(DataValidationError, match="out of order"):
        parsing.parse_candles([make_candle(15), make_candle(0)], BTC, Timeframe.M15)
    with pytest.raises(DataValidationError, match="zero volume"):
        parsing.parse_candles([make_candle(0), make_candle(15, Volume="0")], BTC, Timeframe.M15)


@pytest.mark.parametrize(
    "overrides,match",
    [
        ({"Open": Decimal("500")}, "open"),
        ({"Low": Decimal("200")}, "low"),
        ({"Close": Decimal("0")}, "close"),
        ({"Volume": "-1"}, "volume"),
        ({"Time": NOW_MS}, "unit range"),
        ({"Open": 1.5}, "float"),
    ],
)
def test_candle_invalid_values(make_candle: Factory, overrides: dict[str, Any], match: str) -> None:
    with pytest.raises(DataValidationError, match=match):
        parsing.parse_candles([make_candle(0, **overrides)], BTC, Timeframe.M15)


@pytest.mark.parametrize("missing", ["Time", "Open", "High", "Low", "Close", "Volume"])
def test_candle_missing_field(make_candle: Factory, missing: str) -> None:
    entry = make_candle(0)
    del entry[missing]
    with pytest.raises(DataValidationError, match="missing field"):
        parsing.parse_candles([entry], BTC, Timeframe.M15)


def test_candles_shape() -> None:
    with pytest.raises(ExchangeProtocolError):
        parsing.parse_candles({"s": "error"}, BTC, Timeframe.M15)


def test_datetime_results_are_utc(make_candle: Factory) -> None:
    c = parsing.parse_candles([make_candle(0)], BTC, Timeframe.M15)[0]
    assert c.open_time.tzinfo is UTC or c.open_time.utcoffset() == timedelta(0)
    assert isinstance(c.open_time, datetime)
