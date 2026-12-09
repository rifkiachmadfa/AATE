"""Assembly of the live stack (M8a/M8b). ``assemble_live`` takes already-built exchange objects, so
tests inject fakes; ``cli`` builds the real Indodax clients. Modes:

- ``shadow`` (default): live public data and read-only private data; orders pass through the pilot
  guard and are only LOGGED to ``shadow_orders.jsonl``. No trade client exists in this mode.
- ``live``: real orders, only when ``execution.live_orders_enabled`` is true AND the caller passes
  an explicit arming confirmation (checked in the CLI against ``arming_phrase``).
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from pathlib import Path
from typing import cast

from aate.accounting import WIB_OFFSET_MINUTES, DayBoundary
from aate.config.models import AppConfig
from aate.domain.errors import ConfigError
from aate.exchange.market_data import MarketDataSource
from aate.exchange.order_gateway import OrderGateway
from aate.exchange.private_source import PrivateReadSource
from aate.exchange.timing import WallClock
from aate.live.daemon import LiveDaemon
from aate.live.guard import (
    GuardedGateway,
    HaltController,
    LiveExchange,
    ShadowGateway,
    entries_today,
    open_entry_notional,
)
from aate.live.monitor import HaltMonitor
from aate.live.ops import AlertSink, OpsMonitor
from aate.marketdata.candles import CandleService
from aate.marketdata.store import CandleStore
from aate.orchestration import Journal, MlAdvisor, TickRecord
from aate.paper import LiveMarketView, SqliteJournal, StackSettings, build_stack
from aate.strategy import StrategyRegistry


class Mode(StrEnum):
    SHADOW = "shadow"
    LIVE = "live"


def _records_of(journal: object) -> Callable[[], Sequence[TickRecord]]:
    """Tick records of a journal: a method on SqliteJournal, a list on MemoryJournal."""
    records = getattr(journal, "records", None)
    if callable(records):
        return cast("Callable[[], Sequence[TickRecord]]", records)
    if records is not None:
        return lambda: list(records)
    return lambda: []


def _paper_records(paper_dir: str) -> Callable[[], Sequence[TickRecord]]:
    """Paper journal by convention ``<paper.state_dir>/journal.db``; empty when it does not exist
    (never created here), which the report states as 'paper journal not found'."""
    path = Path(paper_dir) / "journal.db"

    def read() -> Sequence[TickRecord]:
        if not path.exists():
            return []
        paper_journal = SqliteJournal(path)
        try:
            return paper_journal.records()
        finally:
            paper_journal.close()

    return read


@dataclass
class LiveBundle:
    daemon: LiveDaemon
    halt: HaltController
    guard: GuardedGateway
    mode: Mode


def assemble_live(
    *,
    app: AppConfig,
    mode: Mode,
    public: MarketDataSource,
    reader: PrivateReadSource,
    trade: OrderGateway | None,
    store: CandleStore,
    wall_clock: WallClock,
    registry: StrategyRegistry | None = None,
    journal: Journal | None = None,
    ml: MlAdvisor | None = None,
    extra_sinks: Sequence[AlertSink] = (),
) -> LiveBundle:
    pilot, paper, md = app.pilot, app.paper, app.market_data
    if pilot is None or paper is None or md is None or app.execution is None:
        raise ConfigError("live needs [pilot], [paper], [market_data] and [execution]")
    state_dir = Path(pilot.state_dir)
    halt = HaltController(state_dir)

    if mode is Mode.LIVE:
        if trade is None:
            raise ConfigError("live mode needs a trade gateway")
        if not app.execution.live_orders_enabled:
            raise ConfigError("live mode needs execution.live_orders_enabled = true")
        if app.pilot_criteria is None:
            raise ConfigError("live mode needs [pilot_criteria]: declare success/abort BEFORE")
        inner: OrderGateway = trade
        orders_enabled = True
    else:
        inner = ShadowGateway(state_dir / "shadow_orders.jsonl")  # trade client is ignored
        orders_enabled = True  # the sink is the shadow gateway; nothing can reach an exchange

    snapshot = public.get_pairs()
    infos = {i.pair.id: i for i in snapshot.pairs}
    pairs, rules = [], {}
    for pid in pilot.pairs:
        info = infos.get(pid)
        if info is None or not info.trading_enabled:
            raise ConfigError(f"pilot pair {pid} is unknown or not tradable on the exchange")
        pairs.append(info.pair)
        rules[pid] = info.rules

    guard = GuardedGateway(inner, pilot, halt)
    exchange = LiveExchange(guard, reader)
    now = wall_clock.utcnow()
    market = LiveMarketView(
        store,
        public,
        window_candles=md.history_lookback_candles,
        max_candle_age_seconds=pilot.max_candle_age_seconds,
    )
    tick_journal = journal or SqliteJournal(state_dir / "journal.db")
    stack = build_stack(
        app=app,
        registry=registry or StrategyRegistry.from_config(app.strategy_registry),
        rules=rules,
        pairs=pairs,
        market=market,
        exchange=exchange,
        clock=wall_clock,
        state_dir=state_dir,
        settings=StackSettings(
            WIB_OFFSET_MINUTES, paper.exit_slippage_bps, paper.quantity_tolerance
        ),
        journal=tick_journal,
        first_run_at=now,
        ml=ml,
        live_orders_enabled=orders_enabled,
        entry_gate=halt.gate,
    )
    day = DayBoundary(WIB_OFFSET_MINUTES)
    guard.bind(
        lambda exclude: open_entry_notional(stack.positions, stack.execution, exclude),
        lambda: entries_today(stack.positions, day.day_of, day.day_of(wall_clock.utcnow())),
    )
    candles = CandleService(
        public,
        store,
        wall_clock,
        max_candles_per_request=md.max_candles_per_request,
        history_lookback_candles=md.history_lookback_candles,
        max_clock_skew=timedelta(seconds=float(app.exchange.max_quote_age_seconds)),
    )
    daemon = LiveDaemon(
        stack=stack,
        account=reader,
        pilot=pilot,
        halt=halt,
        monitor=HaltMonitor(pilot, app.risk, app.fees, paper, halt),  # type: ignore[arg-type]
        market=market,
        candles=candles,
        pairs=pairs,
        rules=rules,
        quantity_tolerance=paper.quantity_tolerance,
        require_trading=mode is Mode.LIVE,
        ops=OpsMonitor(
            state_dir=state_dir,
            mode=mode.value,
            pilot=pilot,
            fees=app.fees,
            paper=paper,
            day=day,
            records_fn=_records_of(tick_journal),
            paper_records_fn=_paper_records(paper.state_dir),
            extra_sinks=extra_sinks,
        ),
    )
    return LiveBundle(daemon, halt, guard, mode)


__all__ = ["LiveBundle", "Mode", "assemble_live"]
