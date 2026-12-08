from decimal import Decimal
from typing import Any

import pytest
from conftest import (
    NOW,
    NOW_MS,
    account_payload,
    history_entry,
    open_order_entry,
    trade_entry,
)

from aate.domain import (
    DataValidationError,
    ExchangeProtocolError,
    OrderStatus,
    OrderType,
    Pair,
    Side,
)
from aate.exchange.indodax import parsing_private as p

BTC = Pair.parse("btc_idr")


# ------------------------------------------------------------ account


def test_account_parses_permissions_and_balances() -> None:
    account = p.parse_account(account_payload())
    assert account.can_trade and not account.can_withdraw and not account.can_withdraw_fiat
    idr = account.balance_of("idr")
    assert idr is not None and idr.available == Decimal(900000) and idr.hold == Decimal(100000)
    assert idr.total == Decimal(1000000)
    assert account.balance_of("eth") is None


def test_withdraw_flags_are_reported() -> None:
    account = p.parse_account(account_payload(canWithdraw=True, canWithdrawFiat=True))
    assert account.can_withdraw and account.can_withdraw_fiat


@pytest.mark.parametrize("flag", ["canTrade", "canWithdraw", "canWithdrawFiat"])
def test_missing_permission_flag_fails_closed(flag: str) -> None:
    payload = account_payload()
    del payload[flag]
    with pytest.raises(DataValidationError, match=flag):
        p.parse_account(payload)


def test_non_boolean_permission_is_refused() -> None:
    with pytest.raises(DataValidationError):
        p.parse_account(account_payload(canWithdraw="false"))  # a truthy string must not pass


def test_duplicate_or_bad_balances_fail() -> None:
    dup = [{"asset": "IDR", "free": "1", "locked": "0"}] * 2
    with pytest.raises(DataValidationError):
        p.parse_account(account_payload(balances=dup))
    with pytest.raises(DataValidationError):
        p.parse_account(account_payload(balances=[{"asset": "IDR", "free": "-1", "locked": "0"}]))
    with pytest.raises(ExchangeProtocolError):
        p.parse_account(account_payload(balances="nope"))
    with pytest.raises(ExchangeProtocolError):
        p.parse_account([])


# ------------------------------------------------------------ open orders


def test_open_order_maps_to_domain() -> None:
    snap = p.parse_open_orders([open_order_entry()])
    order = snap.orders[0]
    assert order.order_id == "btcidr-limit-6423"  # the FULL id, not the numeric one
    assert order.client_order_id == "clientx-sj82ks82j"
    assert (order.pair, order.side, order.order_type) == (BTC, Side.SELL, OrderType.LIMIT)
    assert order.status is OrderStatus.OPEN
    assert order.price == Decimal("421004000") and order.quantity == Decimal("0.02")
    assert order.filled_quantity == 0 and order.created_at == NOW
    assert snap.rejected == () and snap.truncated is False


def test_partially_filled_and_unknown_status() -> None:
    snap = p.parse_open_orders(
        [
            open_order_entry(status="PARTIALLY_FILLED", executedQty="0.005"),
            open_order_entry(orderId=1, fullOrderId="btcidr-limit-1", status="SOMETHING_NEW"),
        ]
    )
    assert snap.orders[0].status is OrderStatus.PARTIALLY_FILLED
    assert snap.orders[0].filled_quantity == Decimal("0.005")
    # An unrecognised status is kept but flagged UNKNOWN so it can never look benign.
    assert snap.orders[1].status is OrderStatus.UNKNOWN


def test_empty_open_orders() -> None:
    assert p.parse_open_orders([]).orders == ()


def test_market_order_zero_price_becomes_none() -> None:
    order = p.parse_open_orders([open_order_entry(type="MARKET", price="0")]).orders[0]
    assert order.order_type is OrderType.MARKET and order.price is None


def test_blank_client_order_id_is_none() -> None:
    order = p.parse_open_orders([open_order_entry(clientOrderId="")]).orders[0]
    assert order.client_order_id is None


@pytest.mark.parametrize(
    "bad",
    [
        {"symbol": "BTCUSDT"},  # non-IDR pair is out of scope, but must not vanish silently
        {"type": "STOPLIMIT"},
        {"side": "HOLD"},
        {"origQty": "0"},
        {"origQty": "abc"},
        {"price": "-1"},
        {"time": 123},  # seconds instead of milliseconds
        {"fullOrderId": None},
        {"executedQty": "1"},  # executed > original
    ],
)
def test_bad_record_goes_to_rejected_not_dropped(bad: dict[str, Any]) -> None:
    snap = p.parse_open_orders(
        [open_order_entry(**bad), open_order_entry(orderId=2, fullOrderId="btcidr-limit-2")]
    )
    assert [o.order_id for o in snap.orders] == ["btcidr-limit-2"]
    assert len(snap.rejected) == 1


def test_missing_field_is_rejected() -> None:
    entry = open_order_entry()
    del entry["origQty"]
    snap = p.parse_open_orders([entry])
    assert snap.orders == () and len(snap.rejected) == 1


def test_non_object_record_is_rejected() -> None:
    snap = p.parse_open_orders(["junk", 5])
    assert len(snap.rejected) == 2


