import hashlib
import hmac
import json
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest
import respx
from conftest import (
    NOW,
    NOW_MS,
    FakeTime,
    account_payload,
    history_entry,
    open_order_entry,
    trade_entry,
)

from aate.config import IndodaxCredentials, PrivateExchangeConfig
from aate.domain import (
    ConfigError,
    DataValidationError,
    ExchangeAuthError,
    ExchangeClockSkewError,
    ExchangeProtocolError,
    ExchangeRateLimitError,
    ExchangeTimeoutError,
    OrderNotFoundError,
    OrderStatus,
    Pair,
    PermissionNotAllowedError,
)
from aate.exchange import PrivateReadSource
from aate.exchange.indodax import ALLOWED_READ_PATHS, IndodaxPrivateReadClient, RetryPolicy

HOST = "https://private.test"
BTC = Pair.parse("btc_idr")
KEY = "TESTKEY-AAAA-BBBB"
SECRET = "testsecret0123456789abcdef"


def _config(**overrides: Any) -> PrivateExchangeConfig:
    data: dict[str, Any] = {
        "base_url": HOST,
        "timeout_seconds": "5",
        "rate_limit_per_minute": 100,
        "recv_window_ms": 5000,
        "max_history_range_days": 7,
        "max_history_limit": 1000,
    }
    data.update(overrides)
    return PrivateExchangeConfig(**data)


def _creds() -> IndodaxCredentials:
    return IndodaxCredentials(_env_file=None, api_key=KEY, api_secret=SECRET)  # type: ignore[call-arg]


class TickingClock:
    """Wall clock that advances one second per call, to prove each attempt is re-signed."""

    def __init__(self) -> None:
        self.t = NOW

    def utcnow(self) -> datetime:
        current = self.t
        self.t += timedelta(seconds=1)
        return current


@pytest.fixture
def router() -> Iterator[respx.MockRouter]:
    with respx.mock(base_url=HOST, assert_all_called=False) as r:
        yield r


@pytest.fixture
def make_client(fake_time: FakeTime) -> Callable[..., IndodaxPrivateReadClient]:
    def factory(**kw: Any) -> IndodaxPrivateReadClient:
        cfg = kw.pop("config", None) or _config()
        kw.setdefault("wall_clock", fake_time)
        return IndodaxPrivateReadClient(cfg, _creds(), clock=fake_time, sleeper=fake_time, **kw)

    return factory


def _json(data: Any, status: int = 200) -> httpx.Response:
    return httpx.Response(
        status,
        content=json.dumps(data, default=float),
        headers={"content-type": "application/json"},
    )


def _query(request: httpx.Request) -> dict[str, str]:
    return dict(parse_qsl(urlsplit(str(request.url)).query))


# ------------------------------------------------------------ construction


def test_client_satisfies_private_protocol(make_client: Callable[..., Any]) -> None:
    source: PrivateReadSource = make_client()
    assert source is not None


def test_credentials_are_required() -> None:
    empty = IndodaxCredentials(_env_file=None)  # type: ignore[call-arg]
    with pytest.raises(ConfigError):
        IndodaxPrivateReadClient(_config(), empty)


def test_repr_and_errors_never_expose_secrets(
    router: respx.MockRouter, make_client: Callable[..., Any]
) -> None:
    client = make_client()
    assert KEY not in repr(client) and SECRET not in repr(client)
    router.get("/api/v2/account").mock(return_value=_json({"code": -1002, "msg": SECRET}, 401))
    with pytest.raises(ExchangeAuthError) as err:
        client.get_account()
    assert KEY not in str(err.value) and SECRET not in str(err.value)


# ------------------------------------------------------------ signing on the wire


def test_request_is_a_signed_get_with_documented_headers(
    router: respx.MockRouter, make_client: Callable[..., Any]
) -> None:
    route = router.get("/api/v2/account").mock(return_value=_json(account_payload()))
    make_client().get_account()
    request = route.calls.last.request
    assert request.method == "GET"
    assert request.headers["X-APIKEY"] == KEY and request.headers["Accept"] == "application/json"
    query = urlsplit(str(request.url)).query
    expected = hmac.new(SECRET.encode(), query.encode(), hashlib.sha256).hexdigest()
    assert request.headers["Sign"] == expected
    assert _query(request) == {"timestamp": str(NOW_MS), "recvWindow": "5000"}
    assert SECRET not in str(request.url) and not request.content


def test_signature_matches_for_query_with_parameters(
    router: respx.MockRouter, make_client: Callable[..., Any]
) -> None:
    route = router.get("/api/v2/openOrders").mock(return_value=_json([]))
    make_client().get_open_orders(BTC)
    request = route.calls.last.request
    query = urlsplit(str(request.url)).query
    assert query.startswith("symbol=btcidr&")
    assert (
        request.headers["Sign"]
        == hmac.new(SECRET.encode(), query.encode(), hashlib.sha256).hexdigest()
    )


