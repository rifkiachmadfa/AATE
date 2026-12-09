"""Live-data ``MarketView`` (M7f): REAL public candles (from the store the CandleService fills)
and the REAL order book. Fail-closed: a stale newest 15m candle or a failed book fetch gives no
data, so no entry; open positions are still protected from the book."""

from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal

from aate.domain.errors import ExchangeError
from aate.domain.market import Pair
from aate.domain.marketdata import Candle, OrderBook, Timeframe
from aate.exchange.market_data import MarketDataSource
from aate.marketdata.store import CandleStore


class LiveMarketView:
    def __init__(
        self,
        store: CandleStore,
        source: MarketDataSource,
        *,
        window_candles: int,
        max_candle_age_seconds: Decimal,
    ) -> None:
        self._store = store
        self._source = source
        self._window = window_candles
        self._max_age = timedelta(seconds=float(max_candle_age_seconds))

    def candles(self, pair: Pair, timeframe: Timeframe, now: datetime) -> Sequence[Candle]:
        out = self._store.load_latest(
            pair, timeframe, limit=self._window, open_time_max=now - timeframe.duration
        )
        if timeframe is Timeframe.M15:
            if not out or now - out[-1].close_time > self._max_age:
                return ()  # stale or empty: no entry decision on old data
        return out

    def order_book(self, pair: Pair, now: datetime) -> OrderBook | None:
        try:
            return self._source.get_order_book(pair)
        except ExchangeError:
            return None


__all__ = ["LiveMarketView"]
