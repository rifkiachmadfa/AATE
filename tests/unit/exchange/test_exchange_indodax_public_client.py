import json
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
import respx
from conftest import NOW, NOW_MS, NOW_S, FakeTime, candle_entry, pair_entry, ticker_entry

from aate.config import ExchangeConfig
from aate.domain import (
    DataValidationError,
    ExchangeProtocolError,
    ExchangeRateLimitError,
    ExchangeTimeoutError,
    Pair,
    Timeframe,
)
from aate.exchange import MarketDataSource
from aate.exchange.indodax import IndodaxPublicClient, RetryPolicy

HOST = "https://exchange.test"
BTC = Pair.parse("btc_idr")

# Raw JSON text with float literals, as the real API sends them.
PAIRS_RAW = (
    '[{"id":"btcidr","symbol":"BTCIDR","base_currency":"idr","traded_currency":"btc",'
    '"ticker_id":"btc_idr","volume_precision":0,"price_precision":1000,"price_round":8,'
    '"pricescale":1000,"quantity_increment":"0.00000001","trade_min_base_currency":50000,'
    '"trade_min_traded_currency":0.0001,"trade_fee_percent_maker":0.1,'
    '"trade_fee_percent_taker":0.2}]'
)
INCREMENTS = {"increments": {"btc_idr": "1000", "eth_btc": "1"}}


def _config(**overrides: Any) -> ExchangeConfig:
    data: dict[str, Any] = {
        "base_url": HOST,
        "timeout_seconds": "5",
        "public_rate_limit_per_minute": 100,
        "max_quote_age_seconds": "15",
    }
    data.update(overrides)
    return ExchangeConfig(**data)


@pytest.fixture
def router() -> Iterator[respx.MockRouter]:
    with respx.mock(base_url=HOST, assert_all_called=False) as r:
        yield r


@pytest.fixture
def make_client(fake_time: FakeTime) -> Callable[..., IndodaxPublicClient]:
    def factory(**kw: Any) -> IndodaxPublicClient:
        cfg = kw.pop("config", None) or _config()
        return IndodaxPublicClient(
            cfg, clock=fake_time, sleeper=fake_time, wall_clock=fake_time, **kw
        )

    return factory


def _json(data: Any) -> httpx.Response:
    # Decimal test values are emitted as JSON number literals (as the real API does).
    return httpx.Response(
        200, content=json.dumps(data, default=float), headers={"content-type": "application/json"}
    )


def _raw(text: str) -> httpx.Response:
    return httpx.Response(200, content=text, headers={"content-type": "application/json"})


def test_client_satisfies_market_data_protocol(make_client: Callable[..., Any]) -> None:
    client = make_client()
    source: MarketDataSource = client
    assert source is client


# ------------------------------------------------------------ happy paths


def test_server_time(router: respx.MockRouter, make_client: Callable[..., Any]) -> None:
    router.get("/api/server_time").mock(
        return_value=_json({"timezone": "UTC", "server_time": NOW_MS})
    )
    assert make_client().get_server_time() == NOW


def test_get_pairs_decodes_float_literals_exactly_and_cross_checks_tick(
    router: respx.MockRouter, make_client: Callable[..., Any]
) -> None:
    router.get("/api/price_increments").mock(return_value=_json(INCREMENTS))
    router.get("/api/pairs").mock(return_value=_raw(PAIRS_RAW))
    snap = make_client().get_pairs()
    info = snap.pairs[0]
    assert info.rules.min_order_base == Decimal("0.0001")  # not a binary float
    assert info.reported_taker_fee_percent == Decimal("0.2")
    assert snap.rejected == ()


def test_get_price_increments(router: respx.MockRouter, make_client: Callable[..., Any]) -> None:
    router.get("/api/price_increments").mock(return_value=_json(INCREMENTS))
    assert make_client().get_price_increments() == {BTC: Decimal(1000)}


