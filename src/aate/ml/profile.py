"""Training-distribution profile, anomaly score and OOD check (M4d); robust median/MAD z."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import numpy as np
from numpy.typing import NDArray

from aate.ml.contracts import Advice, ModelStatus, unavailable

F64 = NDArray[np.float64]
_MAD_SCALE = 1.4826


@dataclass(frozen=True)
class FeatureProfile:
    names: tuple[str, ...]
    median: tuple[float, ...]
    scale: tuple[float, ...]  # robust sigma, floored > 0

    @staticmethod
    def fit(names: tuple[str, ...], x: F64) -> "FeatureProfile":
        med = np.median(x, axis=0)
        mad = np.median(np.abs(x - med), axis=0) * _MAD_SCALE
        floor = np.maximum(np.std(x, axis=0) * 1e-3, 1e-12)
        sc = np.maximum(mad, floor)
        return FeatureProfile(names, tuple(map(float, med)), tuple(map(float, sc)))

    def max_abs_z(self, row: F64) -> float:
        z = np.abs((row - np.array(self.median)) / np.array(self.scale))
        return float(np.max(z))


def validate_row(names: tuple[str, ...], row: dict[str, float]) -> F64 | str:
    """Return ordered vector or an error string. Missing/extra/non-finite -> error."""
    if set(row) != set(names):
        return "feature_schema_mismatch"
    v = np.array([row[n] for n in names], dtype=np.float64)
    if not np.all(np.isfinite(v)):
        return "non_finite_feature"
    return v


def is_stale(trained_at: datetime, now: datetime, max_age: timedelta) -> bool:
    return now - trained_at > max_age


@dataclass(frozen=True)
class AnomalyModel:
    """score = z^2/(z^2+z_ref^2) of the worst feature: monotone in [0,1), 0.5 at z_ref."""

    version: str
    profile: FeatureProfile
    trained_at: datetime
    max_age: timedelta = timedelta(days=30)
    z_ref: float = 4.0
    ood_z: float = 10.0

    def score(self, row: dict[str, float], now: datetime | None = None) -> Advice:
        now = now or datetime.now(UTC)
        try:
            if is_stale(self.trained_at, now, self.max_age):
                return Advice(ModelStatus.STALE, None, self.version, "model_stale")
            v = validate_row(self.profile.names, row)
            if isinstance(v, str):
                return Advice(ModelStatus.INVALID, None, self.version, v)
            z = self.profile.max_abs_z(v)
        except Exception as exc:  # fail-closed to rule-only, never raise into the trading loop
            return unavailable(f"inference_error:{type(exc).__name__}", self.version)
        if z > self.ood_z:
            return Advice(ModelStatus.OOD, None, self.version, f"max_abs_z={z:.1f}")
        return Advice(ModelStatus.OK, z * z / (z * z + self.z_ref**2), self.version)


def fit_anomaly(
    names: tuple[str, ...], x: F64, version: str, trained_at: datetime, **kw: float | timedelta
) -> AnomalyModel:
    if x.ndim != 2 or x.shape[1] != len(names) or len(x) < 30 or not np.all(np.isfinite(x)):
        raise ValueError("invalid training matrix")
    return AnomalyModel(version, FeatureProfile.fit(names, x), trained_at, **kw)  # type: ignore[arg-type]
