import hashlib
import hmac
from collections.abc import Callable, Iterator
from decimal import Decimal as D
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest
import respx
from conftest import FakeTime

from aate.config import IndodaxCredentials, PrivateExchangeConfig
from aate.domain import (
    ExchangeProtocolError,
    ExchangeTimeoutError,
    OrderNotFoundError,
    OrderRejectedError,
    Pair,
    PermissionNotAllowedError,
    Side,
)
from aate.exchange import OrderGateway
from aate.exchange.indodax.trade import IndodaxTradeClient

HOST = "https://private.test"
BTC = Pair.parse("btc_idr")
KEY, SECRET = "TESTKEY-AAAA-BBBB", "testsecret0123456789abcdef"
CID = "aate-0123456789abcdef0123456789abcde"  # 36 characters


def _config() -> PrivateExchangeConfig:
    return PrivateExchangeConfig.model_validate(
        {
            "base_url": HOST,
            "timeout_seconds": "5",
            "rate_limit_per_minute": 100,
            "recv_window_ms": 5000,
            "max_history_range_days": 7,
            "max_history_limit": 100,
        }
    )


@pytest.fixture
def router() -> Iterator[respx.MockRouter]:
    with respx.mock(base_url=HOST, assert_all_called=False) as r:
        yield r


@pytest.fixture
def make_client(fake_time: FakeTime) -> Callable[..., IndodaxTradeClient]:
    def factory(enabled: bool = True) -> IndodaxTradeClient:
        creds = IndodaxCredentials(_env_file=None, api_key=KEY, api_secret=SECRET)  # type: ignore[call-arg]
        return IndodaxTradeClient(
            _config(),
            creds,
            live_orders_enabled=enabled,
            clock=fake_time,
            sleeper=fake_time,
            wall_clock=fake_time,
        )

    return factory


def _ack(**over: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "symbol": "BTCIDR",
        "orderId": 6423,
        "clientOrderId": CID,
        "side": "BUY",
        "type": "LIMIT",
        "price": "1000",
        "origQty": "2",
        "executedQty": "0",
        "fullOrderId": "btcidr-limit-6423",
    }
    body.update(over)
    return body


def _submit(client: IndodaxTradeClient) -> Any:
    return client.submit_limit(
        pair=BTC, side=Side.BUY, price=D("1000"), quantity=D("2"), client_order_id=CID
    )


def test_submit_sends_signed_form_body_and_parses_ack(
    router: respx.MockRouter, make_client: Callable[..., IndodaxTradeClient]
) -> None:
    route = router.post("/api/v2/order").respond(200, json=_ack())
    client: OrderGateway = make_client()
    ack = _submit(client)  # type: ignore[arg-type]
    request = route.calls.last.request
    body = request.content.decode()
    fields = dict(parse_qsl(body))
    assert (fields["symbol"], fields["side"], fields["type"]) == ("BTCIDR", "BUY", "LIMIT")
    assert (fields["price"], fields["quantity"], fields["newClientOrderId"]) == ("1000", "2", CID)
    assert request.headers["X-APIKEY"] == KEY
    assert (
        request.headers["Sign"]
        == hmac.new(SECRET.encode(), body.encode(), hashlib.sha256).hexdigest()
    )
    assert ack.exchange_order_id == "btcidr-limit-6423"


def test_disabled_client_sends_nothing(
    router: respx.MockRouter, make_client: Callable[..., IndodaxTradeClient]
) -> None:
    with pytest.raises(PermissionNotAllowedError):
        _submit(make_client(enabled=False))
    assert not router.calls


def test_timeout_is_an_unknown_outcome(
    router: respx.MockRouter, make_client: Callable[..., IndodaxTradeClient]
) -> None:
    router.post("/api/v2/order").mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(ExchangeTimeoutError):
        _submit(make_client())
    assert len(router.calls) == 1  # never retried


def test_only_documented_refusals_are_rejections(
    router: respx.MockRouter, make_client: Callable[..., IndodaxTradeClient]
) -> None:
    route = router.post("/api/v2/order")
    route.respond(400, json={"code": -1130, "msg": "precision"})
    with pytest.raises(OrderRejectedError):
        _submit(make_client())
    route.respond(400, json={"code": -2010, "msg": "duplicate client order id"})
    with pytest.raises(ExchangeProtocolError):  # may be our own earlier order: not a rejection
        _submit(make_client())


def test_mismatching_ack_is_unknown_not_accepted(
    router: respx.MockRouter, make_client: Callable[..., IndodaxTradeClient]
) -> None:
    router.post("/api/v2/order").respond(200, json=_ack(origQty="3"))
    with pytest.raises(ExchangeProtocolError):
        _submit(make_client())


def test_cancel_uses_delete_with_client_id(
    router: respx.MockRouter, make_client: Callable[..., IndodaxTradeClient]
) -> None:
    route = router.delete("/api/v2/order").respond(
        200,
        json={
            "symbol": "BTCIDR",
            "orderId": 1,
            "origClientOrderId": CID,
            "executedQty": "0",
            "fullOrderId": "btcidr-limit-6423",
        },
    )
    ack = make_client().cancel_order(pair=BTC, client_order_id=CID)
    query = dict(parse_qsl(urlsplit(str(route.calls.last.request.url)).query))
    assert query["origClientOrderId"] == CID and ack.exchange_order_id == "btcidr-limit-6423"
    router.delete("/api/v2/order").respond(404, json={"code": -2013, "msg": "x"})
    with pytest.raises(OrderNotFoundError):
        make_client().cancel_order(pair=BTC, client_order_id=CID)
