"""Assembly of the paper-trading runner on REAL public data (M7h).

``assemble_paper`` takes an already-built public data source, so tests inject a fake and the CLI
builds the real ``IndodaxPublicClient``. Paper needs NO API key: it reads public candles and
order books only and fills against a ``SimulatedGateway``. The ``CandleService`` is wired as the
daemon's ``refresh`` (it was a no-op default before M7h), so every 15m tick first syncs the
15m/1h/4h candles of the paper pairs. A failed or partial sync leaves old candles; the market
view then reports stale data and no entry is made (fail-closed).

``research_candidates`` is the ADR-026/027 path: paper must be able to evaluate a ``candidate``
strategy, because paper evidence is what promotes it. It is explicit, recorded in
``paper_meta.json`` and cannot change mid-observation. It never touches the live registry.
"""

import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from aate.accounting import WIB_OFFSET_MINUTES
from aate.backtest import research_registry
from aate.config.models import AppConfig
from aate.domain.errors import ConfigError
from aate.domain.market import Pair
from aate.domain.marketdata import Timeframe
from aate.exchange.market_data import MarketDataSource
from aate.exchange.timing import WallClock
from aate.marketdata.candles import CandleService
from aate.marketdata.store import CandleStore
from aate.orchestration import Journal, MlAdvisor, TickRecord
from aate.paper.daemon import PaperDaemon
from aate.paper.journal import SqliteJournal
from aate.paper.market import LiveMarketView
from aate.paper.stack import StackSettings, build_stack
from aate.simulation import SimClock, SimulatedGateway, SimulationConfig
from aate.strategy import StrategyRegistry

_TFS = (Timeframe.M15, Timeframe.H1, Timeframe.H4)
_META = "paper_meta.json"


@dataclass
class PaperBundle:
    daemon: PaperDaemon
    sim: SimulatedGateway
    clock: SimClock
    journal: SqliteJournal
    state_dir: Path
    pairs: tuple[Pair, ...]
    started_at: datetime
    research_candidates: bool


class _TeeJournal:
    """Writes every tick record to the real journal, then to an optional display hook. The hook
    can never break or delay-fail the journal write (its errors are swallowed)."""

    def __init__(self, inner: Journal, hook: Callable[[TickRecord], None] | None) -> None:
        self._inner = inner
        self._hook = hook

    def record(self, record: TickRecord) -> None:
        self._inner.record(record)
        if self._hook is not None:
            try:
                self._hook(record)
            except Exception:  # noqa: BLE001 - display only
                pass


def _sync(candles: CandleService, pairs: list[Pair]) -> None:
    candles.sync_many(pairs, _TFS)  # per-item failures are logged by the service, not raised


def floor_15m(now: datetime) -> datetime:
    """Latest 15m boundary at or before ``now`` (the simulated clock only moves forward, and the
    daemon ticks on boundaries, so the daemon must start AT a boundary, never after one)."""
    return datetime.fromtimestamp((int(now.timestamp()) // 900) * 900, tz=now.tzinfo)


def read_meta(state_dir: Path) -> dict[str, object] | None:
    path = state_dir / _META
    return json.loads(path.read_text()) if path.exists() else None


def _write_meta(state_dir: Path, body: dict[str, object]) -> None:
    tmp = state_dir / (_META + ".tmp")
    tmp.write_text(json.dumps(body, indent=2))
    os.replace(tmp, state_dir / _META)


def assemble_paper(
    *,
    app: AppConfig,
    public: MarketDataSource,
    store: CandleStore,
    wall_clock: WallClock,
    pair_ids: tuple[str, ...],
    research_candidates: bool = False,
    registry: StrategyRegistry | None = None,
    ml: MlAdvisor | None = None,
    on_record: Callable[[TickRecord], None] | None = None,
) -> PaperBundle:
    paper, md = app.paper, app.market_data
    if paper is None or md is None:
        raise ConfigError("paper needs [paper] and [market_data]")
    if not pair_ids:
        raise ConfigError("paper needs at least one pair")
    state_dir = Path(paper.state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)

    snapshot = public.get_pairs()
    infos = {i.pair.id: i for i in snapshot.pairs}
    pairs: list[Pair] = []
    rules = {}
    for pid in pair_ids:
        info = infos.get(pid)
        if info is None or not info.trading_enabled:
            raise ConfigError(f"paper pair {pid} is unknown or not tradable on the exchange")
        pairs.append(info.pair)
        rules[pid] = info.rules

    now = wall_clock.utcnow()
    start_at = floor_15m(now)
    meta = read_meta(state_dir)
    if meta is None:
        started = start_at
        _write_meta(
            state_dir,
            {
                "started_at": started.isoformat(),
                "pairs": list(pair_ids),
                "research_candidates": research_candidates,
            },
        )
    else:  # a restart: the observation run must stay the same run
        if meta["pairs"] != list(pair_ids) or meta["research_candidates"] != research_candidates:
            raise ConfigError(
                "paper_meta.json differs from this run's pairs/research flag; a paper "
                "observation must not change mid-run (archive state_dir to start a new one)"
            )
        started = datetime.fromisoformat(str(meta["started_at"]))

    base = registry or StrategyRegistry.from_config(app.strategy_registry)
    reg = research_registry(base) if research_candidates else base

    clock = SimClock(start_at)
    sim = SimulatedGateway(
        SimulationConfig(fees=app.fees, participation_rate=paper.participation_rate),
        clock,
        {"idr": paper.initial_capital},
        {p: rules[p.id] for p in pairs},
    )
    market = LiveMarketView(
        store,
        public,
        window_candles=md.history_lookback_candles,
        max_candle_age_seconds=paper.max_candle_age_seconds,
    )
    journal = SqliteJournal(state_dir / "journal.db")
    stack = build_stack(
        app=app,
        registry=reg,
        rules=rules,
        pairs=pairs,
        market=market,
        exchange=sim,
        clock=clock,
        state_dir=state_dir,
        settings=StackSettings(
            WIB_OFFSET_MINUTES, paper.exit_slippage_bps, paper.quantity_tolerance
        ),
        journal=_TeeJournal(journal, on_record),
        first_run_at=start_at,
        ml=ml,
    )
    candles = CandleService(
        public,
        store,
        wall_clock,  # the REAL clock: candle closing is decided against exchange time
        max_candles_per_request=md.max_candles_per_request,
        history_lookback_candles=md.history_lookback_candles,
        max_clock_skew=timedelta(seconds=float(app.exchange.max_quote_age_seconds)),
    )
    daemon = PaperDaemon(
        stack=stack,
        sim=sim,
        clock=clock,
        market=market,
        store=store,
        pairs=pairs,
        rules=rules,
        state_dir=state_dir,
        refresh=lambda _now: _sync(candles, pairs),
    )
    return PaperBundle(
        daemon, sim, clock, journal, state_dir, tuple(pairs), started, research_candidates
    )


__all__ = ["PaperBundle", "assemble_paper", "floor_15m", "read_meta"]
