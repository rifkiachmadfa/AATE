"""Automatic halt triggers (M8c). Pure decision logic over what the daemon observed this tick.

Triggers: daily-loss breaker, repeated unclean reconciliation, repeated API/data-refresh failure,
repeated stale data, and live deviation from the PAPER assumptions (fee rate, exit slippage).
A trigger only latches the persistent halt (``HaltController``); it never sends an order itself.
Counters are in memory and reset on restart, which is safe because the halt file persists and a
restart re-runs the full start-up reconciliation.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from aate.config.models import FeeConfig, PaperConfig, PilotConfig, RiskConfig
from aate.execution.orders import ManagedOrder
from aate.execution.positions import ExitReason, Position
from aate.live.guard import HaltController
from aate.risk import RiskContext

_HUNDRED = Decimal(100)
_BPS = Decimal(10_000)


@dataclass(frozen=True)
class TickHealth:
    refresh_failed: bool
    account_unavailable: bool
    reconciliation_clean: bool
    all_pairs_stale: bool


class HaltMonitor:
    def __init__(
        self,
        pilot: PilotConfig,
        risk: RiskConfig,
        fees: FeeConfig,
        paper: PaperConfig,
        halt: HaltController,
    ) -> None:
        self._pilot = pilot
        self._loss_pct = risk.daily_loss_limit_percent
        self._fee_limit = fees.taker_fee_percent + pilot.fee_tolerance_percent
        self._slip_limit = paper.exit_slippage_bps + pilot.slippage_tolerance_bps
        self._halt = halt
        self._unclean = self._api = self._stale = 0
        self._judged: set[str] = set()  # a judged fill/exit can never re-trigger after resume

    def evaluate(
        self,
        *,
        now: datetime,
        health: TickHealth,
        context: RiskContext | None,
        orders: Sequence[ManagedOrder],
        positions: Sequence[Position],
    ) -> str | None:
        """Return the new halt reason when a trigger fired this tick (and latch it), else None."""
        self._unclean = 0 if health.reconciliation_clean else self._unclean + 1
        failed = health.refresh_failed or health.account_unavailable
        self._api = self._api + 1 if failed else 0
        self._stale = self._stale + 1 if health.all_pairs_stale else 0

        reason = (
            self._breaker(context)
            or self._counters()
            or self._fees(orders)
            or self._slippage(orders, positions)
        )
        if reason is None:
            return None
        trigger = reason.split(":", 1)[0]
        before = self._halt.status()
        self._halt.halt(reason, f"auto:{trigger}", now)
        return None if before.halted else reason  # report only a NEW halt

    # ------------------------------------------------------------ triggers

    def _breaker(self, ctx: RiskContext | None) -> str | None:
        if ctx is None:
            return None
        net = ctx.realized_net_pnl_today + ctx.unrealized_net_pnl_today
        limit = ctx.start_of_day_equity * self._loss_pct / _HUNDRED
        if -net >= limit:
            return (
                f"daily_loss_breaker: net PnL {net} reached -{limit} "
                f"({self._loss_pct}% of day start)"
            )
        return None

    def _counters(self) -> str | None:
        p = self._pilot
        if self._unclean >= p.max_unclean_ticks:
            return f"reconciliation_mismatch: unclean for {self._unclean} consecutive ticks"
        if self._api >= p.max_api_error_ticks:
            return f"api_errors: {self._api} consecutive ticks with refresh/account failure"
        if self._stale >= p.max_stale_ticks:
            return f"stale_data: every pilot pair stale for {self._stale} consecutive ticks"
        return None

    def _fees(self, orders: Sequence[ManagedOrder]) -> str | None:
        for order in orders:
            for fill in order.fills:
                if fill.fill_id in self._judged:
                    continue
                self._judged.add(fill.fill_id)
                if fill.fee_currency == fill.pair.quote:
                    fee_quote = fill.fee
                elif fill.fee_currency == fill.pair.base:
                    fee_quote = fill.fee * fill.price
                else:
                    return (
                        f"fee_deviation: unexpected fee currency "
                        f"{fill.fee_currency} on {fill.fill_id}"
                    )
                pct = fee_quote / fill.notional * _HUNDRED
                if pct > self._fee_limit:
                    return (
                        f"fee_deviation: fill {fill.fill_id} fee {pct:.4f}% > "
                        f"limit {self._fee_limit}% (taker + tolerance)"
                    )
        return None

    def _slippage(
        self, orders: Sequence[ManagedOrder], positions: Sequence[Position]
    ) -> str | None:
        """Exit shortfall versus the level that triggered the exit (stop for stop exits, target for
        target exits). Entry slippage is not measurable: a limit BUY cannot fill above its limit."""
        by_id = {o.client_order_id: o for o in orders}
        for position in positions:
            if position.exit_reason in (None, ExitReason.TIME_STOP, ExitReason.MANUAL):
                continue
            reference = (
                position.target_price
                if position.exit_reason is ExitReason.TARGET
                else position.stop_price
            )
            for cid in position.exit_client_order_ids:
                order = by_id.get(cid)
                if order is None or not order.fills or not order.is_terminal or cid in self._judged:
                    continue
                self._judged.add(cid)
                qty = sum((f.quantity for f in order.fills), Decimal(0))
                avg = sum((f.notional for f in order.fills), Decimal(0)) / qty
                bps = (reference - avg) / reference * _BPS
                if bps > self._slip_limit:
                    return (
                        f"slippage_deviation: {position.pair.id} {position.exit_reason.value} exit "
                        f"{bps:.1f} bps below {reference} > limit {self._slip_limit} bps"
                    )
        return None


__all__ = ["HaltMonitor", "TickHealth"]
