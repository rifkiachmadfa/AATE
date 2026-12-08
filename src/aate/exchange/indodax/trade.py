"""Indodax order submission client, Trade API v2 (M3e).

Official docs (indodax-official-api-docs, INDODAX-TradeAPI-2-Private.md):
- ``POST /api/v2/order``: form-encoded body, signed with HMAC-SHA256 over the exact body.
- ``DELETE /api/v2/order``: ``origClientOrderId`` identifies the order.
- Client order id: alphanumeric plus ``_`` and ``-``, at most 36 characters.
- STOP_LIMIT is not available: protective stops cannot rest on the exchange (Position Manager).

Safety properties:
- Two gates before any request: ``live_orders_enabled`` (config master switch, default off) and a
  fixed allowlist of (method, path); nothing else, in particular nothing that moves funds.
- NO retries. A timeout, a 5xx, an unparseable or inconsistent answer is an UNKNOWN outcome and is
  raised as an error the Execution Manager turns into UNKNOWN + reconciliation.
- Only documented definitive refusals raise ``OrderRejectedError``. ``-2010`` also covers a
  duplicate client order id (the first attempt may exist), so it is NOT treated as a rejection.
- An acknowledgement is checked against the request (symbol, client id, side, type, price,
  quantity); any difference is an unknown outcome.
- The secret never leaves this object and is never logged; messages carry only method, path, codes.
"""

from decimal import Decimal
from types import TracebackType
from typing import Any

import httpx

from aate.config.credentials import IndodaxCredentials
from aate.config.models import PrivateExchangeConfig
from aate.domain.enums import OrderType, Side
from aate.domain.errors import (
    ConfigError,
    DataValidationError,
    ExchangeAuthError,
    ExchangeClockSkewError,
    ExchangeProtocolError,
    ExchangeRateLimitError,
    ExchangeTimeoutError,
    OrderNotFoundError,
    OrderRejectedError,
    PermissionNotAllowedError,
)
from aate.domain.market import Pair
from aate.exchange.indodax.private import _error_code, _reject_constant
from aate.exchange.indodax.signing import build_query, sign
from aate.exchange.order_gateway import CancelAck, SubmitAck
from aate.exchange.rate_limiter import SlidingWindowRateLimiter
from aate.exchange.timing import (
    MonotonicClock,
    Sleeper,
    SystemSleeper,
    SystemWallClock,
    WallClock,
)
from aate.execution.orders import CLIENT_ORDER_ID_RE
from aate.logging import get_logger

_log = get_logger("exchange.indodax.trade")

ALLOWED_TRADE_ENDPOINTS: frozenset[tuple[str, str]] = frozenset(
    {("POST", "/api/v2/order"), ("DELETE", "/api/v2/order")}
)

_AUTH_CODES = frozenset({-1002, -1022, -2014, -2015})
_NOT_FOUND_CODES = frozenset({-2013, 1112})
# Documented request-validation failures: the order was not accepted.
_REJECT_CODES = frozenset({-1102, 1109, -1111, -1121, -1130, -1016})


def _plain(value: Decimal) -> str:
    """Decimal as a plain string without exponent (signing allows only [A-Za-z0-9_.-])."""
    text = format(value.normalize(), "f")
    return text if text != "-0" else "0"


def _dec(value: Any, field: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, str | int | Decimal):
        raise ExchangeProtocolError(f"order response: {field} is missing or malformed")
    try:
        result = Decimal(value)
    except ArithmeticError as exc:
        raise ExchangeProtocolError(f"order response: {field} is not a number") from exc
    if not result.is_finite():
        raise ExchangeProtocolError(f"order response: {field} is not finite")
    return result


