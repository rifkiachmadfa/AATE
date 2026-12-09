"""End-to-end backtest (M7d): the SAME ``TradingLoop`` as paper trading, run on a virtual clock
over a ``CandleStore``, filled by ``SimulatedGateway``.

Honest limits (a report on assumptions, never a profitability claim):
- Spread, depth and slippage are explicit assumptions; candles do not contain them.
- Fills follow ``SimulatedGateway`` (touch-only, no price improvement, volume participation cap).
- The Strategy Registry is passed in. The repo config marks Trend-Pullback ``candidate``, so with
  that registry every tick is WAIT unless ``research_candidates=True`` (ADR-026), which flags the
  result ``research_mode`` and is never validation evidence.
- All state lives in memory SQLite, so nothing here tests restart recovery (that is M7g).
"""

import hashlib
import json
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from aate.accounting import (
    WIB_OFFSET_MINUTES,
    DailyPnLTracker,
    DayBoundary,
    SqliteAccountingStore,
)
from aate.backtest.market import BookAssumptions, StoreMarketView
from aate.config.models import AppConfig
from aate.domain import Side
from aate.domain.base import DomainModel
from aate.domain.errors import ConfigError
from aate.domain.market import Pair, PairRules
from aate.domain.marketdata import Timeframe
from aate.domain.orders import Fill
from aate.domain.types import NonNegDec, PositiveDec
from aate.execution import ExecutionManager, OrderLedger, PositionManager, SqliteExecutionStore
from aate.execution.positions import Position, PositionState
from aate.marketdata.store import CandleStore
from aate.orchestration import MemoryJournal, MlAdvisor, Outcome, TickRecord, TradingLoop
from aate.reconciliation.reconciler import Reconciler
from aate.risk import RiskEngine
from aate.simulation import SimClock, SimulatedGateway, SimulationConfig
from aate.strategy import (
    AdaptiveEntryEvaluator,
    EntryEvaluator,
    SqliteReentryStateStore,
    SqliteSelectorStateStore,
    StrategyRegistry,
    StrategySelector,
    StrategyStatus,
)

_ZERO = Decimal(0)
_HUNDRED = Decimal(100)
_STEP = Timeframe.M15.duration


class BacktestAssumptions(DomainModel):
    """Every value is REQUIRED and an assumption. ``utc_offset_minutes`` fixes the trading-day
    boundary of the daily-loss breaker; default WIB (420), decided in ADR-026."""

    initial_capital: PositiveDec  # IDR
    spread_bps: NonNegDec
    depth_quote: PositiveDec
    participation_rate: PositiveDec
    exit_slippage_bps: NonNegDec  # used by the accounting tracker to value open holdings
    utc_offset_minutes: int = WIB_OFFSET_MINUTES  # ADR-026: trading day = WIB
    quantity_tolerance: NonNegDec


@dataclass(frozen=True)
class BacktestSetup:
    store: CandleStore
    app: AppConfig
    registry: StrategyRegistry
    rules: Mapping[str, PairRules]
    pairs: Sequence[Pair]
    start: datetime  # first decision instant (a 15m candle close)
    end: datetime  # last decision instant, inclusive
    assumptions: BacktestAssumptions
    # Research mode (ADR-026): treat `candidate` strategies as eligible for THIS run only. The
    # result is flagged and is never validation evidence; live code has no such switch.
    research_candidates: bool = False
    # Advisory ML (M7e comparison). None = rule-only. It can only veto/block (ADR-022).
    ml: MlAdvisor | None = None


class TradeResult(DomainModel):
    position_id: str
    pair: Pair
    regime: str | None
    opened_at: datetime
    closed_at: datetime | None
    net_pnl: Decimal
    entry_notional: Decimal
    fees: Decimal  # quote currency; base-currency buy fees valued at the fill price


