"""Market data and universe (M1): local candle history, liquidity maths, universe scanner."""

from aate.marketdata.candles import CandleService, SyncResult, closed_only
from aate.marketdata.liquidity import (
    FillEstimate,
    RoundTripCost,
    depth_within_band,
    estimate_fill,
    estimate_round_trip_cost,
    mid_price,
    spread_bps,
)
from aate.marketdata.models import (
    RejectReason,
    UniverseEntry,
    UniverseRejection,
    UniverseSnapshot,
)
from aate.marketdata.store import CandleStore, Gap, SqliteCandleStore
from aate.marketdata.universe import UniverseScanner

__all__ = [
    "CandleService",
    "CandleStore",
    "FillEstimate",
    "Gap",
    "RejectReason",
    "RoundTripCost",
    "SqliteCandleStore",
    "SyncResult",
    "UniverseEntry",
    "UniverseRejection",
    "UniverseScanner",
    "UniverseSnapshot",
    "closed_only",
    "depth_within_band",
    "estimate_fill",
    "estimate_round_trip_cost",
    "mid_price",
    "spread_bps",
]
