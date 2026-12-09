"""Live runner (M8a): the SAME ``TradingLoop`` as paper, on the real exchange.

Start-up order is fixed and fail-closed: permission check -> recover positions/orders -> reconcile
orders AND pilot-asset balances -> fresh data check. ANY issue refuses to start
(``LiveStartRefused``) unless ``protect_only`` is set, which starts halted: no new entries, held
positions still protected. A halt (manual or automatic) blocks entries, cancels working ENTRY
orders and never touches protection of open positions.
"""

import logging
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from decimal import Decimal

from aate.config.models import PilotConfig
from aate.domain.enums import Side
from aate.domain.errors import AateError, ExchangeError
from aate.domain.market import Pair, PairRules
from aate.domain.marketdata import Timeframe
from aate.exchange.private_source import PrivateReadSource, assert_no_withdraw_permission
from aate.execution.orders import OrderState
from aate.execution.positions import PositionState
from aate.live.guard import HaltController
from aate.live.monitor import HaltMonitor, TickHealth
from aate.live.ops import OpsMonitor
from aate.marketdata.candles import CandleService
from aate.orchestration import MarketView, TickRecord
from aate.paper.stack import Stack
from aate.reconciliation.models import ExpectedState

_log = logging.getLogger(__name__)
_TFS = (Timeframe.M15, Timeframe.H1, Timeframe.H4)


class LiveStartRefused(AateError):
    def __init__(self, issues: Sequence[str]) -> None:
        self.issues = tuple(issues)
        super().__init__("live start refused: " + "; ".join(self.issues))


