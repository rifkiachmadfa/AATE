"""Early ML support (M4): dataset pipeline and labels. Advisory only; no order authority."""

from aate.ml.dataset import build_dataset, build_schema, dataset_hash, schema_hash
from aate.ml.labels import chronological_split, label_dataset, label_one
from aate.ml.models import (
    BarrierLabel,
    BarrierOutcome,
    DatasetRow,
    DatasetSplit,
    FeatureDataset,
    FeatureSchema,
    LabelConfig,
    LabeledSample,
)

__all__ = [
    "BarrierLabel",
    "BarrierOutcome",
    "DatasetRow",
    "DatasetSplit",
    "FeatureDataset",
    "FeatureSchema",
    "LabelConfig",
    "LabeledSample",
    "build_dataset",
    "build_schema",
    "chronological_split",
    "dataset_hash",
    "label_dataset",
    "label_one",
    "schema_hash",
]
