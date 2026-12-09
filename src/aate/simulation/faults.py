"""Scripted fault injection for ``SimulatedGateway`` (M7b). Faults are consumed first-in-first-out
per operation, so a test can say "the next submit times out after the order was placed"."""

from enum import StrEnum


class Op(StrEnum):
    SUBMIT = "submit"
    CANCEL = "cancel"
    READ = "read"  # every PrivateReadSource call


class FaultKind(StrEnum):
    # Request took effect on the exchange but the response was lost -> ExchangeTimeoutError.
    TIMEOUT_AFTER_EFFECT = "timeout_after_effect"
    # Request never arrived -> ExchangeTimeoutError, nothing happened ("not found" is NOT proof).
    TIMEOUT_NO_EFFECT = "timeout_no_effect"
    RATE_LIMIT = "rate_limit"  # HTTP 429 -> ExchangeRateLimitError, nothing happened
    # SUBMIT only: the order is accepted and live, but invisible to every order query.
    VANISH = "vanish"


_ALLOWED = {
    Op.SUBMIT: set(FaultKind),
    Op.CANCEL: {
        FaultKind.TIMEOUT_AFTER_EFFECT,
        FaultKind.TIMEOUT_NO_EFFECT,
        FaultKind.RATE_LIMIT,
    },
    Op.READ: {FaultKind.TIMEOUT_NO_EFFECT, FaultKind.RATE_LIMIT},
}


def validate_fault(op: Op, kind: FaultKind) -> None:
    if kind not in _ALLOWED[op]:
        raise ValueError(f"fault {kind.value} is not valid for {op.value}")
