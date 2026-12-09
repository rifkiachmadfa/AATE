"""Adaptive entry evaluation: Selector gate + Trend-Pullback + advisory ML veto (M5c).

Order of authority for a new entry: the Selector must have selected a validated strategy, the
strategy must produce a setup, and advisory ML must not veto or block it. Each stage can only
REMOVE a setup; none can create or enlarge one. The Risk Engine and Execution Manager remain the
only path to an order, and this class never touches them.

Both the Selector and the entry evaluator see EVERY regime result: the Selector records
deactivations, the evaluator records ABNORMAL cooldowns. The strategy is evaluated even when it
is not selected (its output is then discarded) because skipping it would skip that recording.

``MlVerdict`` is deliberately restrictive-only (it can say veto/block, never allow): the
translation from model advice lives in ``aate.ml.gate`` so this package does not import the
optional ML dependencies. No ML verdict means rule-only behaviour; a verdict for another pair or
instant is a caller bug and fails closed.
"""

from collections.abc import Sequence

from aate.domain.base import DomainModel
from aate.domain.market import Pair
from aate.domain.marketdata import Candle
from aate.domain.types import UtcDatetime
from aate.regime import RegimeResult
from aate.strategy.models import STRATEGY_ID, Action, Decision, WaitCode, WaitReason
from aate.strategy.selector import Selection, StrategySelector
from aate.strategy.service import EntryEvaluator


class MlVerdict(DomainModel):
    pair: Pair
    decision_time: UtcDatetime
    veto: bool = False  # entry-quality advice below the configured floor
    block: bool = False  # anomaly advice at/above the block level (or OOD when so configured)
    detail: str = "ok"


class AdaptiveDecision(DomainModel):
    selection: Selection
    decision: Decision


def _wait(pair: Pair, at: UtcDatetime, code: WaitCode, *details: str) -> Decision:
    return Decision(
        pair=pair,
        decision_time=at,
        reasons=tuple(WaitReason(code=code, detail=d) for d in details),
    )


class AdaptiveEntryEvaluator:
    def __init__(self, selector: StrategySelector, trend_pullback: EntryEvaluator) -> None:
        self._selector = selector
        self._trend_pullback = trend_pullback

    def evaluate(
        self,
        candles_15m: Sequence[Candle],
        candles_1h: Sequence[Candle],
        regime: RegimeResult,
        *,
        pair: Pair,
        decision_time: UtcDatetime,
        ml: MlVerdict | None = None,
    ) -> AdaptiveDecision:
        selection = self._selector.select(regime)
        inner = self._trend_pullback.evaluate(
            candles_15m, candles_1h, regime, pair=pair, decision_time=decision_time
        )
        return AdaptiveDecision(
            selection=selection,
            decision=self._combine(selection, inner, regime, pair, decision_time, ml),
        )

    @staticmethod
    def _combine(
        selection: Selection,
        inner: Decision,
        regime: RegimeResult,
        pair: Pair,
        decision_time: UtcDatetime,
        ml: MlVerdict | None,
    ) -> Decision:
        if not selection.selected:
            return _wait(
                pair,
                decision_time,
                WaitCode.STRATEGY_NOT_SELECTED,
                *(f"{r.code.value}: {r.detail}" for r in selection.reasons),
            )
        if (
            selection.pair != pair
            or selection.candle_close_time != regime.candle_close_time
            or selection.strategy_id != STRATEGY_ID
        ):
            return _wait(
                pair,
                decision_time,
                WaitCode.STRATEGY_NOT_SELECTED,
                "selection does not match this pair, candle or a runnable strategy",
            )
        if inner.action is not Action.SETUP:
            return inner
        if ml is None:
            return inner
        if ml.pair != pair or ml.decision_time != decision_time:
            return _wait(
                pair, decision_time, WaitCode.ML_VETO, "ML verdict is for another pair or instant"
            )
        if ml.block:
            return _wait(pair, decision_time, WaitCode.ML_ANOMALY_BLOCK, ml.detail)
        if ml.veto:
            return _wait(pair, decision_time, WaitCode.ML_VETO, ml.detail)
        return inner


__all__ = ["AdaptiveDecision", "AdaptiveEntryEvaluator", "MlVerdict"]
