"""Opt-in live checks for M1 (candle history and universe) against the real Indodax public API.

Run with:
    AATE_CONFIG=config/aate.toml pytest -m integration tests/integration/test_marketdata_live.py -v

Public GET only; nothing is placed. Needs `[market_data]` and `[universe]` in the config, and real
fee values. NOT run in the development sandbox (no network access to indodax.com); these tests
exist to confirm the assumptions listed in ADR-010.
"""

import os
from datetime import timedelta
from pathlib import Path

import pytest

from aate.config import AppConfig, load_config
from aate.domain import Pair, Timeframe
from aate.exchange.indodax import IndodaxPublicClient
from aate.exchange.timing import SystemWallClock
from aate.marketdata import CandleService, SqliteCandleStore, UniverseScanner

pytestmark = pytest.mark.integration

BTC = Pair.parse("btc_idr")


@pytest.fixture(scope="module")
def config() -> AppConfig:
    path = os.environ.get("AATE_CONFIG")
    if not path:
        pytest.skip("set AATE_CONFIG to a valid config file to run live tests")
    cfg = load_config(path)
    if cfg.market_data is None or cfg.universe is None:
        pytest.skip("config needs [market_data] and [universe] sections")
    return cfg


@pytest.fixture(scope="module")
def client(config: AppConfig) -> IndodaxPublicClient:
    with IndodaxPublicClient(config.exchange) as c:
        yield c  # type: ignore[misc]


@pytest.mark.parametrize("timeframe", [Timeframe.M15, Timeframe.H1, Timeframe.H4])
def test_sync_and_read_back_contiguous_closed_candles(
    config: AppConfig, client: IndodaxPublicClient, tmp_path: Path, timeframe: Timeframe
) -> None:
    assert config.market_data is not None
    with SqliteCandleStore(tmp_path / "h.sqlite") as store:
        service = CandleService(
            client,
            store,
            SystemWallClock(),
            max_candles_per_request=config.market_data.max_candles_per_request,
            history_lookback_candles=config.market_data.history_lookback_candles,
            max_clock_skew=timedelta(seconds=float(config.exchange.max_quote_age_seconds)),
        )
        now = service.exchange_now()
        result = service.sync(BTC, timeframe, now=now)
        assert result.ok and result.new_candles > 0
        candles = service.get_closed_candles(BTC, timeframe, count=50, now=now)
        assert all(c.is_closed(now) for c in candles)
        assert store.find_gaps(BTC, timeframe, start=candles[0].open_time, end=now) == ()
        # Re-sync must find identical overlapping candles (history is immutable) and add nothing
        # unless a candle closed in the meantime.
        assert service.sync(BTC, timeframe, now=now).new_candles == 0


def test_universe_scan_accounts_for_every_pair(
    config: AppConfig, client: IndodaxPublicClient
) -> None:
    assert config.universe is not None
    snapshot = UniverseScanner(client, config.universe, config.fees, SystemWallClock()).scan()
    listed = {i.pair for i in client.get_pairs().pairs if i.pair.is_idr}
    seen = {e.pair for e in snapshot.eligible} | {r.pair for r in snapshot.rejected}
    assert seen <= listed
    print(f"eligible={[e.pair.id for e in snapshot.eligible]} complete={snapshot.complete}")
