"""Backtest market view over a ``CandleStore`` (M7d). Candle data has no order book, so the book
is SYNTHESIZED from the last closed 15m candle with explicit spread and depth assumptions."""

from collections.abc import Sequence
from datetime import datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from aate.domain.base import DomainModel
from aate.domain.market import Pair, PairRules
from aate.domain.marketdata import Candle, OrderBook, OrderBookLevel, Timeframe
from aate.domain.types import NonNegDec, PositiveDec
from aate.marketdata.store import CandleStore

_TWO = Decimal(2)
_BPS = Decimal(10_000)


class BookAssumptions(DomainModel):
    """No defaults: candles carry neither spread nor depth, so both must be stated."""

    spread_bps: NonNegDec
    depth_quote: PositiveDec  # quote value resting at each of the best bid and ask


class StoreMarketView:
    """``MarketView`` that only ever returns candles with ``close_time <= now`` (no look-ahead:
    the store query itself is bounded by ``open_time <= now - duration``)."""

    def __init__(
        self,
        store: CandleStore,
        rules: dict[str, PairRules],
        book: BookAssumptions,
        *,
        window_candles: int,
    ) -> None:
        self._store = store
        self._rules = rules
        self._book = book
        self._window = window_candles

    def candles(self, pair: Pair, timeframe: Timeframe, now: datetime) -> Sequence[Candle]:
        return self._store.load_latest(
            pair,
            timeframe,
            limit=self._window,
            open_time_max=now - timeframe.duration,
        )

    def order_book(self, pair: Pair, now: datetime) -> OrderBook | None:
        rules = self._rules.get(pair.id)
        last = self.candles(pair, Timeframe.M15, now)
        if rules is None or not last:
            return None
        close = last[-1].close
        half = self._book.spread_bps / _BPS / _TWO
        tick = rules.price_increment
        if tick is None or tick <= 0:
            return None  # unknown price grid: no quote, so no entry
        bid = (close * (1 - half) / tick).to_integral_value(ROUND_FLOOR) * tick
        ask = (close * (1 + half) / tick).to_integral_value(ROUND_CEILING) * tick
        if bid <= 0 or ask < bid:
            return None
        if bid == ask:  # a locked book is not a valid quote; keep one tick of spread
            ask = bid + tick
        return OrderBook(
            pair=pair,
            bids=(OrderBookLevel(price=bid, volume=self._book.depth_quote / bid),),
            asks=(OrderBookLevel(price=ask, volume=self._book.depth_quote / ask),),
            fetched_at=now,
        )