class IndodaxTradeClient:
    """Implements ``OrderGateway``. Needs a TAPI v2 key with Spot Trading permission."""

    def __init__(
        self,
        config: PrivateExchangeConfig,
        credentials: IndodaxCredentials,
        *,
        live_orders_enabled: bool,
        http_client: httpx.Client | None = None,
        clock: MonotonicClock | None = None,
        sleeper: Sleeper | None = None,
        wall_clock: WallClock | None = None,
    ) -> None:
        if credentials.api_key is None or credentials.api_secret is None:
            raise ConfigError("trade client requires AATE_INDODAX_API_KEY and API_SECRET")
        self._enabled = live_orders_enabled
        self._key = credentials.api_key.get_secret_value()
        self._secret = credentials.api_secret.get_secret_value()
        self._base = str(config.base_url).rstrip("/")
        self._recv_window_ms = config.recv_window_ms
        self._wall: WallClock = wall_clock if wall_clock is not None else SystemWallClock()
        sleeper_ = sleeper if sleeper is not None else SystemSleeper()
        self._limiter = SlidingWindowRateLimiter.per_minute(
            config.rate_limit_per_minute, clock=clock, sleeper=sleeper_
        )
        self._owns_http = http_client is None
        self._http = (
            http_client
            if http_client is not None
            else httpx.Client(timeout=float(config.timeout_seconds), follow_redirects=False)
        )

    def __repr__(self) -> str:
        return f"IndodaxTradeClient(base={self._base!r}, enabled={self._enabled})"

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def __enter__(self) -> "IndodaxTradeClient":
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    # ------------------------------------------------------------ transport

    def _send(self, method: str, path: str, params: list[tuple[str, str]]) -> Any:
        if not self._enabled:
            raise PermissionNotAllowedError("live order sending is disabled (live_orders_enabled)")
        if (method, path) not in ALLOWED_TRADE_ENDPOINTS:
            raise PermissionNotAllowedError(f"{method} {path} is not an allowed trade endpoint")
        self._limiter.acquire()
        query = build_query(
            params,
            timestamp_ms=int(self._wall.utcnow().timestamp() * 1000),
            recv_window_ms=self._recv_window_ms,
        )
        headers = {
            "Accept": "application/json",
            "X-APIKEY": self._key,
            "Sign": sign(self._secret, query),
        }
        try:
            if method == "POST":
                headers["Content-Type"] = "application/x-www-form-urlencoded"
                response = self._http.post(f"{self._base}{path}", content=query, headers=headers)
            else:
                response = self._http.delete(f"{self._base}{path}?{query}", headers=headers)
        except httpx.HTTPError as exc:
            raise ExchangeTimeoutError(
                f"{method} {path}: no response ({type(exc).__name__}); outcome unknown"
            ) from exc
        return self._interpret(method, path, response)

    @staticmethod
    def _interpret(method: str, path: str, response: httpx.Response) -> Any:
        status = response.status_code
        try:
            body: Any = response.json(parse_float=Decimal, parse_constant=_reject_constant)
        except ValueError:
            body = None
        code = _error_code(body)
        where = f"{method} {path}"
        if status == 429 or code == -1003:
            raise ExchangeRateLimitError(f"{where}: rate limited (HTTP {status})")
        if code == -1021:
            raise ExchangeClockSkewError(f"{where}: timestamp outside recvWindow; check clock")
        if status in (401, 403) or code in _AUTH_CODES:
            raise ExchangeAuthError(f"{where}: credentials rejected (HTTP {status}, code {code})")
        if code in _NOT_FOUND_CODES:
            raise OrderNotFoundError(f"{where}: order not found or not yet available")
        if status == 400 and code in _REJECT_CODES:
            raise OrderRejectedError(f"{where}: rejected by exchange (code {code})")
        if 500 <= status < 600:
            raise ExchangeTimeoutError(f"{where}: HTTP {status}; outcome unknown")
        if code == -2010:
            raise ExchangeProtocolError(
                f"{where}: refused (-2010: balance, rules or duplicate client order id); "
                "outcome must be reconciled"
            )
        if status != 200 or code is not None or not isinstance(body, dict):
            raise ExchangeProtocolError(f"{where}: unexpected HTTP {status}, code {code}")
        return body

    # ------------------------------------------------------------ OrderGateway

    @staticmethod
    def _symbol(pair: Pair) -> str:
        if not pair.is_idr:
            raise DataValidationError(f"{pair}: only IDR pairs are supported")
        return f"{pair.base}{pair.quote}".upper()

    def submit_limit(
        self,
        *,
        pair: Pair,
        side: Side,
        price: Decimal,
        quantity: Decimal,
        client_order_id: str,
    ) -> SubmitAck:
        if not CLIENT_ORDER_ID_RE.fullmatch(client_order_id):
            raise DataValidationError("client order id violates the exchange format")
        if price <= 0 or quantity <= 0:
            raise DataValidationError("price and quantity must be positive")
        symbol = self._symbol(pair)
        body = self._send(
            "POST",
            "/api/v2/order",
            [
                ("symbol", symbol),
                ("side", side.value.upper()),
                ("type", "LIMIT"),
                ("price", _plain(price)),
                ("quantity", _plain(quantity)),
                ("newClientOrderId", client_order_id),
                ("timeInForce", "GTC"),
            ],
        )
        return self._parse_ack(body, symbol, pair, side, price, quantity, client_order_id)

    @staticmethod
    def _parse_ack(
        body: dict[str, Any],
        symbol: str,
        pair: Pair,
        side: Side,
        price: Decimal,
        quantity: Decimal,
        client_order_id: str,
    ) -> SubmitAck:
        # Any mismatch is an unknown outcome (the order may exist), never a rejection.
        full_id = body.get("fullOrderId")
        if not isinstance(full_id, str) or not full_id:
            raise ExchangeProtocolError("order response: fullOrderId missing")
        if (
            str(body.get("symbol", "")).upper() != symbol
            or body.get("clientOrderId") != client_order_id
            or str(body.get("side", "")).upper() != side.value.upper()
            or str(body.get("type", "")).upper() != "LIMIT"
            or _dec(body.get("price"), "price") != price
            or _dec(body.get("origQty"), "origQty") != quantity
        ):
            raise ExchangeProtocolError("order response does not match the request")
        return SubmitAck(
            exchange_order_id=full_id,
            client_order_id=client_order_id,
            pair=pair,
            side=side,
            order_type=OrderType.LIMIT,
            price=price,
            quantity=quantity,
            executed_quantity=_dec(body.get("executedQty"), "executedQty"),
        )

    def cancel_order(self, *, pair: Pair, client_order_id: str) -> CancelAck:
        if not CLIENT_ORDER_ID_RE.fullmatch(client_order_id):
            raise DataValidationError("client order id violates the exchange format")
        symbol = self._symbol(pair)
        body = self._send(
            "DELETE",
            "/api/v2/order",
            [("symbol", symbol), ("origClientOrderId", client_order_id)],
        )
        full_id = body.get("fullOrderId")
        if not isinstance(full_id, str) or not full_id:
            raise ExchangeProtocolError("cancel response: fullOrderId missing")
        if str(body.get("symbol", "")).upper() != symbol:
            raise ExchangeProtocolError("cancel response: symbol does not match")
        cid = body.get("origClientOrderId")
        return CancelAck(
            exchange_order_id=full_id,
            client_order_id=cid if isinstance(cid, str) else None,
            executed_quantity=_dec(body.get("executedQty"), "executedQty"),
        )
