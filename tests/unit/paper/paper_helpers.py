"""Shared harness for M7f/M7g: the real stack on FILE stores, a surviving simulated exchange."""

import sys
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal as D
from pathlib import Path

_TESTS = Path(__file__).parents[1]
sys.path.insert(0, str(_TESTS / "backtest"))
sys.path.insert(0, str(_TESTS / "execution"))
sys.path.insert(0, str(_TESTS / "strategy"))
from strategy_helpers import BTC, NOW, WINDOW  # noqa: E402
from test_backtest_engine import END, RULES, _app, _registry, _store  # noqa: E402

from aate.backtest import BookAssumptions, StoreMarketView  # noqa: E402
from aate.domain import Timeframe  # noqa: E402
from aate.paper import PaperDaemon, SqliteJournal, StackSettings, build_stack  # noqa: E402
from aate.simulation import SimClock, SimulatedGateway, SimulationConfig  # noqa: E402

STEP = Timeframe.M15.duration
START = NOW - 4 * STEP
TICKS = [START + i * STEP for i in range((END - START) // STEP + 1)]


@dataclass
class Env:
    tmp: Path
    store: object
    app: object
    clock: SimClock
    sim: SimulatedGateway
    market: object
    journal: SqliteJournal
    daemon: PaperDaemon | None = None
    stack: object = None


def make_env(tmp: Path, participation: str = "1", capital: str = "1000000", view=None) -> Env:
    store, app = _store(), _app()
    clock = SimClock(START)
    sim = SimulatedGateway(
        SimulationConfig(fees=app.fees, participation_rate=D(participation)),
        clock, {"idr": D(capital)}, {BTC: RULES},
    )  # fmt: skip
    market = view or StoreMarketView(
        store, {BTC.id: RULES},
        BookAssumptions(spread_bps=D("7"), depth_quote=D(100_000_000)), window_candles=WINDOW,
    )  # fmt: skip
    return Env(tmp, store, app, clock, sim, market, SqliteJournal(tmp / "journal.db"))


def boot(env: Env, now: datetime) -> Env:
    """(Re)start the bot: new objects over the SAME files and the SAME exchange = a crash and
    restart. Returns the env with a fresh daemon whose ``start`` (recovery) already ran."""
    env.stack = build_stack(
        app=env.app, registry=_registry(), rules={BTC.id: RULES}, pairs=[BTC], market=env.market,
        exchange=env.sim, clock=env.clock, state_dir=env.tmp / "state",
        settings=StackSettings(420, D(0), D("0.00000001")), journal=env.journal,
        first_run_at=START,
    )  # fmt: skip
    env.daemon = PaperDaemon(
        stack=env.stack, sim=env.sim, clock=env.clock, market=env.market, store=env.store,
        pairs=[BTC], rules={BTC.id: RULES}, state_dir=env.tmp / "state",
    )  # fmt: skip
    env.daemon.start(now)
    return env
