"""Equity and daily PnL tracking (M7a).

Definitions (all net of costs, Decimal only):
- Cost basis: per-pair average cost. A buy adds quantity NET of base-currency fees and cost
  including quote-currency fees; a sell removes cost pro rata. Realized net PnL = sell proceeds
  minus quote fee minus removed cost.
- Unrealized net PnL: quantity x BID x (1 - exit cost) - cost, where exit cost = taker fee + the
  explicit exit slippage assumption (never the last price, never the mid).
- Equity: quote balance + held assets valued the same way (what liquidating now would net).
- Trading day: set by an explicit UTC offset (``DayBoundary``); no default, the operator decides.
- Day baseline = first successful observation of the day. ``start_unrealized`` is stored so a
  position carried over midnight only contributes the CHANGE since the day began.
  Realized PnL counts a fill only if the fill's trading day equals the tracker's current day.

Fail-closed: anything that cannot be known (no account, no bid for a held asset, holdings that the
fills do not explain, a fill that cannot be applied, a clock that moved backwards) returns a
blocked result with a reason; the caller must then allow no new entry. A fill that cannot be
applied poisons the state (persisted) until an operator intervenes.
"""

from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Protocol

from pydantic import BeforeValidator, Field, model_validator

from aate.config.models import FeeConfig
from aate.domain.account import AccountInfo
from aate.domain.base import DomainModel
from aate.domain.enums import Side
from aate.domain.market import Pair
from aate.domain.orders import Fill
from aate.domain.types import NonNegDec, PositiveDec, UtcDatetime, to_decimal
from aate.logging import get_logger

_log = get_logger("accounting.tracker")
QUOTE = "idr"
SignedDec = Annotated[Decimal, BeforeValidator(to_decimal)]
_ZERO = Decimal(0)


WIB_OFFSET_MINUTES = 420  # Asia/Jakarta, no DST: the trading day runs 00:00-24:00 WIB (ADR-026)


class DayBoundary:
    """Maps an instant to its trading day for a fixed UTC offset (WIB = 420, UTC = 0)."""

    def __init__(self, utc_offset_minutes: int) -> None:
        if not -720 <= utc_offset_minutes <= 840:
            raise ValueError("utc_offset_minutes must be within -720..840")
        self._offset = timedelta(minutes=utc_offset_minutes)

    def day_of(self, instant: datetime) -> date:
        if instant.tzinfo is None or instant.utcoffset() is None:
            raise ValueError("naive datetime is not allowed")
        return (instant.astimezone(UTC) + self._offset).date()


class PairBook(DomainModel):
    quantity: NonNegDec
    cost: NonNegDec  # quote currency, includes quote-currency buy fees


class DayState(DomainModel):
    day: date
    start_equity: PositiveDec
    start_unrealized: SignedDec
    realized_net: SignedDec


class TrackerState(DomainModel):
    day: DayState | None = None
    books: dict[str, PairBook] = Field(default_factory=dict)
    seen_fills: tuple[str, ...] = ()
    inconsistent: str | None = None  # set when a fill could not be applied; blocks entries


class AccountSnapshot(DomainModel):
    now: UtcDatetime
    trading_day: date
    equity: PositiveDec
    start_of_day_equity: PositiveDec
    realized_net_pnl_today: SignedDec
    unrealized_net_pnl_today: SignedDec
    available_quote: NonNegDec


class SnapshotResult(DomainModel):
    snapshot: AccountSnapshot | None = None
    blocked_reason: str | None = None

    @model_validator(mode="after")
    def _exactly_one(self) -> "SnapshotResult":
        if (self.snapshot is None) == (self.blocked_reason is None):
            raise ValueError("exactly one of snapshot and blocked_reason must be set")
        return self


def _blocked(reason: str) -> SnapshotResult:
    _log.warning("accounting blocked: %s", reason)
    return SnapshotResult(blocked_reason=reason)


class _Inconsistent(Exception):
    pass


class TrackerStore(Protocol):
    def save(self, state: TrackerState) -> None: ...
    def load(self) -> TrackerState | None: ...


