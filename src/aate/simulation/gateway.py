"""Simulated exchange (M7b): ``OrderGateway`` + ``PrivateReadSource`` over an in-memory book.

The same ``ExecutionManager`` and ``Reconciler`` run on top of it, with no simulation branch:
the manager gets this object as its gateway and ``Reconciler(sim)`` as its resolver.

Fill model (same spirit as ``aate.exits.replay``; pessimistic, no price improvement):
- A resting limit order is only considered for candles that OPEN at or after it was created
  and are CLOSED at the simulated time (no look-ahead). A buy fills if the candle low reaches
  its price, a sell if the high does; always AT the limit price.
- Liquidity per candle = ``participation_rate`` x candle volume (base units, shared by all
  orders on the pair), so large orders fill partially over several candles.
- A limit that crosses the quote set via ``set_quote`` fills immediately at ITS OWN price.
- Fees come from ``FeeConfig``: buys pay in base currency, sells in IDR (Indodax). Resting
  fills pay the taker fee unless ``resting_fee="maker"`` (default is the conservative choice).
- Balances are held on order placement and released on cancel; insufficient balance or (when
  ``rules`` are given) an order below minimum/precision is a definitive ``OrderRejectedError``.
Candle volume is ASSUMED to be in base units; confirm against live data before trusting
fill sizes.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from typing import Literal

from pydantic import model_validator

from aate.config.models import FeeConfig
from aate.domain.account import AccountInfo, Balance
from aate.domain.base import DomainModel
from aate.domain.enums import OrderStatus, OrderType, Side
from aate.domain.errors import (
    ExchangeProtocolError,
    ExchangeRateLimitError,
    ExchangeTimeoutError,
    OrderNotFoundError,
    OrderRejectedError,
)
from aate.domain.market import Pair, PairRules
from aate.domain.marketdata import Candle
from aate.domain.orders import Fill, FillsSnapshot, Order, OrdersSnapshot
from aate.domain.types import PositiveDec, require_utc
from aate.exchange.order_gateway import CancelAck, SubmitAck
from aate.simulation.faults import FaultKind, Op, validate_fault

QUOTE = "idr"
_QTY_STEP = Decimal("0.00000001")
_ZERO = Decimal(0)


class SimClock:
    """Virtual wall clock (implements ``WallClock``); it can only move forward."""

    def __init__(self, start: datetime) -> None:
        self._now = require_utc(start)

    def utcnow(self) -> datetime:
        return self._now

    def set(self, now: datetime) -> None:
        now = require_utc(now)
        if now < self._now:
            raise ValueError("simulated clock cannot go backwards")
        self._now = now


class SimulationConfig(DomainModel):
    fees: FeeConfig
    participation_rate: PositiveDec  # fraction of candle volume fillable per candle, (0, 1]
    resting_fee: Literal["taker", "maker"] = "taker"

    @model_validator(mode="after")
    def _check(self) -> "SimulationConfig":
        if self.participation_rate > 1:
            raise ValueError("participation_rate must be <= 1")
        return self


@dataclass
class _Rec:
    seq: int
    order_id: str
    client_order_id: str
    pair: Pair
    side: Side
    price: Decimal
    quantity: Decimal
    created_at: datetime
    updated_at: datetime
    filled: Decimal = _ZERO
    status: OrderStatus = OrderStatus.OPEN
    vanished: bool = False

    @property
    def remaining(self) -> Decimal:
        return self.quantity - self.filled

    @property
    def is_open(self) -> bool:
        return self.status in (OrderStatus.OPEN, OrderStatus.PARTIALLY_FILLED)


class SimulatedGateway:
    def __init__(
        self,
        config: SimulationConfig,
        clock: SimClock,
        balances: Mapping[str, Decimal],
        rules: Mapping[Pair, PairRules] | None = None,
    ) -> None:
        self._cfg = config
        self._clock = clock
        self._rules = rules
        self._bal: dict[str, list[Decimal]] = {}  # currency -> [available, hold]
        for cur, amount in balances.items():
            if amount < 0:
                raise ValueError("initial balance must not be negative")
            self._bal[cur.lower()] = [Decimal(amount), _ZERO]
        self._recs: list[_Rec] = []
        self._by_client: dict[str, _Rec] = {}
        self._fills: list[Fill] = []
        self._quotes: dict[Pair, tuple[Decimal, Decimal]] = {}
        self._faults: dict[Op, list[FaultKind]] = {op: [] for op in Op}

    # ------------------------------------------------------------ driver API

    def inject(self, op: Op, kind: FaultKind, times: int = 1) -> None:
        validate_fault(op, kind)
        self._faults[op].extend([kind] * times)

    def set_quote(self, pair: Pair, bid: Decimal, ask: Decimal) -> None:
        if not 0 < bid <= ask:
            raise ValueError("need 0 < bid <= ask")
        self._quotes[pair] = (bid, ask)

    def on_candle(self, candle: Candle) -> tuple[Fill, ...]:
        """Match resting orders against one CLOSED candle. Returns the new fills."""
        if self._clock.utcnow() < candle.close_time:
            raise ValueError("candle is not closed at the simulated time (look-ahead)")
        budget = candle.volume * self._cfg.participation_rate
        new: list[Fill] = []
        for rec in self._recs:
            if rec.pair != candle.pair or not rec.is_open or rec.created_at > candle.open_time:
                continue
            touched = candle.low <= rec.price if rec.side is Side.BUY else candle.high >= rec.price
            if not touched:
                continue
            qty = min(rec.remaining, budget).quantize(_QTY_STEP, rounding=ROUND_DOWN)
            if qty <= 0:
                continue
            budget -= qty
            new.append(self._fill(rec, qty, candle.close_time, self._resting_pct()))
        return tuple(new)

    def balance(self, currency: str) -> tuple[Decimal, Decimal]:
        available, hold = self._bal.get(currency.lower(), [_ZERO, _ZERO])
        return available, hold

    # ------------------------------------------------------------ OrderGateway

    def submit_limit(
        self,
        *,
        pair: Pair,
        side: Side,
        price: PositiveDec,
        quantity: PositiveDec,
        client_order_id: str,
    ) -> SubmitAck:
        fault = self._take(Op.SUBMIT)
        self._raise_if_no_effect(fault)
        rec = self._place(pair, side, price, quantity, client_order_id)
        if fault is FaultKind.VANISH:
            rec.vanished = True
        if fault is FaultKind.TIMEOUT_AFTER_EFFECT:
            raise ExchangeTimeoutError("simulated: response lost after the order was placed")
        return SubmitAck(
            exchange_order_id=rec.order_id,
            client_order_id=client_order_id,
            pair=pair,
            side=side,
            order_type=OrderType.LIMIT,
            price=price,
            quantity=quantity,
            executed_quantity=rec.filled,
        )

    def cancel_order(self, *, pair: Pair, client_order_id: str) -> CancelAck:
        fault = self._take(Op.CANCEL)
        self._raise_if_no_effect(fault)
        rec = self._by_client.get(client_order_id)
        if rec is None or rec.pair != pair:
            raise OrderNotFoundError("simulated: unknown order")
        if not rec.is_open:
            raise ExchangeProtocolError("simulated: order is not open")
        if rec.side is Side.BUY:
            self._move_hold(pair.quote, rec.price * rec.remaining)
        else:
            self._move_hold(pair.base, rec.remaining)
        rec.status = OrderStatus.CANCELLED
        rec.updated_at = self._clock.utcnow()
        if fault is FaultKind.TIMEOUT_AFTER_EFFECT:
            raise ExchangeTimeoutError("simulated: response lost after the cancel took effect")
        return CancelAck(
            exchange_order_id=rec.order_id,
            client_order_id=client_order_id,
            executed_quantity=rec.filled,
        )

    # ------------------------------------------------------------ PrivateReadSource

    def get_account(self) -> AccountInfo:
        self._read_fault()
        return AccountInfo(
            can_trade=True,
            can_withdraw=False,
            can_withdraw_fiat=False,
            balances=tuple(
                Balance(currency=c, available=a, hold=h)
                for c, (a, h) in sorted(self._bal.items())
                if a + h > 0
            ),
        )

    def get_open_orders(self, pair: Pair | None = None) -> OrdersSnapshot:
        self._read_fault()
        return OrdersSnapshot(
            orders=tuple(
                self._view(r)
                for r in self._recs
                if r.is_open and not r.vanished and (pair is None or r.pair == pair)
            )
        )

    def get_order(
        self, pair: Pair, *, order_id: str | None = None, client_order_id: str | None = None
    ) -> Order:
        self._read_fault()
        for r in self._recs:
            if r.pair != pair or r.vanished:
                continue
            if (order_id is not None and r.order_id == order_id) or (
                client_order_id is not None and r.client_order_id == client_order_id
            ):
                return self._view(r)
        raise OrderNotFoundError("simulated: order not found")

    def get_order_history(
        self,
        pair: Pair,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int | None = None,
    ) -> OrdersSnapshot:
        self._read_fault()
        rows = [
            self._view(r)
            for r in reversed(self._recs)
            if r.pair == pair
            and not r.is_open
            and not r.vanished
            and (start is None or r.updated_at >= start)
            and (end is None or r.updated_at <= end)
        ]
        truncated = limit is not None and len(rows) > limit
        return OrdersSnapshot(orders=tuple(rows[:limit] if limit else rows), truncated=truncated)

    def get_trades(
        self,
        pair: Pair,
        *,
        order_id: str | None = None,
        client_order_id: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int | None = None,
    ) -> FillsSnapshot:
        self._read_fault()
        wanted = order_id
        if client_order_id is not None:
            rec = self._by_client.get(client_order_id)
            wanted = rec.order_id if rec else "\0none"
        rows = [
            f
            for f in self._fills
            if f.pair == pair
            and (wanted is None or f.order_id == wanted)
            and (start is None or f.timestamp >= start)
            and (end is None or f.timestamp <= end)
        ]
        truncated = limit is not None and len(rows) > limit
        return FillsSnapshot(fills=tuple(rows[:limit] if limit else rows), truncated=truncated)

    # ------------------------------------------------------------ internals

    # ------------------------------------------------------------ persistence (paper restarts)

    def export_state(self) -> str:
        """Exchange-side state as JSON, so a paper daemon restart does not erase the simulated
        exchange. Scripted faults are test-only and are not persisted."""
        recs = [
            {
                "seq": r.seq, "order_id": r.order_id, "client_order_id": r.client_order_id,
                "pair": r.pair.id, "side": r.side.value, "price": str(r.price),
                "quantity": str(r.quantity), "created_at": r.created_at.isoformat(),
                "updated_at": r.updated_at.isoformat(), "filled": str(r.filled),
                "status": r.status.value, "vanished": r.vanished,
            }
            for r in self._recs
        ]  # fmt: skip
        return json.dumps(
            {
                "bal": {c: [str(a), str(h)] for c, (a, h) in sorted(self._bal.items())},
                "recs": recs,
                "fills": [f.model_dump_json() for f in self._fills],
                "quotes": {p.id: [str(b), str(a)] for p, (b, a) in self._quotes.items()},
            }
        )

    def import_state(self, text: str) -> None:
        """Replace this gateway's state with an earlier ``export_state`` (restart recovery)."""
        raw = json.loads(text)
        self._bal = {c: [Decimal(a), Decimal(h)] for c, (a, h) in raw["bal"].items()}
        self._recs = [
            _Rec(
                seq=r["seq"], order_id=r["order_id"], client_order_id=r["client_order_id"],
                pair=Pair.parse(r["pair"]), side=Side(r["side"]), price=Decimal(r["price"]),
                quantity=Decimal(r["quantity"]),
                created_at=datetime.fromisoformat(r["created_at"]),
                updated_at=datetime.fromisoformat(r["updated_at"]),
                filled=Decimal(r["filled"]), status=OrderStatus(r["status"]),
                vanished=r["vanished"],
            )
            for r in raw["recs"]
        ]  # fmt: skip
        self._by_client = {r.client_order_id: r for r in self._recs}
        self._fills = [Fill.model_validate_json(f) for f in raw["fills"]]
        self._quotes = {
            Pair.parse(k): (Decimal(b), Decimal(a)) for k, (b, a) in raw["quotes"].items()
        }

    def _take(self, op: Op) -> FaultKind | None:
        queue = self._faults[op]
        return queue.pop(0) if queue else None

    @staticmethod
    def _raise_if_no_effect(fault: FaultKind | None) -> None:
        if fault is FaultKind.TIMEOUT_NO_EFFECT:
            raise ExchangeTimeoutError("simulated: request lost")
        if fault is FaultKind.RATE_LIMIT:
            raise ExchangeRateLimitError("simulated: HTTP 429")

    def _read_fault(self) -> None:
        self._raise_if_no_effect(self._take(Op.READ))

    def _resting_pct(self) -> Decimal:
        fees = self._cfg.fees
        return (
            fees.maker_fee_percent if self._cfg.resting_fee == "maker" else fees.taker_fee_percent
        )

    def _move_hold(self, currency: str, amount: Decimal) -> None:
        bal = self._bal[currency]
        bal[1] -= amount
        bal[0] += amount

    def _place(
        self, pair: Pair, side: Side, price: Decimal, quantity: Decimal, client_order_id: str
    ) -> _Rec:
        if client_order_id in self._by_client:
            # Real Indodax reports a duplicate client id ambiguously (-2010): never "rejected".
            raise ExchangeProtocolError("simulated: duplicate client order id")
        if pair.quote != QUOTE:
            raise OrderRejectedError("simulated: only IDR pairs")
        if self._rules is not None:
            rules = self._rules.get(pair)
            if rules is None or rules.quantize_volume(quantity) != quantity:
                raise OrderRejectedError("simulated: unknown pair or volume precision")
            if not rules.meets_minimums(price, quantity):
                raise OrderRejectedError("simulated: below the minimum order")
        spend_cur, spend = (
            (pair.quote, price * quantity) if side is Side.BUY else (pair.base, quantity)
        )
        bal = self._bal.setdefault(spend_cur, [_ZERO, _ZERO])
        if bal[0] < spend:
            raise OrderRejectedError("simulated: insufficient balance")
        bal[0] -= spend
        bal[1] += spend
        now = self._clock.utcnow()
        rec = _Rec(
            seq=len(self._recs) + 1,
            order_id=str(len(self._recs) + 1),
            client_order_id=client_order_id,
            pair=pair,
            side=side,
            price=price,
            quantity=quantity,
            created_at=now,
            updated_at=now,
        )
        self._recs.append(rec)
        self._by_client[client_order_id] = rec
        quote = self._quotes.get(pair)
        if quote is not None:
            bid, ask = quote
            if (side is Side.BUY and price >= ask) or (side is Side.SELL and price <= bid):
                self._fill(rec, quantity, now, self._cfg.fees.taker_fee_percent)
        return rec

    def _fill(self, rec: _Rec, qty: Decimal, ts: datetime, fee_percent: Decimal) -> Fill:
        pair, notional = rec.pair, rec.price * qty
        fee_raw = (qty if rec.side is Side.BUY else notional) * fee_percent / 100
        fee = fee_raw.quantize(_QTY_STEP, rounding=ROUND_UP)
        if rec.side is Side.BUY:
            self._bal[pair.quote][1] -= notional
            base = self._bal.setdefault(pair.base, [_ZERO, _ZERO])
            base[0] += qty - fee
            fee_currency = pair.base
        else:
            self._bal[pair.base][1] -= qty
            self._bal[pair.quote][0] += notional - fee
            fee_currency = pair.quote
        fill = Fill(
            fill_id=f"T{len(self._fills) + 1}",
            order_id=rec.order_id,
            pair=pair,
            side=rec.side,
            price=rec.price,
            quantity=qty,
            fee=fee,
            fee_currency=fee_currency,
            timestamp=ts,
        )
        self._fills.append(fill)
        rec.filled += qty
        rec.status = OrderStatus.FILLED if rec.remaining == 0 else OrderStatus.PARTIALLY_FILLED
        rec.updated_at = max(rec.updated_at, ts)
        return fill

    @staticmethod
    def _view(r: _Rec) -> Order:
        return Order(
            order_id=r.order_id,
            client_order_id=r.client_order_id,
            pair=r.pair,
            side=r.side,
            order_type=OrderType.LIMIT,
            status=r.status,
            price=r.price,
            quantity=r.quantity,
            filled_quantity=r.filled,
            created_at=r.created_at,
            updated_at=r.updated_at,
        )
