"""Triple-barrier labels (M4b) and purged/embargoed chronological splits.

Conventions (pessimistic, no look-ahead):
- Decision at ``t`` (close of a 15m candle). Entry fills at the OPEN of the candle that opens at
  ``t``, worsened by half-spread plus slippage. ATR comes from features as of ``t``.
- Stop = reference - stop_mult*ATR, target = reference + target_mult*ATR (reference = open).
- If one candle touches both barriers, the STOP is assumed first.
- A candle opening below the stop (gap) fills the stop at that open, not at the stop price.
- Timeout exits at the close of the last holding candle.
- Fees on both legs, spread and slippage are applied; labels are net.
- Future candles missing, non-contiguous, or ATR unusable -> sample is NOT labeled (counted).
"""

from bisect import bisect_left
from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal

from aate.domain.errors import DataValidationError
from aate.domain.marketdata import Candle, Timeframe
from aate.features import FeatureEngine
from aate.ml.models import (
    BarrierLabel,
    BarrierOutcome,
    DatasetSplit,
    FeatureDataset,
    LabelConfig,
    LabeledSample,
)

_BPS = Decimal(10_000)
_PCT = Decimal(100)


def label_one(
    decision_time: datetime,
    atr: Decimal,
    future: Sequence[Candle],
    cfg: LabelConfig,
) -> BarrierLabel | None:
    """``future``: candles opening at/after ``decision_time``, oldest first. None if unlabelable."""
    if atr <= 0 or len(future) < cfg.max_holding_candles:
        return None
    path = future[: cfg.max_holding_candles]
    step = path[0].timeframe.duration
    if path[0].open_time != decision_time:
        return None
    for i, c in enumerate(path):
        if c.open_time != decision_time + i * step:
            return None  # gap: never bridged

    adverse = (cfg.spread_bps / 2 + cfg.slippage_bps) / _BPS
    fee = cfg.taker_fee_percent / _PCT
    ref = path[0].open
    entry = ref * (1 + adverse)
    stop = ref - cfg.stop_atr_multiple * atr
    target = ref + cfg.target_atr_multiple * atr
    if stop <= 0:
        return None

    outcome = BarrierOutcome.TIMEOUT
    raw_exit = path[-1].close
    held = len(path)
    for i, c in enumerate(path):
        if c.low <= stop:  # stop wins ties
            outcome, raw_exit, held = BarrierOutcome.STOP, min(stop, c.open), i + 1
            break
        if c.high >= target:
            outcome, raw_exit, held = BarrierOutcome.TARGET, target, i + 1
            break
    exit_price = raw_exit * (1 - adverse)
    cost_in = entry * (1 + fee)
    net_return = exit_price * (1 - fee) / cost_in - 1
    risk = (cost_in - (stop * (1 - adverse)) * (1 - fee)) / cost_in
    if risk <= 0:
        return None
    return BarrierLabel(
        outcome=outcome,
        entry_price=entry,
        exit_price=exit_price,
        net_return=net_return,
        net_r_multiple=net_return / risk,
        candles_held=held,
        label_end_time=path[held - 1].close_time,
    )


def label_dataset(
    dataset: FeatureDataset,
    candles_15m: Sequence[Candle],
    engine: FeatureEngine,
    cfg: LabelConfig,
) -> tuple[tuple[LabeledSample, ...], dict[str, int]]:
    """Label every row of a single-pair dataset. Returns (samples, unlabeled-reason counts)."""
    by_open = sorted(candles_15m, key=lambda c: c.open_time)
    opens = [c.open_time for c in by_open]
    samples: list[LabeledSample] = []
    unlabeled: dict[str, int] = {}
    for row in dataset.rows:
        try:
            atr = engine.snapshot(by_open, Timeframe.M15, as_of=row.decision_time).atr
        except DataValidationError:
            unlabeled["atr_unavailable"] = unlabeled.get("atr_unavailable", 0) + 1
            continue
        future = by_open[bisect_left(opens, row.decision_time) :][: cfg.max_holding_candles]
        label = label_one(row.decision_time, atr, future, cfg) if atr is not None else None
        if label is None:
            unlabeled["not_labelable"] = unlabeled.get("not_labelable", 0) + 1
            continue
        samples.append(
            LabeledSample(
                pair=row.pair, decision_time=row.decision_time, values=row.values, label=label
            )
        )
    return tuple(samples), unlabeled


def chronological_split(
    samples: Sequence[LabeledSample],
    *,
    train_fraction: Decimal,
    validation_fraction: Decimal,
    embargo: timedelta,
) -> DatasetSplit:
    """Train < validation < test by time (no shuffle), with purging and embargo.

    Cutoffs are quantiles of distinct decision times. PURGE: a sample whose label window reaches
    the next segment's start is dropped. EMBARGO: samples in a later segment within ``embargo``
    of its start are dropped.
    """
    if train_fraction <= 0 or validation_fraction <= 0 or train_fraction + validation_fraction >= 1:
        raise ValueError("fractions must be > 0 and leave a non-empty test segment")
    if embargo < timedelta(0):
        raise ValueError("embargo must be >= 0")
    ordered = sorted(samples, key=lambda s: (s.decision_time, str(s.pair)))
    times = sorted({s.decision_time for s in ordered})
    if len(times) < 3:
        raise ValueError("need at least 3 distinct decision times to split")
    cut1 = times[max(1, min(len(times) - 2, int(len(times) * train_fraction)))]
    cut2 = times[
        max(1, min(len(times) - 1, int(len(times) * (train_fraction + validation_fraction))))
    ]
    if cut2 <= cut1:
        raise ValueError("segments collapse; too few distinct decision times")

    bounds = [(None, cut1), (cut1, cut2), (cut2, None)]
    segments: list[list[LabeledSample]] = [[], [], []]
    purged = embargoed = 0
    for s in ordered:
        k = 0 if s.decision_time < cut1 else (1 if s.decision_time < cut2 else 2)
        start, end = bounds[k]
        if end is not None and s.label.label_end_time > end:
            purged += 1
            continue
        if start is not None and s.decision_time < start + embargo:
            embargoed += 1
            continue
        segments[k].append(s)
    return DatasetSplit(
        train=tuple(segments[0]),
        validation=tuple(segments[1]),
        test=tuple(segments[2]),
        purged=purged,
        embargoed=embargoed,
    )
