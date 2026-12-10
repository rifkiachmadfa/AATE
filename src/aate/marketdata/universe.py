"""Universe scanner (M1): which IDR pairs are liquid enough to be considered at all.

Pipeline per pair, cheapest check first, so the order-book request (one HTTP call per candidate)
is only spent on pairs that already pass the ticker-level filters:

    tradable flag -> fresh valid ticker -> 24h volume -> ticker spread
      -> order book (fresh, valid) -> minimum order -> depth -> fill -> slippage

Fail-closed: a pair is eligible only if every check passed on data fetched during this scan. Any
missing, stale or invalid input rejects that pair with a reason. A failure to list pairs or
tickers at all raises (no universe means WAIT). Rate limiting stops the scan and marks the
remaining candidates unavailable. The result is a filter, not a ranking: no pair is "preferred".
"""

from collections.abc import Collection
from datetime import timedelta
from decimal import Decimal

from aate.config.models import FeeConfig, UniverseConfig
from aate.domain.enums import Side
from aate.domain.errors import (
    AateError,
    DataValidationError,
    ExchangeRateLimitError,
)
from aate.domain.market import Pair
from aate.domain.marketdata import PairInfo, Ticker
from aate.exchange.market_data import MarketDataSource
from aate.exchange.timing import WallClock
from aate.exchange.validation import validate_order_book, validate_ticker
from aate.logging import get_logger
from aate.marketdata.liquidity import (
    depth_within_band,
    estimate_fill,
    estimate_round_trip_cost,
    spread_bps,
)
from aate.marketdata.models import (
    RejectReason,
    UniverseEntry,
    UniverseRejection,
    UniverseSnapshot,
)

_log = get_logger("marketdata.universe")
_BPS = Decimal(10_000)


