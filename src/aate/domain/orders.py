"""Order and fill models (read-side representations; submission lives elsewhere)."""

from decimal import Decimal
from typing import Self

from pydantic import Field, model_validator

from aate.domain.base import DomainModel
from aate.domain.enums import OrderStatus, OrderType, Side
from aate.domain.market import Pair
from aate.domain.marketdata import Rejection
from aate.domain.types import NonNegDec, PositiveDec, Symbol, UtcDatetime


class Order(DomainModel):
    order_id: str = Field(min_length=1)
    client_order_id: str | None = Field(default=None, min_length=1)
    pair: Pair
    side: Side
    order_type: OrderType
    status: OrderStatus
    price: PositiveDec | None = None
    quantity: PositiveDec
    filled_quantity: NonNegDec = Decimal(0)
    created_at: UtcDatetime
    updated_at: UtcDatetime | None = None

    @model_validator(mode="after")
    def _check_consistency(self) -> Self:
        if self.order_type in (OrderType.LIMIT, OrderType.STOP_LIMIT) and self.price is None:
            raise ValueError(f"{self.order_type.value} order requires a price")
        if self.filled_quantity > self.quantity:
            raise ValueError("filled_quantity exceeds quantity")
        if self.updated_at is not None and self.updated_at < self.created_at:
            raise ValueError("updated_at is earlier than created_at")
        return self

    @property
    def remaining_quantity(self) -> Decimal:
        return self.quantity - self.filled_quantity


class Fill(DomainModel):
    fill_id: str = Field(min_length=1)
    order_id: str = Field(min_length=1)
    pair: Pair
    side: Side
    price: PositiveDec
    quantity: PositiveDec
    fee: NonNegDec
    fee_currency: Symbol
    timestamp: UtcDatetime

    @property
    def notional(self) -> Decimal:
        return self.price * self.quantity


class OrdersSnapshot(DomainModel):
    """Orders returned by one query.

    ``rejected`` holds records that could not be parsed: they may be real orders, so any consumer
    must treat a non-empty ``rejected`` as unknown exposure. ``truncated`` means the result hit
    the requested limit and more records may exist.
    """

    orders: tuple[Order, ...] = ()
    rejected: tuple[Rejection, ...] = ()
    truncated: bool = False


class FillsSnapshot(DomainModel):
    """Fills returned by one query; ``rejected`` and ``truncated`` carry the same meaning."""

    fills: tuple[Fill, ...] = ()
    rejected: tuple[Rejection, ...] = ()
    truncated: bool = False
