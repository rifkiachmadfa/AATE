"""Result models for the universe scanner (M1)."""

from datetime import datetime, timedelta
from enum import StrEnum

from aate.domain.base import DomainModel
from aate.domain.market import Pair
from aate.domain.types import NonNegDec, UtcDatetime


class RejectReason(StrEnum):
    PAIR_NOT_TRADABLE = "pair_not_tradable"  # maintenance/suspended flag from the exchange
    NO_FRESH_TICKER = "no_fresh_ticker"  # missing, stale or unparseable ticker
    INVALID_TICKER = "invalid_ticker"
    LOW_VOLUME = "low_volume"
    WIDE_SPREAD = "wide_spread"
    BOOK_UNAVAILABLE = "book_unavailable"  # fetch failed, rate-limited, or invalid payload
    BOOK_STALE = "book_stale"
    INVALID_BOOK = "invalid_book"  # crossed, empty side, unordered levels
    BELOW_MIN_ORDER = "below_min_order"  # reference order cannot meet exchange minimums
    THIN_DEPTH = "thin_depth"
    UNFILLABLE = "unfillable"  # visible book cannot fill the reference notional
    HIGH_SLIPPAGE = "high_slippage"


class UniverseEntry(DomainModel):
    """A pair that passed every filter, with the measurements that justified it."""

    pair: Pair
    volume_quote_24h: NonNegDec
    spread_bps: NonNegDec
    bid_depth_quote: NonNegDec
    ask_depth_quote: NonNegDec
    entry_slippage_bps: NonNegDec
    exit_slippage_bps: NonNegDec
    # Informational estimate (fees + spread + slippage on both legs). Not a filter.
    round_trip_cost_bps: NonNegDec


class UniverseRejection(DomainModel):
    pair: Pair
    reason: RejectReason
    detail: str


class UniverseSnapshot(DomainModel):
    """Output of one scan. ``eligible`` is NOT a ranking: it is sorted by pair id.

    A pair absent from ``eligible`` is NOT tradable, whatever the reason. ``complete`` is False
    when the scan was cut short (for example by rate limiting); remaining pairs are listed in
    ``rejected`` with BOOK_UNAVAILABLE.
    """

    created_at: UtcDatetime
    eligible: tuple[UniverseEntry, ...]
    rejected: tuple[UniverseRejection, ...]
    complete: bool

    def is_eligible(self, pair: Pair) -> bool:
        return any(entry.pair == pair for entry in self.eligible)

    def is_fresh(self, now: datetime, max_age: timedelta) -> bool:
        """True if the snapshot is not older than ``max_age`` and not from the future."""
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("'now' must be timezone-aware")
        age = now - self.created_at
        return timedelta(0) <= age <= max_age
