"""Tiered Opportunity Scanner service (M9c, ADR-031).

Stages, cheapest first, so request budget is spent only on promising pairs:

    pairs + summaries (2 requests)
      -> universe pre-filter from summaries (tradable, volume, spread)       [no requests]
      -> pre-score (momentum 24h, relative strength, spread)                 [no requests]
      -> top M: order-book/liquidity filter (UniverseScanner, shortlist only)
      -> 1h/4h candle sync for survivors
      -> full score -> blockers -> entry threshold -> top K = ``Watchlist``

Fail-closed: failures to list pairs/summaries, a missing BTC reference or a rate-limit abort
give ``complete=False`` and NO entries. A single pair's failure rejects only that pair.
The scanner never sends orders and does not touch the trading path.
"""

import hashlib
import json
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Protocol

from aate.config.models import FeeConfig, RegimeConfig, ScannerConfig, UniverseConfig
from aate.domain.errors import AateError
from aate.domain.market import Pair
from aate.domain.marketdata import Candle, PairInfo, Summaries, Ticker, Timeframe
from aate.exchange.market_data import MarketDataSource
from aate.exchange.timing import WallClock
from aate.features.engine import FeatureEngine
from aate.logging import get_logger
from aate.marketdata.candles import CandleService
from aate.marketdata.models import UniverseEntry, UniverseSnapshot
from aate.marketdata.universe import UniverseScanner
from aate.scanner.models import (
    PairScore,
    RejectCode,
    ScanRejection,
    Stage,
    Watchlist,
    WatchlistEntry,
)
from aate.scanner.scoring import (
    CandleInputs,
    MarketInputs,
    ReferenceInputs,
    full_score,
    prescore,
)

_log = get_logger("scanner.service")
_BPS = Decimal(10_000)
_HUNDRED = Decimal(100)
SCAN_TIMEFRAMES = (Timeframe.H1, Timeframe.H4)


class ScanRecorder(Protocol):
    def record(self, watchlist: Watchlist) -> int: ...