def test_each_retry_is_resigned_with_a_fresh_timestamp(
    router: respx.MockRouter, make_client: Callable[..., Any]
) -> None:
    route = router.get("/api/v2/account").mock(
        side_effect=[httpx.Response(500), _json(account_payload())]
    )
    make_client(wall_clock=TickingClock()).get_account()
    first, second = (c.request for c in route.calls)
    assert _query(first)["timestamp"] != _query(second)["timestamp"]
    assert first.headers["Sign"] != second.headers["Sign"]


# ------------------------------------------------------------ read-only guarantee


def test_only_read_endpoints_are_allowed() -> None:
    assert ALLOWED_READ_PATHS == {
        "/api/v2/account",
        "/api/v2/openOrders",
        "/api/v2/order",
        "/api/v2/order/histories",
        "/api/v2/myTrades",
    }


@pytest.mark.parametrize(
    "path",
    [
        "/api/v2/capital/withdraw/apply",
        "/api/v2/fiat/withdraw",
        "/api/v2/order/cancel",
        "/api/v2/capital/deposit/address/list",
        "/tapi",
        "/api/v2/order/",
        "/api/v2/account/../order",
    ],
)
def test_other_paths_are_refused_before_any_request(
    path: str, router: respx.MockRouter, make_client: Callable[..., Any]
) -> None:
    with pytest.raises(PermissionNotAllowedError):
        make_client()._signed_get(path)
    assert router.calls.call_count == 0


def test_no_write_or_withdraw_methods_exist(make_client: Callable[..., Any]) -> None:
    client = make_client()
    public = {n for n in dir(client) if not n.startswith("_")}
    assert public == {
        "close",
        "get_account",
        "get_open_orders",
        "get_order",
        "get_order_history",
        "get_trades",
    }


def test_post_is_never_used(router: respx.MockRouter, make_client: Callable[..., Any]) -> None:
    router.route(method="POST").mock(return_value=httpx.Response(500))
    router.get("/api/v2/account").mock(return_value=_json(account_payload()))
    make_client().get_account()
    assert all(c.request.method == "GET" for c in router.calls)


# ------------------------------------------------------------ happy paths


def test_get_account(router: respx.MockRouter, make_client: Callable[..., Any]) -> None:
    router.get("/api/v2/account").mock(return_value=_json(account_payload()))
    account = make_client().get_account()
    assert account.balance_of("btc") is not None and account.can_trade


def test_open_orders_all_pairs_and_one_pair(
    router: respx.MockRouter, make_client: Callable[..., Any]
) -> None:
    route = router.get("/api/v2/openOrders").mock(return_value=_json([open_order_entry()]))
    client = make_client()
    assert len(client.get_open_orders().orders) == 1
    assert "symbol" not in _query(route.calls.last.request)
    client.get_open_orders(BTC)
    assert _query(route.calls.last.request)["symbol"] == "btcidr"


def test_get_order_by_full_id_sends_numeric_id(
    router: respx.MockRouter, make_client: Callable[..., Any]
) -> None:
    route = router.get("/api/v2/order").mock(
        return_value=_json(open_order_entry(status="FILLED", executedQty="0.02"))
    )
    order = make_client().get_order(BTC, order_id="btcidr-limit-6423")
    query = _query(route.calls.last.request)
    assert (
        query["orderId"] == "6423"
        and query["symbol"] == "btcidr"
        and "origClientOrderId" not in query
    )
    assert order.status is OrderStatus.FILLED


def test_get_order_by_client_id(router: respx.MockRouter, make_client: Callable[..., Any]) -> None:
    route = router.get("/api/v2/order").mock(return_value=_json(open_order_entry()))
    make_client().get_order(BTC, client_order_id="clientx-sj82ks82j")
    query = _query(route.calls.last.request)
    assert query["origClientOrderId"] == "clientx-sj82ks82j" and "orderId" not in query


@pytest.mark.parametrize("kwargs", [{}, {"order_id": "1", "client_order_id": "x"}])
def test_get_order_needs_exactly_one_identifier(
    kwargs: dict[str, str], make_client: Callable[..., Any]
) -> None:
    with pytest.raises(DataValidationError):
        make_client().get_order(BTC, **kwargs)


def test_get_order_rejects_response_for_another_pair(
    router: respx.MockRouter, make_client: Callable[..., Any]
) -> None:
    router.get("/api/v2/order").mock(
        return_value=_json(open_order_entry(symbol="ETHIDR", fullOrderId="ethidr-limit-1"))
    )
    with pytest.raises(DataValidationError, match="pair"):
        make_client().get_order(BTC, order_id="6423")


