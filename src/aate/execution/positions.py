"""Position Manager (M3d): lifecycle of an entry, protection of what is held, restart recovery.

Facts that shape the design (Indodax docs):
- There are NO stop orders on the exchange (STOP_LIMIT is not available), so the stop is
  enforced by this manager: when the best bid reaches the stop (or target) it sends a limit SELL
  a configured buffer below the bid. It only works while the process runs and sees fresh quotes;
  a stale order book triggers nothing (and is logged), so protection depends on data freshness.
- Fees on a buy are charged in the received asset, so the sellable quantity is the filled
  quantity minus base-currency fees, rounded DOWN to the lot precision.
- Quantities are DERIVED from ledger fills (entry net of fees minus exit fills); the position
  record only holds identity, levels and bookkeeping. The stop is never widened.
Protection is never blocked by the entry gates; only the master switch applies to exits.
"""

from collections.abc import Mapping
from datetime import date, datetime
from decimal import ROUND_DOWN, Decimal
from enum import StrEnum
from typing import Protocol

from pydantic import Field, model_validator

from aate.config.models import ExecutionConfig
from aate.domain.account import AccountInfo
from aate.domain.base import DomainModel
from aate.domain.market import Pair, PairRules
from aate.domain.marketdata import OrderBook, Timeframe
from aate.domain.types import NonNegDec, PositiveDec, UtcDatetime
from aate.execution.ledger import UnknownOrderError
from aate.execution.manager import ExecutionManager, SubmitResult, SubmitStatus
from aate.execution.orders import (
    ManagedOrder,
    OrderState,
    entry_client_order_id,
    new_exit_order,
)
from aate.exits.models import ExitRules, OpenPositionView
from aate.exits.rules import evaluate_exit_rules
from aate.logging import get_logger
from aate.risk.models import ApprovedEntry, PositionRisk
from aate.strategy.models import ExitKind, Setup
from aate.strategy.state import ReentryStateStore

_log = get_logger("execution.positions")


class PositionState(StrEnum):
    PENDING = "pending"  # entry sent, nothing filled yet
    OPEN = "open"  # something is held
    CLOSED = "closed"


class ExitReason(StrEnum):
    STOP = "stop"  # the initial stop
    TARGET = "target"
    TRAILING_STOP = "trailing_stop"  # a stop raised by the trailing rule (M6d)
    TIME_STOP = "time_stop"  # the time-stop rule (M6d)
    MANUAL = "manual"  # closed by hand on the exchange, adopted by `adopt-manual-close` (M8f)


class Position(DomainModel):
    position_id: str = Field(min_length=1)  # the entry's authorization id
    pair: Pair
    entry_client_order_id: str = Field(min_length=1)
    created_at: UtcDatetime
    risk_amount: PositiveDec  # loss at the stop, net of costs (from the approval)
    stop_price: PositiveDec  # current stop; only ever raised (trailing), never lowered
    target_price: PositiveDec
    # M6d. ``None`` on records written before M6d: their stop was never moved.
    initial_stop_price: PositiveDec | None = None
    opened_at: UtcDatetime | None = None  # first time something was seen held (time stop)
    high_water: PositiveDec | None = None  # highest best bid seen while OPEN (trailing)
    state: PositionState = PositionState.PENDING
    entry_counted: bool = True  # False when nothing was ever sent (blocked or rejected)
    exit_reason: ExitReason | None = None
    exit_client_order_ids: tuple[str, ...] = ()
    recorded_sold: NonNegDec = Decimal(0)  # sold quantity already reported to the re-entry lock
    closed_at: UtcDatetime | None = None

    @model_validator(mode="after")
    def _stop_never_below_initial(self) -> "Position":
        if self.initial_stop_price is not None and self.stop_price < self.initial_stop_price:
            raise ValueError("stop_price is below initial_stop_price: a stop was widened")
        return self


class PositionStore(Protocol):
    def save_position(self, position: Position) -> None: ...
    def load_positions(self) -> tuple[Position, ...]: ...
    def load_orders(self) -> tuple[ManagedOrder, ...]: ...


