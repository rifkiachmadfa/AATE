"""M4f: dataset -> labels -> purged split -> trained advisory model (one split mechanism).

Uses ``chronological_split`` (time based, purge + embargo) only. Rows with any missing feature
(``None``) are DROPPED and counted, never imputed. The same rule applies at inference
(``row_dict`` returns None -> no ML contribution, rule-based behaviour stays). Advisory only.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum

import numpy as np
from numpy.typing import NDArray

from aate.ml.baseline import BinaryModel, EvalReport, SplitConfig, fit_binary_segments, matrix_hash
from aate.ml.dataset import schema_hash
from aate.ml.labels import chronological_split
from aate.ml.models import BarrierOutcome, FeatureSchema, LabeledSample
from aate.ml.profile import F64


class Target(StrEnum):
    P_TARGET_BEFORE_STOP = "p_target_before_stop"  # label: target barrier hit first
    ENTRY_QUALITY = "entry_quality_score"  # label: net return after costs > 0


def binary_label(sample: LabeledSample, target: Target) -> float:
    if target is Target.P_TARGET_BEFORE_STOP:
        return 1.0 if sample.label.outcome is BarrierOutcome.TARGET else 0.0
    return 1.0 if sample.label.net_return > 0 else 0.0


def row_dict(schema: FeatureSchema, values: Sequence[Decimal | None]) -> dict[str, float] | None:
    """Named float row for inference; None if any feature is missing (fail-closed)."""
    if len(values) != len(schema.names) or any(v is None for v in values):
        return None
    return {n: float(v) for n, v in zip(schema.names, values, strict=True) if v is not None}


def _matrix(
    samples: Sequence[LabeledSample], schema: FeatureSchema, target: Target
) -> tuple[F64, NDArray[np.float64]]:
    rows = [row_dict(schema, s.values) for s in samples]
    x = np.array([[r[n] for n in schema.names] for r in rows if r is not None], dtype=np.float64)
    keep = [s for s, r in zip(samples, rows, strict=True) if r is not None]
    y = np.array([binary_label(s, target) for s in keep], dtype=np.float64)
    return x.reshape(len(keep), len(schema.names)), y


@dataclass(frozen=True)
class TrainingReport:
    eval: EvalReport
    dataset_hash: str
    schema_hash: str
    purged: int
    embargoed: int
    dropped_missing: int  # rows with a missing feature, per whole sample set


def train_from_samples(
    samples: Sequence[LabeledSample],
    schema: FeatureSchema,
    target: Target,
    version: str,
    trained_at: datetime,
    *,
    train_fraction: Decimal,
    validation_fraction: Decimal,
    embargo: timedelta,
    cfg: SplitConfig | None = None,
    rule_score: dict[tuple[str, datetime], float] | None = None,
) -> tuple[BinaryModel, TrainingReport]:
    """Train on train, calibrate on validation, evaluate on untouched test (all purged).

    ``rule_score`` maps (pair, decision_time) to the rule-based score of that sample; it is
    required for ``EvalReport.adoptable`` to be able to become True. Raises ValueError on
    insufficient or bad data.
    """
    split = chronological_split(
        samples,
        train_fraction=train_fraction,
        validation_fraction=validation_fraction,
        embargo=embargo,
    )
    seg = {
        k: [s for s in getattr(split, k) if row_dict(schema, s.values) is not None]
        for k in ("train", "validation", "test")
    }
    dropped = len(samples) - sum(len(v) for v in seg.values()) - split.purged - split.embargoed
    xs = {k: _matrix(v, schema, target) for k, v in seg.items()}
    rs: NDArray[np.float64] | None = None
    if rule_score is not None:
        try:
            rs = np.array([rule_score[(str(s.pair), s.decision_time)] for s in seg["test"]])
        except KeyError as exc:
            raise ValueError("rule_score missing for a test sample") from exc
    h = matrix_hash(
        schema.names,
        np.vstack([xs[k][0] for k in ("train", "validation", "test")]),
        np.concatenate([xs[k][1] for k in ("train", "validation", "test")]),
    )
    model, rep = fit_binary_segments(
        target.value,
        version,
        schema.names,
        xs["train"],
        xs["validation"],
        xs["test"],
        trained_at,
        cfg,
        rs,
        data_hash=h,
    )
    return model, TrainingReport(
        rep, h, schema_hash(schema), split.purged, split.embargoed, dropped
    )
