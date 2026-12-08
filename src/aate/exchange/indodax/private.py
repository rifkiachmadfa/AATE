"""Indodax private REST client, Trade API v2, READ-ONLY (synchronous, ADR-007/ADR-008).

Implements ``PrivateReadSource``. Safety properties:
- Read-only by construction: the transport only issues GET and only to an allowlist of read
  endpoints. Any other path (order creation, cancellation, withdrawal, ...) raises
  ``PermissionNotAllowedError`` before a request is built. There is no code path that places or
  cancels an order or moves funds.
- Requests are signed with HMAC-SHA256 over the exact query string; the secret never leaves this
  object. Headers, signatures and key material are never logged; messages carry only the path
  and the exchange error code.
- Every request passes the configurable sliding-window rate limiter. Only idempotent GET is
  retried (bounded); each attempt is re-signed with a fresh timestamp. HTTP 429 is never retried.
- Error mapping: 429/-1003 -> ExchangeRateLimitError; 401/403 and -1002/-1022/-2014/-2015 ->
  ExchangeAuthError; -1021 -> ExchangeClockSkewError; -2013/1112 -> OrderNotFoundError (unknown
  outcome, NOT proof of absence); timeout/connection -> ExchangeTimeoutError; everything else ->
  ExchangeProtocolError.
- History queries always send an explicit time window; the exchange default is only the last
  24 hours, which would silently hide older fills.
"""

import json
from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from types import TracebackType
from typing import Any

import httpx

from aate.config.credentials import IndodaxCredentials
from aate.config.models import PrivateExchangeConfig
from aate.domain.account import AccountInfo
from aate.domain.errors import (
    ConfigError,
    DataValidationError,
    ExchangeAuthError,
    ExchangeClockSkewError,
    ExchangeProtocolError,
    ExchangeRateLimitError,
    ExchangeTimeoutError,
    OrderNotFoundError,
    PermissionNotAllowedError,
)
from aate.domain.market import Pair
from aate.domain.orders import FillsSnapshot, Order, OrdersSnapshot
from aate.exchange.indodax import parsing_private as parsing
from aate.exchange.indodax.public import RetryPolicy
from aate.exchange.indodax.signing import build_query, sign
from aate.exchange.rate_limiter import SlidingWindowRateLimiter
from aate.exchange.timing import (
    MonotonicClock,
    Sleeper,
    SystemSleeper,
    SystemWallClock,
    WallClock,
)
from aate.logging import get_logger

_log = get_logger("exchange.indodax.private")

# The complete set of endpoints this client may ever call. All are GET and read-only.
ALLOWED_READ_PATHS: frozenset[str] = frozenset(
    {
        "/api/v2/account",
        "/api/v2/openOrders",
        "/api/v2/order",
        "/api/v2/order/histories",
        "/api/v2/myTrades",
    }
)

_AUTH_CODES = frozenset({-1002, -1022, -2014, -2015})
_NOT_FOUND_CODES = frozenset({-2013, 1112})
_RATE_LIMIT_CODES = frozenset({-1003})
_CLOCK_CODES = frozenset({-1021})
_TRANSIENT_CODES = frozenset({-1001})


def _reject_constant(name: str) -> Any:
    raise ValueError(f"non-finite JSON constant {name}")


def _error_code(body: Any) -> int | None:
    """The exchange error code if ``body`` looks like an error object, else None."""
    if isinstance(body, dict) and "code" in body and "msg" in body:
        code = body["code"]
        if isinstance(code, int) and not isinstance(code, bool):
            return code
        if isinstance(code, Decimal) and code == code.to_integral_value():
            return int(code)
    return None