def test_get_order_non_object_is_protocol_error(
    router: respx.MockRouter, make_client: Callable[..., Any]
) -> None:
    router.get("/api/v2/order").mock(return_value=_json([]))
    with pytest.raises(ExchangeProtocolError):
        make_client().get_order(BTC, order_id="1")


def test_non_idr_pair_is_refused(make_client: Callable[..., Any]) -> None:
    with pytest.raises(DataValidationError, match="IDR"):
        make_client().get_open_orders(Pair.parse("btc_usdt"))


# ------------------------------------------------------------ history window


def test_history_sends_explicit_window_defaulting_to_the_maximum_range(
    router: respx.MockRouter, make_client: Callable[..., Any]
) -> None:
    route = router.get("/api/v2/order/histories").mock(
        return_value=_json({"data": [history_entry()]})
    )
    snap = make_client().get_order_history(BTC)
    query = _query(route.calls.last.request)
    assert query["endTime"] == str(NOW_MS)
    assert query["startTime"] == str(NOW_MS - 7 * 24 * 3600 * 1000)  # not the 24h server default
    assert query["limit"] == "1000" and query["sort"] == "desc"
    assert len(snap.orders) == 1 and snap.truncated is False


def test_trades_by_full_order_id_use_explicit_window(
    router: respx.MockRouter, make_client: Callable[..., Any]
) -> None:
    route = router.get("/api/v2/myTrades").mock(return_value=_json({"data": [trade_entry()]}))
    snap = make_client().get_trades(BTC, order_id="btcidr-limit-6423")
    query = _query(route.calls.last.request)
    assert query["orderId"] == "btcidr-limit-6423" and "startTime" in query and "endTime" in query
    assert snap.fills[0].quantity == Decimal("0.01")


def test_trades_by_client_order_id(
    router: respx.MockRouter, make_client: Callable[..., Any]
) -> None:
    route = router.get("/api/v2/myTrades").mock(return_value=_json({"data": []}))
    make_client().get_trades(BTC, client_order_id="clientx-1")
    assert _query(route.calls.last.request)["clientOrderId"] == "clientx-1"


def test_trades_reject_both_identifiers(make_client: Callable[..., Any]) -> None:
    with pytest.raises(DataValidationError):
        make_client().get_trades(BTC, order_id="a-b-1", client_order_id="x")


def test_history_truncation_is_reported(
    router: respx.MockRouter, make_client: Callable[..., Any]
) -> None:
    rows = [history_entry(orderId=f"btcidr-limit-{i}") for i in range(10)]
    router.get("/api/v2/order/histories").mock(return_value=_json({"data": rows}))
    snap = make_client(config=_config(max_history_limit=10)).get_order_history(BTC)
    assert snap.truncated is True


def test_history_window_validation(make_client: Callable[..., Any]) -> None:
    client = make_client()
    with pytest.raises(DataValidationError, match="exceeds"):
        client.get_order_history(BTC, start=NOW - timedelta(days=8), end=NOW)
    with pytest.raises(DataValidationError, match="before"):
        client.get_order_history(BTC, start=NOW, end=NOW)
    with pytest.raises(DataValidationError, match="timezone"):
        client.get_order_history(BTC, start=datetime(2026, 12, 1), end=NOW)
    with pytest.raises(DataValidationError, match="limit"):
        client.get_order_history(BTC, limit=1001)
    with pytest.raises(DataValidationError, match="limit"):
        client.get_trades(BTC, limit=0)


def test_history_limits_come_from_config(make_client: Callable[..., Any]) -> None:
    client = make_client(config=_config(max_history_range_days=1, max_history_limit=50))
    with pytest.raises(DataValidationError, match="exceeds 1 days"):
        client.get_order_history(BTC, start=NOW - timedelta(days=2), end=NOW)
    with pytest.raises(DataValidationError, match="1..50"):
        client.get_trades(BTC, limit=51)


# ------------------------------------------------------------ error mapping


@pytest.mark.parametrize(
    "status,body,error",
    [
        (429, {"code": -1003, "msg": "x"}, ExchangeRateLimitError),
        (400, {"code": -1003, "msg": "x"}, ExchangeRateLimitError),
        (401, {"code": -1002, "msg": "x"}, ExchangeAuthError),
        (403, {"code": -2015, "msg": "x"}, ExchangeAuthError),
        (400, {"code": -1022, "msg": "x"}, ExchangeAuthError),
        (400, {"code": -2014, "msg": "x"}, ExchangeAuthError),
        (400, {"code": -1021, "msg": "x"}, ExchangeClockSkewError),
        (404, {"code": -2013, "msg": "x"}, OrderNotFoundError),
        (400, {"code": 1112, "msg": "x"}, OrderNotFoundError),
        (400, {"code": -1121, "msg": "x"}, ExchangeProtocolError),
        (404, {"code": -1099, "msg": "x"}, ExchangeProtocolError),
        (400, {"code": -1016, "msg": "market suspended"}, ExchangeProtocolError),
        (418, {}, ExchangeProtocolError),
    ],
)
def test_error_mapping_and_no_retry(
    status: int,
    body: dict[str, Any],
    error: type[Exception],
    router: respx.MockRouter,
    make_client: Callable[..., Any],
    fake_time: FakeTime,
) -> None:
    route = router.get("/api/v2/account").mock(return_value=_json(body, status))
    with pytest.raises(error):
        make_client().get_account()
    assert route.call_count == 1 and fake_time.sleeps == []


