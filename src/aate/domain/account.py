"""Account-level models."""

from decimal import Decimal

from aate.domain.base import DomainModel
from aate.domain.types import NonNegDec, Symbol


class Balance(DomainModel):
    """Balance of one currency: freely available plus amount held by open orders."""

    currency: Symbol
    available: NonNegDec
    hold: NonNegDec = Decimal(0)

    @property
    def total(self) -> Decimal:
        return self.available + self.hold
