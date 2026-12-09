"""End-to-end backtest over the real TradingLoop (M7d)."""

from aate.backtest.engine import (
    BacktestAssumptions,
    BacktestMetrics,
    BacktestResult,
    BacktestSetup,
    TradeResult,
    research_registry,
    run_backtest,
)
from aate.backtest.market import BookAssumptions, StoreMarketView

__all__ = [
    "BacktestAssumptions",
    "BacktestMetrics",
    "BacktestResult",
    "BacktestSetup",
    "BookAssumptions",
    "StoreMarketView",
    "TradeResult",
    "research_registry",
    "run_backtest",
]
