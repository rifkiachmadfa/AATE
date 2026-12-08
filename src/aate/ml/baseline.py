"""Baseline Logistic Regression + Platt calibration + eval vs prior/rule-only (M4c).

Used for both ``entry_quality_score`` and ``p_target_before_stop`` (binary labels supplied by
the caller; triple-barrier label building is M4a scope). Chronological split only, with an
embargo gap so overlapping label horizons cannot leak across segments. Advisory output only.
"""

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import numpy as np
from numpy.typing import NDArray
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import brier_score_loss, log_loss, roc_auc_score

from aate.ml.contracts import Advice, ModelStatus, unavailable
from aate.ml.profile import F64, FeatureProfile, is_stale, validate_row

_EPS = 1e-6


@dataclass(frozen=True)
class SplitConfig:
    train_frac: float = 0.6
    calib_frac: float = 0.2  # remainder is the untouched test segment
    embargo_rows: int = 5  # >= label horizon in rows
    min_rows_per_class: int = 10
    top_quantile: float = 0.3


def chrono_split(n: int, cfg: SplitConfig) -> tuple[slice, slice, slice]:
    a = int(n * cfg.train_frac)
    b = a + int(n * cfg.calib_frac)
    e = cfg.embargo_rows
    return slice(0, a), slice(a + e, b), slice(b + e, n)


@dataclass(frozen=True)
class EvalReport:
    n_train: int
    n_calib: int
    n_test: int
    base_rate_test: float
    brier_model: float
    brier_raw: float  # before calibration
    brier_prior: float  # constant train base rate
    logloss_model: float
    ece_model: float
    auc_model: float
    auc_rule: float | None
    top_precision_model: float
    top_precision_rule: float | None
    beats_prior: bool
    beats_rule: bool | None  # None when no rule score supplied

    @property
    def adoptable(self) -> bool:
        """Necessary, NOT sufficient: still needs walk-forward + paper gates."""
        return self.beats_prior and self.beats_rule is not False


def _logit(p: NDArray[np.float64]) -> NDArray[np.float64]:
    p = np.clip(p, _EPS, 1 - _EPS)
    return np.asarray(np.log(p / (1 - p)), dtype=np.float64)


def ece(y: NDArray[np.float64], p: NDArray[np.float64], bins: int = 10) -> float:
    idx = np.minimum((p * bins).astype(int), bins - 1)
    out = 0.0
    for k in range(bins):
        m = idx == k
        if m.any():
            out += m.mean() * abs(float(y[m].mean()) - float(p[m].mean()))
    return float(out)


def _top_precision(y: NDArray[np.float64], s: NDArray[np.float64], q: float) -> float:
    k = max(1, int(len(y) * q))
    return float(y[np.argsort(-s, kind="stable")[:k]].mean())


@dataclass
class BinaryModel:
    name: str  # "entry_quality_score" | "p_target_before_stop"
    version: str
    feature_names: tuple[str, ...]
    trained_at: datetime
    train_window: tuple[int, int]
    dataset_hash: str
    profile: FeatureProfile
    mean: F64
    std: F64
    clf: LogisticRegression
    platt: LogisticRegression
    max_age: timedelta = timedelta(days=30)
    ood_z: float = 10.0

    def _raw(self, x: F64) -> NDArray[np.float64]:
        p = self.clf.predict_proba((x - self.mean) / self.std)[:, 1]
        return np.asarray(p, dtype=np.float64)

    def calibrated(self, x: F64) -> NDArray[np.float64]:
        z = _logit(self._raw(x)).reshape(-1, 1)
        return np.asarray(self.platt.predict_proba(z)[:, 1], dtype=np.float64)

    def predict(self, row: dict[str, float], now: datetime | None = None) -> Advice:
        now = now or datetime.now(UTC)
        try:
            if is_stale(self.trained_at, now, self.max_age):
                return Advice(ModelStatus.STALE, None, self.version, "model_stale")
            v = validate_row(self.feature_names, row)
            if isinstance(v, str):
                return Advice(ModelStatus.INVALID, None, self.version, v)
            if self.profile.max_abs_z(v) > self.ood_z:
                return Advice(ModelStatus.OOD, None, self.version, "feature_ood")
            p = float(self.calibrated(v.reshape(1, -1))[0])
        except Exception as exc:  # never raise into the trading loop
            return unavailable(f"inference_error:{type(exc).__name__}", self.version)
        return Advice(ModelStatus.OK, min(max(p, 0.0), 1.0), self.version)


