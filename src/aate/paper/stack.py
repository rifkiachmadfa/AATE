"""Builds the trading stack on FILE-backed SQLite (M7f/M7g) so a restart can recover from disk.

Same ``TradingLoop`` as the backtest (M7d); only the stores differ (files, not ``:memory:``).
The exchange side is whatever ``gateway`` is: ``SimulatedGateway`` in paper mode.
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Protocol

from aate.accounting import DailyPnLTracker, DayBoundary, SqliteAccountingStore
from aate.config.models import AppConfig
from aate.domain.errors import ConfigError, DataValidationError
from aate.domain.market import Pair, PairRules
from aate.exchange.order_gateway import OrderGateway
from aate.exchange.private_source import PrivateReadSource
from aate.exchange.timing import WallClock
from aate.execution import ExecutionManager, OrderLedger, PositionManager, SqliteExecutionStore
from aate.orchestration import Journal, MarketView, MlAdvisor, PairProvider, TradingLoop
from aate.reconciliation.reconciler import Reconciler
from aate.risk import RiskEngine
from aate.strategy import (
    AdaptiveEntryEvaluator,
    EntryEvaluator,
    SqliteReentryStateStore,
    SqliteSelectorStateStore,
    StrategyRegistry,
    StrategySelector,
)


class Exchange(OrderGateway, PrivateReadSource, Protocol):
    """Order gateway plus private reads in one object (``SimulatedGateway`` is both)."""


@dataclass(frozen=True)
class StackSettings:
    utc_offset_minutes: int
    exit_slippage_bps: Decimal
    quantity_tolerance: Decimal


@dataclass
class Stack:
    loop: TradingLoop
    execution: ExecutionManager
    positions: PositionManager
    tracker: DailyPnLTracker
    reconciler: Reconciler


def build_stack(
    *,
    app: AppConfig,
    registry: StrategyRegistry,
    rules: Mapping[str, PairRules],
    pairs: Sequence[Pair],
    market: MarketView,
    exchange: Exchange,
    clock: WallClock,
    state_dir: Path,
    settings: StackSettings,
    journal: Journal,
    first_run_at: datetime,
    ml: MlAdvisor | None = None,
    live_orders_enabled: bool = True,
    entry_gate: Callable[[], str | None] | None = None,
    pair_provider: PairProvider | None = None,
) -> Stack:
    """Open (or re-open) every store under ``state_dir``. Re-opening is a restart: nothing is
    re-initialized, and the caller then runs ``positions.recover`` before the first tick."""
    for name in ("market_data", "features", "regime", "trend_pullback", "reentry", "selector"):
        if getattr(app, name) is None:
            raise ConfigError(f"stack needs config section: {name}")
    for name in ("risk", "exits", "execution"):
        if getattr(app, name) is None:
            raise ConfigError(f"stack needs config section: {name}")
    assert app.market_data and app.features and app.regime and app.trend_pullback
    assert app.reentry and app.selector and app.risk and app.exits and app.execution
    state_dir.mkdir(parents=True, exist_ok=True)
    window = app.market_data.history_lookback_candles

    reentry = SqliteReentryStateStore(state_dir / "reentry.db")
    try:
        reentry.initialize(first_run_at - timedelta(hours=2))
    except DataValidationError as exc:
        if "already initialized" not in str(exc):
            raise  # any other store failure is real; only a restart is expected here
    reconciler = Reconciler(exchange, wall_clock=clock)
    # Paper keeps the default True (simulated exchange). M8 passes the real, armed decision.
    exec_cfg = app.execution.model_copy(update={"live_orders_enabled": live_orders_enabled})
    store = SqliteExecutionStore(state_dir / "execution.db")
    execution = ExecutionManager(
        exchange,
        reconciler,
        OrderLedger(),
        store,
        reentry,
        exec_cfg,
    )
    positions = PositionManager(execution, store, reentry, exec_cfg)
    tracker = DailyPnLTracker(
        SqliteAccountingStore(state_dir / "accounting.db"),
        DayBoundary(settings.utc_offset_minutes),
        app.fees,
        exit_slippage_bps=settings.exit_slippage_bps,
        quantity_tolerance=settings.quantity_tolerance,
    )
    selector = StrategySelector(
        registry, SqliteSelectorStateStore(state_dir / "selector.db"), app.selector
    )
    inner = EntryEvaluator(
        reentry, app.trend_pullback, app.reentry, app.features, window_candles=window
    )
    loop = TradingLoop(
        pairs=pairs,
        rules=rules,
        market=market,
        account=exchange,
        reconciler=reconciler,
        tracker=tracker,
        execution=execution,
        positions=positions,
        evaluator=AdaptiveEntryEvaluator(selector, inner),
        risk=RiskEngine(app.risk, app.fees),
        risk_config=app.risk,
        fees=app.fees,
        features_config=app.features,
        regime_config=app.regime,
        exit_config=app.exits,
        window_candles=window,
        journal=journal,
        ml=ml,
        entry_gate=entry_gate,
        pair_provider=pair_provider,
    )
    return Stack(loop, execution, positions, tracker, reconciler)


__all__ = ["Exchange", "Stack", "StackSettings", "build_stack"]