class LiveDaemon:
    def __init__(
        self,
        *,
        stack: Stack,
        account: PrivateReadSource,
        pilot: PilotConfig,
        halt: HaltController,
        monitor: HaltMonitor,
        market: MarketView,
        candles: CandleService,
        pairs: Sequence[Pair],
        rules: Mapping[str, PairRules],
        quantity_tolerance: Decimal,
        require_trading: bool,
        ops: OpsMonitor | None = None,
    ) -> None:
        self._ops = ops  # M8d: observability only; None disables heartbeat/alerts/reports
        self._s, self._account, self._pilot = stack, account, pilot
        self._halt, self._monitor = halt, monitor
        self._market, self._candles = market, candles
        self._pairs, self._rules = tuple(pairs), rules
        self._tol = quantity_tolerance
        self._require_trading = require_trading
        self._last: datetime | None = None
        self.started = False

    # ------------------------------------------------------------ start-up

    def preflight(self, now: datetime) -> list[str]:
        """Every start-up check; an empty list means the exchange and local state agree."""
        issues: list[str] = []
        try:
            account = self._account.get_account()
            assert_no_withdraw_permission(account)  # raises: never starts with withdrawal on
        except (ExchangeError, AateError) as exc:
            return [f"account check failed: {type(exc).__name__}: {exc}"]
        if self._require_trading and not account.can_trade:
            issues.append("API key has no Spot Trading permission")
        try:
            self._candles.exchange_now()  # clock skew vs the exchange
        except AateError as exc:
            issues.append(f"exchange time check failed: {exc}")
        try:
            recovery = self._s.positions.recover(account, self._rules, now)
        except AateError as exc:
            return [*issues, f"recovery failed: {type(exc).__name__}: {exc}"]
        issues.extend(f"recovery: {i}" for i in recovery.issues)
        try:
            report = self._s.reconciler.reconcile(
                ExpectedState(orders=self._s.execution.tracked_orders())
            )
        except AateError as exc:
            return [*issues, f"reconciliation failed: {type(exc).__name__}: {exc}"]
        if not report.entries_allowed:
            issues.extend(
                f"reconciliation: {d.kind.value} {d.key}: {d.detail}" for d in report.discrepancies
            )
        issues.extend(self._balance_issues(account))
        self._refresh()
        for pair in self._pairs:
            if not self._market.candles(pair, Timeframe.M15, now):
                issues.append(f"no fresh 15m candles for {pair.id}")
        return issues

    def _balance_issues(self, account) -> list[str]:  # type: ignore[no-untyped-def]
        """Pilot-asset holdings must equal what open positions say we hold (dust below the
        exchange minimum order is ignored)."""
        out: list[str] = []
        for pair in self._pairs:
            expected = sum(
                (
                    self._s.positions.remaining(p)
                    for p in self._s.positions.positions()
                    if p.pair == pair and p.state is not PositionState.CLOSED
                ),
                Decimal(0),
            )
            bal = account.balance_of(pair.base)
            held = bal.total if bal is not None else Decimal(0)
            minimum = self._rules[pair.id].min_order_base
            if held - expected >= max(minimum, self._tol) and held - expected > 0:
                out.append(
                    f"balance: {pair.base} held {held} but positions explain only {expected}"
                )
            elif expected - held > self._tol:
                out.append(f"balance: {pair.base} held {held} is below position {expected}")
        return out

    def start(self, now: datetime, *, protect_only: bool = False) -> list[str]:
        issues = self.preflight(now)
        if issues:
            if not protect_only:
                self._alert(now, "start_refused", "critical", "; ".join(issues))
                raise LiveStartRefused(issues)
            self._halt.halt("; ".join(issues)[:500], "auto:preflight", now)
            self._alert(
                now, "start_protect_only", "critical", f"mode={self._mode}; " + "; ".join(issues)
            )
        else:
            self._alert(
                now, "started", "info", f"runner started mode={self._mode}, start-up checks clean"
            )
        self.started = True
        self._beat(now)
        return issues

    @property
    def _mode(self) -> str:
        return "live" if self._require_trading else "shadow"

    def stop_notice(self, now: datetime) -> int:
        """Call when the runner is about to exit. Open positions are UNPROTECTED from now on (there
        is no exchange-side stop order), so say so loudly. Returns the number of such positions."""
        open_positions = [
            p for p in self._s.positions.positions() if p.state is not PositionState.CLOSED
        ]
        if open_positions and self._mode == "live":
            names = ", ".join(sorted({p.pair.id for p in open_positions}))
            self._alert(
                now,
                "stopped_with_open_position",
                "critical",
                f"runner stopped with {len(open_positions)} open position(s) ({names}): "
                "NOT protected (no exchange-side stop). Restart or close manually NOW.",
            )
        else:
            self._alert(now, "stopped", "info", f"runner stopped mode={self._mode}")
        return len(open_positions)

    def _alert(self, now: datetime, kind: str, severity: str, message: str) -> None:
        if self._ops is not None:
            self._ops.alert(now, kind, severity, message)

    def _beat(self, now: datetime) -> None:
        if self._ops is not None:
            self._ops.beat(now, self._halt.status())

    # ------------------------------------------------------------ tick

    def _refresh(self) -> bool:
        """Sync candles for the pilot pairs. True when anything failed (data may be stale)."""
        try:
            results = self._candles.sync_many(self._pairs, _TFS)
        except Exception as exc:  # noqa: BLE001 - failed refresh = stale data = fails closed
            _log.warning("candle refresh failed: %s", exc)
            return True
        return any(not r.ok for r in results)

    def tick(self, now: datetime) -> TickRecord:
        if not self.started:
            raise RuntimeError("tick before a successful start")
        refresh_failed = self._refresh()
        if self._halt.status().halted:
            self._cancel_entries(now)
        record = self._s.loop.step(now)
        stale = all(not self._market.candles(p, Timeframe.M15, now) for p in self._pairs)
        health = TickHealth(
            refresh_failed=refresh_failed,
            account_unavailable=(record.entries_blocked or "").startswith("account unavailable"),
            reconciliation_clean=record.reconciliation_clean,
            all_pairs_stale=stale,
        )
        new_halt = self._monitor.evaluate(
            now=now,
            health=health,
            context=self._s.loop.last_context,
            orders=self._s.execution.ledger.all(),
            positions=self._s.positions.positions(),
        )
        if new_halt is not None:
            _log.error("HALT: %s", new_halt)
            self._cancel_entries(now)
        if self._ops is not None:
            try:  # reporting must never stop protection or the next tick
                self._ops.on_tick(
                    now,
                    record=record,
                    health=health,
                    halt=self._halt.status(),
                    context=self._s.loop.last_context,
                    orders=self._s.execution.ledger.all(),
                    positions=self._s.positions.positions(),
                )
            except Exception as exc:  # noqa: BLE001
                _log.error("ops reporting failed: %s: %s", type(exc).__name__, exc)
        return record

    def _cancel_entries(self, now: datetime) -> int:
        """Cancel working ENTRY orders only (BUY). Exit orders are never cancelled by a halt."""
        count = 0
        for order in self._s.execution.ledger.active():
            if order.side is Side.BUY and order.state in (
                OrderState.OPEN,
                OrderState.PARTIALLY_FILLED,
            ):
                self._s.execution.cancel(order.client_order_id, now)
                count += 1
        return count

    def run(
        self,
        *,
        now_fn: Callable[[], datetime],
        sleep: Callable[[float], None],
        should_stop: Callable[[], bool],
    ) -> None:
        """Tick shortly after every 15m close until ``should_stop``."""
        margin = float(self._pilot.tick_margin_seconds)
        beat_every = float(self._pilot.heartbeat_interval_seconds)
        while not should_stop():
            now = now_fn()
            self._beat(now)  # also notices a manual halt/resume from a second terminal
            boundary = datetime.fromtimestamp((int(now.timestamp()) // 900) * 900, tz=now.tzinfo)
            due = boundary + timedelta(seconds=margin)
            if now >= due and (self._last is None or boundary > self._last):
                self.tick(boundary)
                self._last = boundary
            else:
                wait = max(1.0, (due - now).total_seconds() if now < due else 30.0)
                sleep(min(wait, beat_every))


__all__ = ["LiveDaemon", "LiveStartRefused"]
