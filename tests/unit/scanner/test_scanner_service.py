"""Offline end-to-end tests of ScannerService, the snapshot store and fail-closed behaviour."""

import tomllib
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from scanner_helpers import BTC, ETH, NOW, SOL, grid_candle, scanner_cfg, small_features

from aate.config import FeeConfig, RegimeConfig, UniverseConfig
from aate.domain import (
    Candle,
    ExchangeProtocolError,
    OrderBook,
    OrderBookLevel,
    Pair,
    PairInfo,
    PairRules,
    PairsSnapshot,
    Ticker,
    TickersSnapshot,
    Timeframe,
)
from aate.domain.marketdata import Summaries
from aate.features.engine import FeatureEngine
from aate.marketdata.candles import CandleService
from aate.marketdata.store import SqliteCandleStore
from aate.marketdata.universe import UniverseScanner
from aate.scanner import RejectCode, ScannerService, SqliteScanStore, Watchlist

_RAW = tomllib.loads(
    (Path(__file__).resolve().parents[3] / "config" / "aate.example.toml").read_text(),
    parse_float=Decimal,
)
UCFG = UniverseConfig.model_validate(_RAW["universe"])
RCFG = RegimeConfig.model_validate(_RAW["regime"])
FEES = FeeConfig(maker_fee_percent=Decimal("0.20"), taker_fee_percent=Decimal("0.30"))
WINDOW = 20


class Clock:
    def utcnow(self) -> datetime:
        return NOW


