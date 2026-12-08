"""Fail-closed market-data validation. Every check raises ``DataValidationError``.

These functions are pure (no network, no clock access): callers pass ``now`` explicitly.
"""

from collections.abc import Sequence
from datetime import datetime, timedelta

from aate.domain.errors import DataValidationError
from aate.domain.marketdata import Candle, OrderBook, OrderBookLevel, PublicTrade, Ticker, Timeframe


def validate_candles(
    candles: Sequence[Candle],
    timeframe: Timeframe,
    *,
    allow_zero_volume: bool = False,
) -> None:
    """Candles must be non-empty, same pair/timeframe, strictly ascending and contiguous.

    Zero-volume candles are rejected by default (an illiquid pair must not feed strategies).
    """
    if not candles:
        raise DataValidationError("no candles")
    step = timeframe.duration
    first = candles[0]
    for index, candle in enumerate(candles):
        if candle.pair != first.pair:
            raise DataValidationError(f"candle {index}: mixed pairs")
        if candle.timeframe != timeframe:
            raise DataValidationError(
                f"candle {index}: timeframe {candle.timeframe} != expected {timeframe}"
            )
        if candle.volume == 0 and not allow_zero_volume:
            raise DataValidationError(
                f"candle {index} at {candle.open_time.isoformat()}: zero volume"
            )
        if index == 0:
            continue
        delta = candle.open_time - candles[index - 1].open_time
        if delta == timedelta(0):
            raise DataValidationError(f"candle {index}: duplicate open_time")
        if delta < timedelta(0):
            raise DataValidationError(f"candle {index}: out of order (descending open_time)")
        if delta != step:
            raise DataValidationError(f"candle {index}: gap of {delta}, expected {step}")


def _check_levels(levels: Sequence[OrderBookLevel], *, descending: bool, side: str) -> None:
    for index in range(1, len(levels)):
        prev, cur = levels[index - 1].price, levels[index].price
        if prev == cur:
            raise DataValidationError(f"order book {side}: duplicate price level {cur}")
        if (prev < cur) if descending else (prev > cur):
            raise DataValidationError(f"order book {side}: levels out of order at index {index}")


def validate_order_book(book: OrderBook) -> None:
    if not book.bids or not book.asks:
        raise DataValidationError("order book has an empty side")
    _check_levels(book.bids, descending=True, side="bids")
    _check_levels(book.asks, descending=False, side="asks")
    if book.bids[0].price >= book.asks[0].price:
        raise DataValidationError(
            f"order book is crossed: best bid {book.bids[0].price} >= best ask {book.asks[0].price}"
        )


def validate_ticker(ticker: Ticker) -> None:
    """Time-independent sanity of one ticker."""
    if ticker.low > ticker.high:
        raise DataValidationError(f"{ticker.pair}: low {ticker.low} above high {ticker.high}")
    if not (ticker.low <= ticker.last <= ticker.high):
        raise DataValidationError(f"{ticker.pair}: last {ticker.last} outside [low, high]")
    if ticker.bid >= ticker.ask:
        raise DataValidationError(
            f"{ticker.pair}: crossed quote bid {ticker.bid} >= ask {ticker.ask}"
        )
    if ticker.volume_base == 0 or ticker.volume_quote == 0:
        raise DataValidationError(f"{ticker.pair}: zero 24h volume")


def validate_quote_fresh(ticker: Ticker, *, now: datetime, max_age: timedelta) -> None:
    """Reject a quote whose exchange timestamp differs from local UTC by more than ``max_age``.

    The absolute difference is used so that a badly skewed local clock also fails closed.
    """
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("'now' must be timezone-aware")
    skew = abs(now - ticker.server_time)
    if skew > max_age:
        raise DataValidationError(
            f"{ticker.pair}: stale quote (|local - exchange| = {skew}, allowed {max_age})"
        )


def validate_trades(trades: Sequence[PublicTrade]) -> None:
    """Trade ids must be unique and times monotonic in one direction (either).

    An empty sequence is valid (no recent trades).
    """
    seen: set[str] = set()
    for trade in trades:
        if trade.trade_id in seen:
            raise DataValidationError(f"duplicate trade id {trade.trade_id}")
        seen.add(trade.trade_id)
    if len(trades) < 2:
        return
    deltas = [trades[i].time - trades[i - 1].time for i in range(1, len(trades))]
    if any(d > timedelta(0) for d in deltas) and any(d < timedelta(0) for d in deltas):
        raise DataValidationError("trades are not monotonic in time")
