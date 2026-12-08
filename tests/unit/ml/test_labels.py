from datetime import timedelta
from decimal import Decimal

import pytest
from feature_helpers import BTC, GRID_START, make_candle

from aate.domain import Timeframe
from aate.ml import BarrierOutcome, LabelConfig, chronological_split, label_one
from aate.ml.models import BarrierLabel, LabeledSample

T0 = GRID_START
STEP = Timeframe.M15.duration


def cfg(**kw: object) -> LabelConfig:
    base: dict[str, object] = {
        "target_atr_multiple": "2",
        "stop_atr_multiple": "1",
        "max_holding_candles": 4,
        "taker_fee_percent": "0.3",
        "spread_bps": "10",
        "slippage_bps": "5",
    }
    base.update(kw)
    return LabelConfig.model_validate(base)


def path(*hl: tuple[int, int], close: int = 1000) -> list:
    # open 1000 for every candle; (high, low) given
    return [
        make_candle(T0 + i * STEP, o=1000, h=h, low=lo, c=close) for i, (h, lo) in enumerate(hl)
    ]


ATR = Decimal(10)  # stop 990, target 1020


def test_target_hit_is_net_of_costs() -> None:
    lb = label_one(T0, ATR, path((1005, 995), (1025, 1000), (1010, 1000), (1010, 1000)), cfg())
    assert lb is not None and lb.outcome is BarrierOutcome.TARGET
    assert lb.candles_held == 2
    assert Decimal("0") < lb.net_return < Decimal("0.02")  # below gross 2%
    assert lb.net_r_multiple > 0
    assert lb.label_end_time == T0 + 2 * STEP


def test_stop_wins_tie_when_both_barriers_touched() -> None:
    lb = label_one(T0, ATR, path((1030, 985), (1000, 1000), (1000, 1000), (1000, 1000)), cfg())
    assert lb is not None and lb.outcome is BarrierOutcome.STOP
    assert lb.net_return < 0 and lb.net_r_multiple < 0


def test_timeout_exits_at_last_close() -> None:
    lb = label_one(T0, ATR, path((1005, 995), (1005, 995), (1005, 995), (1005, 995)), cfg())
    assert lb is not None and lb.outcome is BarrierOutcome.TIMEOUT and lb.candles_held == 4


@pytest.mark.parametrize("case", ["short_future", "gap", "late_start", "zero_atr"])
def test_unlabelable_fails_closed(case: str) -> None:
    candles = path((1005, 995), (1005, 995), (1005, 995), (1005, 995))
    atr = ATR
    if case == "short_future":
        candles = candles[:3]
    elif case == "gap":
        candles = [candles[0], candles[1], candles[3], candles[3]]
    elif case == "late_start":
        candles = candles[1:] + [make_candle(T0 + 4 * STEP, o=1000, h=1005, low=995, c=1000)]
    else:
        atr = Decimal(0)
    assert label_one(T0, atr, candles, cfg()) is None


def _sample(i: int, hold: int = 1) -> LabeledSample:
    t = T0 + i * STEP
    lb = BarrierLabel(
        outcome=BarrierOutcome.TIMEOUT,
        entry_price=1000,
        exit_price=1000,
        net_return=0,
        net_r_multiple=0,
        candles_held=hold,
        label_end_time=t + hold * STEP,
    )
    return LabeledSample(pair=BTC, decision_time=t, values=(Decimal(i),), label=lb)


def test_split_is_chronological_with_purge_and_embargo() -> None:
    samples = [_sample(i, hold=3) for i in range(30)]
    sp = chronological_split(
        samples,
        train_fraction=Decimal("0.5"),
        validation_fraction=Decimal("0.2"),
        embargo=timedelta(minutes=30),
    )
    assert sp.train and sp.validation and sp.test
    assert max(s.decision_time for s in sp.train) < min(s.decision_time for s in sp.validation)
    assert max(s.decision_time for s in sp.validation) < min(s.decision_time for s in sp.test)
    cut1 = sp.validation[0].decision_time - timedelta(minutes=30)  # first kept after embargo
    # no training label window reaches into validation
    assert all(s.label.label_end_time <= cut1 + timedelta(minutes=30) for s in sp.train)
    assert sp.purged > 0 and sp.embargoed > 0


def test_split_rejects_bad_fractions_and_too_few_times() -> None:
    with pytest.raises(ValueError):
        chronological_split(
            [_sample(i) for i in range(10)],
            train_fraction=Decimal("0.7"),
            validation_fraction=Decimal("0.3"),
            embargo=timedelta(0),
        )
    with pytest.raises(ValueError):
        chronological_split(
            [_sample(0), _sample(1)],
            train_fraction=Decimal("0.5"),
            validation_fraction=Decimal("0.2"),
            embargo=timedelta(0),
        )


def test_gap_through_stop_fills_at_open_not_at_stop() -> None:
    candles = path((1005, 995), (1005, 995), (1005, 995), (1005, 995))
    candles[1] = make_candle(T0 + STEP, o=960, h=965, low=950, c=955)  # opens below stop 990
    lb = label_one(T0, ATR, candles, cfg())
    assert lb is not None and lb.outcome is BarrierOutcome.STOP
    assert lb.exit_price < Decimal(960)  # open less adverse cost, never the 990 stop
    assert lb.net_r_multiple < -1