class IndodaxPrivateReadClient:
    def __init__(
        self,
        config: PrivateExchangeConfig,
        credentials: IndodaxCredentials,
        *,
        http_client: httpx.Client | None = None,
        retry: RetryPolicy | None = None,
        clock: MonotonicClock | None = None,
        sleeper: Sleeper | None = None,
        wall_clock: WallClock | None = None,
    ) -> None:
        if credentials.api_key is None or credentials.api_secret is None:
            raise ConfigError("private client requires AATE_INDODAX_API_KEY and API_SECRET")
        self._key = credentials.api_key.get_secret_value()
        self._secret = credentials.api_secret.get_secret_value()
        self._base = str(config.base_url).rstrip("/")
        self._recv_window_ms = config.recv_window_ms
        self._max_range = timedelta(days=config.max_history_range_days)
        self._max_limit = config.max_history_limit
        self._retry = retry if retry is not None else RetryPolicy()
        self._sleeper: Sleeper = sleeper if sleeper is not None else SystemSleeper()
        self._wall: WallClock = wall_clock if wall_clock is not None else SystemWallClock()
        self._limiter = SlidingWindowRateLimiter.per_minute(
            config.rate_limit_per_minute, clock=clock, sleeper=self._sleeper
        )
        self._owns_http = http_client is None
        self._http = (
            http_client
            if http_client is not None
            else httpx.Client(timeout=float(config.timeout_seconds), follow_redirects=False)
        )

    def __repr__(self) -> str:  # never expose key material through repr/tracebacks
        return f"IndodaxPrivateReadClient(base={self._base!r})"

    # ------------------------------------------------------------ lifecycle

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def __enter__(self) -> "IndodaxPrivateReadClient":
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    # ------------------------------------------------------------ transport

    def _signed_get(self, path: str, params: Sequence[tuple[str, str]] = ()) -> Any:
        if path not in ALLOWED_READ_PATHS:
            raise PermissionNotAllowedError(
                f"endpoint {path} is not allowed for a read-only client"
            )
        last_error: Exception | None = None
        for attempt in range(1, self._retry.max_attempts + 1):
            self._limiter.acquire()
            last_error = None
            # Re-sign every attempt: the timestamp must be fresh or recvWindow rejects it.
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
                response = self._http.get(f"{self._base}{path}?{query}", headers=headers)
            except httpx.TimeoutException as exc:
                last_error = ExchangeTimeoutError(f"GET {path}: timeout ({type(exc).__name__})")
            except httpx.TransportError as exc:
                last_error = ExchangeTimeoutError(
                    f"GET {path}: connection failure ({type(exc).__name__})"
                )
            else:
                outcome = self._interpret(path, response)
                if not isinstance(outcome, _Retry):
                    return outcome
                last_error = outcome.error
            if attempt < self._retry.max_attempts:
                _log.warning(
                    "retrying GET %s (attempt %d/%d)", path, attempt, self._retry.max_attempts
                )
                self._sleeper.sleep(self._retry.backoff_seconds * (2 ** (attempt - 1)))
        assert last_error is not None
        raise last_error

    def _interpret(self, path: str, response: httpx.Response) -> Any:
        """Decoded body on success, ``_Retry`` for a transient failure, or raise a mapped error."""
        status = response.status_code
        body: Any = None
        decode_failed = False
        try:
            body = json.loads(response.text, parse_float=Decimal, parse_constant=_reject_constant)
        except ValueError:
            decode_failed = True
        code = _error_code(body)

        if status == 429 or code in _RATE_LIMIT_CODES:
            raise ExchangeRateLimitError(f"GET {path}: rate limited (HTTP {status})")
        if code in _CLOCK_CODES:
            raise ExchangeClockSkewError(f"GET {path}: timestamp outside recvWindow; check clock")
        if status in (401, 403) or code in _AUTH_CODES:
            raise ExchangeAuthError(
                f"GET {path}: credentials rejected (HTTP {status}, code {code})"
            )
        if code in _NOT_FOUND_CODES:
            raise OrderNotFoundError(f"GET {path}: order not found or not yet available")
        if 500 <= status < 600 or code in _TRANSIENT_CODES:
            return _Retry(ExchangeProtocolError(f"GET {path}: HTTP {status}, code {code}"))
        if status != 200 or code is not None:
            raise ExchangeProtocolError(f"GET {path}: unexpected HTTP {status}, code {code}")
        if decode_failed:
            raise ExchangeProtocolError(f"GET {path}: response is not valid JSON")
        return body

    # ------------------------------------------------------------ helpers

    @staticmethod
    def _symbol(pair: Pair) -> str:
        if not pair.is_idr:
            raise DataValidationError(f"{pair}: only IDR pairs are supported")
        return f"{pair.base}{pair.quote}"

    def _window(
        self, start: datetime | None, end: datetime | None, limit: int | None
    ) -> tuple[list[tuple[str, str]], int]:
        for name, value in (("start", start), ("end", end)):
            if value is not None and (value.tzinfo is None or value.utcoffset() is None):
                raise DataValidationError(f"history: {name} must be timezone-aware")
        now = self._wall.utcnow()
        end_ = end if end is not None else now
        start_ = start if start is not None else end_ - self._max_range
        if start_ >= end_:
            raise DataValidationError("history: start must be before end")
        if end_ - start_ > self._max_range:
            raise DataValidationError(f"history: window exceeds {self._max_range.days} days")
        limit_ = limit if limit is not None else self._max_limit
        if not (0 < limit_ <= self._max_limit):
            raise DataValidationError(f"history: limit must be within 1..{self._max_limit}")
        params = [
            ("startTime", str(int(start_.timestamp() * 1000))),
            ("endTime", str(int(end_.timestamp() * 1000))),
            ("limit", str(limit_)),
            ("sort", "desc"),
        ]
        return params, limit_

    # ------------------------------------------------------------ PrivateReadSource

    def get_account(self) -> AccountInfo:
        return parsing.parse_account(self._signed_get("/api/v2/account"))

    def get_open_orders(self, pair: Pair | None = None) -> OrdersSnapshot:
        params = [] if pair is None else [("symbol", self._symbol(pair))]
        return parsing.parse_open_orders(self._signed_get("/api/v2/openOrders", params))

    def get_order(
        self, pair: Pair, *, order_id: str | None = None, client_order_id: str | None = None
    ) -> Order:
        if (order_id is None) == (client_order_id is None):
            raise DataValidationError("get_order: provide exactly one of order_id, client_order_id")
        params = [("symbol", self._symbol(pair))]
        if order_id is not None:
            params.append(("orderId", parsing.numeric_order_id(pair, order_id)))
        else:
            assert client_order_id is not None
            params.append(("origClientOrderId", client_order_id))
        data = self._signed_get("/api/v2/order", params)
        order = parsing.parse_order(parsing.expect_object(data, "order"), ctx="order")
        if order.pair != pair:
            raise DataValidationError(f"order: returned pair {order.pair} is not {pair}")
        return order

    def get_order_history(
        self,
        pair: Pair,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int | None = None,
    ) -> OrdersSnapshot:
        window, limit_ = self._window(start, end, limit)
        params = [("symbol", self._symbol(pair)), *window]
        data = self._signed_get("/api/v2/order/histories", params)
        return parsing.parse_order_history(data, limit=limit_)

    def get_trades(
        self,
        pair: Pair,
        *,
        order_id: str | None = None,
        client_order_id: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int | None = None,
    ) -> FillsSnapshot:
        if order_id is not None and client_order_id is not None:
            raise DataValidationError(
                "get_trades: provide at most one of order_id, client_order_id"
            )
        window, limit_ = self._window(start, end, limit)
        params = [("symbol", self._symbol(pair)), *window]
        # myTrades takes the FULL order id ('btcidr-limit-6423'), unlike /api/v2/order.
        if order_id is not None:
            params.append(("orderId", order_id))
        if client_order_id is not None:
            params.append(("clientOrderId", client_order_id))
        data = self._signed_get("/api/v2/myTrades", params)
        return parsing.parse_trades(data, limit=limit_)


class _Retry:
    """Marker for a transient failure that may be retried (GET only)."""

    def __init__(self, error: Exception) -> None:
        self.error = error
