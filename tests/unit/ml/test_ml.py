from datetime import UTC, datetime, timedelta

import numpy as np
import pytest

from aate.ml.baseline import SplitConfig, chrono_split, train_binary_model
from aate.ml.contracts import (
    Advice,
    AnomalyPolicy,
    ModelStatus,
    anomaly_decision,
    apply_score_advice,
)
from aate.ml.profile import fit_anomaly
from aate.ml.regime_model import RegimeAdvice, combine_regime, train_regime_model
from aate.regime.models import Regime

T0 = datetime(2026, 12, 1, tzinfo=UTC)
NOW = T0 + timedelta(days=1)
NAMES = ("a", "b")


def _data(n=600, seed=0):
    r = np.random.default_rng(seed)
    x = r.normal(size=(n, 2))
    p = 1 / (1 + np.exp(-(1.5 * x[:, 0])))
    y = (r.random(n) < p).astype(float)
    return x, y


def test_split_is_chronological_with_embargo():
    tr, ca, te = chrono_split(100, SplitConfig(embargo_rows=5))
    assert tr.stop + 5 == ca.start and ca.stop + 5 == te.start and te.stop == 100


def test_binary_model_beats_prior_and_predicts():
    x, y = _data()
    m, rep = train_binary_model(
        "p_target_before_stop",
        "v1",
        NAMES,
        x,
        y,
        T0,
        rule_score=np.random.default_rng(1).random(len(y)),
    )
    assert rep.beats_prior and rep.auc_model > 0.6 and rep.ece_model < 0.15
    assert rep.beats_rule is True and rep.adoptable
    adv = m.predict({"a": 1.0, "b": 0.0}, NOW)
    assert adv.status is ModelStatus.OK and 0.5 < adv.value <= 1.0
    assert m.dataset_hash == train_binary_model("n", "v1", NAMES, x, y, T0)[0].dataset_hash


def test_binary_model_fail_closed_paths():
    x, y = _data()
    m, _ = train_binary_model("e", "v1", NAMES, x, y, T0)
    assert m.predict({"a": 1.0, "b": 0.0}, T0 + timedelta(days=99)).status is ModelStatus.STALE
    assert m.predict({"a": 1.0}, NOW).status is ModelStatus.INVALID
    assert m.predict({"a": float("nan"), "b": 0.0}, NOW).status is ModelStatus.INVALID
    assert m.predict({"a": 1e6, "b": 0.0}, NOW).status is ModelStatus.OOD
    with pytest.raises(ValueError):
        train_binary_model("e", "v1", NAMES, x[:50], y[:50], T0)  # too few rows per class
    with pytest.raises(ValueError):
        train_binary_model("e", "v1", NAMES, x, np.where(y > 0, 2.0, 0.0), T0)


def test_noise_labels_do_not_beat_prior():
    x, _ = _data()
    y = (np.random.default_rng(9).random(len(x)) < 0.4).astype(float)
    _, rep = train_binary_model("e", "v1", NAMES, x, y, T0)
    assert not rep.beats_prior or rep.brier_model > rep.brier_prior - 0.01


def test_anomaly_penalty_block_and_fallback():
    x, _ = _data()
    am = fit_anomaly(NAMES, x, "an1", T0)
    ok = am.score({"a": 0.0, "b": 0.0}, NOW)
    assert ok.status is ModelStatus.OK and anomaly_decision(ok).score_multiplier == 1.0
    hi = am.score({"a": 7.0, "b": 0.0}, NOW)
    d = anomaly_decision(hi, AnomalyPolicy(penalty_start=0.3, block_at=0.9))
    assert hi.status is ModelStatus.OK and 0.0 < d.score_multiplier < 1.0 and not d.blocked
    ood = am.score({"a": 1e5, "b": 0.0}, NOW)
    assert ood.status is ModelStatus.OOD and anomaly_decision(ood).blocked
    for adv in (am.score({"a": 0.0}, NOW), am.score({"a": 0.0, "b": 0.0}, T0 + timedelta(days=99))):
        d = anomaly_decision(adv)
        assert not d.blocked and d.score_multiplier == 1.0 and "fallback_rule_only" in d.reason
    assert anomaly_decision(Advice(ModelStatus.OK, 0.95)).blocked


def test_score_advice_never_exceeds_rule():
    assert apply_score_advice(0.7, Advice(ModelStatus.OK, 0.99)) == 0.7
    assert apply_score_advice(0.7, Advice(ModelStatus.OK, 0.1), veto_below=0.3) == 0.0
    assert apply_score_advice(0.7, Advice(ModelStatus.STALE, None)) == 0.7
    with pytest.raises(ValueError):
        Advice(ModelStatus.OK, None)


def test_regime_model_and_combine_cannot_upgrade():
    r = np.random.default_rng(3)
    x = r.normal(size=(600, 2))
    lab = [
        Regime.TREND_UP if a > 0.5 else Regime.TREND_DOWN if a < -0.5 else Regime.RANGE
        for a in x[:, 0]
    ]
    m, acc, base = train_regime_model("r1", NAMES, x, lab, T0)
    assert acc > base
    adv = m.predict({"a": 2.0, "b": 0.0}, NOW)
    assert adv.top is not None and adv.top[0] is Regime.TREND_UP
    assert combine_regime(Regime.TREND_UP, adv) is Regime.TREND_UP
    assert combine_regime(Regime.RANGE, adv) is Regime.UNKNOWN  # confident disagreement vetoes
    for blocked in (Regime.ABNORMAL, Regime.UNKNOWN):
        assert combine_regime(blocked, adv) is blocked  # never upgraded
    dead = RegimeAdvice(ModelStatus.STALE, None)
    assert combine_regime(Regime.RANGE, dead) is Regime.RANGE
    assert m.predict({"a": 1e6, "b": 0.0}, NOW).status is ModelStatus.OOD
    with pytest.raises(ValueError):
        train_regime_model("r", NAMES, x, [Regime.ABNORMAL] * 600, T0)


def test_model_without_rule_baseline_is_not_adoptable():
    x, y = _data()
    _, rep = train_binary_model("e", "v1", NAMES, x, y, T0)
    assert rep.beats_prior and rep.beats_rule is None and not rep.adoptable


def test_embargo_shorter_than_label_horizon_is_rejected():
    with pytest.raises(ValueError, match="label leakage"):
        SplitConfig(embargo_rows=5, label_horizon_rows=16)
    assert SplitConfig(embargo_rows=16, label_horizon_rows=16).embargo_rows == 16
