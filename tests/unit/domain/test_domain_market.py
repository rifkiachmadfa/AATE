from decimal import ROUND_UP, Decimal

import pytest
from pydantic import ValidationError

from aate.domain import DataValidationError, Pair, PairRules


def _rules(**overrides: object) -> PairRules:
    data: dict[str, object] = {
        "pair": Pair.parse("btc_idr"),
        "price_precision": 0,
        "volume_precision": 8,
        "price_increment": None,
        "min_order_base": "0.0001",
        "min_order_quote": "10000",
    }
    data.update(overrides)
    return PairRules(**data)  # type: ignore[arg-type]


def test_pair_parse_and_id() -> None:
    pair = Pair.parse(" BTC_IDR ")
    assert (pair.base, pair.quote, pair.id, str(pair)) == ("btc", "idr", "btc_idr", "btc_idr")
    assert pair.is_idr


def test_non_idr_pair_is_flagged() -> None:
    assert not Pair.parse("eth_btc").is_idr


@pytest.mark.parametrize("bad", ["btcidr", "btc_idr_x", "", "_idr", "btc_"])
def test_pair_parse_rejects_malformed(bad: str) -> None:
    with pytest.raises(DataValidationError):
        Pair.parse(bad)


def test_pair_is_hashable_and_equal() -> None:
    assert {Pair.parse("btc_idr"): 1}[Pair.parse("BTC_IDR")] == 1


def test_models_are_frozen() -> None:
    pair = Pair.parse("btc_idr")
    with pytest.raises(ValidationError):
        pair.base = "eth"  # type: ignore[misc]


def test_unknown_fields_forbidden() -> None:
    with pytest.raises(ValidationError):
        Pair(base="btc", quote="idr", extra="x")  # type: ignore[call-arg]


def test_quantize_volume_rounds_down() -> None:
    rules = _rules(volume_precision=4)
    assert rules.quantize_volume(Decimal("0.123489")) == Decimal("0.1234")
    assert rules.quantize_volume(Decimal("0.99999")) == Decimal("0.9999")


def test_quantize_volume_zero_precision() -> None:
    assert _rules(volume_precision=0).quantize_volume(Decimal("7.9")) == Decimal("7")


def test_quantize_volume_rejects_negative() -> None:
    with pytest.raises(ValueError):
        _rules().quantize_volume(Decimal("-1"))


def test_quantize_price_precision_only() -> None:
    rules = _rules(price_precision=2)
    assert rules.quantize_price(Decimal("123.456")) == Decimal("123.45")
    assert rules.quantize_price(Decimal("123.451"), rounding=ROUND_UP) == Decimal("123.46")


def test_quantize_price_with_increment() -> None:
    rules = _rules(price_precision=0, price_increment="1000")
    assert rules.quantize_price(Decimal("123456")) == Decimal("123000")
    assert rules.quantize_price(Decimal("123456"), rounding=ROUND_UP) == Decimal("124000")


def test_quantize_price_rejects_non_positive() -> None:
    with pytest.raises(ValueError):
        _rules().quantize_price(Decimal("0"))


def test_meets_minimums() -> None:
    rules = _rules()
    assert rules.meets_minimums(Decimal("1000000000"), Decimal("0.0001"))
    # base quantity too small
    assert not rules.meets_minimums(Decimal("1000000000"), Decimal("0.00001"))
    # quote value too small: 100 * 0.0001 = 0.01 < 10000
    assert not rules.meets_minimums(Decimal("100"), Decimal("0.0001"))


@pytest.mark.parametrize("field", ["price_precision", "volume_precision"])
@pytest.mark.parametrize("bad", [-1, 19])
def test_precision_bounds(field: str, bad: int) -> None:
    with pytest.raises(ValidationError):
        _rules(**{field: bad})


def test_rules_reject_float_minimums() -> None:
    with pytest.raises(ValidationError):
        _rules(min_order_quote=10000.5)
