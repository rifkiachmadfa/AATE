"""Feature engine (M2a): causal indicators over closed candles, with explicit warm-up."""

from aate.features.engine import (
    DECIMAL_PRECISION,
    FeatureEngine,
    closed_candles_at,
    compute_multi_timeframe,
    compute_snapshot,
)
from aate.features.models import (
    FeatureName,
    FeatureSnapshot,
    MissingFeature,
    MissingReason,
    MultiTimeframeFeatures,
    SwingPoint,
)

__all__ = [
    "DECIMAL_PRECISION",
    "FeatureEngine",
    "FeatureName",
    "FeatureSnapshot",
    "MissingFeature",
    "MissingReason",
    "MultiTimeframeFeatures",
    "SwingPoint",
    "closed_candles_at",
    "compute_multi_timeframe",
    "compute_snapshot",
]
