"""Opportunity Scanner (M9, ADR-031): dynamic pair selection. Advisory; never sends orders."""

from aate.scanner.feed import WatchlistFeed
from aate.scanner.lifecycle import (
    EventKind,
    LifecycleEvent,
    LifecycleResult,
    LifecycleState,
    MemoryLifecycleStore,
    WatchlistManager,
    watchlist_config_hash,
)
from aate.scanner.lifecycle_store import SqliteLifecycleStore
from aate.scanner.models import (
    Adjustment,
    Blocker,
    PairScore,
    RejectCode,
    ScanRejection,
    ScoreComponent,
    Stage,
    Watchlist,
    WatchlistEntry,
)
from aate.scanner.scoring import (
    CandleInputs,
    MarketInputs,
    ReferenceInputs,
    full_score,
    prescore,
)
from aate.scanner.service import ScannerService, scanner_config_hash
from aate.scanner.store import SqliteScanStore

__all__ = [
    "Adjustment",
    "Blocker",
    "CandleInputs",
    "EventKind",
    "LifecycleEvent",
    "LifecycleResult",
    "LifecycleState",
    "MemoryLifecycleStore",
    "MarketInputs",
    "PairScore",
    "ReferenceInputs",
    "RejectCode",
    "ScanRejection",
    "ScannerService",
    "ScoreComponent",
    "SqliteLifecycleStore",
    "SqliteScanStore",
    "Stage",
    "Watchlist",
    "WatchlistFeed",
    "WatchlistManager",
    "WatchlistEntry",
    "full_score",
    "prescore",
    "scanner_config_hash",
    "watchlist_config_hash",
]