class BacktestMetrics(DomainModel):
    steps: int
    blocked_steps: int  # ticks whose equity could not be established
    start_equity: Decimal
    end_equity: Decimal
    net_pnl: Decimal  # end equity (marked to market, net of exit costs) minus start equity
    return_pct: Decimal
    trades: int  # closed positions
    open_at_end: int
    wins: int
    expectancy: Decimal | None  # mean net PnL per closed trade
    profit_factor: Decimal | None  # gross wins / gross losses; None without losses
    max_drawdown_pct: Decimal
    exposure: Decimal  # share of steps with a live position
    turnover: Decimal  # filled notional / start equity
    fees_total: Decimal
    fee_drag_pct: Decimal  # fees / start equity, in percent
    entries_submitted: int
    strategy_switches: int  # tick-to-tick changes of the selected strategy, per pair
    ticks_by_regime: dict[str, int]
    pnl_by_regime: dict[str, Decimal]
    outcomes: dict[str, int]
    reject_counts: dict[str, int]  # reason code -> count (includes minimum-order rejections)


class BacktestResult(DomainModel):
    research_mode: bool
    config_hash: str
    data_hash: str
    metrics: BacktestMetrics
    trades: tuple[TradeResult, ...]
    result_hash: str


RESEARCH_EVIDENCE = "backtest-research-only: NOT validation evidence"


def research_registry(registry: StrategyRegistry) -> StrategyRegistry:
    """Backtest-only copy where candidates are selectable. Nothing is persisted or promoted."""
    return StrategyRegistry(
        tuple(
            spec
            if spec.status is StrategyStatus.VALIDATED
            else spec.model_copy(
                update={"status": StrategyStatus.VALIDATED, "evidence_ref": RESEARCH_EVIDENCE}
            )
            for spec in registry.specs
        )
    )


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _require(app: AppConfig) -> None:
    names = (
        "market_data", "features", "regime", "trend_pullback", "reentry", "selector", "risk",
        "exits", "execution",
    )  # fmt: skip
    missing = [n for n in names if getattr(app, n) is None]
    if missing:
        raise ConfigError(f"backtest needs config sections: {', '.join(missing)}")


def _data_hash(setup: BacktestSetup, window: int) -> str:
    h = hashlib.sha256()
    for pair in sorted(setup.pairs, key=lambda p: p.id):
        for tf in (Timeframe.M15, Timeframe.H1, Timeframe.H4):
            first = setup.start - (window + 1) * tf.duration
            for c in setup.store.load(pair, tf, start=first, end=setup.end):
                h.update(
                    f"{pair.id}|{tf.value}|{c.open_time.isoformat()}|{c.open}|{c.high}|{c.low}"
                    f"|{c.close}|{c.volume}\n".encode()
                )
    return h.hexdigest()


def _config_hash(setup: BacktestSetup) -> str:
    parts = [
        setup.app.model_dump_json(),
        setup.assumptions.model_dump_json(),
        json.dumps([s.model_dump(mode="json") for s in setup.registry.specs], sort_keys=True),
        json.dumps({k: v.model_dump(mode="json") for k, v in sorted(setup.rules.items())}),
        json.dumps([p.id for p in sorted(setup.pairs, key=lambda p: p.id)]),
        f"research={setup.research_candidates}",
        f"ml={None if setup.ml is None else setup.ml.model_version}",
        setup.start.isoformat(),
        setup.end.isoformat(),
    ]
    return _sha("\n".join(parts))


def _value(fill: Fill, buy: bool) -> tuple[Decimal, Decimal]:
    """(cash effect, fee valued in quote). Buy fees are charged in base, valued at fill price."""
    fee = fill.fee * fill.price if fill.fee_currency != "idr" else fill.fee
    cash = -fill.notional if buy else fill.notional
    if fill.fee_currency == "idr":
        cash -= fill.fee
    return cash, fee


