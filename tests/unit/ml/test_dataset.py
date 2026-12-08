from decimal import Decimal

from feature_helpers import aggregate, random_walk, small_config

from aate.domain import Timeframe
from aate.features import FeatureEngine
from aate.ml import LabelConfig, build_dataset, dataset_hash, label_dataset

TFS = (Timeframe.M15, Timeframe.H1, Timeframe.H4)


def _setup(n: int = 480):
    c15 = random_walk(n)
    data = {
        Timeframe.M15: c15,
        Timeframe.H1: aggregate(c15, Timeframe.H1),
        Timeframe.H4: aggregate(c15, Timeframe.H4),
    }
    engine = FeatureEngine(small_config(), window_candles=40)
    times = [c.close_time for c in c15][::4]
    return c15, data, engine, times


def test_dataset_skips_warmup_and_is_deterministic() -> None:
    _, data, engine, times = _setup()
    ds = build_dataset(data, engine, times)
    assert ds.rows and sum(ds.skipped.values()) > 0  # early instants skipped, counted
    assert all(len(r.values) == len(ds.schema_.names) for r in ds.rows)
    assert dataset_hash(ds.schema_, ds.rows) == dataset_hash(
        build_dataset(data, engine, times).schema_, build_dataset(data, engine, times).rows
    )


def test_dataset_row_is_causal() -> None:
    c15, data, engine, times = _setup()
    ds = build_dataset(data, engine, times)
    row = ds.rows[len(ds.rows) // 2]
    cut = {tf: [c for c in cs if c.close_time <= row.decision_time] for tf, cs in data.items()}
    again = build_dataset(cut, engine, [row.decision_time])
    assert again.rows and again.rows[0].values == row.values


def test_label_dataset_leaves_tail_unlabeled() -> None:
    c15, data, engine, times = _setup()
    ds = build_dataset(data, engine, times)
    cfg = LabelConfig(
        target_atr_multiple=Decimal(2),
        stop_atr_multiple=Decimal(1),
        max_holding_candles=8,
        taker_fee_percent=Decimal("0.3"),
        spread_bps=Decimal(10),
        slippage_bps=Decimal(5),
    )
    samples, unl = label_dataset(ds, c15, engine, cfg)
    assert samples and unl.get("not_labelable", 0) > 0
    assert all(s.label.label_end_time <= c15[-1].close_time for s in samples)
