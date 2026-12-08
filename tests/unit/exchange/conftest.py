"""Shared builders and fakes for exchange tests. Payloads mimic the official Public REST docs."""

from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

NOW = datetime(2026, 12, 8, 10, 0, 0, tzinfo=UTC)
NOW_S = int(NOW.timestamp())
NOW_MS = NOW_S * 1000


class FakeTime:
    """Implements MonotonicClock, Sleeper and WallClock deterministically."""

    def __init__(self) -> None:
        self.t = 1000.0
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.t += seconds

    def utcnow(self) -> datetime:
        return NOW


@pytest.fixture
def fake_time() -> FakeTime:
    return FakeTime()


def pair_entry(**overrides: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": "btcidr",
        "symbol": "BTCIDR",
        "base_currency": "idr",
        "traded_currency": "btc",
        "traded_currency_unit": "BTC",
        "description": "BTC/IDR",
        "ticker_id": "btc_idr",
        "volume_precision": 0,
        "price_precision": 1000,
        "price_round": 8,
        "pricescale": 1000,
        "quantity_increment": "0.00000001",
        "trade_min_base_currency": 50000,
        "trade_min_traded_currency": Decimal("0.0001"),
        "has_memo": False,
        "memo_name": False,
    }
    entry.update(overrides)
    return entry


def ticker_entry(base: str = "btc", **overrides: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "high": "120009000",
        "low": "116735000",
        f"vol_{base}": "218.31103295",
        "vol_idr": "25831203178",
        "last": "117136000",
        "buy": "116938000",
        "sell": "117136000",
        "server_time": NOW_S,
    }
    entry.update(overrides)
    return entry


def candle_entry(minutes_from_start: int = 0, **overrides: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "Time": NOW_S + minutes_from_start * 60,
        "Open": Decimal("100"),
        "High": Decimal("110"),
        "Low": Decimal("95"),
        "Close": Decimal("105"),
        "Volume": "12.5",
    }
    entry.update(overrides)
    return entry


@pytest.fixture
def make_pair() -> Callable[..., dict[str, Any]]:
    return pair_entry


@pytest.fixture
def make_ticker() -> Callable[..., dict[str, Any]]:
    return ticker_entry


@pytest.fixture
def make_candle() -> Callable[..., dict[str, Any]]:
    return candle_entry
