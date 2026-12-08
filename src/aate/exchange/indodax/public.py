"""Indodax public REST client (synchronous, ADR-007). Implements ``MarketDataSource``.

Safety properties:
- Every request first passes the configurable sliding-window rate limiter.
- Only GET is used. GET is idempotent, so a bounded retry is allowed for timeouts, connection
  errors and 5xx. HTTP 429 is NOT retried: it raises ``ExchangeRateLimitError`` immediately.
- Error mapping: 429 -> ExchangeRateLimitError; timeout/connection -> ExchangeTimeoutError;
  other non-200, redirects, undecodable JSON, wrong shape -> ExchangeProtocolError.
- Redirects are never followed. Exception messages contain only the endpoint path.
- JSON is decoded with ``parse_float=Decimal`` and NaN/Infinity rejected, so no float is used.
"""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from types import TracebackType
from typing import Any

import httpx

from aate.config.models import ExchangeConfig
from aate.domain.errors import (
    DataValidationError,
    ExchangeProtocolError,
    ExchangeRateLimitError,
    ExchangeTimeoutError,
)
from aate.domain.market import Pair
from aate.domain.marketdata import (
    Candle,
    OrderBook,
    PairInfo,
    PairsSnapshot,
    PublicTrade,
    Rejection,
    Summaries,
    Ticker,
    TickersSnapshot,
    Timeframe,
)
from aate.exchange.indodax import parsing
from aate.exchange.rate_limiter import SlidingWindowRateLimiter
from aate.exchange.timing import (
    MonotonicClock,
    Sleeper,
    SystemSleeper,
    SystemWallClock,
    WallClock,
)
from aate.exchange.validation import validate_quote_fresh
from aate.logging import get_logger

_log = get_logger("exchange.indodax.public")


@dataclass(frozen=True)
class RetryPolicy:
    """Bounded retry for idempotent GETs. ``max_attempts`` counts the first try."""

    max_attempts: int = 3
    backoff_seconds: float = 0.5

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        if self.backoff_seconds < 0:
            raise ValueError("backoff_seconds must be >= 0")


def _reject_constant(name: str) -> Any:
    raise ValueError(f"non-finite JSON constant {name}")