def dataset_hash(names: tuple[str, ...], x: F64, y: NDArray[np.float64]) -> str:
    h = hashlib.sha256()
    h.update("|".join(names).encode())
    h.update(np.ascontiguousarray(x).tobytes())
    h.update(np.ascontiguousarray(y).tobytes())
    return h.hexdigest()


def _need_both(y: NDArray[np.float64], seg: str, k: int) -> None:
    pos = int(y.sum())
    if pos < k or len(y) - pos < k:
        raise ValueError(f"{seg}: need >= {k} rows per class (pos={pos}, neg={len(y) - pos})")


def train_binary_model(
    name: str,
    version: str,
    names: tuple[str, ...],
    x: F64,
    y: NDArray[np.float64],
    trained_at: datetime,
    cfg: SplitConfig | None = None,
    rule_score: NDArray[np.float64] | None = None,
    c: float = 1.0,
) -> tuple[BinaryModel, EvalReport]:
    """Rows MUST be in chronological order. Raises ValueError on bad/insufficient data."""
    cfg = cfg or SplitConfig()
    if x.ndim != 2 or x.shape[1] != len(names) or len(x) != len(y):
        raise ValueError("shape mismatch")
    if not (np.all(np.isfinite(x)) and set(np.unique(y)) <= {0.0, 1.0}):
        raise ValueError("non-finite features or non-binary labels")
    if rule_score is not None and len(rule_score) != len(y):
        raise ValueError("rule_score length mismatch")
    tr, ca, te = chrono_split(len(y), cfg)
    k = cfg.min_rows_per_class
    for seg, sl in (("train", tr), ("calib", ca), ("test", te)):
        _need_both(y[sl], seg, k)
    mean = x[tr].mean(axis=0)
    std = np.maximum(x[tr].std(axis=0), 1e-12)
    clf = LogisticRegression(C=c, max_iter=1000).fit((x[tr] - mean) / std, y[tr])
    raw_c = clf.predict_proba((x[ca] - mean) / std)[:, 1]
    platt = LogisticRegression(C=1e6, max_iter=1000).fit(_logit(raw_c).reshape(-1, 1), y[ca])
    model = BinaryModel(
        name,
        version,
        names,
        trained_at,
        (0, tr.stop),
        dataset_hash(names, x, y),
        FeatureProfile.fit(names, x[tr]),
        mean,
        std,
        clf,
        platt,
    )
    yt = y[te]
    p = model.calibrated(x[te])
    raw_t = model._raw(x[te])
    prior = float(y[tr].mean())
    b_model = float(brier_score_loss(yt, p))
    b_prior = float(brier_score_loss(yt, np.full_like(yt, prior)))
    auc_m = float(roc_auc_score(yt, p))
    auc_r = top_r = None
    if rule_score is not None:
        auc_r = float(roc_auc_score(yt, rule_score[te]))
        top_r = _top_precision(yt, rule_score[te], cfg.top_quantile)
    top_m = _top_precision(yt, p, cfg.top_quantile)
    rep = EvalReport(
        len(y[tr]),
        len(y[ca]),
        len(yt),
        float(yt.mean()),
        b_model,
        float(brier_score_loss(yt, raw_t)),
        b_prior,
        float(log_loss(yt, np.clip(p, _EPS, 1 - _EPS), labels=[0, 1])),
        ece(yt, p),
        auc_m,
        auc_r,
        top_m,
        top_r,
        b_model < b_prior,
        None if auc_r is None else (auc_m > auc_r and top_m >= (top_r or 0.0)),
    )
    return model, rep