def _trade(position: Position, ledger: OrderLedger, regime: str | None) -> TradeResult | None:
    if position.state is not PositionState.CLOSED or not position.entry_counted:
        return None
    entry = ledger.get(position.entry_client_order_id)
    exits = [ledger.get(i) for i in position.exit_client_order_ids]
    pnl, fees, notional = _ZERO, _ZERO, _ZERO
    for order, buy in [(entry, True), *((o, False) for o in exits)]:
        for fill in order.fills:
            cash, fee = _value(fill, buy)
            pnl += cash
            fees += fee
            notional += fill.notional if buy else _ZERO
            # A base-currency buy fee needs no extra term: the position sells that much less.
    if notional == 0:
        return None  # nothing was ever bought
    return TradeResult(
        position_id=position.position_id,
        pair=position.pair,
        regime=regime,
        opened_at=position.created_at,
        closed_at=position.closed_at,
        net_pnl=pnl,
        entry_notional=notional,
        fees=fees,
    )


def run_backtest(setup: BacktestSetup) -> BacktestResult:
    app = setup.app
    _require(app)
    assert app.market_data and app.features and app.regime and app.trend_pullback
    assert app.reentry and app.selector and app.risk and app.exits and app.execution
    a = setup.assumptions
    window = app.market_data.history_lookback_candles
    if setup.start.utcoffset() is None or setup.end < setup.start:
        raise ConfigError("start/end must be timezone-aware and ordered")

    clock = SimClock(setup.start)
    sim = SimulatedGateway(
        SimulationConfig(fees=app.fees, participation_rate=a.participation_rate),
        clock,
        {"idr": a.initial_capital},
        {p: setup.rules[p.id] for p in setup.pairs},
    )
    reentry = SqliteReentryStateStore(":memory:")
    reentry.initialize(setup.start - timedelta(hours=2))
    reconciler = Reconciler(sim, wall_clock=clock)
    # ``live_orders_enabled`` only lets the manager call its gateway; this gateway is simulated.
    exec_cfg = app.execution.model_copy(update={"live_orders_enabled": True})
    execution = ExecutionManager(
        sim, reconciler, OrderLedger(), SqliteExecutionStore(":memory:"), reentry, exec_cfg
    )
    positions = PositionManager(execution, SqliteExecutionStore(":memory:"), reentry, exec_cfg)
    tracker = DailyPnLTracker(
        SqliteAccountingStore(":memory:"),
        DayBoundary(a.utc_offset_minutes),
        app.fees,
        exit_slippage_bps=a.exit_slippage_bps,
        quantity_tolerance=a.quantity_tolerance,
    )
    market = StoreMarketView(
        setup.store,
        dict(setup.rules),
        BookAssumptions(spread_bps=a.spread_bps, depth_quote=a.depth_quote),
        window_candles=window,
    )
    registry = research_registry(setup.registry) if setup.research_candidates else setup.registry
    selector = StrategySelector(registry, SqliteSelectorStateStore(":memory:"), app.selector)
    inner = EntryEvaluator(
        reentry, app.trend_pullback, app.reentry, app.features, window_candles=window
    )
    journal = MemoryJournal()
    loop = TradingLoop(
        pairs=setup.pairs,
        rules=setup.rules,
        market=market,
        account=sim,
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
        ml=setup.ml,
    )

    equity: list[Decimal] = []
    steps = blocked = live_steps = 0
    now = setup.start
    while now <= setup.end:
        clock.set(now)
        for pair in setup.pairs:  # the candle that just closed may fill resting orders
            for candle in setup.store.load(pair, Timeframe.M15, start=now - _STEP, end=now - _STEP):
                sim.on_candle(candle)
        loop.step(now)
        bids = {}
        for pair in setup.pairs:
            book = market.order_book(pair, now)
            if book is not None and book.best_bid is not None:
                bids[pair] = book.best_bid.price
        snap = tracker.observe(now, sim.get_account(), bids).snapshot
        steps += 1
        if snap is None:
            blocked += 1
        else:
            equity.append(snap.equity)
        if any(p.state is not PositionState.CLOSED for p in positions.positions()):
            live_steps += 1
        now += _STEP

    return _result(
        setup, journal.records, positions, execution, equity, steps, blocked, live_steps, window
    )


