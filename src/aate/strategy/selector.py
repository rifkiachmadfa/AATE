"""Strategy Selector: hysteresis and cooldown on top of the registry (M5b). Never places orders.

Asymmetric by design. LEAVING a strategy is immediate: any regime change, a blocked/defensive
regime or a missing validated mapping deactivates it at once (the safe direction). ACTIVATING a
strategy needs ALL of: regime persistence, a minimum heuristic regime score, and a cooldown since
the last deactivation. A pair with no stored state starts its cooldown now, so a deleted state
file never makes a strategy selectable sooner. Unreadable or unwritable state means WAIT.

Call ``select`` for EVERY regime result so deactivations are recorded. The score is the regime
detector's uncalibrated heuristic, not a probability. The selection only says which validated
strategy may handle the regime; it is not a trade signal and never bypasses the Risk Engine.
"""

from datetime import datetime, timedelta
from enum import StrEnum

from pydantic import Field, model_validator

from aate.config import SelectorConfig
from aate.domain.base import DomainModel
from aate.domain.errors import DataValidationError
from aate.domain.market import Pair
from aate.domain.types import UtcDatetime
from aate.regime import Regime, RegimeResult
from aate.strategy.registry import LookupCode, StrategyLookup, StrategyRegistry
from aate.strategy.selector_state import SelectorState, SelectorStateStore

_CANDLE = timedelta(minutes=15)


class SelectionCode(StrEnum):
    SELECTED = "selected"
    BLOCKED_REGIME = "blocked_regime"
    DEFENSIVE_REGIME = "defensive_regime"
    NO_VALIDATED_STRATEGY = "no_validated_strategy"
    PERSISTENCE_PENDING = "persistence_pending"
    LOW_CONFIDENCE = "low_confidence"
    COOLDOWN = "cooldown"
    STALE_INPUT = "stale_input"
    STATE_UNAVAILABLE = "state_unavailable"


class SelectionReason(DomainModel):
    code: SelectionCode
    detail: str = Field(min_length=1)


class Selection(DomainModel):
    pair: Pair
    candle_close_time: UtcDatetime
    regime: Regime
    strategy_id: str | None = None
    strategy_version: str | None = None
    reasons: tuple[SelectionReason, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _check(self) -> "Selection":
        codes = {r.code for r in self.reasons}
        if self.strategy_id is not None:
            if codes != {SelectionCode.SELECTED} or self.strategy_version is None:
                raise ValueError("a selected strategy carries exactly the SELECTED reason")
        elif SelectionCode.SELECTED in codes:
            raise ValueError("SELECTED reason requires a strategy")
        return self

    @property
    def selected(self) -> bool:
        return self.strategy_id is not None


_LOOKUP_CODE = {
    LookupCode.BLOCKED_REGIME: SelectionCode.BLOCKED_REGIME,
    LookupCode.DEFENSIVE_REGIME: SelectionCode.DEFENSIVE_REGIME,
    LookupCode.NO_VALIDATED_STRATEGY: SelectionCode.NO_VALIDATED_STRATEGY,
}


def _wait(regime: RegimeResult, *reasons: SelectionReason) -> Selection:
    return Selection(
        pair=regime.pair,
        candle_close_time=regime.candle_close_time,
        regime=regime.regime,
        reasons=reasons,
    )


def decide(
    regime: RegimeResult,
    lookup: StrategyLookup,
    state: SelectorState | None,
    config: SelectorConfig,
) -> tuple[Selection, SelectorState | None]:
    """Pure transition. Returns the selection and the state to persist (None = leave as is)."""
    close = regime.candle_close_time
    if state is not None and close < state.last_seen_close_time:
        return _wait(
            regime, SelectionReason(code=SelectionCode.STALE_INPUT, detail="older candle")
        ), None

    spec = lookup.strategy if lookup.selected else None
    still_active = (
        spec is not None
        and state is not None
        and state.active_regime is regime.regime
        and state.active_strategy_id == spec.strategy_id
    )
    # Cooldown origin, fixed BEFORE the gates so that the candle that deactivates a strategy
    # already counts. No history: the cooldown starts now (fail-closed).
    deactivated: datetime | None
    if state is None or (state.active_strategy_id is not None and not still_active):
        deactivated = close
    else:
        deactivated = state.last_deactivated_at

    new_id: str | None = None
    selection: Selection
    if spec is None:
        selection = _wait(
            regime, SelectionReason(code=_LOOKUP_CODE[lookup.code], detail=lookup.detail)
        )
    elif still_active:
        new_id = spec.strategy_id
        selection = _selected(regime, spec.strategy_id, spec.version, lookup.detail)
    else:
        reasons = _gates(regime, deactivated, config)
        if reasons:
            selection = _wait(regime, *reasons)
        else:
            new_id = spec.strategy_id
            selection = _selected(regime, spec.strategy_id, spec.version, lookup.detail)

    new_state = SelectorState(
        pair=regime.pair,
        active_regime=regime.regime,
        active_strategy_id=new_id,
        last_deactivated_at=deactivated,
        last_seen_close_time=close,
    )
    return selection, new_state


def _selected(regime: RegimeResult, strategy_id: str, version: str, detail: str) -> Selection:
    return Selection(
        pair=regime.pair,
        candle_close_time=regime.candle_close_time,
        regime=regime.regime,
        strategy_id=strategy_id,
        strategy_version=version,
        reasons=(SelectionReason(code=SelectionCode.SELECTED, detail=detail),),
    )


def _gates(
    regime: RegimeResult, origin: datetime | None, config: SelectorConfig
) -> list[SelectionReason]:
    reasons: list[SelectionReason] = []
    if regime.persistence_candles < config.min_persistence_candles:
        reasons.append(
            SelectionReason(
                code=SelectionCode.PERSISTENCE_PENDING,
                detail=f"{regime.persistence_candles} < {config.min_persistence_candles} candles",
            )
        )
    score = regime.uncalibrated_score
    if score is None or score < config.min_regime_score:
        reasons.append(
            SelectionReason(
                code=SelectionCode.LOW_CONFIDENCE,
                detail=f"regime score {score} < {config.min_regime_score}",
            )
        )
    if origin is not None:
        until = origin + config.switch_cooldown_candles * _CANDLE
        if regime.candle_close_time < until:
            reasons.append(
                SelectionReason(
                    code=SelectionCode.COOLDOWN, detail=f"cooldown until {until.isoformat()}"
                )
            )
    return reasons


class StrategySelector:
    def __init__(
        self,
        registry: StrategyRegistry,
        store: SelectorStateStore | None,
        config: SelectorConfig,
    ) -> None:
        """``store=None`` (it could not be opened) means every selection is WAIT."""
        self._registry = registry
        self._store = store
        self._config = config

    def select(self, regime: RegimeResult) -> Selection:
        if self._store is None:
            return _unavailable(regime, "no state store")
        try:
            state = self._store.load(regime.pair)
            selection, new_state = decide(
                regime, self._registry.lookup(regime.regime), state, self._config
            )
            if new_state is not None:
                self._store.save(new_state)
        except DataValidationError as exc:
            return _unavailable(regime, str(exc))
        return selection


def _unavailable(regime: RegimeResult, detail: str) -> Selection:
    return _wait(regime, SelectionReason(code=SelectionCode.STATE_UNAVAILABLE, detail=detail))


__all__ = ["Selection", "SelectionCode", "SelectionReason", "StrategySelector", "decide"]
