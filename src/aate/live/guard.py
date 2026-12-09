"""Pilot guard rails (M8b/M8c): halt file, guarded and shadow gateways, arming phrase.

Everything here fails closed. The ``GuardedGateway`` is the LAST line before the exchange client:
whatever the loop, ML or a bug decides, a BUY outside the pilot limits (or while halted) is
refused as ``OrderRejectedError`` ("definitively not sent"). SELL orders and cancels are never
blocked, because an open position must always stay protectable.
"""

import hashlib
import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from aate.config.models import AppConfig, PilotConfig
from aate.domain.enums import OrderType, Side
from aate.domain.errors import OrderRejectedError
from aate.domain.market import Pair
from aate.domain.types import PositiveDec
from aate.exchange.order_gateway import CancelAck, OrderGateway, SubmitAck
from aate.exchange.private_source import PrivateReadSource
from aate.execution.orders import OrderState

# ---------------------------------------------------------------- halt (kill switch)


@dataclass(frozen=True)
class HaltStatus:
    halted: bool
    reason: str = ""
    source: str = ""  # "manual" or "auto:<trigger>"
    at: str = ""


class HaltController:
    """Persistent kill switch in ``<state_dir>/halt.json``. A missing file means NOT halted; an
    unreadable or malformed file means HALTED. Only an explicit ``resume`` clears it, never a
    restart, so an automatic halt survives a crash."""

    def __init__(self, state_dir: Path) -> None:
        self._file = state_dir / "halt.json"

    def status(self) -> HaltStatus:
        if not self._file.exists():
            return HaltStatus(False)
        try:
            body = json.loads(self._file.read_text())
            if body.get("halted") is not True:
                raise ValueError("halt file without halted=true")
            return HaltStatus(True, str(body["reason"]), str(body["source"]), str(body["at"]))
        except (OSError, ValueError, KeyError, TypeError):
            return HaltStatus(True, "halt file unreadable", "auto:halt_file", "")

    def gate(self) -> str | None:
        st = self.status()
        return f"halted ({st.source}): {st.reason}" if st.halted else None

    def halt(self, reason: str, source: str, now: datetime | None = None) -> HaltStatus:
        """Idempotent: the FIRST halt reason is kept (a later trigger does not overwrite it)."""
        current = self.status()
        if current.halted:
            return current
        at = (now or datetime.now(UTC)).isoformat()
        body = {"halted": True, "reason": reason, "source": source, "at": at}
        self._write(body)
        return HaltStatus(True, reason, source, at)

    def resume(self) -> None:
        try:
            self._file.unlink()
        except FileNotFoundError:
            pass

    def _write(self, body: dict[str, object]) -> None:
        self._file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._file.with_suffix(".tmp")
        tmp.write_text(json.dumps(body))
        os.replace(tmp, self._file)  # atomic


# ---------------------------------------------------------------- arming


def arming_phrase(app: AppConfig) -> str:
    """The exact text the operator must type to arm live orders. It embeds a hash of the WHOLE
    config and the allocation cap, so editing any limit after reading the phrase invalidates it."""
    if app.pilot is None:
        raise ValueError("arming needs the [pilot] section")
    digest = hashlib.sha256(app.model_dump_json().encode()).hexdigest()[:8]
    return f"ARM-LIVE-{digest}-{app.pilot.allocation_cap_quote.normalize():f}IDR"


# ---------------------------------------------------------------- gateways


class GuardedGateway:
    """Implements ``OrderGateway`` around the real trade client; enforces the ``[pilot]`` limits.

    ``bind`` supplies position-derived inputs after the stack exists; until then every BUY is
    refused (fail-closed)."""

    def __init__(self, inner: OrderGateway, pilot: PilotConfig, halt: HaltController) -> None:
        self._inner = inner
        self._pilot = pilot
        self._halt = halt
        self._exposure: Callable[[str], Decimal] | None = None
        self._entries_today: Callable[[], int] | None = None

    def bind(self, exposure: Callable[[str], Decimal], entries_today: Callable[[], int]) -> None:
        """``exposure(exclude_client_order_id)``: notional of open entries other than the one
        being checked. ``entries_today()``: entries counted today INCLUDING the one in flight."""
        self._exposure, self._entries_today = exposure, entries_today

    def check_buy(
        self, pair: Pair, price: Decimal, quantity: Decimal, client_order_id: str
    ) -> str | None:
        gate = self._halt.gate()
        if gate is not None:
            return gate
        if pair.id not in self._pilot.pairs:
            return f"{pair.id} is not in the pilot whitelist"
        notional = price * quantity
        if notional > self._pilot.max_order_notional_quote:
            cap = self._pilot.max_order_notional_quote
            return f"order notional {notional} exceeds pilot max {cap}"
        if self._exposure is None or self._entries_today is None:
            return "pilot guard is not bound to the position state"
        try:
            exposure = self._exposure(client_order_id)
            entries = self._entries_today()
        except Exception as exc:  # noqa: BLE001 - unknown exposure fails closed
            return f"cannot determine pilot exposure: {type(exc).__name__}"
        if exposure + notional > self._pilot.allocation_cap_quote:
            cap = self._pilot.allocation_cap_quote
            return f"open entries {exposure} + {notional} exceed allocation cap {cap}"
        if entries > self._pilot.max_entries_per_day:
            return f"pilot entry cap {self._pilot.max_entries_per_day}/day reached"
        return None

    def submit_limit(
        self,
        *,
        pair: Pair,
        side: Side,
        price: PositiveDec,
        quantity: PositiveDec,
        client_order_id: str,
    ) -> SubmitAck:
        if side is Side.BUY:
            reason = self.check_buy(pair, price, quantity, client_order_id)
            if reason is not None:
                raise OrderRejectedError(f"pilot guard: {reason}")
        return self._inner.submit_limit(
            pair=pair, side=side, price=price, quantity=quantity, client_order_id=client_order_id
        )

    def cancel_order(self, *, pair: Pair, client_order_id: str) -> CancelAck:
        return self._inner.cancel_order(pair=pair, client_order_id=client_order_id)