def _result(
    setup: BacktestSetup,
    records: list[TickRecord],
    positions: PositionManager,
    execution: ExecutionManager,
    equity: list[Decimal],
    steps: int,
    blocked: int,
    live_steps: int,
    window: int,
) -> BacktestResult:
    a = setup.assumptions
    regime_at_entry: dict[str, str] = {}
    last_strategy: dict[str, str | None] = {}
    switches = 0
    ticks_by_regime: Counter[str] = Counter()
    outcomes: Counter[str] = Counter()
    rejects: Counter[str] = Counter()
    for rec in records:
        sent = iter(rec.submitted)
        for line in rec.pairs:
            outcomes[line.outcome.value] += 1
            if line.regime is not None:
                ticks_by_regime[line.regime.value] += 1
            if line.outcome is Outcome.SUBMITTED:
                regime_at_entry[next(sent)] = line.regime.value if line.regime else "UNKNOWN"
            if line.outcome in (Outcome.WAIT, Outcome.REJECTED, Outcome.NO_DATA):
                for reason in line.reasons:
                    rejects[reason.split(":", 1)[0]] += 1
            if line.pair.id in last_strategy and last_strategy[line.pair.id] != line.strategy_id:
                switches += 1
            last_strategy[line.pair.id] = line.strategy_id

    trades = tuple(
        t
        for p in positions.positions()
        if (t := _trade(p, execution.ledger, regime_at_entry.get(p.position_id))) is not None
    )
    trades = tuple(sorted(trades, key=lambda t: (t.opened_at, t.position_id)))
    wins = [t.net_pnl for t in trades if t.net_pnl > 0]
    losses = [-t.net_pnl for t in trades if t.net_pnl < 0]
    pnl_by_regime: dict[str, Decimal] = {}
    for t in trades:
        key = t.regime or "UNKNOWN"
        pnl_by_regime[key] = pnl_by_regime.get(key, _ZERO) + t.net_pnl
    peak, max_dd = _ZERO, _ZERO
    for e in equity:
        peak = max(peak, e)
        if peak > 0:
            max_dd = max(max_dd, (peak - e) / peak * _HUNDRED)
    start_eq = equity[0] if equity else a.initial_capital
    end_eq = equity[-1] if equity else a.initial_capital
    fills = [f for o in execution.ledger.all() for f in o.fills]
    fees_total = sum((_value(f, f.side is Side.BUY)[1] for f in fills), _ZERO)
    metrics = BacktestMetrics(
        steps=steps,
        blocked_steps=blocked,
        start_equity=start_eq,
        end_equity=end_eq,
        net_pnl=end_eq - start_eq,
        return_pct=(end_eq - start_eq) / start_eq * _HUNDRED,
        trades=len(trades),
        open_at_end=sum(1 for p in positions.positions() if p.state is not PositionState.CLOSED),
        wins=len(wins),
        expectancy=(sum((t.net_pnl for t in trades), _ZERO) / len(trades)) if trades else None,
        profit_factor=(sum(wins, _ZERO) / sum(losses, _ZERO)) if losses else None,
        max_drawdown_pct=max_dd,
        exposure=Decimal(live_steps) / Decimal(steps) if steps else _ZERO,
        turnover=sum((f.notional for f in fills), _ZERO) / start_eq,
        fees_total=fees_total,
        fee_drag_pct=fees_total / start_eq * _HUNDRED,
        entries_submitted=sum(len(r.submitted) for r in records),
        strategy_switches=switches,
        ticks_by_regime=dict(sorted(ticks_by_regime.items())),
        pnl_by_regime=dict(sorted(pnl_by_regime.items())),
        outcomes=dict(sorted(outcomes.items())),
        reject_counts=dict(sorted(rejects.items())),
    )
    body = metrics.model_dump_json() + "".join(t.model_dump_json() for t in trades)
    return BacktestResult(
        research_mode=setup.research_candidates,
        config_hash=_config_hash(setup),
        data_hash=_data_hash(setup, window),
        metrics=metrics,
        trades=trades,
        result_hash=_sha(body),
    )