def test_duplicate_order_ids_fail_the_whole_response() -> None:
    with pytest.raises(DataValidationError, match="duplicate"):
        p.parse_open_orders([open_order_entry(), open_order_entry()])


def test_open_orders_wrong_shape_is_protocol_error() -> None:
    with pytest.raises(ExchangeProtocolError):
        p.parse_open_orders({"orders": []})


# ------------------------------------------------------------ single order


def test_get_order_parses_object() -> None:
    order = p.parse_order(open_order_entry(status="FILLED", executedQty="0.02"))
    assert order.status is OrderStatus.FILLED and order.remaining_quantity == 0


def test_get_order_without_full_id_fails_closed() -> None:
    entry = open_order_entry()
    del entry["fullOrderId"]
    with pytest.raises(DataValidationError):
        p.parse_order(entry)


def test_expect_object_rejects_arrays() -> None:
    with pytest.raises(ExchangeProtocolError):
        p.expect_object([], "order")


# ------------------------------------------------------------ order history


def test_history_uses_full_order_id_and_oriqty() -> None:
    snap = p.parse_order_history({"data": [history_entry()]}, limit=100)
    order = snap.orders[0]
    assert order.order_id == "btcidr-limit-6423" and order.quantity == Decimal("0.01")
    assert order.status is OrderStatus.FILLED and order.side is Side.BUY
    assert order.created_at == NOW and order.updated_at == NOW.replace(second=1)
    assert snap.truncated is False


def test_history_cancelled_with_stp_reason_still_parses() -> None:
    entry = history_entry(status="CANCELLED", executedQty="0", cancelReason="SELF_TRADE_PREVENTION")
    snap = p.parse_order_history({"data": [entry]}, limit=100)
    assert snap.orders[0].status is OrderStatus.CANCELLED


def test_history_finish_before_submit_is_rejected() -> None:
    snap = p.parse_order_history({"data": [history_entry(finishTime=NOW_MS - 5000)]}, limit=100)
    assert snap.orders == () and len(snap.rejected) == 1


def test_history_truncation_is_flagged_at_the_limit() -> None:
    rows = [history_entry(orderId=f"btcidr-limit-{i}") for i in range(10)]
    assert p.parse_order_history({"data": rows}, limit=10).truncated is True
    assert p.parse_order_history({"data": rows[:9]}, limit=10).truncated is False


@pytest.mark.parametrize("data", [[], {}, {"data": None}, {"data": {}}, {"rows": []}])
def test_history_wrong_shape_is_protocol_error(data: Any) -> None:
    with pytest.raises(ExchangeProtocolError):
        p.parse_order_history(data, limit=10)


# ------------------------------------------------------------ trades


def test_trade_maps_to_fill() -> None:
    fill = p.parse_trades({"data": [trade_entry()]}, limit=500).fills[0]
    assert fill.fill_id == "72057594037936570" and fill.order_id == "btcidr-limit-6423"
    assert fill.pair == BTC and fill.side is Side.BUY
    assert fill.price == Decimal("117000000") and fill.quantity == Decimal("0.01")
    assert fill.fee == Decimal(468) and fill.fee_currency == "idr" and fill.timestamp == NOW


def test_is_buyer_false_is_sell() -> None:
    assert (
        p.parse_trades({"data": [trade_entry(isBuyer=False)]}, limit=10).fills[0].side is Side.SELL
    )


def test_non_boolean_is_buyer_is_rejected() -> None:
    snap = p.parse_trades({"data": [trade_entry(isBuyer="true")]}, limit=10)
    assert snap.fills == () and snap.rejected[0].key == "72057594037936570"


@pytest.mark.parametrize(
    "bad", [{"qty": "0"}, {"price": "x"}, {"commission": "-1"}, {"symbol": "BTCUSDT"}, {"time": 5}]
)
def test_bad_trade_is_rejected(bad: dict[str, Any]) -> None:
    snap = p.parse_trades({"data": [trade_entry(**bad)]}, limit=10)
    assert snap.fills == () and len(snap.rejected) == 1


def test_duplicate_trade_ids_fail() -> None:
    with pytest.raises(DataValidationError, match="duplicate"):
        p.parse_trades({"data": [trade_entry(), trade_entry()]}, limit=10)


def test_trades_truncation_flag() -> None:
    rows = [trade_entry(tradeId=str(i)) for i in range(3)]
    assert p.parse_trades({"data": rows}, limit=3).truncated is True


# ------------------------------------------------------------ numeric order id


@pytest.mark.parametrize(
    "value,expected",
    [("6423", "6423"), ("btcidr-limit-6423", "6423"), ("BTCIDR-LIMIT-77", "77"), (" 5 ", "5")],
)
def test_numeric_order_id(value: str, expected: str) -> None:
    assert p.numeric_order_id(BTC, value) == expected


@pytest.mark.parametrize("value", ["", "abc", "btcidr-limit-", "ethidr-limit-1", "1-2", "6423; x"])
def test_numeric_order_id_rejects_foreign_or_malformed(value: str) -> None:
    with pytest.raises(DataValidationError):
        p.numeric_order_id(BTC, value)
