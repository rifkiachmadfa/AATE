"""Trading pair and per-pair exchange rules.

Rule values (precision, minimums) always come from the exchange or configuration;
nothing here hardcodes them.
"""

from decimal import ROUND_DOWN, Decimal

from pydantic import Field

from aate.domain.base import DomainModel
from aate.domain.errors import DataValidationError
from aate.domain.types import NonNegDec, PositiveDec, Symbol


class Pair(DomainModel):
    """A spot pair such as btc_idr (base asset, quote asset)."""

    base: Symbol
    quote: Symbol

    @classmethod
    def parse(cls, pair_id: str) -> "Pair":
        parts = pair_id.strip().split("_")
        if len(parts) != 2:
            raise DataValidationError(f"pair id must look like 'base_quote', got {pair_id!r}")
        try:
            return cls(base=parts[0], quote=parts[1])
        except ValueError as exc:
            raise DataValidationError(f"invalid pair id {pair_id!r}") from exc

    @property
    def id(self) -> str:
        return f"{self.base}_{self.quote}"

    @property
    def is_idr(self) -> bool:
        return self.quote == "idr"

    def __str__(self) -> str:
        return self.id


class PairRules(DomainModel):
    """Precision and minimum-order rules for one pair, as reported by the exchange."""

    pair: Pair
    price_precision: int = Field(ge=0, le=18)
    volume_precision: int = Field(ge=0, le=18)
    price_increment: PositiveDec | None = None
    min_order_base: NonNegDec
    min_order_quote: NonNegDec

    def quantize_volume(self, volume: Decimal) -> Decimal:
        """Round volume DOWN to the allowed precision so an order never exceeds intent."""
        if volume < 0:
            raise ValueError("volume must not be negative")
        return volume.quantize(Decimal(1).scaleb(-self.volume_precision), rounding=ROUND_DOWN)

    def quantize_price(self, price: Decimal, rounding: str = ROUND_DOWN) -> Decimal:
        """Round price to the tick increment (if any) and price precision."""
        if price <= 0:
            raise ValueError("price must be positive")
        if self.price_increment is not None:
            steps = (price / self.price_increment).to_integral_value(rounding=rounding)
            price = steps * self.price_increment
        return price.quantize(Decimal(1).scaleb(-self.price_precision), rounding=rounding)

    def meets_minimums(self, price: Decimal, volume: Decimal) -> bool:
        """True if the order satisfies both minimum base quantity and minimum quote value."""
        return volume >= self.min_order_base and price * volume >= self.min_order_quote