def test_pair_with_inconsistent_identifiers_is_rejected_not_tradable(
    router: respx.MockRouter, make_client: Callable[..., Any]
) -> None:
    entry = pair_entry(id="btc-custom", symbol="BTC-CUSTOM")
    router.get("/api/price_increments").mock(return_value=_json(INCREMENTS))
    router.get("/api/pairs").mock(return_value=_json([entry]))
    client = make_client()
    snap = client.get_pairs()
    assert snap.pairs == () and len(snap.rejected) == 1


def test_ticker_uses_documented_compact_id_and_returns_fresh_quote(
    router: respx.MockRouter, make_client: Callable[..., Any]
) -> None:
    route = router.get("/api/ticker/btcidr").mock(return_value=_json({"ticker": ticker_entry()}))
    ticker = make_client().get_ticker(BTC)
    assert route.called and ticker.pair == BTC and ticker.server_time == NOW


def test_candles_use_symbol_from_pairs_and_send_documented_params(
    router: respx.MockRouter, make_client: Callable[..., Any]
) -> None:
    router.get("/api/price_increments").mock(return_value=_json(INCREMENTS))
    router.get("/api/pairs").mock(return_value=_raw(PAIRS_RAW))
    route = router.get("/tradingview/history_v2").mock(
        return_value=_json([candle_entry(0), candle_entry(15)])
    )
    client = make_client()
    client.get_pairs()
    start, end = NOW, NOW + timedelta(minutes=30)
    candles = client.get_candles(BTC, Timeframe.M15, start=start, end=end)
    params = route.calls.last.request.url.params
    assert dict(params) == {
        "from": str(NOW_S),
        "to": str(NOW_S + 1800),
        "tf": "15",
        "symbol": "BTCIDR",
    }
    assert len(candles) == 2


@pytest.mark.parametrize(
    "tf,param", [(Timeframe.H1, "60"), (Timeframe.H4, "240"), (Timeframe.D1, "1D")]
)
def test_candle_timeframe_params(
    router: respx.MockRouter, make_client: Callable[..., Any], tf: Timeframe, param: str
) -> None:
    route = router.get("/tradingview/history_v2").mock(return_value=_json([candle_entry(0)]))
    make_client().get_candles(BTC, tf, start=NOW, end=NOW + timedelta(days=1))
    assert route.calls.last.request.url.params["tf"] == param


def test_candles_beyond_requested_end_rejected(
    router: respx.MockRouter, make_client: Callable[..., Any]
) -> None:
    router.get("/tradingview/history_v2").mock(
        return_value=_json([candle_entry(0), candle_entry(15)])
    )
    with pytest.raises(DataValidationError, match="beyond"):
        make_client().get_candles(BTC, Timeframe.M15, start=NOW, end=NOW + timedelta(minutes=5))


def test_candle_request_argument_validation(make_client: Callable[..., Any]) -> None:
    client = make_client()
    with pytest.raises(DataValidationError, match="before end"):
        client.get_candles(BTC, Timeframe.M15, start=NOW, end=NOW)
    with pytest.raises(DataValidationError, match="timezone-aware"):
        client.get_candles(BTC, Timeframe.M15, start=datetime(2026, 1, 1), end=NOW)


def test_non_idr_pair_rejected_before_any_request(make_client: Callable[..., Any]) -> None:
    with pytest.raises(DataValidationError, match="only IDR"):
        make_client().get_ticker(Pair.parse("eth_btc"))


def test_all_tickers_drops_stale_into_rejected(
    router: respx.MockRouter, make_client: Callable[..., Any]
) -> None:
    stale = ticker_entry("eth", server_time=NOW_S - 3600)
    router.get("/api/ticker_all").mock(
        return_value=_json({"tickers": {"btc_idr": ticker_entry(), "eth_idr": stale}})
    )
    snap = make_client().get_all_tickers()
    assert [t.pair.id for t in snap.tickers] == ["btc_idr"]
    assert snap.rejected[0].key == "eth_idr" and "stale" in snap.rejected[0].reason


