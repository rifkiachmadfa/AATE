from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError

from aate.domain import Balance, Fill, Order, OrderStatus, OrderType, Pair, Side

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
PAIR = Pair.parse("btc_idr")


def _order(**overrides: object) -> Order:
    data: dict[str, object] = {
        "order_id": "123",
        "pair": PAIR,
        "side": Side.BUY,
        "order_type": OrderType.LIMIT,
        "status": OrderStatus.OPEN,
        "price": "1000000000",
        "quantity": "0.01",
        "created_at": T0,
    }
    data.update(overrides)
    return Order(**data)  # type: ignore[arg-type]


def _fill(**overrides: object) -> Fill:
    data: dict[str, object] = {
        "fill_id": "t1",
        "order_id": "123",
        "pair": PAIR,
        "side": Side.BUY,
        "price": "1000000000",
        "quantity": "0.01",
        "fee": "0.00003",
        "fee_currency": "BTC",
        "timestamp": T0,
    }
    data.update(overrides)
    return Fill(**data)  # type: ignore[arg-type]


def test_balance_total_and_normalization() -> None:
    bal = Balance(currency="IDR", available="900000", hold="100000")  # type: ignore[arg-type]
    assert bal.currency == "idr"
    assert bal.total == Decimal("1000000")


def test_balance_hold_defaults_to_zero() -> None:
    assert Balance(currency="btc", available="0.5").total == Decimal("0.5")  # type: ignore[arg-type]


def test_balance_rejects_negative() -> None:
    with pytest.raises(ValidationError):
        Balance(currency="btc", available="-1")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        Balance(currency="btc", available="1", hold="-1")  # type: ignore[arg-type]


def test_order_valid_and_remaining() -> None:
    order = _order(filled_quantity="0.004")
    assert order.remaining_quantity == Decimal("0.006")


def test_limit_order_requires_price() -> None:
    with pytest.raises(ValidationError):
        _order(price=None)


def test_stop_limit_order_requires_price() -> None:
    with pytest.raises(ValidationError):
        _order(order_type=OrderType.STOP_LIMIT, price=None)


def test_market_order_may_omit_price() -> None:
    assert _order(order_type=OrderType.MARKET, price=None).price is None


def test_filled_cannot_exceed_quantity() -> None:
    with pytest.raises(ValidationError):
        _order(filled_quantity="0.02")


def test_quantity_must_be_positive() -> None:
    with pytest.raises(ValidationError):
        _order(quantity="0")


def test_updated_at_not_before_created_at() -> None:
    with pytest.raises(ValidationError):
        _order(updated_at=T0 - timedelta(seconds=1))


def test_order_rejects_naive_timestamp() -> None:
    with pytest.raises(ValidationError):
        _order(created_at=datetime(2026, 1, 1))


def test_order_ids_must_not_be_empty() -> None:
    with pytest.raises(ValidationError):
        _order(order_id="")
    with pytest.raises(ValidationError):
        _order(client_order_id="")


def test_order_status_parsed_from_string() -> None:
    assert _order(status="partially_filled").status is OrderStatus.PARTIALLY_FILLED


def test_order_rejects_unknown_status() -> None:
    with pytest.raises(ValidationError):
        _order(status="exploded")


def test_fill_notional_and_fee_currency() -> None:
    fill = _fill()
    assert fill.notional == Decimal("10000000")
    assert fill.fee_currency == "btc"


def test_fill_fee_cannot_be_negative() -> None:
    with pytest.raises(ValidationError):
        _fill(fee="-0.1")


def test_fill_rejects_float_price() -> None:
    with pytest.raises(ValidationError):
        _fill(price=1000000000.0)