class DailyPnLTracker:
    def __init__(
        self,
        store: TrackerStore,
        boundary: DayBoundary,
        fees: FeeConfig,
        *,
        exit_slippage_bps: Decimal,
        quantity_tolerance: Decimal,
    ) -> None:
        if exit_slippage_bps < 0 or quantity_tolerance < 0:
            raise ValueError("exit_slippage_bps and quantity_tolerance must not be negative")
        self._store = store
        self._boundary = boundary
        self._exit_factor = Decimal(1) - (fees.taker_fee_percent / 100 + exit_slippage_bps / 10_000)
        self._tol = quantity_tolerance
        self._state = store.load() or TrackerState()

    @property
    def state(self) -> TrackerState:
        return self._state

    def _commit(self, new: TrackerState) -> None:
        self._store.save(new)  # persist first: a failed write leaves memory unchanged
        self._state = new

    # ------------------------------------------------------------ fills

    def ingest_fills(self, fills: Iterable[Fill]) -> None:
        """Apply new fills (idempotent by pair + fill id). Never raises for bad data: it sets
        ``inconsistent`` so every later ``observe`` is blocked."""
        st = self._state
        if st.inconsistent is not None:
            return
        seen = set(st.seen_fills)
        order = list(st.seen_fills)
        books = dict(st.books)
        realized, reason = _ZERO, None
        for f in sorted(fills, key=lambda x: (x.timestamp, x.fill_id)):
            key = f"{f.pair.id}:{f.fill_id}"
            if key in seen:
                continue
            try:
                pnl = self._apply(books, f)
            except _Inconsistent as exc:
                reason = f"fill {key}: {exc}"
                break
            seen.add(key)
            order.append(key)
            if pnl is not None and st.day is not None:
                if self._boundary.day_of(f.timestamp) == st.day.day:
                    realized += pnl
        day = st.day
        if day is not None and realized != 0:
            day = day.model_copy(update={"realized_net": day.realized_net + realized})
        new = TrackerState(day=day, books=books, seen_fills=tuple(order), inconsistent=reason)
        if new != st:
            self._commit(new)

    def _apply(self, books: dict[str, PairBook], f: Fill) -> Decimal | None:
        base, quote = f.pair.base, f.pair.quote
        if quote != QUOTE:
            raise _Inconsistent("not an IDR pair")
        base_fee = quote_fee = _ZERO
        if f.fee_currency == base:
            base_fee = f.fee
        elif f.fee_currency == quote:
            quote_fee = f.fee
        elif f.fee != 0:
            raise _Inconsistent(f"unsupported fee currency {f.fee_currency}")
        book = books.get(f.pair.id, PairBook(quantity=_ZERO, cost=_ZERO))
        if f.side is Side.BUY:
            qty = f.quantity - base_fee
            if qty <= 0:
                raise _Inconsistent("fee consumes the whole bought quantity")
            books[f.pair.id] = PairBook(
                quantity=book.quantity + qty, cost=book.cost + f.notional + quote_fee
            )
            return None
        if base_fee > 0:
            raise _Inconsistent("base-currency fee on a sell is not supported")
        if f.quantity > book.quantity + self._tol:
            raise _Inconsistent("sold more than the fills account for")
        if f.quantity >= book.quantity:
            removed, books[f.pair.id] = book.cost, PairBook(quantity=_ZERO, cost=_ZERO)
        else:
            removed = book.cost * f.quantity / book.quantity
            books[f.pair.id] = PairBook(
                quantity=book.quantity - f.quantity, cost=book.cost - removed
            )
        return f.notional - quote_fee - removed

    # ------------------------------------------------------------ observation

    def observe(
        self, now: datetime, account: AccountInfo | None, bids: Mapping[Pair, Decimal]
    ) -> SnapshotResult:
        st = self._state
        if st.inconsistent is not None:
            return _blocked(f"accounting state inconsistent: {st.inconsistent}")
        if account is None:
            return _blocked("account balances unknown")
        if self._exit_factor <= 0:
            return _blocked("exit cost assumption leaves no value")
        quote_bal = account.balance_of(QUOTE)
        equity = quote_bal.total if quote_bal else _ZERO
        available = quote_bal.available if quote_bal else _ZERO
        totals = {b.currency: b.total for b in account.balances if b.currency != QUOTE}
        unrealized = _ZERO
        assets = {a for a, t in totals.items() if t > 0}
        assets |= {k.split("_")[0] for k, b in st.books.items() if b.quantity > 0}
        for asset in sorted(assets):
            pair = Pair(base=asset, quote=QUOTE)
            total = totals.get(asset, _ZERO)
            book = st.books.get(pair.id)
            held = book.quantity if book else _ZERO
            if abs(total - held) > self._tol:
                return _blocked(f"{pair.id}: balance {total} not explained by fills ({held})")
            bid = bids.get(pair)
            if bid is None or bid <= 0:
                return _blocked(f"{pair.id}: no usable bid to value the holding")
            value = total * bid * self._exit_factor
            equity += value
            if book is not None:
                unrealized += held * bid * self._exit_factor - book.cost
        if equity <= 0:
            return _blocked("equity is not positive")
        today = self._boundary.day_of(now)
        day = st.day
        if day is not None and today < day.day:
            return _blocked("clock is earlier than the current trading day")
        if day is None or today > day.day:
            day = DayState(
                day=today, start_equity=equity, start_unrealized=unrealized, realized_net=_ZERO
            )
            self._commit(st.model_copy(update={"day": day}))
        return SnapshotResult(
            snapshot=AccountSnapshot(
                now=now,
                trading_day=day.day,
                equity=equity,
                start_of_day_equity=day.start_equity,
                realized_net_pnl_today=day.realized_net,
                unrealized_net_pnl_today=unrealized - day.start_unrealized,
                available_quote=available,
            )
        )
