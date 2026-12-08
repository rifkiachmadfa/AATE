"""Exchange-agnostic market-data interface.

Strategy and risk code depend on this Protocol, never on an exchange implementation.
All methods are synchronous (ADR-007) and fail closed: they raise ``DataValidationError``,
``ExchangeProtocolError``, ``ExchangeRateLimitError`` or ``ExchangeTimeoutError`` instead of
returning questionable data.
"""

from datetime import datetime
from decimal import Decimal
from typing import Protocol

from aate.domain.market import Pair
from aate.domain.marketdata import (
    Candle,
    OrderBook,
    PairsSnapshot,
    PublicTrade,
    Summaries,
    Ticker,
    TickersSnapshot,
    Timeframe,
)


class MarketDataSource(Protocol):
    def get_server_time(self) -> datetime:
        """Exchange time in UTC."""
        ...

    def get_pairs(self) -> PairsSnapshot:
        """IDR pairs with rules. Pairs missing from the snapshot are NOT tradable."""
        ...

    def get_price_increments(self) -> dict[Pair, Decimal]: ...

    def get_ticker(self, pair: Pair) -> Ticker: ...

    def get_all_tickers(self) -> TickersSnapshot: ...

    def get_summaries(self) -> Summaries: ...

    def get_trades(self, pair: Pair) -> tuple[PublicTrade, ...]:
        """Recent public trades in ascending chronological order."""
        ...

    def get_order_book(self, pair: Pair) -> OrderBook: ...

    def get_candles(
        self, pair: Pair, timeframe: Timeframe, *, start: datetime, end: datetime
    ) -> tuple[Candle, ...]:
        """Contiguous candles with open_time in ascending order."""
        ...