def test_summaries_drops_stale(router: respx.MockRouter, make_client: Callable[..., Any]) -> None:
    router.get("/api/summaries").mock(
        return_value=_json(
            {
                "tickers": {"btc_idr": ticker_entry(server_time=NOW_S - 3600)},
                "prices_24h": {"btcidr": "1"},
                "prices_7d": {"btcidr": "1"},
            }
        )
    )
    s = make_client().get_summaries()
    assert s.tickers.tickers == () and "stale" in s.tickers.rejected[0].reason
    assert s.prices_24h == {"btc_idr": Decimal(1)}


def test_trades_and_depth(router: respx.MockRouter, make_client: Callable[..., Any]) -> None:
    router.get("/api/trades/btcidr").mock(
        return_value=_json(
            [
                {"date": str(NOW_S), "price": "5", "amount": "1", "tid": "2", "type": "buy"},
                {"date": str(NOW_S - 5), "price": "5", "amount": "1", "tid": "1", "type": "sell"},
            ]
        )
    )
    router.get("/api/depth/btcidr").mock(
        return_value=_json({"buy": [[4, "1"]], "sell": [[5, "1"]]})
    )
    client = make_client()
    assert [t.trade_id for t in client.get_trades(BTC)] == ["1", "2"]
    book = client.get_order_book(BTC)
    assert book.fetched_at == NOW and book.best_ask is not None


def test_stale_single_ticker_rejected(
    router: respx.MockRouter, make_client: Callable[..., Any]
) -> None:
    router.get("/api/ticker/btcidr").mock(
        return_value=_json({"ticker": ticker_entry(server_time=NOW_S - 600)})
    )
    with pytest.raises(DataValidationError, match="stale"):
        make_client().get_ticker(BTC)


# ------------------------------------------------------------ error mapping


def test_429_maps_to_rate_limit_without_retry(
    router: respx.MockRouter, make_client: Callable[..., Any], fake_time: FakeTime
) -> None:
    route = router.get("/api/server_time").mock(return_value=httpx.Response(429))
    with pytest.raises(ExchangeRateLimitError):
        make_client().get_server_time()
    assert route.call_count == 1 and fake_time.sleeps == []


def test_timeout_retried_then_maps_to_timeout_error(
    router: respx.MockRouter, make_client: Callable[..., Any], fake_time: FakeTime
) -> None:
    route = router.get("/api/server_time").mock(side_effect=httpx.ReadTimeout("slow"))
    client = make_client(retry=RetryPolicy(max_attempts=3, backoff_seconds=1.0))
    with pytest.raises(ExchangeTimeoutError, match="timeout"):
        client.get_server_time()
    assert route.call_count == 3
    assert fake_time.sleeps == [1.0, 2.0]  # exponential backoff, no sleep after last attempt


def test_connection_error_maps_to_timeout_error(
    router: respx.MockRouter, make_client: Callable[..., Any]
) -> None:
    router.get("/api/server_time").mock(side_effect=httpx.ConnectError("refused"))
    with pytest.raises(ExchangeTimeoutError, match="connection"):
        make_client(retry=RetryPolicy(max_attempts=1)).get_server_time()


def test_5xx_retried_and_recovers(
    router: respx.MockRouter, make_client: Callable[..., Any]
) -> None:
    route = router.get("/api/server_time").mock(
        side_effect=[httpx.Response(503), _json({"timezone": "UTC", "server_time": NOW_MS})]
    )
    assert make_client().get_server_time() == NOW
    assert route.call_count == 2


def test_persistent_5xx_maps_to_protocol_error(
    router: respx.MockRouter, make_client: Callable[..., Any]
) -> None:
    route = router.get("/api/server_time").mock(return_value=httpx.Response(502))
    with pytest.raises(ExchangeProtocolError, match="502"):
        make_client(retry=RetryPolicy(max_attempts=2)).get_server_time()
    assert route.call_count == 2


