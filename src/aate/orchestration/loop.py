"""Single-tick orchestrator (M7c): data -> features -> regime -> ML advisory -> selector ->
evaluator -> target -> proposal -> Risk Engine -> Execution -> Position Manager.

``TradingLoop.step(now)`` has no sleep and no clock of its own: time and data sources are
injected, so backtest and paper trading run the same code. Order inside a tick:

1. Position protection (``PositionManager.tick``) ALWAYS runs first.
2. Fills are applied to the accounting tracker, then the exchange state is reconciled.
3. Only then are entries evaluated, and only if the account and reconciliation state is known.
   Any doubt blocks entries; it never blocks protection.
Every pair gets a journal line (regime, selector reason, model version, reject reasons).
"""

import logging
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from aate.accounting import DailyPnLTracker, SnapshotResult, build_risk_context
from aate.config.models import ExitConfig, FeaturesConfig, FeeConfig, RegimeConfig, RiskConfig
from aate.domain.errors import DataValidationError, ExchangeError
from aate.domain.market import Pair, PairRules
from aate.domain.marketdata import Candle, OrderBook, Timeframe
from aate.domain.orders import Fill
from aate.exchange.private_source import PrivateReadSource
from aate.execution import ExecutionManager, PositionManager, SubmitStatus
from aate.execution.positions import PositionState
from aate.exits.models import TargetCosts
from aate.exits.target import plan_target
from aate.features import compute_snapshot
from aate.features.engine import closed_candles_at
from aate.marketdata.liquidity import estimate_round_trip_cost
from aate.orchestration.models import (
    Journal,
    MarketView,
    MlAdvisor,
    Outcome,
    PairJournal,
    PairProvider,
    TickRecord,
)
from aate.reconciliation.models import ExpectedState
from aate.reconciliation.reconciler import Reconciler
from aate.regime import RegimeResult
from aate.regime.detector import detect_regime_from_candles
from aate.risk import RiskContext, RiskEngine, TradeProposal
from aate.strategy import Action, AdaptiveEntryEvaluator, MlVerdict, Setup

_log = logging.getLogger(__name__)
_HUNDRED = Decimal(100)
_TIMEFRAMES = (Timeframe.M15, Timeframe.H1, Timeframe.H4)