class IndodaxPublicClient:
    def __init__(
        self,
        config: ExchangeConfig,
        *,
        http_client: httpx.Client | None = None,
        retry: RetryPolicy | None = None,
        clock: MonotonicClock | None = None,
        sleeper: Sleeper | None = None,
        wall_clock: WallClock | None = None,
    ) -> None:
        self._base = str(config.base_url).rstrip("/")
        self._max_quote_age = timedelta(seconds=float(config.max_quote_age_seconds))
        self._retry = retry if retry is not None else RetryPolicy()
        self._sleeper: Sleeper = sleeper if sleeper is not None else SystemSleeper()
        self._wall: WallClock = wall_clock if wall_clock is not None else SystemWallClock()
        self._limiter = SlidingWindowRateLimiter.per_minute(
            config.public_rate_limit_per_minute, clock=clock, sleeper=self._sleeper
        )
        self._owns_http = http_client is None
        self._http = (
            http_client
            if http_client is not None
            else httpx.Client(timeout=float(config.timeout_seconds), follow_redirects=False)
        )
        self._pair_ids: dict[Pair, PairInfo] = {}

    # ------------------------------------------------------------ lifecycle

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def __enter__(self) -> "IndodaxPublicClient":
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    # ------------------------------------------------------------ transport

    def _get_json(self, path: str, params: dict[str, str] | None = None) -> Any:
        url = f"{self._base}{path}"
        last_error: Exception | None = None
        for attempt in range(1, self._retry.max_attempts + 1):
            self._limiter.acquire()
            last_error = None
            try:
                response = self._http.get(url, params=params)
            except httpx.TimeoutException as exc:
                last_error = ExchangeTimeoutError(f"GET {path}: timeout ({type(exc).__name__})")
            except httpx.TransportError as exc:
                last_error = ExchangeTimeoutError(
                    f"GET {path}: connection failure ({type(exc).__name__})"
                )
            else:
                status = response.status_code
                if status == 429:
                    raise ExchangeRateLimitError(f"GET {path}: HTTP 429 rate limited")
                if 500 <= status < 600:
                    last_error = ExchangeProtocolError(f"GET {path}: HTTP {status}")
                elif status != 200:
                    raise ExchangeProtocolError(f"GET {path}: unexpected HTTP {status}")
                else:
                    return self._decode(path, response)
            if attempt < self._retry.max_attempts:
                _log.warning(
                    "retrying GET %s (attempt %d/%d)", path, attempt, self._retry.max_attempts
                )
                self._sleeper.sleep(self._retry.backoff_seconds * (2 ** (attempt - 1)))
        assert last_error is not None
        raise last_error

    @staticmethod
    def _decode(path: str, response: httpx.Response) -> Any:
        try:
            return json.loads(response.text, parse_float=Decimal, parse_constant=_reject_constant)
        except ValueError as exc:  # JSONDecodeError is a ValueError
            raise ExchangeProtocolError(f"GET {path}: response is not valid JSON") from exc

    # ------------------------------------------------------------ pair ids

    def _ids(self, pair: Pair) -> tuple[str, str]:
        """(id used by ticker/trades/depth, symbol used by history).

        Uses identifiers learned from /api/pairs when available, otherwise derives them as
        documented ('btcidr' / 'BTCIDR'). IDR pairs only.
        """
        if not pair.is_idr:
            raise DataValidationError(f"{pair}: only IDR pairs are supported")
        known = self._pair_ids.get(pair)
        if known is not None:
            return known.exchange_id, known.symbol
        compact = f"{pair.base}{pair.quote}"
        return compact, compact.upper()

    # ------------------------------------------------------------ MarketDataSource

    def get_server_time(self) -> datetime:
        return parsing.parse_server_time(self._get_json("/api/server_time"))

    def _fetch_increments(self) -> dict[Pair, Decimal]:
        increments, rejected = parsing.parse_price_increments(
            self._get_json("/api/price_increments")
        )
        self._warn_rejected("price_increments", rejected)
        return increments

    def get_price_increments(self) -> dict[Pair, Decimal]:
        return self._fetch_increments()

    def get_pairs(self) -> PairsSnapshot:
        increments = self._fetch_increments()
        snapshot = parsing.parse_pairs(self._get_json("/api/pairs"), increments)
        self._warn_rejected("pairs", snapshot.rejected)
        self._pair_ids = {info.pair: info for info in snapshot.pairs}
        return snapshot

    def get_ticker(self, pair: Pair) -> Ticker:
        pair_id, _ = self._ids(pair)
        ticker = parsing.parse_ticker(self._get_json(f"/api/ticker/{pair_id}"), pair)
        validate_quote_fresh(ticker, now=self._wall.utcnow(), max_age=self._max_quote_age)
        return ticker

    def _drop_stale(self, snapshot: TickersSnapshot) -> TickersSnapshot:
        now = self._wall.utcnow()
        fresh: list[Ticker] = []
        rejected = list(snapshot.rejected)
        for ticker in snapshot.tickers:
            try:
                validate_quote_fresh(ticker, now=now, max_age=self._max_quote_age)
            except DataValidationError as exc:
                rejected.append(Rejection(key=ticker.pair.id, reason=str(exc)))
            else:
                fresh.append(ticker)
        return TickersSnapshot(tickers=tuple(fresh), rejected=tuple(rejected))

    def get_all_tickers(self) -> TickersSnapshot:
        snapshot = self._drop_stale(parsing.parse_all_tickers(self._get_json("/api/ticker_all")))
        self._warn_rejected("ticker_all", snapshot.rejected)
        return snapshot

    def get_summaries(self) -> Summaries:
        parsed = parsing.parse_summaries(self._get_json("/api/summaries"))
        tickers = self._drop_stale(parsed.tickers)
        self._warn_rejected("summaries", tickers.rejected)
        return Summaries(tickers=tickers, prices_24h=parsed.prices_24h, prices_7d=parsed.prices_7d)

    def get_trades(self, pair: Pair) -> tuple[PublicTrade, ...]:
        pair_id, _ = self._ids(pair)
        return parsing.parse_trades(self._get_json(f"/api/trades/{pair_id}"), pair)

    def get_order_book(self, pair: Pair) -> OrderBook:
        pair_id, _ = self._ids(pair)
        data = self._get_json(f"/api/depth/{pair_id}")
        return parsing.parse_order_book(data, pair, self._wall.utcnow())

    def get_candles(
        self, pair: Pair, timeframe: Timeframe, *, start: datetime, end: datetime
    ) -> tuple[Candle, ...]:
        for name, value in (("start", start), ("end", end)):
            if value.tzinfo is None or value.utcoffset() is None:
                raise DataValidationError(f"candles: {name} must be timezone-aware")
        if start >= end:
            raise DataValidationError("candles: start must be before end")
        _, symbol = self._ids(pair)
        params = {
            "from": str(int(start.timestamp())),
            "to": str(int(end.timestamp())),
            "tf": parsing.TIMEFRAME_PARAM[timeframe],
            "symbol": symbol,
        }
        candles = parsing.parse_candles(
            self._get_json("/tradingview/history_v2", params), pair, timeframe
        )
        if candles[-1].open_time > end:
            raise DataValidationError("candles: data extends beyond the requested end")
        return candles

    # ------------------------------------------------------------ logging

    @staticmethod
    def _warn_rejected(source: str, rejected: tuple[Rejection, ...]) -> None:
        if rejected:
            _log.warning(
                "%s: %d record(s) rejected",
                source,
                len(rejected),
                extra={"rejected": [{"key": r.key, "reason": r.reason} for r in rejected[:20]]},
            )
