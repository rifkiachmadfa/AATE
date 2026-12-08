"""Error hierarchy for AATE. All errors derive from AateError."""


class AateError(Exception):
    """Base class for all AATE errors."""


class ConfigError(AateError):
    """Configuration is missing, malformed or fails validation. Startup must abort."""


class DataValidationError(AateError):
    """External or internal data failed validation (missing field, bad value, stale, duplicate)."""


class PermissionNotAllowedError(AateError):
    """An operation outside the allowed set was requested.

    Example: a trading call made through a read-only adapter.
    """


class ExchangeError(AateError):
    """Base class for errors raised while talking to the exchange."""


class ExchangeAuthError(ExchangeError):
    """Credentials rejected or missing permission."""


class ExchangeRateLimitError(ExchangeError):
    """The exchange or the local limiter rejected the request because of rate limits."""


class ExchangeProtocolError(ExchangeError):
    """The exchange returned a response that is malformed or violates the expected contract."""


class ExchangeTimeoutError(ExchangeError):
    """No usable response was received. The outcome of the request is UNKNOWN.

    Never retry a non-idempotent operation after this error; reconcile state first.
    """


class ExchangeClockSkewError(ExchangeError):
    """The exchange rejected the request timestamp (outside recvWindow).

    The local clock is probably skewed. Operator action is required; do not retry blindly.
    """


class OrderNotFoundError(ExchangeError):
    """The exchange reported that an order was not found *or not yet available*.

    This is NOT proof that the order does not exist: a freshly created order may not be visible
    yet. Callers must treat it as an unknown outcome, never as permission to resubmit.
    """


class OrderRejectedError(ExchangeError):
    """The exchange DEFINITIVELY refused an order request (invalid parameters or trading rules).

    Only raised for codes where the documentation says the request was not accepted. Ambiguous
    refusals (for example -2010, which also covers a duplicate client order id) are NOT mapped to
    this error: the caller must treat them as an unknown outcome and reconcile.
    """