@pytest.mark.parametrize("status", [400, 403, 404])
def test_other_4xx_is_protocol_error_without_retry(
    router: respx.MockRouter, make_client: Callable[..., Any], status: int
) -> None:
    route = router.get("/api/server_time").mock(return_value=httpx.Response(status))
    with pytest.raises(ExchangeProtocolError):
        make_client().get_server_time()
    assert route.call_count == 1


def test_redirect_is_not_followed(
    router: respx.MockRouter, make_client: Callable[..., Any]
) -> None:
    route = router.get("/api/server_time").mock(
        return_value=httpx.Response(302, headers={"location": "https://evil.test/"})
    )
    with pytest.raises(ExchangeProtocolError, match="302"):
        make_client().get_server_time()
    assert route.call_count == 1


@pytest.mark.parametrize(
    "body", ["not json", "", "<html>", '{"timezone": NaN}', '{"server_time": Infinity}']
)
def test_undecodable_or_non_finite_json_is_protocol_error(
    router: respx.MockRouter, make_client: Callable[..., Any], body: str
) -> None:
    router.get("/api/server_time").mock(return_value=_raw(body))
    with pytest.raises(ExchangeProtocolError, match="not valid JSON"):
        make_client().get_server_time()


def test_wrong_shape_is_protocol_error(
    router: respx.MockRouter, make_client: Callable[..., Any]
) -> None:
    router.get("/api/server_time").mock(return_value=_json([1, 2, 3]))
    with pytest.raises(ExchangeProtocolError):
        make_client().get_server_time()


def test_error_messages_do_not_leak_url_or_query(
    router: respx.MockRouter, make_client: Callable[..., Any]
) -> None:
    router.get("/tradingview/history_v2").mock(side_effect=httpx.ReadTimeout("t"))
    with pytest.raises(ExchangeTimeoutError) as info:
        make_client(retry=RetryPolicy(max_attempts=1)).get_candles(
            BTC, Timeframe.M15, start=NOW, end=NOW + timedelta(hours=1)
        )
    text = str(info.value)
    assert "exchange.test" not in text and "symbol" not in text and "from=" not in text


# ------------------------------------------------------------ rate limiting & lifecycle


def test_requests_are_throttled_by_configured_limit(
    router: respx.MockRouter, make_client: Callable[..., Any], fake_time: FakeTime
) -> None:
    router.get("/api/server_time").mock(
        return_value=_json({"timezone": "UTC", "server_time": NOW_MS})
    )
    client = make_client(config=_config(public_rate_limit_per_minute=2))
    for _ in range(3):
        client.get_server_time()
    assert fake_time.sleeps == [pytest.approx(60.0)]


def test_each_retry_attempt_consumes_a_rate_limit_slot(
    router: respx.MockRouter, make_client: Callable[..., Any], fake_time: FakeTime
) -> None:
    router.get("/api/server_time").mock(side_effect=httpx.ReadTimeout("t"))
    client = make_client(
        config=_config(public_rate_limit_per_minute=1),
        retry=RetryPolicy(max_attempts=2, backoff_seconds=0),
    )
    with pytest.raises(ExchangeTimeoutError):
        client.get_server_time()
    assert any(s == pytest.approx(60.0) for s in fake_time.sleeps)


def test_owned_http_client_is_closed_but_injected_one_is_not(fake_time: FakeTime) -> None:
    with IndodaxPublicClient(_config(), clock=fake_time, sleeper=fake_time) as owned:
        inner = owned._http
    assert inner.is_closed
    injected = httpx.Client()
    IndodaxPublicClient(_config(), http_client=injected, clock=fake_time, sleeper=fake_time).close()
    assert not injected.is_closed
    injected.close()


def test_retry_policy_validation() -> None:
    with pytest.raises(ValueError):
        RetryPolicy(max_attempts=0)
    with pytest.raises(ValueError):
        RetryPolicy(backoff_seconds=-1)


def test_decoder_never_yields_float() -> None:
    parsed = json.loads('{"a": 0.1}', parse_float=Decimal)
    assert isinstance(parsed["a"], Decimal)
