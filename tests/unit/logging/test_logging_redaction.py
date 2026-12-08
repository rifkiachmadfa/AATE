from decimal import Decimal

import pytest
from pydantic import SecretStr

from aate.logging import REDACTED, Redactor, is_sensitive_key


@pytest.mark.parametrize(
    "name",
    ["Key", "Sign", "api_key", "API-KEY", "api_secret", "Authorization", "password", "x_token",
     "signature", "private_key"],
)
def test_sensitive_keys_detected(name: str) -> None:
    assert is_sensitive_key(name)


@pytest.mark.parametrize("name", ["pair", "order_id", "price", "keyword", "design", "side"])
def test_normal_keys_not_flagged(name: str) -> None:
    assert not is_sensitive_key(name)


def test_redact_mapping_by_key_including_nested() -> None:
    data = {
        "Key": "abc",
        "Sign": "deadbeef",
        "pair": "btc_idr",
        "nested": {"api_secret": "s3", "price": Decimal("1.5")},
        "items": [{"token": "t"}, "plain"],
    }
    out = Redactor().redact(data)
    assert out["Key"] == REDACTED
    assert out["Sign"] == REDACTED
    assert out["pair"] == "btc_idr"
    assert out["nested"]["api_secret"] == REDACTED
    assert out["nested"]["price"] == "1.5"
    assert out["items"][0]["token"] == REDACTED
    assert out["items"][1] == "plain"


def test_redact_secretstr_object() -> None:
    assert Redactor().redact(SecretStr("hunter2hunter2")) == REDACTED


def test_registered_secret_scrubbed_from_text() -> None:
    red = Redactor()
    red.register("my-api-secret-1234")
    red.register(SecretStr("another-key-5678"))
    out = red.scrub_text("auth my-api-secret-1234 and another-key-5678 done")
    assert "my-api-secret-1234" not in out
    assert "another-key-5678" not in out
    assert out.count(REDACTED) == 2


def test_registered_secret_scrubbed_inside_values_and_unknown_objects() -> None:
    red = Redactor()
    red.register("topsecretvalue")

    class Thing:
        def __str__(self) -> str:
            return "Thing(topsecretvalue)"

    out = red.redact({"note": "has topsecretvalue inside", "obj": Thing()})
    assert "topsecretvalue" not in str(out)


def test_longest_secret_replaced_first() -> None:
    red = Redactor()
    red.register("abcd1234")
    red.register("abcd1234-extended")
    assert red.scrub_text("x abcd1234-extended y") == f"x {REDACTED} y"


def test_empty_secret_is_ignored() -> None:
    red = Redactor()
    red.register("")
    assert red.scrub_text("unchanged") == "unchanged"


def test_primitives_pass_through() -> None:
    out = Redactor().redact({"a": 1, "b": True, "c": None, "d": 1.5})
    assert out == {"a": 1, "b": True, "c": None, "d": 1.5}
