"""Dataset builder (M4a): feature vectors at decision instants, causal, with hashes.

Only stationary features are used (distances in ATR units, percentages, ratios); raw price
levels are excluded. A decision instant whose snapshots are stale, short of history or have any
missing feature group is SKIPPED and counted, never filled. A swing distance that is ``None``
because no pivot exists is a market fact and stays ``None``.
"""

import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal

from aate.config import FEATURE_TIMEFRAMES
from aate.domain.errors import DataValidationError
from aate.domain.marketdata import Candle, Timeframe
from aate.features import FeatureEngine, FeatureSnapshot
from aate.ml.models import DatasetRow, FeatureDataset, FeatureSchema, LabeledSample

_SCALARS = (
    "atr_pct",
    "adx",
    "plus_di",
    "minus_di",
    "rsi",
    "volume_ratio",
    "obv_flow_ratio",
    "atr_pct_percentile",
    "ema_fast_distance_atr",
    "ema_slow_distance_atr",
    "vwap_distance_atr",
)
_DERIVED = ("ema_spread_atr", "swing_high_dist_atr", "swing_low_dist_atr")
PER_TIMEFRAME_NAMES = _SCALARS + _DERIVED


def build_schema(timeframes: Sequence[Timeframe] = FEATURE_TIMEFRAMES) -> FeatureSchema:
    return FeatureSchema(
        names=tuple(f"{tf.value}__{n}" for tf in timeframes for n in PER_TIMEFRAME_NAMES)
    )


def _vector(snap: FeatureSnapshot) -> tuple[Decimal | None, ...]:
    atr = snap.atr
    values: list[Decimal | None] = [getattr(snap, n) for n in _SCALARS]
    positive_atr = atr is not None and atr > 0
    spread = (
        (snap.ema_fast - snap.ema_slow) / atr
        if positive_atr and snap.ema_fast is not None and snap.ema_slow is not None and atr
        else None
    )
    high = snap.last_swing_high
    low = snap.last_swing_low
    values.append(spread)
    values.append((high.price - snap.close) / atr if high and positive_atr and atr else None)
    values.append((snap.close - low.price) / atr if low and positive_atr and atr else None)
    return tuple(values)


def build_dataset(
    candles_by_timeframe: Mapping[Timeframe, Sequence[Candle]],
    engine: FeatureEngine,
    decision_times: Sequence[datetime],
    timeframes: Sequence[Timeframe] = FEATURE_TIMEFRAMES,
) -> FeatureDataset:
    """One pair. ``decision_times`` must be strictly increasing; each uses closed candles only."""
    schema = build_schema(timeframes)
    rows: list[DatasetRow] = []
    skipped: dict[str, int] = {}

    def skip(reason: str) -> None:
        skipped[reason] = skipped.get(reason, 0) + 1

    for t in decision_times:
        try:
            multi = engine.multi_timeframe(candles_by_timeframe, decision_time=t)
        except DataValidationError:
            skip("data_validation")
            continue
        if not all(multi.get(tf).is_complete for tf in timeframes):
            skip("incomplete_features")
            continue
        values: tuple[Decimal | None, ...] = ()
        for tf in timeframes:
            values += _vector(multi.get(tf))
        rows.append(DatasetRow(pair=multi.pair, decision_time=t, values=values))
    return FeatureDataset(schema=schema, rows=tuple(rows), skipped=skipped)


def schema_hash(schema: FeatureSchema) -> str:
    return hashlib.sha256(json.dumps(schema.names).encode()).hexdigest()


def dataset_hash(schema: FeatureSchema, samples: Sequence[DatasetRow | LabeledSample]) -> str:
    """Deterministic content hash (schema + rows, and labels when present)."""
    h = hashlib.sha256()
    h.update(schema_hash(schema).encode())
    for s in samples:
        record: list[object] = [str(s.pair), s.decision_time.isoformat()]
        record.append([None if v is None else str(v) for v in s.values])
        if isinstance(s, LabeledSample):
            lb = s.label
            record += [
                lb.outcome.value,
                str(lb.net_return),
                str(lb.net_r_multiple),
                lb.candles_held,
                lb.label_end_time.isoformat(),
            ]
        h.update(json.dumps(record).encode())
    return h.hexdigest()
