"""Reusable validated types.

Money, prices and quantities are Decimal. Floats are rejected so that binary rounding
error can never enter order arithmetic.
"""

import re
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any

from pydantic import AfterValidator, BeforeValidator, Field


def to_decimal(value: Any) -> Decimal:
    """Convert str/int/Decimal to a finite Decimal. Reject float and bool."""
    if isinstance(value, bool | float):
        raise ValueError("float and bool are not accepted; use str, int or Decimal")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int | str):
        try:
            result = Decimal(value)
        except InvalidOperation as exc:
            raise ValueError(f"not a valid decimal: {value!r}") from exc
    else:
        raise ValueError(f"unsupported type for a decimal value: {type(value).__name__}")
    if not result.is_finite():
        raise ValueError("decimal must be finite")
    return result


def require_utc(value: datetime) -> datetime:
    """Reject naive datetimes and normalize aware ones to UTC."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("naive datetime is not allowed; timestamps must be timezone-aware")
    return value.astimezone(UTC)


_SYMBOL_RE = re.compile(r"[a-z0-9]{1,20}")


def normalize_symbol(value: str) -> str:
    """Lower-case and validate a currency or asset symbol."""
    result = value.strip().lower()
    if not _SYMBOL_RE.fullmatch(result):
        raise ValueError(f"invalid symbol: {value!r}")
    return result


PositiveDec = Annotated[Decimal, BeforeValidator(to_decimal), Field(gt=0)]
NonNegDec = Annotated[Decimal, BeforeValidator(to_decimal), Field(ge=0)]
UtcDatetime = Annotated[datetime, AfterValidator(require_utc)]
Symbol = Annotated[str, AfterValidator(normalize_symbol)]
