"""Result models of the Opportunity Scanner (M9, ADR-031).

Every score keeps its components, penalties and blockers so a ranking can be audited. The
``Watchlist`` is fail-closed: an incomplete scan has no entries, and a stale watchlist allows no
new entries (``allows_new_entries``).
"""

from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BeforeValidator, Field, model_validator

from aate.domain.base import DomainModel
from aate.domain.market import Pair
from aate.domain.types import NonNegDec, PositiveDec, UtcDatetime, to_decimal

SignedDec = Annotated[Decimal, BeforeValidator(to_decimal)]
UnitDec = Annotated[Decimal, BeforeValidator(to_decimal), Field(ge=0, le=1)]
ScoreDec = Annotated[Decimal, BeforeValidator(to_decimal), Field(ge=0, le=100)]


class Stage(StrEnum):
    UNIVERSE = "universe"
    PRESCORE = "prescore"
    CANDLES = "candles"
    FULL_SCORE = "full_score"
    RANK = "rank"


class RejectCode(StrEnum):
    NOT_TRADABLE = "not_tradable"
    NO_SUMMARY_DATA = "no_summary_data"
    LOW_VOLUME = "low_volume"
    WIDE_SPREAD = "wide_spread"
    MISSING_REFERENCE = "missing_reference"
    BELOW_PRESCORE_CUTOFF = "below_prescore_cutoff"
    UNIVERSE_FILTER = "universe_filter"
    CANDLES_UNAVAILABLE = "candles_unavailable"
    FEATURES_MISSING = "features_missing"
    COST_TOO_HIGH = "cost_too_high"
    PUMP_AND_DUMP = "pump_and_dump"
    DOWNTREND = "downtrend"
    BELOW_ENTRY_THRESHOLD = "below_entry_threshold"
    BELOW_TOP_K = "below_top_k"


class ScoreComponent(DomainModel):
    name: str
    raw: SignedDec | None  # the measurement behind the score (unit in ``detail``)
    score: UnitDec  # 0..1
    weight: UnitDec  # normalized weight
    points: ScoreDec  # score * weight * 100
    detail: str


class Adjustment(DomainModel):
    """A penalty in points (subtracted from the weighted total)."""

    name: str
    points: NonNegDec
    detail: str


class Blocker(DomainModel):
    code: RejectCode
    detail: str


class PairScore(DomainModel):
    pair: Pair
    stage: Literal["prescore", "full"]
    total: ScoreDec
    components: tuple[ScoreComponent, ...]
    penalties: tuple[Adjustment, ...] = ()
    blockers: tuple[Blocker, ...] = ()
    last: PositiveDec
    spread_bps: NonNegDec
    volume_quote_24h: NonNegDec
    ret_24h_pct: SignedDec
    ret_7d_pct: SignedDec | None = None

    @property
    def blocked(self) -> bool:
        return bool(self.blockers)


class ScanRejection(DomainModel):
    pair: Pair
    stage: Stage
    code: RejectCode
    detail: str


class WatchlistEntry(DomainModel):
    rank: int = Field(ge=1)
    score: PairScore

    @property
    def pair(self) -> Pair:
        return self.score.pair


class Watchlist(DomainModel):
    created_at: UtcDatetime
    complete: bool
    error: str | None = None
    config_hash: str
    estimated_requests: int = Field(ge=0)
    max_age_seconds: int = Field(gt=0)
    entries: tuple[WatchlistEntry, ...] = ()
    rejected: tuple[ScanRejection, ...] = ()
    scores: tuple[PairScore, ...] = ()  # every pair that received a score (audit/recording)

    @model_validator(mode="after")
    def _fail_closed(self) -> "Watchlist":
        if not self.complete and self.entries:
            raise ValueError("an incomplete scan must have no entries")
        if self.error is not None and self.complete:
            raise ValueError("a scan with an error cannot be complete")
        return self

    @property
    def pairs(self) -> tuple[Pair, ...]:
        return tuple(e.pair for e in self.entries)

    def is_fresh(self, now: datetime) -> bool:
        age = now - self.created_at
        return timedelta(0) <= age <= timedelta(seconds=self.max_age_seconds)

    def allows_new_entries(self, now: datetime, pair: Pair) -> bool:
        """New entries only for a listed pair on a complete, fresh watchlist."""
        return self.complete and self.is_fresh(now) and pair in self.pairs