def scanner_config_hash(cfg: ScannerConfig) -> str:
    """Stable hash of the scanner configuration (used by paper_meta in M9f)."""
    payload = json.dumps(cfg.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def _median(values: Sequence[Decimal]) -> Decimal:
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    return ordered[mid] if n % 2 else (ordered[mid - 1] + ordered[mid]) / 2


def _spread_bps(t: Ticker) -> Decimal:
    mid = (t.bid + t.ask) / 2
    return (t.ask - t.bid) / mid * _BPS


def _ret_pct(last: Decimal, past: Decimal) -> Decimal:
    return (last / past - 1) * _HUNDRED


class ScannerService:
    def __init__(
        self,
        source: MarketDataSource,
        universe_scanner: UniverseScanner,
        candles: CandleService,
        features: FeatureEngine,
        *,
        scanner_cfg: ScannerConfig,
        universe_cfg: UniverseConfig,
        regime_cfg: RegimeConfig,
        fees: FeeConfig,  # noqa: ARG002 (cost comes from UniverseEntry, which uses fees)
        wall_clock: WallClock,
        window_candles: int,
        recorder: ScanRecorder | None = None,
    ) -> None:
        self._source = source
        self._universe = universe_scanner
        self._candles = candles
        self._features = features
        self._cfg = scanner_cfg
        self._ucfg = universe_cfg
        self._rcfg = regime_cfg
        self._wall = wall_clock
        self._window = window_candles
        self._recorder = recorder
        self._hash = scanner_config_hash(scanner_cfg)

    # ------------------------------------------------------------ public

    def scan(self) -> Watchlist:
        created_at = self._wall.utcnow()
        try:
            watchlist = self._scan(created_at)
        except AateError as exc:
            _log.warning("scan failed closed: %s", exc)
            watchlist = self._empty(created_at, f"{type(exc).__name__}: {exc}")
        if self._recorder is not None:
            try:
                self._recorder.record(watchlist)
            except Exception as exc:  # noqa: BLE001 - recording must never affect the watchlist
                _log.warning("scan snapshot not recorded: %s", exc)
        _log.info(
            "scan: complete=%s entries=%d rejected=%d",
            watchlist.complete,
            len(watchlist.entries),
            len(watchlist.rejected),
        )
        return watchlist

    # ------------------------------------------------------------ internals

    def _empty(
        self,
        created_at: datetime,
        error: str,
        rejected: Sequence[ScanRejection] = (),
        scores: Sequence[PairScore] = (),
    ) -> Watchlist:
        return Watchlist(
            created_at=created_at,
            complete=False,
            error=error,
            config_hash=self._hash,
            estimated_requests=0,
            max_age_seconds=self._cfg.watchlist_max_age_seconds,
            rejected=tuple(rejected),
            scores=tuple(scores),
        )

    def _scan(self, created_at: datetime) -> Watchlist:
        cfg = self._cfg
        pairs = self._source.get_pairs()
        summaries = self._source.get_summaries()
        rejected: list[ScanRejection] = []

        # ---- stage 1: cheap universe filter from summaries
        markets = self._markets(pairs.pairs, summaries, rejected)
        btc = self._btc_return(summaries)
        if btc is None:
            return self._empty(
                created_at,
                f"reference {cfg.btc_pair} has no summary price data",
                rejected,
            )
        if not markets:
            return self._empty(created_at, "no pair passed the summaries pre-filter", rejected)
        ref = ReferenceInputs(
            btc_ret_24h_pct=btc,
            median_ret_24h_pct=_median([m.ret_24h_pct for m in markets.values()]),
            median_spread_bps=_median([m.spread_bps for m in markets.values()]),
        )

        # ---- stage 2: pre-score, shortlist top M
        pre = sorted(
            (prescore(m, ref, cfg) for m in markets.values()),
            key=lambda s: (-s.total, s.pair.id),
        )
        shortlist = pre[: cfg.full_score_candidates]
        for s in pre[cfg.full_score_candidates :]:
            rejected.append(
                ScanRejection(
                    pair=s.pair,
                    stage=Stage.PRESCORE,
                    code=RejectCode.BELOW_PRESCORE_CUTOFF,
                    detail=f"pre-score {s.total} below the top {cfg.full_score_candidates}",
                )
            )
        scores: list[PairScore] = list(pre)
        estimated = 5 + 3 * len(shortlist)
        complete = True

        # ---- stage 3: liquidity/order-book filter on the shortlist only
        snapshot = self._universe.scan(only={s.pair for s in shortlist})
        complete = complete and snapshot.complete
        eligible = self._eligible(snapshot, shortlist, rejected)

        # ---- stage 4: candles for survivors
        inputs, candle_complete, now = self._candle_inputs(eligible, markets, rejected)
        complete = complete and candle_complete

        # ---- stage 5: full score, blockers, threshold, top K
        final = self._rank(inputs, markets, ref, now, rejected, scores)
        if not complete:
            return Watchlist(
                created_at=created_at,
                complete=False,
                error="scan incomplete (rate limit or partial universe); no entries",
                config_hash=self._hash,
                estimated_requests=estimated,
                max_age_seconds=cfg.watchlist_max_age_seconds,
                rejected=tuple(rejected),
                scores=tuple(scores),
            )
        return Watchlist(
            created_at=created_at,
            complete=True,
            config_hash=self._hash,
            estimated_requests=estimated,
            max_age_seconds=cfg.watchlist_max_age_seconds,
            entries=tuple(WatchlistEntry(rank=i + 1, score=s) for i, s in enumerate(final)),
            rejected=tuple(rejected),
            scores=tuple(scores),
        )

    def _markets(
        self, infos: Sequence[PairInfo], summaries: Summaries, rejected: list[ScanRejection]
    ) -> dict[Pair, MarketInputs]:
        tickers = {t.pair: t for t in summaries.tickers.tickers}
        out: dict[Pair, MarketInputs] = {}
        for info in sorted((i for i in infos if i.pair.is_idr), key=lambda i: i.pair.id):
            pair = info.pair

            def reject(code: RejectCode, detail: str, pair: Pair = pair) -> None:
                rejected.append(
                    ScanRejection(pair=pair, stage=Stage.UNIVERSE, code=code, detail=detail)
                )

            ticker = tickers.get(pair)
            p24 = summaries.prices_24h.get(pair.id)
            if not info.trading_enabled:
                reject(RejectCode.NOT_TRADABLE, "exchange flags the pair as not tradable")
            elif ticker is None or p24 is None:
                reject(RejectCode.NO_SUMMARY_DATA, "no ticker or 24h reference price")
            elif ticker.volume_quote < self._ucfg.min_volume_quote_24h:
                reject(RejectCode.LOW_VOLUME, f"24h volume {ticker.volume_quote} IDR")
            elif (spread := _spread_bps(ticker)) > self._ucfg.max_spread_bps:
                reject(RejectCode.WIDE_SPREAD, f"spread {spread:.1f} bp")
            else:
                p7 = summaries.prices_7d.get(pair.id)
                out[pair] = MarketInputs(
                    pair=pair,
                    last=ticker.last,
                    spread_bps=spread,
                    volume_quote_24h=ticker.volume_quote,
                    ret_24h_pct=_ret_pct(ticker.last, p24),
                    ret_7d_pct=None if p7 is None else _ret_pct(ticker.last, p7),
                )
        return out

    def _btc_return(self, summaries: Summaries) -> Decimal | None:
        btc = Pair.parse(self._cfg.btc_pair)
        ticker = next((t for t in summaries.tickers.tickers if t.pair == btc), None)
        p24 = summaries.prices_24h.get(btc.id)
        if ticker is None or p24 is None:
            return None
        return _ret_pct(ticker.last, p24)

    def _eligible(
        self,
        snapshot: UniverseSnapshot,
        shortlist: Sequence[PairScore],
        rejected: list[ScanRejection],
    ) -> list[UniverseEntry]:
        for r in snapshot.rejected:
            rejected.append(
                ScanRejection(
                    pair=r.pair,
                    stage=Stage.UNIVERSE,
                    code=RejectCode.UNIVERSE_FILTER,
                    detail=f"{r.reason.value}: {r.detail}",
                )
            )
        wanted = {s.pair for s in shortlist}
        return [e for e in snapshot.eligible if e.pair in wanted]

    def _candle_inputs(
        self,
        eligible: Sequence[UniverseEntry],
        markets: dict[Pair, MarketInputs],
        rejected: list[ScanRejection],
    ) -> tuple[
        dict[Pair, tuple[UniverseEntry, dict[Timeframe, tuple[Candle, ...]]]], bool, datetime
    ]:
        if not eligible:
            return {}, True, self._wall.utcnow()
        complete = True
        results = self._candles.sync_many([e.pair for e in eligible], SCAN_TIMEFRAMES)
        failed: dict[Pair, str] = {}
        for r in results:
            if not r.ok:
                failed.setdefault(r.pair, r.error or "sync failed")
                if "rate limit" in (r.error or ""):
                    complete = False
        now = self._candles.exchange_now()
        out: dict[Pair, tuple[UniverseEntry, dict[Timeframe, tuple[Candle, ...]]]] = {}
        for entry in eligible:
            pair = entry.pair
            if pair in failed:
                self._reject_candles(rejected, pair, failed[pair])
                continue
            try:
                by_tf = {
                    tf: self._candles.get_closed_candles(pair, tf, count=self._window, now=now)
                    for tf in SCAN_TIMEFRAMES
                }
            except AateError as exc:
                self._reject_candles(rejected, pair, f"{type(exc).__name__}: {exc}")
                continue
            out[pair] = (entry, by_tf)
        return out, complete, now

    @staticmethod
    def _reject_candles(rejected: list[ScanRejection], pair: Pair, detail: str) -> None:
        rejected.append(
            ScanRejection(
                pair=pair,
                stage=Stage.CANDLES,
                code=RejectCode.CANDLES_UNAVAILABLE,
                detail=detail,
            )
        )

    def _rank(
        self,
        inputs: dict[Pair, tuple[UniverseEntry, dict[Timeframe, tuple[Candle, ...]]]],
        markets: dict[Pair, MarketInputs],
        ref: ReferenceInputs,
        now: datetime,
        rejected: list[ScanRejection],
        scores: list[PairScore],
    ) -> list[PairScore]:
        cfg = self._cfg
        passed: list[PairScore] = []
        for pair in sorted(inputs, key=lambda p: p.id):
            entry, by_tf = inputs[pair]
            try:
                f1h = self._features.snapshot(by_tf[Timeframe.H1], Timeframe.H1, as_of=now)
                f4h = self._features.snapshot(by_tf[Timeframe.H4], Timeframe.H4, as_of=now)
            except AateError as exc:
                rejected.append(
                    ScanRejection(
                        pair=pair,
                        stage=Stage.FULL_SCORE,
                        code=RejectCode.FEATURES_MISSING,
                        detail=f"{type(exc).__name__}: {exc}",
                    )
                )
                continue
            c1, c4 = by_tf[Timeframe.H1], by_tf[Timeframe.H4]
            score = full_score(
                markets[pair],
                ref,
                CandleInputs(
                    f1h=f1h,
                    f4h=f4h,
                    ret_1h_pct=_ret_pct(c1[-1].close, c1[-2].close),
                    ret_4h_pct=_ret_pct(c4[-1].close, c4[-2].close),
                    round_trip_cost_bps=entry.round_trip_cost_bps,
                ),
                cfg,
                self._rcfg,
            )
            scores.append(score)
            if score.blocked:
                b = score.blockers[0]
                rejected.append(
                    ScanRejection(pair=pair, stage=Stage.FULL_SCORE, code=b.code, detail=b.detail)
                )
            elif score.total < cfg.entry_score_threshold:
                rejected.append(
                    ScanRejection(
                        pair=pair,
                        stage=Stage.RANK,
                        code=RejectCode.BELOW_ENTRY_THRESHOLD,
                        detail=f"score {score.total} < {cfg.entry_score_threshold}",
                    )
                )
            else:
                passed.append(score)
        passed.sort(key=lambda s: (-s.total, s.pair.id))
        for s in passed[cfg.watchlist_size :]:
            rejected.append(
                ScanRejection(
                    pair=s.pair,
                    stage=Stage.RANK,
                    code=RejectCode.BELOW_TOP_K,
                    detail=f"score {s.total} outside top {cfg.watchlist_size}",
                )
            )
        return passed[: cfg.watchlist_size]
