from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from pydantic import BaseModel, ValidationError

from aate.domain.types import NonNegDec, PositiveDec, Symbol, UtcDatetime, to_decimal


class _M(BaseModel):
    pos: PositiveDec
    non_neg: NonNegDec
    ts: UtcDatetime
    sym: Symbol


def _ok(**overrides: object) -> dict[str, object]:
    data: dict[str, object] = {
        "pos": "1.5",
        "non_neg": 0,
        "ts": datetime(2026, 1, 1, tzinfo=UTC),
        "sym": " BTC ",
    }
    data.update(overrides)
    return data


@pytest.mark.parametrize("value", ["1.25", 3, Decimal("0.10")])
def test_to_decimal_accepts_str_int_decimal(value: object) -> None:
    assert isinstance(to_decimal(value), Decimal)


@pytest.mark.parametrize("value", [1.5, True, None, [1], "abc", "NaN", "Infinity", Decimal("NaN")])
def test_to_decimal_rejects_bad_values(value: object) -> None:
    with pytest.raises(ValueError):
        to_decimal(value)


def test_float_never_enters_models() -> None:
    with pytest.raises(ValidationError):
        _M(**_ok(pos=0.1))  # type: ignore[arg-type]


def test_exact_decimal_arithmetic_is_preserved() -> None:
    m = _M(**_ok(pos="0.1"))  # type: ignore[arg-type]
    assert m.pos * 3 == Decimal("0.3")


def test_positive_rejects_zero_and_negative() -> None:
    for bad in ("0", "-1"):
        with pytest.raises(ValidationError):
            _M(**_ok(pos=bad))  # type: ignore[arg-type]


def test_non_negative_allows_zero_rejects_negative() -> None:
    assert _M(**_ok(non_neg="0")).non_neg == 0  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        _M(**_ok(non_neg="-0.01"))  # type: ignore[arg-type]


def test_naive_datetime_rejected() -> None:
    with pytest.raises(ValidationError):
        _M(**_ok(ts=datetime(2026, 1, 1)))  # type: ignore[arg-type]


def test_naive_iso_string_rejected() -> None:
    with pytest.raises(ValidationError):
        _M(**_ok(ts="2026-01-01T00:00:00"))  # type: ignore[arg-type]


def test_aware_datetime_normalized_to_utc() -> None:
    wib = timezone(timedelta(hours=7))
    m = _M(**_ok(ts=datetime(2026, 1, 1, 7, 0, tzinfo=wib)))  # type: ignore[arg-type]
    assert m.ts == datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    assert m.ts.utcoffset() == timedelta(0)


def test_symbol_is_normalized() -> None:
    assert _M(**_ok()).sym == "btc"  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", ["", "bt c", "btc-idr", "x" * 21])
def test_symbol_rejects_invalid(bad: str) -> None:
    with pytest.raises(ValidationError):
        _M(**_ok(sym=bad))  # type: ignore[arg-type]
