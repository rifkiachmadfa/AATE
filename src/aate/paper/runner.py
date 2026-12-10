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
from aate.execution import PositionState
from aate.execution.positions import ExitReason
from aate.features.engine import FeatureEngine
from aate.marketdata.candles import CandleService
from aate.marketdata.store import CandleStore
from aate.marketdata.universe import UniverseScanner
from aate.orchestration import Journal, MlAdvisor, TickRecord
from aate.paper.daemon import PaperDaemon
from aate.paper.journal import SqliteJournal
from aate.paper.market import LiveMarketView
from aate.paper.stack import StackSettings, build_stack
from aate.scanner import (
    ScannerService,
    SqliteLifecycleStore,
    SqliteScanStore,
    WatchlistFeed,
    WatchlistManager,
    scanner_config_hash,
    watchlist_config_hash,
)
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
    feed: WatchlistFeed | None = None  # M9f: set when pairs are chosen by the scanner
    stores: tuple[object, ...] = ()  # closeables owned by the bundle (scanner/lifecycle DBs)

    @property
    def auto_pairs(self) -> bool:
        return self.feed is not None

    def close(self) -> None:
        self.journal.close()
        for store in self.stores:
            close = getattr(store, "close", None)
            if callable(close):
                close()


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
    auto_pairs: bool = False,
    research_candidates: bool = False,
    registry: StrategyRegistry | None = None,
    ml: MlAdvisor | None = None,
    on_record: Callable[[TickRecord], None] | None = None,
) -> PaperBundle:
    paper, md = app.paper, app.market_data
    if paper is None or md is None:
        raise ConfigError("paper needs [paper] and [market_data]")
    if auto_pairs:
        if pair_ids:
            raise ConfigError("--pairs auto cannot be combined with explicit pair ids")
        for name in ("scanner", "watchlist", "universe", "features", "regime"):
            if getattr(app, name) is None:
                raise ConfigError(f"--pairs auto needs the [{name}] config section")
    elif not pair_ids:
        raise ConfigError("paper needs at least one pair")
    state_dir = Path(paper.state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)

    snapshot = public.get_pairs()
    infos = {i.pair.id: i for i in snapshot.pairs}
    pairs: list[Pair] = []
    rules = {}
    if auto_pairs:  # rules for EVERY tradable IDR pair: the watchlist can pick any of them
        for pid, known in infos.items():
            if known.pair.is_idr and known.trading_enabled:
                rules[pid] = known.rules
    for pid in pair_ids:
        info = infos.get(pid)
        if info is None or not info.trading_enabled:
            raise ConfigError(f"paper pair {pid} is unknown or not tradable on the exchange")
        pairs.append(info.pair)
        rules[pid] = info.rules

    now = wall_clock.utcnow()
    start_at = floor_15m(now)
    meta = read_meta(state_dir)
    lock: dict[str, object] = (
        {
            # M9f: an auto run locks the scanner/lifecycle CONFIG, not the pair list (which moves).
            "pairs": "auto",
            "scanner_config_hash": scanner_config_hash(app.scanner),  # type: ignore[arg-type]
            "watchlist_config_hash": watchlist_config_hash(app.watchlist),  # type: ignore[arg-type]
        }
        if auto_pairs
        else {"pairs": list(pair_ids)}
    )
    if meta is None:
        started = start_at
        _write_meta(
            state_dir,
            {
                "started_at": started.isoformat(),
                **lock,
                "research_candidates": research_candidates,
            },
        )
    else:  # a restart: the observation run must stay the same run
        same = all(meta.get(k) == v for k, v in lock.items())
        if auto_pairs and meta.get("pairs") != "auto":
            same = False
        if not same or meta["research_candidates"] != research_candidates:
            raise ConfigError(
                "paper_meta.json differs from this run's pairs/scanner config/research flag; a "
                "paper observation must not change mid-run (archive state_dir to start a new one)"
            )
        started = datetime.fromisoformat(str(meta["started_at"]))

    base = registry or StrategyRegistry.from_config(app.strategy_registry)
    reg = research_registry(base) if research_candidates else base

    clock = SimClock(start_at)
    sim = SimulatedGateway(
        SimulationConfig(fees=app.fees, participation_rate=paper.participation_rate),
        clock,
        {"idr": paper.initial_capital},
        {infos[pid].pair: r for pid, r in rules.items()},
    )
    market = LiveMarketView(
        store,
        public,
        window_candles=md.history_lookback_candles,
        max_candle_age_seconds=paper.max_candle_age_seconds,
    )
    journal = SqliteJournal(state_dir / "journal.db")
    candles = CandleService(
        public,
        store,
        wall_clock,  # the REAL clock: candle closing is decided against exchange time
        max_candles_per_request=md.max_candles_per_request,
        history_lookback_candles=md.history_lookback_candles,
        max_clock_skew=timedelta(seconds=float(app.exchange.max_quote_age_seconds)),
    )
    feed: WatchlistFeed | None = None
    stores: list[object] = []
    if auto_pairs:
        assert app.scanner and app.watchlist and app.universe and app.features and app.regime
        scan_store = SqliteScanStore(state_dir / "scans.db")
        life_store = SqliteLifecycleStore(state_dir / "watchlist.db")
        stores = [scan_store, life_store]
        scanner = ScannerService(
            public,
            UniverseScanner(public, app.universe, app.fees, wall_clock),
            candles,
            FeatureEngine(app.features, window_candles=md.history_lookback_candles),
            scanner_cfg=app.scanner,
            universe_cfg=app.universe,
            regime_cfg=app.regime,
            fees=app.fees,
            wall_clock=wall_clock,
            window_candles=md.history_lookback_candles,
            recorder=scan_store,
        )
        feed = WatchlistFeed(
            scanner,
            WatchlistManager(app.watchlist, app.scanner, life_store),
            interval_seconds=app.scanner.scan_interval_seconds,
            wall_clock=wall_clock,
        )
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
        pair_provider=feed,
    )
    refresh = lambda _now: _sync(candles, pairs)  # noqa: E731
    pairs_fn = None
    if feed is not None:
        feed.attach(
            held=lambda: stack.loop.held_pairs(),
            stop_outs=lambda: [
                (p.position_id, p.pair, p.closed_at or p.created_at)
                for p in stack.positions.positions()
                if p.state is PositionState.CLOSED and p.exit_reason is ExitReason.STOP
            ],
        )
        auto_feed = feed

        def refresh(now: datetime) -> None:
            auto_feed.refresh(now)  # never raises; failure = no new entries
            # data for every monitored pair (members + held): 15m for entries and protection
            _sync(candles, list(auto_feed.manager.monitored(stack.loop.held_pairs())))

        pairs_fn = lambda now: auto_feed.manager.monitored(stack.loop.held_pairs())  # noqa: E731,ARG005
    daemon = PaperDaemon(
        stack=stack,
        sim=sim,
        clock=clock,
        market=market,
        store=store,
        pairs=pairs,
        rules=rules,
        state_dir=state_dir,
        refresh=refresh,
        pairs_fn=pairs_fn,
    )
    return PaperBundle(
        daemon,
        sim,
        clock,
        journal,
        state_dir,
        tuple(pairs),
        started,
        research_candidates,
        feed,
        tuple(stores),
    )


__all__ = ["PaperBundle", "assemble_paper", "floor_15m", "read_meta"]
