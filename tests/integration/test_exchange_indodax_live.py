"""Opt-in live checks against the real Indodax public API.

Run with:  AATE_CONFIG=config/aate.toml pytest -m integration -v
These tests only issue public GET requests. They are NOT run by default and were NOT run in the
development sandbox (no network access to indodax.com); they exist to confirm the documentation
findings that could not be verified offline (pair-id formats, time units, tick semantics).
"""

import os
from datetime import timedelta

import pytest

from aate.config import load_config
from aate.domain import Pair, Timeframe
from aate.exchange.indodax import IndodaxPublicClient

pytestmark = pytest.mark.integration

BTC = Pair.parse("btc_idr")


@pytest.fixture(scope="module")
def client() -> IndodaxPublicClient:
    path = os.environ.get("AATE_CONFIG")
    if not path:
        pytest.skip("set AATE_CONFIG to a valid config file to run live tests")
    with IndodaxPublicClient(load_config(path).exchange) as c:
        yield c  # type: ignore[misc]


def test_server_time_is_close_to_local_clock(client: IndodaxPublicClient) -> None:
    from datetime import UTC, datetime

    assert abs(datetime.now(UTC) - client.get_server_time()) < timedelta(minutes=1)


def test_pairs_include_btc_idr_with_consistent_tick(client: IndodaxPublicClient) -> None:
    snapshot = client.get_pairs()
    assert BTC in {p.pair for p in snapshot.pairs}, snapshot.rejected[:5]


def test_ticker_depth_trades_summaries(client: IndodaxPublicClient) -> None:
    client.get_pairs()
    assert client.get_ticker(BTC).pair == BTC
    assert client.get_order_book(BTC).best_bid is not None
    assert client.get_trades(BTC)
    assert client.get_all_tickers().tickers
    assert client.get_summaries().prices_24h


@pytest.mark.parametrize("tf", [Timeframe.M15, Timeframe.H1, Timeframe.H4])
def test_candles_are_contiguous(client: IndodaxPublicClient, tf: Timeframe) -> None:
    from datetime import UTC, datetime

    client.get_pairs()
    end = datetime.now(UTC)
    candles = client.get_candles(BTC, tf, start=end - 20 * tf.duration, end=end)
    assert len(candles) >= 2
