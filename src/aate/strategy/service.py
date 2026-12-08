"""Joins the pure Trend-Pullback evaluator with the persistent re-entry state (M2c).

Call ``evaluate`` for EVERY regime result, not only TREND_UP: this is where an ABNORMAL label is
recorded so that its cooldown outlives the condition and a restart.
"""

from collections.abc import Sequence
from datetime import datetime

from aate.config import FeaturesConfig, ReentryConfig, TrendPullbackConfig
from aate.domain.errors import DataValidationError
from aate.domain.market import Pair
from aate.domain.marketdata import Candle
from aate.regime import Regime, RegimeResult
from aate.strategy.models import Decision, ReentryState
from aate.strategy.state import ReentryStateStore
from aate.strategy.trend_pullback import evaluate_trend_pullback


class EntryEvaluator:
    def __init__(
        self,
        store: ReentryStateStore | None,
        config: TrendPullbackConfig,
        reentry_config: ReentryConfig,
        features_config: FeaturesConfig,
        *,
        window_candles: int,
    ) -> None:
        """``store=None`` (it could not be opened) means every decision is WAIT."""
        self._store = store
        self._config = config
        self._reentry = reentry_config
        self._features = features_config
        self._window = window_candles
        # Abnormal observations not yet persisted; the pair stays blocked until they are.
        self._unrecorded: dict[Pair, datetime] = {}

    def evaluate(
        self,
        candles_15m: Sequence[Candle],
        candles_1h: Sequence[Candle],
        regime: RegimeResult,
        *,
        pair: Pair,
        decision_time: datetime,
    ) -> Decision:
        if regime.pair == pair and regime.regime is Regime.ABNORMAL:
            previous = self._unrecorded.get(pair, decision_time)
            self._unrecorded[pair] = max(previous, decision_time)
        return evaluate_trend_pullback(
            candles_15m,
            candles_1h,
            regime,
            self._state(pair),
            self._config,
            self._reentry,
            self._features,
            pair=pair,
            decision_time=decision_time,
            window_candles=self._window,
        )

    def _state(self, pair: Pair) -> ReentryState | None:
        if self._store is None:
            return None
        try:
            pending = self._unrecorded.get(pair)
            if pending is not None:
                self._store.record_abnormal(pair, pending)
                del self._unrecorded[pair]
            return self._store.load_state(pair)
        except DataValidationError:
            return None


__all__ = ["EntryEvaluator"]