class UniverseScanner:
    def __init__(
        self,
        source: MarketDataSource,
        config: UniverseConfig,
        fees: FeeConfig,
        wall_clock: WallClock,
    ) -> None:
        self._source = source
        self._cfg = config
        self._fees = fees
        self._wall = wall_clock

    def scan(self, only: Collection[Pair] | None = None) -> UniverseSnapshot:
        """Evaluate every IDR pair, or only the pairs in ``only`` (M9: scanner shortlist, so the
        order-book requests are spent on candidates instead of the whole market)."""
        pairs = self._source.get_pairs()
        tickers = {t.pair: t for t in self._source.get_all_tickers().tickers}
        created_at = self._wall.utcnow()

        eligible: list[UniverseEntry] = []
        rejected: list[UniverseRejection] = []
        complete = True

        candidates = sorted(
            (
                info
                for info in pairs.pairs
                if info.pair.is_idr and (only is None or info.pair in only)
            ),
            key=lambda i: i.pair.id,
        )
        screened = [(info, self._prefilter(info, tickers.get(info.pair))) for info in candidates]
        for position, (info, early) in enumerate(screened):
            pair = info.pair
            if early is not None:
                rejected.append(UniverseRejection(pair=pair, reason=early[0], detail=early[1]))
                continue
            try:
                outcome = self._evaluate_book(info, tickers[pair])
            except ExchangeRateLimitError as exc:
                complete = False
                for rest_info, rest_early in screened[position:]:
                    if rest_early is None:
                        rest_early = (
                            RejectReason.BOOK_UNAVAILABLE,
                            f"scan aborted by rate limit: {exc}",
                        )
                    rejected.append(
                        UniverseRejection(
                            pair=rest_info.pair, reason=rest_early[0], detail=rest_early[1]
                        )
                    )
                _log.warning("universe scan aborted by rate limit")
                break
            except AateError as exc:
                rejected.append(
                    UniverseRejection(
                        pair=pair,
                        reason=RejectReason.BOOK_UNAVAILABLE,
                        detail=f"{type(exc).__name__}: {exc}",
                    )
                )
                continue
            if isinstance(outcome, UniverseEntry):
                eligible.append(outcome)
            else:
                rejected.append(UniverseRejection(pair=pair, reason=outcome[0], detail=outcome[1]))

        _log.info(
            "universe scan: %d eligible, %d rejected, complete=%s",
            len(eligible),
            len(rejected),
            complete,
        )
        return UniverseSnapshot(
            created_at=created_at,
            eligible=tuple(eligible),
            rejected=tuple(rejected),
            complete=complete,
        )

    # ------------------------------------------------------------ checks

    def _prefilter(self, info: PairInfo, ticker: Ticker | None) -> tuple[RejectReason, str] | None:
        if not info.trading_enabled:
            return RejectReason.PAIR_NOT_TRADABLE, "exchange flags the pair as not trading"
        if ticker is None:
            return RejectReason.NO_FRESH_TICKER, "no fresh ticker in the snapshot"
        try:
            validate_ticker(ticker)
        except DataValidationError as exc:
            return RejectReason.INVALID_TICKER, str(exc)
        if ticker.volume_quote < self._cfg.min_volume_quote_24h:
            return (
                RejectReason.LOW_VOLUME,
                f"24h volume {ticker.volume_quote} < {self._cfg.min_volume_quote_24h}",
            )
        mid = (ticker.bid + ticker.ask) / 2
        ticker_spread = (ticker.ask - ticker.bid) / mid * _BPS
        if ticker_spread > self._cfg.max_spread_bps:
            return (
                RejectReason.WIDE_SPREAD,
                f"ticker spread {ticker_spread:.2f} bp > {self._cfg.max_spread_bps} bp",
            )
        return None

    def _evaluate_book(
        self, info: PairInfo, ticker: Ticker
    ) -> UniverseEntry | tuple[RejectReason, str]:
        pair = info.pair
        cfg = self._cfg
        book = self._source.get_order_book(pair)
        age = self._wall.utcnow() - book.fetched_at
        if age < timedelta(0) or age > timedelta(seconds=float(cfg.max_order_book_age_seconds)):
            return RejectReason.BOOK_STALE, f"order book age {age} outside allowed window"
        try:
            validate_order_book(book)
        except DataValidationError as exc:
            return RejectReason.INVALID_BOOK, str(exc)

        spread = spread_bps(book)
        if spread > cfg.max_spread_bps:
            return (
                RejectReason.WIDE_SPREAD,
                f"book spread {spread:.2f} bp > {cfg.max_spread_bps} bp",
            )

        # Can the reference order satisfy exchange minimums after precision rounding?
        best_ask = book.asks[0].price
        volume = info.rules.quantize_volume(cfg.reference_notional / best_ask)
        if volume <= 0 or not info.rules.meets_minimums(best_ask, volume):
            return (
                RejectReason.BELOW_MIN_ORDER,
                f"reference order {cfg.reference_notional} does not meet exchange minimums",
            )

        bid_depth, ask_depth = depth_within_band(book, cfg.depth_band_bps)
        required = cfg.reference_notional * cfg.min_depth_multiple
        if bid_depth < required or ask_depth < required:
            return (
                RejectReason.THIN_DEPTH,
                f"depth within {cfg.depth_band_bps} bp: bids {bid_depth:.0f}, asks "
                f"{ask_depth:.0f}, required {required:.0f} each",
            )

        buy = estimate_fill(book, Side.BUY, cfg.reference_notional)
        sell = estimate_fill(book, Side.SELL, cfg.reference_notional)
        if not (buy.fully_fillable and sell.fully_fillable):
            return RejectReason.UNFILLABLE, "visible book cannot fill the reference notional"
        assert buy.slippage_bps is not None and sell.slippage_bps is not None
        worst = max(buy.slippage_bps, sell.slippage_bps)
        if worst > cfg.max_slippage_bps:
            return (
                RejectReason.HIGH_SLIPPAGE,
                f"slippage {worst:.2f} bp > {cfg.max_slippage_bps} bp",
            )

        cost = estimate_round_trip_cost(
            book, cfg.reference_notional, fee_percent_per_side=self._fees.taker_fee_percent
        )
        return UniverseEntry(
            pair=pair,
            volume_quote_24h=ticker.volume_quote,
            spread_bps=spread,
            bid_depth_quote=bid_depth,
            ask_depth_quote=ask_depth,
            entry_slippage_bps=buy.slippage_bps,
            exit_slippage_bps=sell.slippage_bps,
            round_trip_cost_bps=cost.total_bps,
        )
