"""Candle sync and validated reads on top of ``MarketDataSource`` and ``CandleStore`` (M1).

Safety properties
- Which candles are "closed" is decided with EXCHANGE time (``exchange_now``), after checking the
  local clock against it. A skewed local clock could otherwise mark a still-forming candle as
  closed and persist an incomplete bar permanently.
- Only closed candles are stored (the store enforces it too). The forming candle is dropped.
- Each incremental sync re-requests the newest stored candle (overlap of one). The store compares
  it with what is stored, so a silent exchange-side revision of history is detected.
- ``get_closed_candles`` returns exactly ``count`` contiguous, non-zero-volume closed candles
  whose newest member is the most recent one that should exist, or raises. It never repairs or
  interpolates. A pair with holes in its recent history therefore fails closed (no trade).
- Per-item failures in ``sync_many`` are isolated and reported; they never raise past the loop,
  except rate limiting, which aborts the remaining items (further requests would fail too).
"""

from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta

from aate.domain.base import DomainModel
from aate.domain.errors import AateError, DataValidationError, ExchangeRateLimitError
from aate.domain.market import Pair
from aate.domain.marketdata import Candle, Timeframe
from aate.exchange.market_data import MarketDataSource
from aate.exchange.timing import WallClock
from aate.exchange.validation import validate_candles
from aate.logging import get_logger
from aate.marketdata.store import CandleStore

_log = get_logger("marketdata.candles")


def closed_only(candles: Sequence[Candle], at: datetime) -> tuple[Candle, ...]:
    """Candles that are complete at ``at`` (must be timezone-aware). Order is preserved."""
    return tuple(c for c in candles if c.is_closed(at))


class SyncResult(DomainModel):
    pair: Pair
    timeframe: Timeframe
    ok: bool
    new_candles: int = 0
    error: str | None = None


class CandleService:
    def __init__(
        self,
        source: MarketDataSource,
        store: CandleStore,
        wall_clock: WallClock,
        *,
        max_candles_per_request: int,
        history_lookback_candles: int,
        max_clock_skew: timedelta,
    ) -> None:
        if max_candles_per_request < 1 or history_lookback_candles < 1:
            raise ValueError("max_candles_per_request and history_lookback_candles must be >= 1")
        if max_clock_skew <= timedelta(0):
            raise ValueError("max_clock_skew must be positive")
        self._source = source
        self._store = store
        self._wall = wall_clock
        self._max_per_request = max_candles_per_request
        self._lookback = history_lookback_candles
        self._max_skew = max_clock_skew

    # ------------------------------------------------------------ time

    def exchange_now(self) -> datetime:
        """Exchange UTC time, verified to be within ``max_clock_skew`` of the local clock."""
        server = self._source.get_server_time()
        skew = abs(self._wall.utcnow() - server)
        if skew > self._max_skew:
            raise DataValidationError(
                f"local clock differs from exchange time by {skew} (allowed {self._max_skew}); "
                "refusing to decide which candles are closed"
            )
        return server

    # ------------------------------------------------------------ sync

    def sync(self, pair: Pair, timeframe: Timeframe, *, now: datetime) -> SyncResult:
        """Fetch closed candles newer than the stored history. ``now`` must be exchange time.

        Raises on any data or exchange problem (nothing is half-trusted); candles stored by
        earlier chunks of an interrupted run remain valid because they were closed and verified.
        """
        step = timeframe.duration
        floor = now - step * self._lookback
        latest = self._store.latest_open_time(pair, timeframe)
        cursor = floor if latest is None else max(latest, floor)
        stored_new = 0
        while cursor < now:
            chunk_end = min(now, cursor + step * self._max_per_request)
            fetched = self._source.get_candles(pair, timeframe, start=cursor, end=chunk_end)
            closed = closed_only(fetched, now)
            stored_new += self._store.upsert_candles(closed, at=now)
            cursor = chunk_end
        return SyncResult(pair=pair, timeframe=timeframe, ok=True, new_candles=stored_new)

    def sync_many(
        self, pairs: Iterable[Pair], timeframes: Iterable[Timeframe]
    ) -> tuple[SyncResult, ...]:
        """Sync every (pair, timeframe). Failures are isolated and returned, not raised.

        A failure to establish verified exchange time raises (nothing can be synced safely).
        """
        now = self.exchange_now()
        tfs = tuple(timeframes)
        results: list[SyncResult] = []
        queue = [(p, tf) for p in pairs for tf in tfs]
        for index, (pair, tf) in enumerate(queue):
            try:
                results.append(self.sync(pair, tf, now=now))
            except ExchangeRateLimitError as exc:
                for rest_pair, rest_tf in queue[index:]:
                    results.append(
                        SyncResult(
                            pair=rest_pair,
                            timeframe=rest_tf,
                            ok=False,
                            error=f"aborted after rate limit: {exc}",
                        )
                    )
                _log.warning("candle sync aborted by rate limit at item %d/%d", index, len(queue))
                break
            except AateError as exc:
                _log.warning("candle sync failed for %s %s: %s", pair, tf, exc)
                results.append(
                    SyncResult(
                        pair=pair, timeframe=tf, ok=False, error=f"{type(exc).__name__}: {exc}"
                    )
                )
        return tuple(results)

    # ------------------------------------------------------------ read

    def get_closed_candles(
        self, pair: Pair, timeframe: Timeframe, *, count: int, now: datetime
    ) -> tuple[Candle, ...]:
        """The newest ``count`` closed candles, contiguous and current, or ``DataValidationError``.

        ``now`` must be exchange time (see ``exchange_now``).
        """
        if count < 1:
            raise ValueError("count must be >= 1")
        step = timeframe.duration
        candles = self._store.load_latest(pair, timeframe, limit=count, open_time_max=now - step)
        if len(candles) < count:
            raise DataValidationError(
                f"{pair} {timeframe}: only {len(candles)} closed candle(s) stored, need {count}"
            )
        validate_candles(candles, timeframe)  # contiguous, same pair/timeframe, non-zero volume
        newest = candles[-1]
        if now - newest.close_time >= step:
            raise DataValidationError(
                f"{pair} {timeframe}: newest stored closed candle opened "
                f"{newest.open_time.isoformat()}; a more recent one should exist (stale history)"
            )
        return candles
