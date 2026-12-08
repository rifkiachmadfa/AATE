from decimal import Decimal

import pytest
from pydantic import ValidationError

from aate.domain import (
    AateError,
    AccountInfo,
    Balance,
    ExchangeClockSkewError,
    ExchangeError,
    FillsSnapshot,
    OrderNotFoundError,
    OrdersSnapshot,
)


def _account(*balances: Balance) -> AccountInfo:
    return AccountInfo(
        can_trade=True, can_withdraw=False, can_withdraw_fiat=False, balances=tuple(balances)
    )


def test_balance_lookup_is_case_insensitive() -> None:
    account = _account(Balance(currency="idr", available="10", hold="5"))
    found = account.balance_of(" IDR ")
    assert found is not None and found.total == Decimal(15)
    assert account.balance_of("btc") is None


def test_duplicate_currencies_are_refused() -> None:
    with pytest.raises(ValidationError):
        _account(Balance(currency="idr", available="1"), Balance(currency="IDR", available="2"))


def test_account_is_immutable_and_forbids_extras() -> None:
    account = _account()
    with pytest.raises(ValidationError):
        account.can_withdraw = True  # type: ignore[misc]
    with pytest.raises(ValidationError):
        AccountInfo(  # type: ignore[call-arg]
            can_trade=True, can_withdraw=False, can_withdraw_fiat=False, balances=(), extra=1
        )


def test_new_errors_belong_to_the_exchange_hierarchy() -> None:
    assert issubclass(ExchangeClockSkewError, ExchangeError)
    assert issubclass(OrderNotFoundError, ExchangeError)
    assert issubclass(OrderNotFoundError, AateError)


def test_snapshots_default_to_empty_and_not_truncated() -> None:
    assert OrdersSnapshot().truncated is False and OrdersSnapshot().orders == ()
    assert FillsSnapshot().rejected == ()
