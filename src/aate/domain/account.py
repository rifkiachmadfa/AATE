"""Account-level models."""

from decimal import Decimal
from typing import Self

from pydantic import model_validator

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


class AccountInfo(DomainModel):
    """Account snapshot: API-key permission flags and balances (read-only view)."""

    can_trade: bool
    can_withdraw: bool
    can_withdraw_fiat: bool
    balances: tuple[Balance, ...]

    @model_validator(mode="after")
    def _unique_currencies(self) -> Self:
        currencies = [b.currency for b in self.balances]
        if len(currencies) != len(set(currencies)):
            raise ValueError("duplicate currency in balances")
        return self

    def balance_of(self, currency: str) -> Balance | None:
        key = currency.strip().lower()
        return next((b for b in self.balances if b.currency == key), None)
