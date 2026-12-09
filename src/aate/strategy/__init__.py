"""Trend-Pullback baseline, anti-FOMO checks and the re-entry guard (M2c). Never places orders."""

from aate.strategy.adaptive import AdaptiveDecision, AdaptiveEntryEvaluator, MlVerdict
from aate.strategy.models import (
    STRATEGY_ID,
    STRATEGY_VERSION,
    Action,
    Decision,
    ExitKind,
    ReentryState,
    Setup,
    SetupNotUsableError,
    WaitCode,
    WaitReason,
)
from aate.strategy.registry import (
    LookupCode,
    StrategyLookup,
    StrategyRegistry,
    StrategyRegistryError,
    StrategySpec,
    StrategyStatus,
)
from aate.strategy.selector import (
    Selection,
    SelectionCode,
    SelectionReason,
    StrategySelector,
)
from aate.strategy.selector_state import (
    SelectorState,
    SelectorStateStore,
    SqliteSelectorStateStore,
)
from aate.strategy.service import EntryEvaluator
from aate.strategy.state import ReentryStateStore, SqliteReentryStateStore
from aate.strategy.trend_pullback import evaluate_trend_pullback

__all__ = [
    "STRATEGY_ID",
    "STRATEGY_VERSION",
    "Action",
    "AdaptiveDecision",
    "AdaptiveEntryEvaluator",
    "Decision",
    "EntryEvaluator",
    "ExitKind",
    "LookupCode",
    "MlVerdict",
    "ReentryState",
    "ReentryStateStore",
    "Selection",
    "SelectionCode",
    "SelectionReason",
    "SelectorState",
    "SelectorStateStore",
    "Setup",
    "SetupNotUsableError",
    "SqliteReentryStateStore",
    "SqliteSelectorStateStore",
    "StrategySelector",
    "StrategyLookup",
    "StrategyRegistry",
    "StrategyRegistryError",
    "StrategySpec",
    "StrategyStatus",
    "WaitCode",
    "WaitReason",
    "evaluate_trend_pullback",
]
