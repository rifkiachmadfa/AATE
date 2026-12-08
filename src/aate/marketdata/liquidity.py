"""Pure order-book liquidity maths (M1): spread, depth, slippage and round-trip cost.

No network, no clock, no I/O. All arithmetic is Decimal. Callers pass fees explicitly (from
configuration, ADR-006); nothing exchange-dependent is hardcoded here.

Conventions
- ``bps`` = basis points of the reference price (1 bp = 0.01%).
- Slippage is measured against the BEST price on the side being consumed, so it excludes the
  spread (the spread is reported separately).
- A fill estimate that cannot be completed from the visible book is reported as NOT fully
  fillable; it never extrapolates beyond visible depth.
"""

from decimal import Decimal

from aate.domain.base import DomainModel
from aate.domain.enums import Side
from aate.domain.marketdata import OrderBook, OrderBookLevel
from aate.domain.types import NonNegDec

_BPS = Decimal(10_000)
_TWO = Decimal(2)


class FillEstimate(DomainModel):
    """Result of walking the book for a market-style fill."""

    side: Side
    requested_quote: NonNegDec
    filled_quote: NonNegDec
    filled_base: NonNegDec
    best_price: NonNegDec
    average_price: NonNegDec | None  # None if nothing was filled
    slippage_bps: NonNegDec | None  # None if nothing was filled
    levels_used: int
    fully_fillable: bool


class RoundTripCost(DomainModel):
    """Estimated cost of buying then selling the same base quantity, in bps of notional."""

    fee_bps: NonNegDec
    spread_bps: NonNegDec
    entry_slippage_bps: NonNegDec
    exit_slippage_bps: NonNegDec

    @property
    def total_bps(self) -> Decimal:
        return self.fee_bps + self.spread_bps + self.entry_slippage_bps + self.exit_slippage_bps


def mid_price(book: OrderBook) -> Decimal:
    bid, ask = book.best_bid, book.best_ask
    if bid is None or ask is None:
        raise ValueError("order book has an empty side")
    return (bid.price + ask.price) / _TWO


def spread_bps(book: OrderBook) -> Decimal:
    """(best ask - best bid) / mid, in bps. The book must not be crossed."""
    bid, ask = book.best_bid, book.best_ask
    if bid is None or ask is None:
        raise ValueError("order book has an empty side")
    if bid.price >= ask.price:
        raise ValueError("order book is crossed")
    return (ask.price - bid.price) / mid_price(book) * _BPS


def depth_within_band(book: OrderBook, band_bps: Decimal) -> tuple[Decimal, Decimal]:
    """Quote value (price x volume) resting within +/- ``band_bps`` of mid: (bids, asks)."""
    if band_bps <= 0:
        raise ValueError("band_bps must be positive")
    mid = mid_price(book)
    lower = mid * (1 - band_bps / _BPS)
    upper = mid * (1 + band_bps / _BPS)
    bids = sum((lv.price * lv.volume for lv in book.bids if lv.price >= lower), Decimal(0))
    asks = sum((lv.price * lv.volume for lv in book.asks if lv.price <= upper), Decimal(0))
    return bids, asks


def _walk(levels: tuple[OrderBookLevel, ...], quote: Decimal) -> tuple[Decimal, Decimal, int]:
    """Consume ``quote`` of value from best-first levels: (quote filled, base filled, levels)."""
    remaining, base, used = quote, Decimal(0), 0
    for level in levels:
        if remaining <= 0:
            break
        level_quote = level.price * level.volume
        take = level_quote if level_quote <= remaining else remaining
        base += take / level.price
        remaining -= take
        used += 1
    return quote - remaining, base, used


def estimate_fill(book: OrderBook, side: Side, quote_notional: Decimal) -> FillEstimate:
    """Estimate a market-style fill worth ``quote_notional`` (quote currency).

    BUY consumes asks; SELL consumes bids. For SELL, ``quote_notional`` is the value of the base
    quantity sold, measured at the best bid.
    """
    if quote_notional <= 0:
        raise ValueError("quote_notional must be positive")
    levels = book.asks if side is Side.BUY else book.bids
    if not levels:
        raise ValueError("order book has an empty side")
    best = levels[0].price
    filled_quote, filled_base, used = _walk(levels, quote_notional)
    fully = filled_quote == quote_notional
    if filled_base > 0:
        avg = filled_quote / filled_base
        slip = (avg - best) / best * _BPS if side is Side.BUY else (best - avg) / best * _BPS
        slip = max(slip, Decimal(0))
    else:
        avg, slip = None, None
    return FillEstimate(
        side=side,
        requested_quote=quote_notional,
        filled_quote=filled_quote,
        filled_base=filled_base,
        best_price=best,
        average_price=avg,
        slippage_bps=slip,
        levels_used=used,
        fully_fillable=fully,
    )


def estimate_round_trip_cost(
    book: OrderBook, quote_notional: Decimal, *, fee_percent_per_side: Decimal
) -> RoundTripCost:
    """Cost of a buy and a sell, each worth ``quote_notional``, as bps of notional.

    ``fee_percent_per_side`` is in percent (0.30 = 0.30%) and comes from configuration. Both
    legs must be fully fillable, otherwise ``ValueError`` is raised (no extrapolation).
    """
    if fee_percent_per_side < 0:
        raise ValueError("fee_percent_per_side must not be negative")
    buy = estimate_fill(book, Side.BUY, quote_notional)
    sell = estimate_fill(book, Side.SELL, quote_notional)
    if not (buy.fully_fillable and sell.fully_fillable):
        raise ValueError("order book depth cannot fill the notional on both sides")
    assert buy.slippage_bps is not None and sell.slippage_bps is not None
    return RoundTripCost(
        fee_bps=fee_percent_per_side * 2 * 100,  # percent -> bps, two legs
        spread_bps=spread_bps(book),
        entry_slippage_bps=buy.slippage_bps,
        exit_slippage_bps=sell.slippage_bps,
    )
