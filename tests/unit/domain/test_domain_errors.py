import pytest

from aate.domain import (
    AateError,
    ConfigError,
    DataValidationError,
    ExchangeAuthError,
    ExchangeError,
    ExchangeProtocolError,
    ExchangeRateLimitError,
    ExchangeTimeoutError,
    PermissionNotAllowedError,
)


@pytest.mark.parametrize(
    "exc",
    [
        ConfigError,
        DataValidationError,
        PermissionNotAllowedError,
        ExchangeError,
        ExchangeAuthError,
        ExchangeRateLimitError,
        ExchangeProtocolError,
        ExchangeTimeoutError,
    ],
)
def test_all_errors_derive_from_aate_error(exc: type[Exception]) -> None:
    assert issubclass(exc, AateError)


@pytest.mark.parametrize(
    "exc",
    [ExchangeAuthError, ExchangeRateLimitError, ExchangeProtocolError, ExchangeTimeoutError],
)
def test_exchange_errors_share_a_base(exc: type[Exception]) -> None:
    assert issubclass(exc, ExchangeError)


def test_timeout_documents_unknown_outcome() -> None:
    assert "UNKNOWN" in (ExchangeTimeoutError.__doc__ or "")
