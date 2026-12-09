"""Shared fixtures for M8a-c tests (mock data only; no network)."""

import sys
from datetime import datetime
from decimal import Decimal as D
from pathlib import Path

_UNIT = Path(__file__).parents[1]
sys.path.insert(0, str(_UNIT / "paper"))
from paper_helpers import BTC, END, RULES, START, STEP, TICKS, make_env  # noqa: E402
from test_backtest_engine import _app, _registry  # noqa: E402

from aate.config import PaperConfig, PilotConfig, PilotCriteriaConfig  # noqa: E402
from aate.domain import OrderBook, PairInfo, PairsSnapshot  # noqa: E402

__all__ = [
    "BTC",
    "END",
    "RULES",
    "START",
    "STEP",
    "TICKS",
    "make_env",
    "_app",
    "_registry",
    "pilot",
    "paper",
    "criteria",
]


def pilot(state_dir: str = "x", **over) -> PilotConfig:  # noqa: ANN003
    base = {
        "pairs": ("btc_idr",),
        "allocation_cap_quote": "500000",
        "max_order_notional_quote": "300000",
        "max_entries_per_day": 3,
        "state_dir": state_dir,
        "max_candle_age_seconds": "1800",
        "tick_margin_seconds": "20",
        "max_unclean_ticks": 2,
        "max_api_error_ticks": 2,
        "max_stale_ticks": 2,
        "slippage_tolerance_bps": "20",
        "fee_tolerance_percent": "0.05",
        "heartbeat_interval_seconds": "60",
        "heartbeat_stale_seconds": "300",
    }
    return PilotConfig.model_validate({**base, **over})


def criteria(**over) -> PilotCriteriaConfig:  # noqa: ANN003
    base = {
        "min_days": 14,
        "max_days": 28,
        "min_closed_trades": 10,
        "abort_cumulative_loss_percent": "5",
        "abort_max_auto_halts": 3,
    }
    return PilotCriteriaConfig.model_validate({**base, **over})


def paper() -> PaperConfig:
    return PaperConfig.model_validate(
        {
            "observation_days": 14,
            "min_closed_trades": 30,
            "state_dir": "x",
            "initial_capital": "900000",
            "participation_rate": "0.1",
            "exit_slippage_bps": "10",
            "quantity_tolerance": "0.00000001",
            "max_candle_age_seconds": "1800",
        }
    )


class FakePublic:
    """Public data source over the test candle store: no network, a book from the env market."""

    def __init__(self, env, enabled: bool = True) -> None:  # noqa: ANN001
        self._env, self._enabled = env, enabled

    def get_server_time(self) -> datetime:
        return self._env.clock.utcnow()

    def get_pairs(self) -> PairsSnapshot:
        info = PairInfo(
            rules=RULES, exchange_id="btcidr", symbol="BTCIDR", ticker_id="btc_idr",
            trading_enabled=self._enabled,
        )  # fmt: skip
        return PairsSnapshot(pairs=(info,))

    def get_candles(self, pair, timeframe, *, start, end):  # noqa: ANN001, ANN201
        return ()

    def get_order_book(self, pair) -> OrderBook | None:  # noqa: ANN001
        return self._env.market.order_book(pair, self._env.clock.utcnow())


D = D  # re-export for tests
