"""Market-data domain models (Decimal-based, exchange-agnostic).

These models only enforce *structural* invariants (positive prices, UTC timestamps, OHLC
consistency). Cross-record checks (ordering, duplicates, crossed books, staleness) live in
``aate.exchange.validation`` so they can be applied to any market-data source.
"""

from datetime import datetime, timedelta
from enum import StrEnum

from pydantic import model_validator

from aate.domain.base import DomainModel
from aate.domain.enums import Side
from aate.domain.market import Pair, PairRules
from aate.domain.types import NonNegDec, PositiveDec, UtcDatetime


class Timeframe(StrEnum):
    """Candle timeframes. Values are the exchange-neutral spellings used in configuration."""

    M1 = "1m"
    M15 = "15m"
    M30 = "30m"
    H1 = "1h"
    H4 = "4h"
    D1 = "1d"
    D3 = "3d"
    W1 = "1w"

    @property
    def duration(self) -> timedelta:
        return _DURATIONS[self]


_DURATIONS: dict[Timeframe, timedelta] = {
    Timeframe.M1: timedelta(minutes=1),
    Timeframe.M15: timedelta(minutes=15),
    Timeframe.M30: timedelta(minutes=30),
    Timeframe.H1: timedelta(hours=1),
    Timeframe.H4: timedelta(hours=4),
    Timeframe.D1: timedelta(days=1),
    Timeframe.D3: timedelta(days=3),
    Timeframe.W1: timedelta(weeks=1),
}


class Candle(DomainModel):
    """One OHLCV candle. ``open_time`` is the candle's opening instant in UTC."""

    pair: Pair
    timeframe: Timeframe
    open_time: UtcDatetime
    open: PositiveDec
    high: PositiveDec
    low: PositiveDec
    close: PositiveDec
    volume: NonNegDec

    @model_validator(mode="after")
    def _check_ohlc(self) -> "Candle":
        if self.low > self.high:
            raise ValueError("candle low is above high")
        if not (self.low <= self.open <= self.high):
            raise ValueError("candle open is outside [low, high]")
        if not (self.low <= self.close <= self.high):
            raise ValueError("candle close is outside [low, high]")
        return self

    @property
    def close_time(self) -> datetime:
        """Instant at which this candle is complete (exclusive end)."""
        return self.open_time + self.timeframe.duration

    def is_closed(self, at: datetime) -> bool:
        """True if the candle is complete at instant ``at`` (must be timezone-aware)."""
        if at.tzinfo is None or at.utcoffset() is None:
            raise ValueError("'at' must be timezone-aware")
        return at >= self.close_time


class OrderBookLevel(DomainModel):
    price: PositiveDec
    volume: PositiveDec


class OrderBook(DomainModel):
    """Order book snapshot. ``bids`` are best-first (descending), ``asks`` best-first (ascending).

    ``fetched_at`` is the LOCAL UTC time of retrieval: the exchange depth payload carries no
    timestamp, so its staleness cannot be checked against exchange time.
    """

    pair: Pair
    bids: tuple[OrderBookLevel, ...]
    asks: tuple[OrderBookLevel, ...]
    fetched_at: UtcDatetime

    @property
    def best_bid(self) -> OrderBookLevel | None:
        return self.bids[0] if self.bids else None

    @property
    def best_ask(self) -> OrderBookLevel | None:
        return self.asks[0] if self.asks else None


class Ticker(DomainModel):
    pair: Pair
    high: PositiveDec
    low: PositiveDec
    last: PositiveDec
    bid: PositiveDec
    ask: PositiveDec
    volume_base: NonNegDec
    volume_quote: NonNegDec
    server_time: UtcDatetime


class PublicTrade(DomainModel):
    pair: Pair
    trade_id: str
    time: UtcDatetime
    price: PositiveDec
    amount: PositiveDec
    side: Side


class Rejection(DomainModel):
    """A record that was dropped from a snapshot, with the reason. Absence means NOT tradable."""

    key: str
    reason: str


class PairInfo(DomainModel):
    """A listed IDR pair with its exchange rules and identifiers.

    ``trading_enabled`` is False when the exchange flags the pair as in maintenance or
    suspended. Callers must not trade a pair whose flag is False.

    ``reported_*_fee_percent`` are INFORMATIONAL ONLY (as echoed by /api/pairs). Fees used for
    any calculation come from configuration (ADR-006), never from these fields.
    """

    rules: PairRules
    exchange_id: str
    symbol: str
    ticker_id: str
    trading_enabled: bool
    reported_maker_fee_percent: NonNegDec | None = None
    reported_taker_fee_percent: NonNegDec | None = None

    @property
    def pair(self) -> Pair:
        return self.rules.pair


class PairsSnapshot(DomainModel):
    pairs: tuple[PairInfo, ...]
    rejected: tuple[Rejection, ...] = ()


class TickersSnapshot(DomainModel):
    tickers: tuple[Ticker, ...]
    rejected: tuple[Rejection, ...] = ()


class Summaries(DomainModel):
    """/api/summaries. Price maps are keyed by pair id in 'base_quote' form."""

    tickers: TickersSnapshot
    prices_24h: dict[str, PositiveDec]
    prices_7d: dict[str, PositiveDec]
