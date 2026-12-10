"""Ports and journal records for the single-tick orchestrator (M7c)."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol

from aate.domain.base import DomainModel
from aate.domain.market import Pair
from aate.domain.marketdata import Candle, OrderBook, Timeframe
from aate.domain.types import UtcDatetime
from aate.regime import Regime, RegimeResult
from aate.strategy import MlVerdict


class MarketView(Protocol):
    """Read-only market data at an instant. The loop never asks for the future: it filters
    candles to ``close_time <= now`` itself, so a leaky source cannot cause look-ahead."""

    def candles(self, pair: Pair, timeframe: Timeframe, now: datetime) -> Sequence[Candle]: ...

    def order_book(self, pair: Pair, now: datetime) -> OrderBook | None: ...


@dataclass(frozen=True)
class PairSelection:
    """Which pairs the loop works on this tick (M9f).

    ``entry``: pairs that may get a NEW entry (watchlist members, fresh, not on cooldown).
    ``monitored``: pairs whose order book is read and whose positions are managed. The loop
    always adds every pair with a position or open order, so ``monitored`` can only grow.
    """

    entry: tuple[Pair, ...]
    monitored: tuple[Pair, ...]
    note: str | None = None


class PairProvider(Protocol):
    def selection(self, now: datetime) -> PairSelection: ...


class MlAdvisor(Protocol):
    """Advisory only: it can veto or block via ``MlVerdict``, never send or enlarge an order."""

    model_version: str

    def advise(self, pair: Pair, regime: RegimeResult, now: datetime) -> MlVerdict | None: ...


class Outcome(StrEnum):
    NO_DATA = "no_data"
    WAIT = "wait"
    REJECTED = "rejected"
    SUBMITTED = "submitted"
    SKIPPED = "skipped"  # not evaluated (entries blocked, or the pair already has a position)


class PairJournal(DomainModel):
    pair: Pair
    outcome: Outcome
    regime: Regime | None = None
    selection: str | None = None  # selector code
    strategy_id: str | None = None
    model_version: str | None = None
    ml_detail: str | None = None
    reasons: tuple[str, ...] = ()


class TickRecord(DomainModel):
    """One line of the decision journal: why the loop did or did not act at ``now``."""

    now: UtcDatetime
    reconciliation_clean: bool
    entries_blocked: str | None = None  # tick-level reason; None means entries were evaluated
    protected_positions: int = 0
    submitted: tuple[str, ...] = ()  # authorization ids of entries sent this tick
    monitored: tuple[Pair, ...] = ()  # M9f: pairs whose book/positions were handled this tick
    selection_note: str | None = None  # M9f: why the entry set is what it is (e.g. no watchlist)
    pairs: tuple[PairJournal, ...] = ()


class Journal(Protocol):
    def record(self, record: TickRecord) -> None: ...


class MemoryJournal:
    def __init__(self) -> None:
        self.records: list[TickRecord] = []

    def record(self, record: TickRecord) -> None:
        self.records.append(record)