def test_server_errors_are_retried_then_raised(
    router: respx.MockRouter, make_client: Callable[..., Any], fake_time: FakeTime
) -> None:
    route = router.get("/api/v2/account").mock(return_value=httpx.Response(503))
    with pytest.raises(ExchangeProtocolError):
        make_client(retry=RetryPolicy(max_attempts=3, backoff_seconds=1)).get_account()
    assert route.call_count == 3 and fake_time.sleeps == [1, 2]


def test_internal_error_code_is_transient(
    router: respx.MockRouter, make_client: Callable[..., Any]
) -> None:
    route = router.get("/api/v2/account").mock(
        side_effect=[_json({"code": -1001, "msg": "x"}, 500), _json(account_payload())]
    )
    assert make_client().get_account().can_trade and route.call_count == 2


def test_timeout_and_connection_failure_are_unknown_outcome(
    router: respx.MockRouter, make_client: Callable[..., Any]
) -> None:
    route = router.get("/api/v2/account").mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(ExchangeTimeoutError):
        make_client().get_account()
    assert route.call_count == 3
    router.get("/api/v2/account").mock(side_effect=httpx.ConnectError("down"))
    with pytest.raises(ExchangeTimeoutError):
        make_client().get_account()


def test_http_200_carrying_an_error_body_is_not_success(
    router: respx.MockRouter, make_client: Callable[..., Any]
) -> None:
    router.get("/api/v2/account").mock(return_value=_json({"code": -1121, "msg": "bad"}))
    with pytest.raises(ExchangeProtocolError):
        make_client().get_account()
    router.get("/api/v2/account").mock(return_value=_json({"code": -1002, "msg": "bad"}))
    with pytest.raises(ExchangeAuthError):
        make_client().get_account()


@pytest.mark.parametrize("text", ["<html>", "", "NaN", "[Infinity]", '{"a": '])
def test_undecodable_or_non_finite_json_is_protocol_error(
    text: str, router: respx.MockRouter, make_client: Callable[..., Any]
) -> None:
    router.get("/api/v2/account").mock(return_value=httpx.Response(200, content=text))
    with pytest.raises(ExchangeProtocolError):
        make_client().get_account()


def test_redirect_is_not_followed(
    router: respx.MockRouter, make_client: Callable[..., Any]
) -> None:
    router.get("/api/v2/account").mock(
        return_value=httpx.Response(302, headers={"location": "https://evil.test/"})
    )
    with pytest.raises(ExchangeProtocolError):
        make_client().get_account()


def test_float_literals_decode_exactly(
    router: respx.MockRouter, make_client: Callable[..., Any]
) -> None:
    text = (
        '[{"symbol":"BTCIDR","fullOrderId":"btcidr-limit-1","clientOrderId":"c","side":"BUY",'
        f'"price":117000000,"origQty":0.1,"executedQty":0.05,"status":"PARTIALLY_FILLED",'
        f'"type":"LIMIT","time":{NOW_MS}}}]'
    )
    router.get("/api/v2/openOrders").mock(return_value=httpx.Response(200, content=text))
    order = make_client().get_open_orders().orders[0]
    assert order.quantity == Decimal("0.1") and order.filled_quantity == Decimal("0.05")


# ------------------------------------------------------------ rate limiting


def test_rate_limit_comes_from_config_and_blocks_instead_of_exceeding(
    router: respx.MockRouter, make_client: Callable[..., Any], fake_time: FakeTime
) -> None:
    router.get("/api/v2/openOrders").mock(return_value=_json([]))
    client = make_client(config=_config(rate_limit_per_minute=2))
    for _ in range(3):
        client.get_open_orders()
    assert fake_time.sleeps and fake_time.sleeps[0] > 0


def test_http_429_is_never_retried(
    router: respx.MockRouter, make_client: Callable[..., Any]
) -> None:
    route = router.get("/api/v2/account").mock(return_value=httpx.Response(429))
    with pytest.raises(ExchangeRateLimitError):
        make_client().get_account()
    assert route.call_count == 1
