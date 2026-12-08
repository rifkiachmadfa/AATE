from datetime import UTC, datetime, timedelta
from decimal import Decimal

import numpy as np
import pytest
from feature_helpers import aggregate, random_walk, small_config

from aate.domain import Timeframe
from aate.features import FeatureEngine
from aate.ml import LabelConfig, build_dataset, label_dataset
from aate.ml.baseline import SplitConfig
from aate.ml.models import (
    BarrierLabel,
    BarrierOutcome,
    FeatureSchema,
    LabeledSample,
)
from aate.ml.training import Target, binary_label, row_dict, train_from_samples

T0 = datetime(2026, 11, 1, tzinfo=UTC)
STEP = timedelta(minutes=15)
SCHEMA = FeatureSchema(names=("a", "b"))
PAIR = random_walk(2)[0].pair


def _sample(i: int, a: float, win: bool, hold: int = 4, b: float | None = 0.0) -> LabeledSample:
    t = T0 + i * STEP
    lb = BarrierLabel(
        outcome=BarrierOutcome.TARGET if win else BarrierOutcome.STOP,
        entry_price=1000,
        exit_price=1000,
        net_return=Decimal("0.01") if win else Decimal("-0.01"),
        net_r_multiple=1 if win else -1,
        candles_held=hold,
        label_end_time=t + hold * STEP,
    )
    vals = (Decimal(str(a)), None if b is None else Decimal(str(b)))
    return LabeledSample(pair=PAIR, decision_time=t, values=vals, label=lb)


def _samples(n: int = 900, seed: int = 1) -> list[LabeledSample]:
    r = np.random.default_rng(seed)
    out = []
    for i in range(n):
        a = float(r.normal())
        win = bool(r.random() < 1 / (1 + np.exp(-1.5 * a)))
        out.append(_sample(i, a, win, b=float(r.normal())))
    return out


def _train(samples, **kw):
    return train_from_samples(
        samples,
        SCHEMA,
        Target.P_TARGET_BEFORE_STOP,
        "v1",
        T0 + timedelta(days=30),
        train_fraction=Decimal("0.6"),
        validation_fraction=Decimal("0.2"),
        embargo=timedelta(hours=2),
        **kw,
    )


def test_pipeline_trains_calibrated_model_with_purging() -> None:
    model, rep = _train(_samples())
    assert rep.eval.beats_prior and rep.purged > 0 and len(rep.dataset_hash) == 64
    assert model.name == "p_target_before_stop"
    assert _train(_samples())[1].dataset_hash == rep.dataset_hash  # reproducible


def test_missing_feature_rows_are_dropped_not_imputed() -> None:
    s = _samples()
    s[100] = _sample(100, 0.1, True, b=None)
    _, rep = _train(s)
    assert rep.dropped_missing == 1
    assert row_dict(SCHEMA, s[100].values) is None


def test_adoptable_needs_rule_score_and_it_must_be_beaten() -> None:
    s = _samples()
    _, rep = _train(s)
    assert not rep.eval.adoptable  # no rule baseline supplied
    perfect = {
        (str(x.pair), x.decision_time): binary_label(x, Target.P_TARGET_BEFORE_STOP) for x in s
    }
    _, rep2 = _train(s, rule_score=perfect)
    assert rep2.eval.beats_rule is False and not rep2.eval.adoptable
    with pytest.raises(ValueError, match="rule_score missing"):
        _train(s, rule_score={})


def test_target_labels() -> None:
    win, loss = _sample(0, 0, True), _sample(1, 0, False)
    assert binary_label(win, Target.P_TARGET_BEFORE_STOP) == 1.0
    assert binary_label(loss, Target.ENTRY_QUALITY) == 0.0


def test_too_little_data_fails_closed() -> None:
    with pytest.raises(ValueError):
        _train(_samples(40), cfg=SplitConfig())


def test_end_to_end_candles_to_model_offline() -> None:
    c15 = random_walk(2400)
    data = {
        Timeframe.M15: c15,
        Timeframe.H1: aggregate(c15, Timeframe.H1),
        Timeframe.H4: aggregate(c15, Timeframe.H4),
    }
    engine = FeatureEngine(small_config(), window_candles=40)
    ds = build_dataset(data, engine, [c.close_time for c in c15][::2])
    cfg = LabelConfig(
        target_atr_multiple=Decimal(1),
        stop_atr_multiple=Decimal(1),
        max_holding_candles=8,
        taker_fee_percent=Decimal("0.3"),
        spread_bps=Decimal(10),
        slippage_bps=Decimal(5),
    )
    samples, _ = label_dataset(ds, c15, engine, cfg)
    model, rep = train_from_samples(
        samples,
        ds.schema_,
        Target.P_TARGET_BEFORE_STOP,
        "e2e",
        c15[-1].close_time,
        train_fraction=Decimal("0.6"),
        validation_fraction=Decimal("0.2"),
        embargo=cfg.max_holding_candles * Timeframe.M15.duration,
        cfg=SplitConfig(min_rows_per_class=3, embargo_rows=8, label_horizon_rows=8),
    )
    assert rep.purged >= 0 and model.feature_names == ds.schema_.names
    assert 0.0 <= rep.eval.brier_model <= 1.0  # no claim about edge on random-walk data
