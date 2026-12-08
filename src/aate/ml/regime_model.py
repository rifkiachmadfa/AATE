"""ML regime classifier (M4e). Rule-based detector stays the fallback AND the authority.

ML may only DOWNGRADE a rule regime to UNKNOWN (veto) when it confidently disagrees; it can
never produce/clear ABNORMAL or UNKNOWN, nor upgrade UNKNOWN/ABNORMAL into a tradable regime.
Labels are supplied by the caller; do not train on the rule detector's own output and then
claim added value (circular) - evaluate out-of-sample against forward outcomes.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import numpy as np
from sklearn.linear_model import LogisticRegression

from aate.ml.baseline import SplitConfig, chrono_split
from aate.ml.contracts import ModelStatus, unavailable
from aate.ml.profile import F64, FeatureProfile, is_stale, validate_row
from aate.regime.models import Regime

ML_REGIMES = (Regime.TREND_UP, Regime.TREND_DOWN, Regime.RANGE, Regime.HIGH_VOLATILITY)
_TRADABLE_GUARDED = {Regime.TREND_UP, Regime.TREND_DOWN, Regime.RANGE, Regime.HIGH_VOLATILITY}


@dataclass(frozen=True)
class RegimeAdvice:
    status: ModelStatus
    probabilities: dict[Regime, float] | None
    model_version: str | None = None
    reason: str = ""

    @property
    def top(self) -> tuple[Regime, float] | None:
        probs = self.probabilities
        if self.status is not ModelStatus.OK or not probs:
            return None
        r = max(probs, key=lambda k: probs[k])
        return r, probs[r]


@dataclass
class RegimeModel:
    version: str
    feature_names: tuple[str, ...]
    trained_at: datetime
    dataset_hash: str
    profile: FeatureProfile
    mean: F64
    std: F64
    clf: LogisticRegression
    classes: tuple[Regime, ...]
    max_age: timedelta = timedelta(days=30)
    ood_z: float = 10.0

    def predict(self, row: dict[str, float], now: datetime | None = None) -> RegimeAdvice:
        now = now or datetime.now(UTC)
        v = None
        try:
            if is_stale(self.trained_at, now, self.max_age):
                return RegimeAdvice(ModelStatus.STALE, None, self.version, "model_stale")
            v = validate_row(self.feature_names, row)
            if isinstance(v, str):
                return RegimeAdvice(ModelStatus.INVALID, None, self.version, v)
            if self.profile.max_abs_z(v) > self.ood_z:
                return RegimeAdvice(ModelStatus.OOD, None, self.version, "feature_ood")
            pr = self.clf.predict_proba(((v - self.mean) / self.std).reshape(1, -1))[0]
        except Exception as exc:
            a = unavailable(f"inference_error:{type(exc).__name__}", self.version)
            return RegimeAdvice(a.status, None, self.version, a.reason)
        probs = {c: float(p) for c, p in zip(self.classes, pr, strict=True)}
        return RegimeAdvice(ModelStatus.OK, probs, self.version)


def train_regime_model(
    version: str,
    names: tuple[str, ...],
    x: F64,
    labels: list[Regime],
    trained_at: datetime,
    cfg: SplitConfig | None = None,
) -> tuple[RegimeModel, float, float]:
    """Train on the chronological train segment (rows in time order). Returns
    (model, test_accuracy, majority_class_test_accuracy). Raises ValueError on bad data."""
    from aate.ml.baseline import dataset_hash

    cfg = cfg or SplitConfig()
    if len(labels) != len(x) or x.ndim != 2 or x.shape[1] != len(names):
        raise ValueError("shape mismatch")
    if any(lb not in ML_REGIMES for lb in labels) or not np.all(np.isfinite(x)):
        raise ValueError("labels must be in ML_REGIMES and features finite")
    y = np.array([lb.value for lb in labels])
    tr, _, te = chrono_split(len(y), cfg)
    if len(set(y[tr])) < 2 or len(y[te]) < 10:
        raise ValueError("insufficient class diversity or test rows")
    mean, std = x[tr].mean(axis=0), np.maximum(x[tr].std(axis=0), 1e-12)
    clf = LogisticRegression(max_iter=2000).fit((x[tr] - mean) / std, y[tr])
    classes = tuple(Regime(c) for c in clf.classes_)
    acc = float((clf.predict((x[te] - mean) / std) == y[te]).mean())
    vals, counts = np.unique(y[tr], return_counts=True)
    maj = vals[np.argmax(counts)]
    base = float((y[te] == maj).mean())
    codes = np.array([ML_REGIMES.index(lb) for lb in labels], dtype=np.float64)
    h = dataset_hash(names, x, codes)
    m = RegimeModel(
        version, names, trained_at, h, FeatureProfile.fit(names, x[tr]), mean, std, clf, classes
    )
    return m, acc, base


def combine_regime(rule: Regime, adv: RegimeAdvice, min_conf: float = 0.6) -> Regime:
    """Rule regime wins unless ML confidently disagrees on a tradable regime -> UNKNOWN (block).
    ABNORMAL/UNKNOWN from rules are never changed. Unavailable/stale/OOD/invalid -> rule."""
    if rule not in _TRADABLE_GUARDED:
        return rule
    top = adv.top
    if top is None:
        return rule
    reg, conf = top
    if reg is not rule and conf >= min_conf:
        return Regime.UNKNOWN
    return rule
