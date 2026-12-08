"""Shared builders and a scriptable fake MarketDataSource for M1 tests (no network)."""

from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from aate.config import FeeConfig, UniverseConfig
from aate.domain import (
    Candle,
    ExchangeProtocolError,
    OrderBook,
    OrderBookLevel,
    Pair,
    PairInfo,
    PairRules,
    PairsSnapshot,
    Ticker,
    TickersSnapshot,
    Timeframe,
)

NOW = datetime(2026, 12, 8, 10, 7, 30, tzinfo=UTC)  # mid-candle for 15m/1h/4h
BTC = Pair.parse("btc_idr")
ETH = Pair.parse("eth_idr")
TF = Timeframe.M15


class FakeClock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def utcnow(self) -> datetime:
        return self.now


def candle(
    open_time: datetime,
    *,
    pair: Pair = BTC,
    tf: Timeframe = TF,
    close: str = "11",
    volume: str = "5",
) -> Candle:
    return Candle(
        pair=pair,
        timeframe=tf,
        open_time=open_time,
        open="10",
        high="12",
        low="9",
        close=close,
        volume=volume,
    )


def candle_run(
    first_open: datetime, n: int, *, pair: Pair = BTC, tf: Timeframe = TF
) -> list[Candle]:
    return [candle(first_open + i * tf.duration, pair=pair, tf=tf) for i in range(n)]


def levels(*pairs: tuple[str, str]) -> tuple[OrderBookLevel, ...]:
    return tuple(OrderBookLevel(price=p, volume=v) for p, v in pairs)


def book(
    bids: tuple[OrderBookLevel, ...],
    asks: tuple[OrderBookLevel, ...],
    *,
    pair: Pair = BTC,
    fetched_at: datetime = NOW,
) -> OrderBook:
    return OrderBook(pair=pair, bids=bids, asks=asks, fetched_at=fetched_at)


def good_book(pair: Pair = BTC, fetched_at: datetime = NOW) -> OrderBook:
    """Spread ~10bp, ~2M IDR depth per side, a 300k fill stays in the first level."""
    return book(
        levels(("100000", "20"), ("99900", "20")),
        levels(("100100", "20"), ("100200", "20")),
        pair=pair,
        fetched_at=fetched_at,
    )


def pair_info(
    pair: Pair = BTC,
    *,
    enabled: bool = True,
    min_quote: str = "50000",
    min_base: str = "0.0001",
) -> PairInfo:
    return PairInfo(
        rules=PairRules(
            pair=pair,
            price_precision=0,
            volume_precision=8,
            min_order_base=min_base,
            min_order_quote=min_quote,
        ),
        exchange_id=f"{pair.base}idr",
        symbol=f"{pair.base.upper()}IDR",
        ticker_id=pair.id,
        trading_enabled=enabled,
    )


def ticker(
    pair: Pair = BTC,
    *,
    bid: str = "100000",
    ask: str = "100100",
    volume_quote: str = "5000000000",
) -> Ticker:
    return Ticker(
        pair=pair,
        high="101000",
        low="99000",
        last="100050",
        bid=bid,
        ask=ask,
        volume_base="50",
        volume_quote=volume_quote,
        server_time=NOW,
    )


def universe_config(**overrides: Any) -> UniverseConfig:
    values: dict[str, Any] = {
        "min_volume_quote_24h": "1000000000",
        "max_spread_bps": "25",
        "reference_notional": "300000",
        "depth_band_bps": "50",
        "min_depth_multiple": "5",
        "max_slippage_bps": "20",
        "max_order_book_age_seconds": "10",
    }
    values.update(overrides)
    return UniverseConfig.model_validate(values)


FEES = FeeConfig(maker_fee_percent=Decimal("0.20"), taker_fee_percent=Decimal("0.30"))


class FakeSource:
    """Scriptable MarketDataSource. Values may be exceptions, which are raised on access."""

    def __init__(self) -> None:
        self.server_time: datetime | Exception = NOW
        self.pairs: list[PairInfo] | Exception = []
        self.tickers: list[Ticker] | Exception = []
        self.books: dict[Pair, OrderBook | Exception] = {}
        self.candle_provider: (
            Callable[[Pair, Timeframe, datetime, datetime], list[Candle]] | None
        ) = None
        self.candle_errors: dict[Pair, Exception] = {}
        self.book_calls: list[Pair] = []
        self.candle_calls: list[tuple[Pair, Timeframe, datetime, datetime]] = []

    def get_server_time(self) -> datetime:
        if isinstance(self.server_time, Exception):
            raise self.server_time
        return self.server_time

    def get_pairs(self) -> PairsSnapshot:
        if isinstance(self.pairs, Exception):
            raise self.pairs
        return PairsSnapshot(pairs=tuple(self.pairs))

    def get_all_tickers(self) -> TickersSnapshot:
        if isinstance(self.tickers, Exception):
            raise self.tickers
        return TickersSnapshot(tickers=tuple(self.tickers))

    def get_order_book(self, pair: Pair) -> OrderBook:
        self.book_calls.append(pair)
        result = self.books.get(pair)
        if result is None:
            raise ExchangeProtocolError(f"no book scripted for {pair}")
        if isinstance(result, Exception):
            raise result
        return result

    def get_candles(
        self, pair: Pair, timeframe: Timeframe, *, start: datetime, end: datetime
    ) -> tuple[Candle, ...]:
        self.candle_calls.append((pair, timeframe, start, end))
        if pair in self.candle_errors:
            raise self.candle_errors[pair]
        assert self.candle_provider is not None
        return tuple(self.candle_provider(pair, timeframe, start, end))


@pytest.fixture
def source() -> FakeSource:
    return FakeSource()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


def history_provider(
    all_candles: dict[tuple[Pair, Timeframe], list[Candle]],
) -> Callable[[Pair, Timeframe, datetime, datetime], list[Candle]]:
    """Behave like an exchange: return stored candles with start <= open_time <= end."""

    def provide(pair: Pair, tf: Timeframe, start: datetime, end: datetime) -> list[Candle]:
        return [c for c in all_candles[(pair, tf)] if start <= c.open_time <= end]

    return provide


T_OPEN = datetime(2026, 12, 8, 6, 0, tzinfo=UTC)  # 4h-aligned reference grid start
