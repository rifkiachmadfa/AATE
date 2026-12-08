"""Pure parsers: decoded Indodax Trade API v2 private JSON -> domain models. No network, no clock.

Fail-closed policy (same as the public parsers):
- Wrong top-level shape raises ``ExchangeProtocolError``.
- A missing field or invalid value in a single-record response raises ``DataValidationError``.
- In list responses a bad record goes to ``rejected`` instead of being silently dropped. A rejected
  record may be a real order or fill, so consumers must treat it as unknown state.
- An unrecognised order status maps to ``OrderStatus.UNKNOWN``, never to a benign status.

Documentation notes (official TAPI v2 private docs, checked 2026-12-08):
- Open orders and get-order use a numeric ``orderId`` plus ``fullOrderId`` ("btcidr-limit-6423");
  order history and trades use the FULL id in ``orderId``. ``Order.order_id`` is always the full id.
- History/trades are wrapped as ``{"data": [...]}``; open orders is a bare array.
- Order history spells the original quantity ``oriQty`` (sic).
- ``time``/``submitTime``/``finishTime`` are milliseconds.
"""

import re
from collections.abc import Mapping
from typing import Any, TypeVar

from aate.domain.account import AccountInfo, Balance
from aate.domain.enums import OrderStatus, OrderType, Side
from aate.domain.errors import DataValidationError, ExchangeProtocolError
from aate.domain.market import Pair
from aate.domain.marketdata import Rejection
from aate.domain.orders import Fill, FillsSnapshot, Order, OrdersSnapshot
from aate.exchange.indodax.parsing import (
    _build,
    _dec,
    _field,
    _list,
    _mapping,
    _pair_from_compact,
    _record,
    _text,
    unix_millis,
)

_STATUS: dict[str, OrderStatus] = {
    "NEW": OrderStatus.OPEN,
    "PARTIALLY_FILLED": OrderStatus.PARTIALLY_FILLED,
    "FILLED": OrderStatus.FILLED,
    "CANCELLED": OrderStatus.CANCELLED,
    "REJECTED": OrderStatus.REJECTED,
}
_TYPE: dict[str, OrderType] = {"LIMIT": OrderType.LIMIT, "MARKET": OrderType.MARKET}
_SIDE: dict[str, Side] = {"BUY": Side.BUY, "SELL": Side.SELL}

_ORDER_ID = re.compile(r"(?:(?P<symbol>[A-Za-z0-9]+)-(?P<kind>[A-Za-z]+)-)?(?P<number>[0-9]+)")

T = TypeVar("T")


def numeric_order_id(pair: Pair, order_id: str) -> str:
    """Numeric id for /api/v2/order from a numeric id or a full id such as 'btcidr-limit-6423'."""
    match = _ORDER_ID.fullmatch(order_id.strip())
    if match is None:
        raise DataValidationError(f"order id has an unrecognised format: {order_id!r}")
    symbol = match.group("symbol")
    if symbol is not None and symbol.lower() != f"{pair.base}{pair.quote}":
        raise DataValidationError(f"order id {order_id!r} does not belong to pair {pair}")
    return match.group("number")


def _pair(symbol: Any, ctx: str) -> Pair:
    pair = _pair_from_compact(_text(symbol, f"{ctx}.symbol"))
    if pair is None:
        raise DataValidationError(f"{ctx}: symbol {symbol!r} is not an IDR pair")
    return pair


def _enum(table: Mapping[str, T], value: Any, ctx: str) -> T:
    key = _text(value, ctx).upper()
    if key not in table:
        raise DataValidationError(f"{ctx}: unrecognised value {value!r}")
    return table[key]


def _optional_text(record: Mapping[str, Any], key: str) -> str | None:
    value = record.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise DataValidationError(f"{key}: expected a string")
    return value.strip() or None


def _status(value: Any, ctx: str) -> OrderStatus:
    # Unknown status must not look benign: UNKNOWN blocks entries downstream.
    key = _text(value, ctx).upper()
    return _STATUS.get(key, OrderStatus.UNKNOWN)


# ---------------------------------------------------------------- account


def parse_account(data: Any) -> AccountInfo:
    root = _mapping(data, "account")
    permissions: dict[str, bool] = {}
    for key in ("canTrade", "canWithdraw", "canWithdrawFiat"):
        flag = _field(root, key, "account")
        if not isinstance(flag, bool):
            raise DataValidationError(f"account.{key}: expected a boolean")
        permissions[key] = flag
    raw_balances = _list(root.get("balances"), "account.balances")
    balances: list[Balance] = []
    for index, raw in enumerate(raw_balances):
        ctx = f"account.balances[{index}]"
        record = _record(raw, ctx)
        balances.append(
            _build(
                Balance,
                ctx,
                currency=_field(record, "asset", ctx),
                available=_dec(_field(record, "free", ctx), f"{ctx}.free"),
                hold=_dec(_field(record, "locked", ctx), f"{ctx}.locked"),
            )
        )
    return _build(
        AccountInfo,
        "account",
        can_trade=permissions["canTrade"],
        can_withdraw=permissions["canWithdraw"],
        can_withdraw_fiat=permissions["canWithdrawFiat"],
        balances=tuple(balances),
    )


# ---------------------------------------------------------------- orders