class ShadowGateway:
    """Shadow mode sink: records what WOULD have been sent and never touches an exchange.
    It answers ``OrderRejectedError`` ("definitively not sent"), so the position closes cleanly and
    nothing is left UNKNOWN. It holds no network client and cannot be turned into a live one."""

    def __init__(self, log_file: Path) -> None:
        self._file = log_file
        self.intents: list[dict[str, str]] = []

    def submit_limit(
        self,
        *,
        pair: Pair,
        side: Side,
        price: PositiveDec,
        quantity: PositiveDec,
        client_order_id: str,
    ) -> SubmitAck:
        intent = {
            "at": datetime.now(UTC).isoformat(),
            "pair": pair.id,
            "side": side.value,
            "type": OrderType.LIMIT.value,
            "price": str(price),
            "quantity": str(quantity),
            "client_order_id": client_order_id,
        }
        self.intents.append(intent)
        self._file.parent.mkdir(parents=True, exist_ok=True)
        with self._file.open("a") as fh:
            fh.write(json.dumps(intent) + "\n")
        raise OrderRejectedError("shadow mode: order computed but not sent")

    def cancel_order(self, *, pair: Pair, client_order_id: str) -> CancelAck:
        raise OrderRejectedError("shadow mode: nothing to cancel")


class LiveExchange:
    """One object that is both ``OrderGateway`` and ``PrivateReadSource`` (the ``Exchange``
    protocol of ``build_stack``): writes go to ``gateway``, reads to ``reader``."""

    def __init__(self, gateway: OrderGateway, reader: PrivateReadSource) -> None:
        self._gw = gateway
        self._rd = reader

    def submit_limit(self, **kwargs):  # type: ignore[no-untyped-def]
        return self._gw.submit_limit(**kwargs)

    def cancel_order(self, **kwargs):  # type: ignore[no-untyped-def]
        return self._gw.cancel_order(**kwargs)

    def get_account(self):  # type: ignore[no-untyped-def]
        return self._rd.get_account()

    def get_open_orders(self, pair=None):  # type: ignore[no-untyped-def]
        return self._rd.get_open_orders(pair)

    def get_order(self, pair, **kwargs):  # type: ignore[no-untyped-def]
        return self._rd.get_order(pair, **kwargs)

    def get_order_history(self, pair, **kwargs):  # type: ignore[no-untyped-def]
        return self._rd.get_order_history(pair, **kwargs)

    def get_trades(self, pair, **kwargs):  # type: ignore[no-untyped-def]
        return self._rd.get_trades(pair, **kwargs)


# ---------------------------------------------------------------- position-derived inputs


def open_entry_notional(positions, execution, exclude: str) -> Decimal:  # type: ignore[no-untyped-def]
    """Conservative notional of entries not yet closed: a working entry counts at its full limit
    notional, a finished one at what it actually bought. Partial exits are ignored (overstates)."""
    total = Decimal(0)
    for position in positions.positions():
        if position.state.value == "closed" or position.entry_client_order_id == exclude:
            continue
        order = execution.ledger.get(position.entry_client_order_id)  # unknown id raises
        if order.state in (OrderState.REJECTED, OrderState.CANCELLED) and not order.fills:
            continue
        total += (
            sum((f.notional for f in order.fills), Decimal(0))
            if order.is_terminal
            else order.price * order.quantity
        )
    return total


def entries_today(positions, day_of: Callable[[datetime], object], today: object) -> int:  # type: ignore[no-untyped-def]
    return sum(
        1 for p in positions.positions() if p.entry_counted and day_of(p.created_at) == today
    )


__all__ = [
    "GuardedGateway", "HaltController", "HaltStatus", "LiveExchange", "ShadowGateway",
    "arming_phrase", "entries_today", "open_entry_notional",
]  # fmt: skip