class Source:
    def __init__(self, pairs: tuple[Pair, ...] = (BTC, ETH, SOL)) -> None:
        self.pairs = pairs
        self.p24: dict[str, str] = {"btc_idr": "99000", "eth_idr": "97000", "sol_idr": "100000"}
        self.summaries_error: Exception | None = None
        self.book_error: Exception | None = None
        self.book_calls: list[Pair] = []

    def _info(self, pair: Pair) -> PairInfo:
        return PairInfo(
            rules=PairRules(
                pair=pair,
                price_precision=0,
                volume_precision=8,
                min_order_base="0.0001",
                min_order_quote="50000",
            ),
            exchange_id=f"{pair.base}idr",
            symbol=pair.base.upper(),
            ticker_id=pair.id,
            trading_enabled=True,
        )

    def _ticker(self, pair: Pair) -> Ticker:
        return Ticker(
            pair=pair,
            high="101000",
            low="99000",
            last="100050",
            bid="100000",
            ask="100100",
            volume_base="50",
            volume_quote="5000000000",
            server_time=NOW,
        )

    def get_server_time(self) -> datetime:
        return NOW

    def get_pairs(self) -> PairsSnapshot:
        return PairsSnapshot(pairs=tuple(self._info(p) for p in self.pairs))

    def get_all_tickers(self) -> TickersSnapshot:
        return TickersSnapshot(tickers=tuple(self._ticker(p) for p in self.pairs))

    def get_summaries(self) -> Summaries:
        if self.summaries_error is not None:
            raise self.summaries_error
        prices = {k: v for k, v in self.p24.items() if k in {p.id for p in self.pairs}}
        return Summaries(tickers=self.get_all_tickers(), prices_24h=prices, prices_7d=dict(prices))

    def get_order_book(self, pair: Pair) -> OrderBook:
        self.book_calls.append(pair)
        if self.book_error is not None:
            raise self.book_error
        return OrderBook(
            pair=pair,
            bids=(
                OrderBookLevel(price="100000", volume="20"),
                OrderBookLevel(price="99900", volume="20"),
            ),
            asks=(
                OrderBookLevel(price="100100", volume="20"),
                OrderBookLevel(price="100200", volume="20"),
            ),
            fetched_at=NOW,
        )

    def get_candles(
        self, pair: Pair, timeframe: Timeframe, *, start: datetime, end: datetime
    ) -> tuple[Candle, ...]:
        step = timeframe.duration
        epoch = datetime.fromtimestamp(0, tz=NOW.tzinfo)
        first = epoch + ((start - epoch) // step) * step
        out: list[Candle] = []
        t = first if first >= start else first + step
        while t + step <= end:
            out.append(grid_candle(pair, timeframe, t, 100000))
            t += step
        return tuple(out)


def _service(source: Source, recorder: Any = None, **cfg: Any) -> ScannerService:
    store = SqliteCandleStore(":memory:")
    candles = CandleService(
        source,  # type: ignore[arg-type]
        store,
        Clock(),
        max_candles_per_request=500,
        history_lookback_candles=60,
        max_clock_skew=timedelta(seconds=30),
    )
    return ScannerService(
        source,  # type: ignore[arg-type]
        UniverseScanner(source, UCFG, FEES, Clock()),  # type: ignore[arg-type]
        candles,
        FeatureEngine(
            small_features(), window_candles=WINDOW, timeframes=(Timeframe.H1, Timeframe.H4)
        ),
        scanner_cfg=scanner_cfg(
            watchlist_size=2,
            full_score_candidates=3,
            entry_score_threshold=1,
            retain_score_threshold=1,
            max_cost_atr_ratio=100,
            **cfg,
        ),
        universe_cfg=UCFG,
        regime_cfg=RCFG,
        fees=FEES,
        wall_clock=Clock(),
        window_candles=WINDOW,
        recorder=recorder,
    )


def test_scan_builds_ranked_watchlist_and_spends_books_on_shortlist_only() -> None:
    source = Source()
    watchlist = _service(source).scan()
    assert watchlist.complete and watchlist.error is None
    assert 1 <= len(watchlist.entries) <= 2
    assert [e.rank for e in watchlist.entries] == list(range(1, len(watchlist.entries) + 1))
    totals = [e.score.total for e in watchlist.entries]
    assert totals == sorted(totals, reverse=True)
    assert all(e.score.stage == "full" and e.score.components for e in watchlist.entries)
    assert len(source.book_calls) <= 3
    assert watchlist.allows_new_entries(NOW, watchlist.entries[0].pair)
    assert not watchlist.allows_new_entries(NOW, Pair.parse("doge_idr"))


def test_shortlist_cutoff_limits_order_book_requests() -> None:
    source = Source(pairs=(BTC, ETH, SOL, Pair.parse("ada_idr"), Pair.parse("xrp_idr")))
    source.p24.update({"ada_idr": "100000", "xrp_idr": "100000"})
    watchlist = _service(source).scan()
    assert len(set(source.book_calls)) == 3  # M = 3 of 5
    cut = [r for r in watchlist.rejected if r.code is RejectCode.BELOW_PRESCORE_CUTOFF]
    assert len(cut) == 2


def test_stale_watchlist_allows_no_new_entries() -> None:
    watchlist = _service(Source()).scan()
    pair = watchlist.entries[0].pair
    later = NOW + timedelta(seconds=watchlist.max_age_seconds + 1)
    assert not watchlist.is_fresh(later)
    assert not watchlist.allows_new_entries(later, pair)
    assert not watchlist.allows_new_entries(NOW - timedelta(seconds=1), pair)  # clock anomaly


@pytest.mark.parametrize("failure", ["summaries", "btc_missing"])
def test_unusable_inputs_fail_closed_with_no_entries(failure: str) -> None:
    source = Source()
    if failure == "summaries":
        source.summaries_error = ExchangeProtocolError("boom")
    else:
        del source.p24["btc_idr"]
    watchlist = _service(source).scan()
    assert not watchlist.complete and watchlist.entries == () and watchlist.error


def test_failing_order_books_reject_pairs_and_leave_no_entries() -> None:
    source = Source()
    source.book_error = ExchangeProtocolError("no book")
    watchlist = _service(source).scan()
    assert watchlist.entries == ()
    assert any(r.code is RejectCode.UNIVERSE_FILTER for r in watchlist.rejected)


def test_snapshot_store_round_trip_and_recording_failure_is_isolated(tmp_path: Path) -> None:
    with SqliteScanStore(tmp_path / "scans.sqlite") as store:
        watchlist = _service(Source(), recorder=store).scan()
        assert store.count() == 1
        loaded = store.latest_watchlist()
        assert loaded == watchlist
        assert store.load_watchlist(1).entries == watchlist.entries
        assert store.scan_ids(start=NOW - timedelta(hours=1), end=NOW) == [1]
        rows = store._conn.execute("SELECT COUNT(*) FROM scan_scores").fetchone()[0]  # noqa: SLF001
        assert rows == len(watchlist.scores) > 0

    class Broken:
        def record(self, watchlist: Watchlist) -> int:
            raise RuntimeError("disk full")

    survived = _service(Source(), recorder=Broken()).scan()
    assert survived.complete and survived.entries  # recording failure never changes the result


def test_scan_store_rejects_foreign_database(tmp_path: Path) -> None:
    import sqlite3

    from aate.domain import DataValidationError

    path = tmp_path / "other.sqlite"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE x (a)")
    conn.commit()
    conn.close()
    with pytest.raises(DataValidationError):
        SqliteScanStore(path)