class TradingLoop:
    def __init__(
        self,
        *,
        pairs: Sequence[Pair] = (),
        rules: Mapping[str, PairRules],
        market: MarketView,
        account: PrivateReadSource,
        reconciler: Reconciler,
        tracker: DailyPnLTracker,
        execution: ExecutionManager,
        positions: PositionManager,
        evaluator: AdaptiveEntryEvaluator,
        risk: RiskEngine,
        risk_config: RiskConfig,
        fees: FeeConfig,
        features_config: FeaturesConfig,
        regime_config: RegimeConfig,
        exit_config: ExitConfig,
        window_candles: int,
        journal: Journal,
        ml: MlAdvisor | None = None,
        entry_gate: Callable[[], str | None] | None = None,
        pair_provider: PairProvider | None = None,
    ) -> None:
        self._pairs = tuple(sorted(pairs, key=lambda p: p.id))  # fixed order: deterministic
        self._rules = rules
        self._market = market
        self._account = account
        self._reconciler = reconciler
        self._tracker = tracker
        self._exec = execution
        self._positions = positions
        self._evaluator = evaluator
        self._risk = risk
        self._risk_cfg = risk_config
        self._fees = fees
        self._features = features_config
        self._regime_cfg = regime_config
        self._exit_cfg = exit_config
        self._window = window_candles
        self._journal = journal
        self._ml = ml
        # M8c: returns a reason to block ALL new entries this tick (halt), else None. Protection
        # and reconciliation are unaffected. An exception from the gate blocks entries too.
        self._entry_gate = entry_gate
        # M9f: dynamic pair set. Without a provider the fixed ``pairs`` are used (unchanged).
        self._provider = pair_provider
        self._monitored: tuple[Pair, ...] = self._pairs
        self.last_context: RiskContext | None = None  # newest successful risk context (monitor)
        self._previous: dict[Pair, RegimeResult] = {}

    # ------------------------------------------------------------------ the tick

    def step(self, now: datetime) -> TickRecord:
        entry_pairs, note = self._plan(now)
        books = self._books(now)
        protected = self._protect(books, now)
        self._tracker.ingest_fills(self._fills())
        clean = self._reconcile()

        blocked: str | None = None
        ctx: RiskContext | None = None
        gate = self._gate()
        if gate is not None:
            blocked = gate
        elif not clean:
            blocked = "reconciliation is not clean"
        else:
            ctx, blocked = self._context(now, books, clean)

        lines: list[PairJournal] = []
        submitted: list[str] = []
        for pair in entry_pairs:
            if blocked is not None or ctx is None:
                lines.append(
                    PairJournal(pair=pair, outcome=Outcome.SKIPPED, reasons=(blocked or "",))
                )
                continue
            line, auth_id = self._entry(pair, books.get(pair.id), ctx, now)
            lines.append(line)
            if auth_id is not None:
                submitted.append(auth_id)
                self._tracker.ingest_fills(self._fills())
                ctx, blocked = self._context(now, books, clean)  # exposure changed
        record = TickRecord(
            now=now,
            reconciliation_clean=clean,
            entries_blocked=blocked,
            protected_positions=protected,
            submitted=tuple(submitted),
            monitored=self._monitored,
            selection_note=note,
            pairs=tuple(lines),
        )
        self._journal.record(record)
        return record

    # ------------------------------------------------------------------ protection / state

    def held_pairs(self) -> set[Pair]:
        return self._held()

    def _held(self) -> set[Pair]:
        """Pairs with a live position or an active/unresolved order: ALWAYS monitored (safety)."""
        held = {p.pair for p in self._positions.positions() if p.state is not PositionState.CLOSED}
        held.update(o.pair for o in self._exec.tracked_orders())
        held.update(o.pair for o in self._exec.ledger.unresolved())
        return held

    def _plan(self, now: datetime) -> tuple[tuple[Pair, ...], str | None]:
        """Entry pairs and (stored in ``_monitored``) the pairs to read and protect this tick.
        A provider failure means NO new entries; held and fixed pairs stay monitored."""
        held = self._held()
        static = set(self._pairs)
        if self._provider is None:
            entry, monitored, note = self._pairs, static | held, None
        else:
            try:
                sel = self._provider.selection(now)
                entry, note = sel.entry, sel.note
                monitored = {*sel.monitored, *sel.entry, *static, *held}
            except Exception as exc:  # noqa: BLE001 - fail closed: no entries, keep protecting
                _log.warning("pair provider failed: %s", exc)
                entry, monitored = (), static | held
                note = f"pair provider failed: {type(exc).__name__}"
        self._monitored = tuple(sorted(monitored, key=lambda p: p.id))
        return tuple(sorted(entry, key=lambda p: p.id)), note

    def _gate(self) -> str | None:
        if self._entry_gate is None:
            return None
        try:
            return self._entry_gate()
        except Exception as exc:  # noqa: BLE001 - an unreadable halt state fails closed
            return f"entry gate failed: {type(exc).__name__}"

    def _books(self, now: datetime) -> dict[str, OrderBook]:
        found: dict[str, OrderBook] = {}
        for pair in self._monitored:
            try:
                book = self._market.order_book(pair, now)
            except (ExchangeError, DataValidationError) as exc:
                _log.warning("order book unavailable for %s: %s", pair, exc)
                continue
            if book is not None:
                found[pair.id] = book
        return found

    def _live(self, pair: Pair | None = None) -> list[str]:
        return [
            p.position_id
            for p in self._positions.positions()
            if p.state is not PositionState.CLOSED and (pair is None or p.pair == pair)
        ]

    def _protect(self, books: Mapping[str, OrderBook], now: datetime) -> int:
        atr: dict[str, Decimal] = {}
        for position in self._positions.positions():
            if position.state is PositionState.CLOSED or position.pair.id in atr:
                continue
            try:
                closed = closed_candles_at(
                    self._market.candles(position.pair, Timeframe.M15, now), now
                )
                snap = compute_snapshot(
                    closed, Timeframe.M15, self._features, as_of=now, window_candles=self._window
                )
            except DataValidationError:
                continue  # no ATR: the trailing stop is simply left where it is
            if snap.atr is not None:
                atr[position.pair.id] = snap.atr
        return len(self._positions.tick(books, self._rules, now, atr))

    def _fills(self) -> list[Fill]:
        fills = [f for order in self._exec.ledger.all() for f in order.fills]
        return sorted(fills, key=lambda f: (f.timestamp, f.fill_id))

    def _reconcile(self) -> bool:
        try:
            report = self._reconciler.reconcile(ExpectedState(orders=self._exec.tracked_orders()))
        except (ExchangeError, DataValidationError) as exc:  # auth/permission errors propagate
            _log.warning("reconciliation failed: %s", exc)
            return False
        return report.entries_allowed

    def _context(
        self, now: datetime, books: Mapping[str, OrderBook], clean: bool
    ) -> tuple[RiskContext | None, str | None]:
        try:
            account = self._account.get_account()
        except (ExchangeError, DataValidationError) as exc:
            return None, f"account unavailable: {exc}"
        bids: dict[Pair, Decimal] = {}
        for pair in self._monitored:
            book = books.get(pair.id)
            if book is not None and book.best_bid is not None:
                bids[pair] = book.best_bid.price
        snapshot = self._tracker.observe(now, account, bids)
        result = build_risk_context(
            snapshot,
            self._positions.risk_inputs(self._tracker_day(snapshot)),
            reconciliation_clean=clean,
        )
        if result.context is not None:
            self.last_context = result.context
        return result.context, result.blocked_reason

    @staticmethod
    def _tracker_day(snapshot: SnapshotResult) -> date:
        # Unknown snapshot: any date works, the context is blocked anyway.
        return snapshot.snapshot.trading_day if snapshot.snapshot else date.min

    # ------------------------------------------------------------------ entries

    def _entry(
        self, pair: Pair, book: OrderBook | None, ctx: RiskContext, now: datetime
    ) -> tuple[PairJournal, str | None]:
        def line(outcome: Outcome, *reasons: str, **extra: Any) -> tuple[PairJournal, None]:
            return PairJournal(pair=pair, outcome=outcome, reasons=reasons, **extra), None

        if self._live(pair):
            return line(Outcome.SKIPPED, "position or entry already active for this pair")
        rules = self._rules.get(pair.id)
        if rules is None or book is None:
            return line(Outcome.NO_DATA, "no pair rules or order book")
        try:
            candles = {
                tf: closed_candles_at(self._market.candles(pair, tf, now), now)
                for tf in _TIMEFRAMES
            }
        except DataValidationError as exc:
            return line(Outcome.NO_DATA, f"candles rejected: {exc}")
        regime = detect_regime_from_candles(
            candles,
            book,
            self._regime_cfg,
            self._features,
            pair=pair,
            decision_time=now,
            window_candles=self._window,
            previous=self._previous.get(pair),
        )
        self._previous[pair] = regime
        ml, version, ml_detail = self._advise(pair, regime, now)
        extra: dict[str, Any] = {
            "regime": regime.regime,
            "model_version": version,
            "ml_detail": ml_detail,
        }
        adaptive = self._evaluator.evaluate(
            candles[Timeframe.M15],
            candles[Timeframe.H1],
            regime,
            pair=pair,
            decision_time=now,
            ml=ml,
        )
        extra["selection"] = adaptive.selection.reasons[0].code.value
        extra["strategy_id"] = adaptive.selection.strategy_id
        decision = adaptive.decision
        if decision.action is not Action.SETUP or decision.setup is None:
            return line(
                Outcome.WAIT, *(f"{r.code.value}: {r.detail}" for r in decision.reasons), **extra
            )

        reasons, approved_id = self._propose(decision.setup, candles, book, rules, ctx, now)
        if approved_id is None:
            return line(Outcome.REJECTED, *reasons, **extra)
        return (
            PairJournal(pair=pair, outcome=Outcome.SUBMITTED, reasons=tuple(reasons), **extra),
            approved_id,
        )

    def _advise(
        self, pair: Pair, regime: RegimeResult, now: datetime
    ) -> tuple[MlVerdict | None, str | None, str | None]:
        if self._ml is None:
            return None, None, "rule-only"
        try:
            verdict = self._ml.advise(pair, regime, now)
        except Exception as exc:  # noqa: BLE001 - advisory only: failure means no ML input
            _log.warning("ML advisor failed for %s: %s", pair, exc)
            return None, self._ml.model_version, f"ml_error: {type(exc).__name__}"
        return verdict, self._ml.model_version, None if verdict is None else verdict.detail

    def _propose(
        self,
        setup: Setup,
        candles: Mapping[Timeframe, Sequence[Candle]],
        book: OrderBook,
        rules: PairRules,
        ctx: RiskContext,
        now: datetime,
    ) -> tuple[list[str], str | None]:
        """Target -> proposal -> Risk Engine -> Position Manager. Returns (reasons, auth_id)."""
        if now >= setup.expires_at:
            return ["setup already expired"], None
        cfg = self._risk_cfg
        floor = (
            cfg.min_net_reward_risk_above_soft
            if ctx.entries_today >= cfg.entries_soft_target
            else cfg.min_net_reward_risk
        )
        risk_amount = ctx.equity * cfg.risk_per_trade_percent / _HUNDRED
        distance = (setup.confirmation_close - setup.invalidation_price) / setup.confirmation_close
        notional = min(ctx.available_quote, risk_amount / distance)
        if notional <= 0:
            return ["no quote balance available"], None
        try:
            cost = estimate_round_trip_cost(
                book, notional, fee_percent_per_side=self._fees.taker_fee_percent
            )
            snap15 = compute_snapshot(
                candles[Timeframe.M15],
                Timeframe.M15,
                self._features,
                as_of=now,
                window_candles=self._window,
            )
            snap1h = compute_snapshot(
                candles[Timeframe.H1],
                Timeframe.H1,
                self._features,
                as_of=now,
                window_candles=self._window,
            )
        except (ValueError, DataValidationError) as exc:
            return [f"cannot cost the setup: {exc}"], None
        result = plan_target(
            setup,
            snap15,
            snap1h,
            TargetCosts(
                taker_fee_percent=self._fees.taker_fee_percent,
                spread_bps=cost.spread_bps,
                entry_slippage_bps=cost.entry_slippage_bps,
                exit_slippage_bps=cost.exit_slippage_bps,
            ),
            min_net_reward_risk=floor,
            config=self._exit_cfg,
            tick_size=rules.price_increment,
        )
        if result.plan is None:
            return [f"target_{r.code.value}: {r.detail}" for r in result.reasons], None
        plan = result.plan
        assert book.best_bid is not None and book.best_ask is not None
        proposal = TradeProposal(
            pair=setup.pair,
            setup_id=setup.setup_id,
            pullback_id=setup.pullback_id,
            strategy_id=setup.strategy_id,
            strategy_version=setup.strategy_version,
            created_at=now,
            expires_at=setup.expires_at,
            entry_price=plan.entry_price,
            stop_price=plan.stop_price,
            target_price=plan.target_price,
            best_bid=book.best_bid.price,
            best_ask=book.best_ask.price,
            est_entry_slippage_bps=cost.entry_slippage_bps,
            est_exit_slippage_bps=cost.exit_slippage_bps,
        )
        decision = self._risk.assess(proposal, rules, ctx)
        if decision.approved is None:
            return [f"risk_{r.code.value}: {r.detail}" for r in decision.reasons], None
        sent = self._positions.open_entry(decision.approved, setup, book, now)
        if sent.status is not SubmitStatus.ACCEPTED:
            return [f"execution_{sent.status.value}: {sent.reason or ''}"], None
        return [], decision.approved.authorization_id