def parse_order(
    data: Any, *, id_key: str = "fullOrderId", quantity_key: str = "origQty", ctx: str = "order"
) -> Order:
    """One order record (open orders, get-order, or history)."""
    record = _record(data, ctx)
    pair = _pair(_field(record, "symbol", ctx), ctx)
    order_type = _enum(_TYPE, _field(record, "type", ctx), f"{ctx}.type")
    price = _dec(_field(record, "price", ctx), f"{ctx}.price")
    created_key = "submitTime" if "submitTime" in record else "time"
    updated = record.get("finishTime")
    return _build(
        Order,
        ctx,
        order_id=_text(_field(record, id_key, ctx), f"{ctx}.{id_key}"),
        client_order_id=_optional_text(record, "clientOrderId"),
        pair=pair,
        side=_enum(_SIDE, _field(record, "side", ctx), f"{ctx}.side"),
        order_type=order_type,
        status=_status(_field(record, "status", ctx), f"{ctx}.status"),
        # A market order has no limit price; the exchange may report 0 for it.
        price=None if order_type is OrderType.MARKET and price == 0 else price,
        quantity=_dec(_field(record, quantity_key, ctx), f"{ctx}.{quantity_key}"),
        filled_quantity=_dec(_field(record, "executedQty", ctx), f"{ctx}.executedQty"),
        created_at=unix_millis(_field(record, created_key, ctx), f"{ctx}.{created_key}"),
        updated_at=None if updated is None else unix_millis(updated, f"{ctx}.finishTime"),
    )


def _order_list(
    items: list[Any], *, id_key: str, quantity_key: str, limit: int | None, source: str
) -> OrdersSnapshot:
    orders: list[Order] = []
    rejected: list[Rejection] = []
    for index, raw in enumerate(items):
        ctx = f"{source}[{index}]"
        try:
            orders.append(parse_order(raw, id_key=id_key, quantity_key=quantity_key, ctx=ctx))
        except DataValidationError as exc:
            key = ctx
            if isinstance(raw, dict) and isinstance(raw.get(id_key), str):
                key = raw[id_key]
            rejected.append(Rejection(key=key, reason=str(exc)))
    ids = [o.order_id for o in orders]
    if len(ids) != len(set(ids)):
        raise DataValidationError(f"{source}: duplicate order ids in one response")
    return OrdersSnapshot(
        orders=tuple(orders),
        rejected=tuple(rejected),
        truncated=limit is not None and len(items) >= limit,
    )


def parse_open_orders(data: Any) -> OrdersSnapshot:
    return _order_list(
        _list(data, "openOrders"),
        id_key="fullOrderId",
        quantity_key="origQty",
        limit=None,
        source="openOrders",
    )


def parse_order_history(data: Any, *, limit: int) -> OrdersSnapshot:
    items = _list(_mapping(data, "order_histories").get("data"), "order_histories.data")
    return _order_list(
        items, id_key="orderId", quantity_key="oriQty", limit=limit, source="order_histories"
    )


# ---------------------------------------------------------------- trades


def parse_fill(data: Any, ctx: str = "trade") -> Fill:
    record = _record(data, ctx)
    is_buyer = _field(record, "isBuyer", ctx)
    if not isinstance(is_buyer, bool):
        raise DataValidationError(f"{ctx}.isBuyer: expected a boolean")
    return _build(
        Fill,
        ctx,
        fill_id=_text(_field(record, "tradeId", ctx), f"{ctx}.tradeId"),
        order_id=_text(_field(record, "orderId", ctx), f"{ctx}.orderId"),
        pair=_pair(_field(record, "symbol", ctx), ctx),
        side=Side.BUY if is_buyer else Side.SELL,
        price=_dec(_field(record, "price", ctx), f"{ctx}.price"),
        quantity=_dec(_field(record, "qty", ctx), f"{ctx}.qty"),
        fee=_dec(_field(record, "commission", ctx), f"{ctx}.commission"),
        fee_currency=_field(record, "commissionAsset", ctx),
        timestamp=unix_millis(_field(record, "time", ctx), f"{ctx}.time"),
    )


def parse_trades(data: Any, *, limit: int) -> FillsSnapshot:
    items = _list(_mapping(data, "myTrades").get("data"), "myTrades.data")
    fills: list[Fill] = []
    rejected: list[Rejection] = []
    for index, raw in enumerate(items):
        ctx = f"myTrades[{index}]"
        try:
            fills.append(parse_fill(raw, ctx))
        except DataValidationError as exc:
            key = raw["tradeId"] if isinstance(raw, dict) and "tradeId" in raw else ctx
            rejected.append(Rejection(key=str(key), reason=str(exc)))
    ids = [f.fill_id for f in fills]
    if len(ids) != len(set(ids)):
        raise DataValidationError("myTrades: duplicate trade ids in one response")
    return FillsSnapshot(
        fills=tuple(fills), rejected=tuple(rejected), truncated=len(items) >= limit
    )


def expect_object(data: Any, ctx: str) -> Mapping[str, Any]:
    """Public wrapper used by the client for single-object responses."""
    if not isinstance(data, dict):
        raise ExchangeProtocolError(f"{ctx}: expected a JSON object, got {type(data).__name__}")
    return data