class RiskInputs(DomainModel):
    """The state-derived fields of ``RiskContext`` (ADR-014 left them to the caller)."""

    open_positions: tuple[PositionRisk, ...]
    entries_today: int
    unknown_order_count: int


class RecoveryReport(DomainModel):
    issues: tuple[str, ...] = ()

    @property
    def entries_allowed(self) -> bool:
        return not self.issues


class PositionManager:
    def __init__(
        self,
        execution: ExecutionManager,
        store: PositionStore,
        reentry: ReentryStateStore,
        config: ExecutionConfig,
        exit_rules: ExitRules | None = None,
    ) -> None:
        self._exec = execution
        self._store = store
        self._reentry = reentry
        self._cfg = config
        # Trailing/time rules. None or empty = off (default). The caller passes
        # ``build_exit_rules(cfg.exits, "live")``, which keeps only ``validated`` rules (ADR-023).
        self._rules = exit_rules or ExitRules()
        self._positions: dict[str, Position] = {}

    # ------------------------------------------------------------ entry

    def open_entry(
        self, approved: ApprovedEntry, setup: Setup, book: OrderBook, now: datetime
    ) -> SubmitResult:
        position = Position(
            position_id=approved.authorization_id,
            pair=approved.pair,
            entry_client_order_id=entry_client_order_id(approved),
            created_at=now,
            risk_amount=approved.risk_amount,
            stop_price=approved.stop_price,
            target_price=approved.target_price,
            initial_stop_price=approved.stop_price,
        )
        if position.position_id in self._positions:
            return SubmitResult(status=SubmitStatus.BLOCKED, reason="position already exists")
        self._put(position)  # on disk before anything can be sent
        result = self._exec.submit_entry(approved, setup, book, now)
        if result.status in (SubmitStatus.BLOCKED, SubmitStatus.REJECTED):
            self._put(
                position.model_copy(
                    update={
                        "state": PositionState.CLOSED,
                        "entry_counted": False,
                        "closed_at": now,
                    }
                )
            )
        return result

    # ------------------------------------------------------------ derived values

    def _order(self, client_order_id: str) -> ManagedOrder | None:
        try:
            return self._exec.ledger.get(client_order_id)
        except UnknownOrderError:  # never created, so never sent
            return None

    def _exits(self, position: Position) -> list[ManagedOrder]:
        found = (self._order(i) for i in position.exit_client_order_ids)
        return [o for o in found if o is not None]

    def remaining(self, position: Position) -> Decimal:
        """Base quantity still held: entry fills net of base-currency fees minus exit fills."""
        entry = self._order(position.entry_client_order_id)
        if entry is None:
            return Decimal(0)
        base = position.pair.base
        bought = entry.filled_quantity - sum(
            (f.fee for f in entry.fills if f.fee_currency == base), Decimal(0)
        )
        sold = sum((o.filled_quantity for o in self._exits(position)), Decimal(0))
        return max(bought - sold, Decimal(0))

    # ------------------------------------------------------------ lifecycle

    def sync(self, position: Position, rules: PairRules, now: datetime) -> Position:
        if position.state is PositionState.CLOSED:
            return position
        entry = self._order(position.entry_client_order_id)
        if entry is None:
            return self._put(
                position.model_copy(
                    update={"state": PositionState.CLOSED, "entry_counted": False, "closed_at": now}
                )
            )
        update: dict[str, object] = {}
        exits = self._exits(position)
        sold = sum((o.filled_quantity for o in exits), Decimal(0))
        if sold > position.recorded_sold:
            newest = max(f.timestamp for o in exits for f in o.fills)
            kind = ExitKind.STOP_OUT if self._is_loss_stop(position, entry) else ExitKind.OTHER
            self._reentry.record_exit(
                position.pair, newest, kind
            )  # any sell that reduces a position
            update["recorded_sold"] = sold
        remaining = rules.quantize_volume(self.remaining(position))
        avg = entry.average_fill_price
        dust = remaining == 0 or avg is None or not rules.meets_minimums(avg, remaining)
        exit_active = any(not o.is_terminal for o in exits)
        if entry.filled_quantity == 0:
            if entry.is_terminal:
                update.update(
                    state=PositionState.CLOSED,
                    entry_counted=entry.state is not OrderState.REJECTED,
                    closed_at=now,
                )
        elif dust and entry.is_terminal and not exit_active:
            update.update(state=PositionState.CLOSED, closed_at=now)
        else:
            update["state"] = PositionState.OPEN
            if position.opened_at is None:
                update["opened_at"] = now
        return self._put(position.model_copy(update=update)) if update else position

    @staticmethod
    def _is_loss_stop(position: Position, entry: ManagedOrder) -> bool:
        """STOP_OUT (re-entry cooldown) for the initial stop, and for a trailing stop that still
        sits below the average entry price (a loss)."""
        if position.exit_reason is ExitReason.STOP:
            return True
        avg = entry.average_fill_price
        return (
            position.exit_reason is ExitReason.TRAILING_STOP
            and avg is not None
            and position.stop_price < avg
        )

    def tick(
        self,
        books: Mapping[str, OrderBook],
        rules: Mapping[str, PairRules],
        now: datetime,
        atr: Mapping[str, Decimal] | None = None,
    ) -> tuple[Position, ...]:
        """One management pass: refresh orders, cancel stale ones, sync and protect positions.

        ``atr`` maps pair id to the current 15m ATR for the trailing rule; a missing value
        means the stop is left where it is."""
        self._exec.refresh_active(now)
        self._exec.cancel_timed_out(now)
        for position in list(self._positions.values()):
            pair_rules = rules.get(position.pair.id)
            if position.state is PositionState.CLOSED:
                continue
            if pair_rules is None:
                _log.error("no pair rules for %s; cannot manage its position", position.pair)
                continue
            position = self.sync(position, pair_rules, now)
            book = books.get(position.pair.id)
            if position.state is PositionState.OPEN and book is not None:
                position, time_exit = self._track(position, book, pair_rules, now, atr or {})
                self._protect(position, book, pair_rules, now, time_exit=time_exit)
        return self.positions()

    def _fresh_bid(self, position: Position, book: OrderBook, now: datetime) -> Decimal | None:
        bid = book.best_bid
        age = (now - book.fetched_at).total_seconds()
        if (
            bid is None
            or book.pair != position.pair
            or age < 0
            or (Decimal(str(age)) > self._cfg.max_book_age_seconds)
        ):
            return None
        return bid.price

    def _track(
        self,
        position: Position,
        book: OrderBook,
        rules: PairRules,
        now: datetime,
        atr: Mapping[str, Decimal],
    ) -> tuple[Position, bool]:
        """High-water mark, trailing stop and time stop (M6d). Returns the (possibly updated)
        position and whether the time stop fired. Fail-closed: anything unusable changes nothing,
        and the stop is only ever raised."""
        bid = self._fresh_bid(position, book, now)
        entry = self._order(position.entry_client_order_id)
        avg = entry.average_fill_price if entry is not None else None
        if bid is None or avg is None or position.opened_at is None:
            return position, False
        opened_at = position.opened_at
        high = max(position.high_water or avg, bid)
        if high != position.high_water:
            position = self._put(position.model_copy(update={"high_water": high}))
        if self._rules.trailing is None and self._rules.time_stop is None:
            return position, False
        initial = position.initial_stop_price or position.stop_price
        try:
            view = OpenPositionView(
                entry_price=avg,
                initial_stop=initial,
                current_stop=position.stop_price,
                high_water=max(high, avg),
                candles_held=max(0, int((now - opened_at) / Timeframe.M15.duration)),
                atr=atr.get(position.pair.id),
            )
        except ValueError:
            _log.error("%s: exit-rule inputs are inconsistent; rules skipped", position.pair)
            return position, False
        tick = rules.price_increment or Decimal(1).scaleb(-rules.price_precision)
        result = evaluate_exit_rules(view, self._rules, tick_size=tick)
        if result.new_stop is not None and result.new_stop > position.stop_price:
            position = self._put(position.model_copy(update={"stop_price": result.new_stop}))
            _log.info("%s: trailing stop raised to %s", position.pair, result.new_stop)
        return position, result.time_exit

    def _protect(
        self,
        position: Position,
        book: OrderBook,
        rules: PairRules,
        now: datetime,
        *,
        time_exit: bool = False,
    ) -> None:
        price_now = self._fresh_bid(position, book, now)
        bid = book.best_bid
        if price_now is None or bid is None:
            _log.warning("%s: no fresh bid, protection not evaluated", position.pair)
            return
        if bid.price <= position.stop_price:
            raised = position.stop_price > (position.initial_stop_price or position.stop_price)
            reason = ExitReason.TRAILING_STOP if raised else ExitReason.STOP
        elif bid.price >= position.target_price:
            reason = ExitReason.TARGET
        elif time_exit:
            reason = ExitReason.TIME_STOP
        else:
            return
        exits = self._exits(position)
        if any(not o.is_terminal for o in exits):
            return  # an exit is already working; the timeout cancels it if it does not fill
        entry = self._order(position.entry_client_order_id)
        if entry is not None and entry.state in (OrderState.OPEN, OrderState.PARTIALLY_FILLED):
            self._exec.cancel(entry.client_order_id, now)  # stop adding to a failing position
        quantity = rules.quantize_volume(self.remaining(position))
        buffer = bid.price * self._cfg.exit_price_buffer_bps / Decimal(10_000)
        price = rules.quantize_price(bid.price - buffer, ROUND_DOWN)
        if quantity == 0 or price <= 0 or not rules.meets_minimums(price, quantity):
            _log.error("%s: exit order would violate exchange minimums", position.pair)
            return
        order = new_exit_order(
            position_id=position.position_id,
            sequence=len(position.exit_client_order_ids) + 1,
            pair=position.pair,
            price=price,
            quantity=quantity,
            now=now,
        )
        position = self._put(
            position.model_copy(
                update={
                    "exit_reason": reason,
                    "exit_client_order_ids": (
                        *position.exit_client_order_ids,
                        order.client_order_id,
                    ),
                }
            )
        )
        result = self._exec.submit_exit(order, now)
        _log.warning("%s: %s exit -> %s", position.pair, reason.value, result.status.value)

    # ------------------------------------------------------------ restart recovery

    def recover(
        self, account: AccountInfo, rules: Mapping[str, PairRules], now: datetime
    ) -> RecoveryReport:
        """Reload orders and positions after a restart, ask the exchange about every unfinished
        order and check balances. ANY issue blocks entries; protection continues in ``tick``."""
        self._exec.ledger.restore(self._store.load_orders())
        self._positions = {p.position_id: p for p in self._store.load_positions()}
        self._exec.refresh_active(now)
        issues: list[str] = []
        for position in list(self._positions.values()):
            if position.state is PositionState.CLOSED:
                continue
            pair_rules = rules.get(position.pair.id)
            if pair_rules is None:
                issues.append(f"{position.pair}: no pair rules")
                continue
            position = self.sync(position, pair_rules, now)
            if position.state is PositionState.OPEN:
                balance = account.balance_of(position.pair.base)
                held = balance.total if balance is not None else Decimal(0)
                if held < self.remaining(position):
                    issues.append(f"{position.pair}: exchange balance is below the position")
        for order in self._exec.ledger.unresolved():
            issues.append(f"{order.client_order_id}: outcome unresolved ({order.state.value})")
        return RecoveryReport(issues=tuple(issues))

    # ------------------------------------------------------------ views

    def positions(self) -> tuple[Position, ...]:
        return tuple(self._positions.values())

    def risk_inputs(self, day: date) -> RiskInputs:
        live = [p for p in self._positions.values() if p.state is not PositionState.CLOSED]
        return RiskInputs(
            open_positions=tuple(
                PositionRisk(pair=p.pair, risk_amount=p.risk_amount) for p in live
            ),
            entries_today=sum(
                1
                for p in self._positions.values()
                if p.entry_counted and p.created_at.date() == day
            ),
            unknown_order_count=len(self._exec.ledger.unresolved()),
        )

    def _put(self, position: Position) -> Position:
        known = self._positions.get(position.position_id)
        if known is not None and position.stop_price < known.stop_price:
            raise ValueError("refusing to lower a position's stop")  # never widened
        self._store.save_position(position)
        self._positions[position.position_id] = position
        return position
