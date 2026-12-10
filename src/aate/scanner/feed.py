"""Dynamic pair set for the trading loop (M9f, ADR-032).

``WatchlistFeed`` runs the scanner on its cadence, passes the result through the lifecycle
(``WatchlistManager``) and implements the loop's ``PairProvider``:

* ``entry``: watchlist members only, on a COMPLETE, FRESH watchlist and not on cooldown.
* ``monitored``: members plus every held pair (position or open order), so position management
  never depends on the watchlist.

Fail-closed: no scan yet, a failed/incomplete scan or a stale watchlist => no entries (held pairs
are still monitored). Freshness is judged on the WALL clock: in paper the tick time is a
15m boundary BEFORE the scan finished, so comparing it with ``created_at`` would call every
watchlist 'from the future' (= stale). ``refresh`` never raises.
"""

from collections.abc import Callable, Collection, Sequence
from datetime import datetime, timedelta

from aate.domain.market import Pair
from aate.exchange.timing import WallClock
from aate.logging import get_logger
from aate.orchestration.models import PairSelection
from aate.scanner.lifecycle import LifecycleResult, WatchlistManager
from aate.scanner.models import Watchlist
from aate.scanner.service import ScannerService

_log = get_logger("scanner.feed")

StopOut = tuple[str, Pair, datetime]  # (position id, pair, closed at)


class WatchlistFeed:
    def __init__(
        self,
        scanner: ScannerService,
        manager: WatchlistManager,
        *,
        interval_seconds: int,
        wall_clock: WallClock,
    ) -> None:
        self._scanner = scanner
        self._manager = manager
        self._interval = timedelta(seconds=interval_seconds)
        self._wall = wall_clock
        self._held: Callable[[], Collection[Pair]] = lambda: ()
        self._stop_outs: Callable[[], Sequence[StopOut]] = lambda: ()
        self._last_tick: datetime | None = None
        self._result: LifecycleResult | None = None
        self._error: str | None = None

    def attach(
        self,
        held: Callable[[], Collection[Pair]],
        stop_outs: Callable[[], Sequence[StopOut]],
    ) -> None:
        """Bind the position view after the stack exists (the stack needs this feed first)."""
        self._held, self._stop_outs = held, stop_outs

    @property
    def manager(self) -> WatchlistManager:
        return self._manager

    @property
    def last_watchlist(self) -> Watchlist | None:
        return None if self._result is None else self._result.watchlist

    # ------------------------------------------------------------ refresh (before a tick)

    def refresh(self, now: datetime) -> None:
        for position_id, pair, closed_at in self._safe(self._stop_outs, ()):
            try:
                self._manager.record_stop_out(position_id, pair, closed_at)
            except Exception as exc:  # noqa: BLE001 - a cooldown not stored must not stop the tick
                _log.warning("stop-out cooldown for %s not stored: %s", pair, exc)
        if self._last_tick is not None and now - self._last_tick < self._interval:
            return
        self._last_tick = now
        try:
            raw = self._scanner.scan()
            self._result = self._manager.update(raw, tuple(self._held()), self._wall.utcnow())
            self._error = None
            for event in self._result.events:
                _log.info("watchlist %s %s: %s", event.kind.value, event.pair, event.detail)
        except Exception as exc:  # noqa: BLE001 - fail closed: no scan => no new entries
            self._result = None
            self._error = f"{type(exc).__name__}: {exc}"
            _log.warning("watchlist refresh failed closed: %s", self._error)

    # ------------------------------------------------------------ PairProvider

    def selection(self, now: datetime) -> PairSelection:  # noqa: ARG002 (wall clock decides)
        held = tuple(self._held())
        monitored = self._manager.monitored(held)
        if self._result is None:
            note: str | None = self._error or "no watchlist yet; no new entries"
            return PairSelection(entry=(), monitored=monitored, note=note)
        wl = self._result.watchlist
        wall = self._wall.utcnow()
        entry = tuple(
            p
            for p in wl.pairs
            if wl.allows_new_entries(wall, p) and not self._manager.in_cooldown(p, wall)
        )
        note = None
        if not wl.complete:
            note = wl.error or "watchlist incomplete; no new entries"
        elif not wl.is_fresh(wall):
            note = "watchlist stale; no new entries"
        return PairSelection(entry=entry, monitored=monitored, note=note)

    def _safe(self, fn: Callable[[], Sequence[StopOut]], default: Sequence[StopOut]):  # type: ignore[no-untyped-def]
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            _log.warning("stop-out source failed: %s", exc)
            return default


__all__ = ["StopOut", "WatchlistFeed"]
