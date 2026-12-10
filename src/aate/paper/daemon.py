"""Paper-trading daemon (M7f): real public data, simulated fills, restart recovery.

``tick`` is the unit of work and has no sleep, so tests drive it directly; ``run`` only adds
15m scheduling with injected ``now`` and ``sleep``. Startup always does recover -> reconcile
BEFORE the first entry evaluation. The simulated exchange is persisted next to the other state,
so a restart finds the same balances and orders (fills that happened while down are replayed
from stored candles).
"""

import json
import os
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path

from aate.domain.market import Pair, PairRules
from aate.domain.marketdata import Timeframe
from aate.execution.positions import PositionState, RecoveryReport
from aate.marketdata.store import CandleStore
from aate.orchestration import MarketView, TickRecord
from aate.paper.stack import Stack
from aate.simulation import SimClock, SimulatedGateway

_STEP = Timeframe.M15.duration


class PaperDaemon:
    def __init__(
        self,
        *,
        stack: Stack,
        sim: SimulatedGateway,
        clock: SimClock,
        market: MarketView,
        store: CandleStore,
        pairs: Sequence[Pair],
        rules: Mapping[str, PairRules],
        state_dir: Path,
        refresh: Callable[[datetime], None] = lambda now: None,
        pairs_fn: Callable[[datetime], Sequence[Pair]] | None = None,
    ) -> None:
        self._s = stack
        self._sim = sim
        self._clock = clock
        self._market = market
        self._store = store
        self._pairs = tuple(pairs)
        self._pairs_fn = pairs_fn  # M9f: dynamic (monitored) pairs, e.g. watchlist + held
        self._rules = rules
        self._file = state_dir / "sim_state.json"
        self._refresh = refresh  # e.g. CandleService.sync_many; may raise, handled in tick
        self._fed_until: datetime | None = None
        self._last: datetime | None = None
        self.recovery: RecoveryReport | None = None

    # ------------------------------------------------------------ lifecycle

    def start(self, now: datetime) -> RecoveryReport:
        """Restore the simulated exchange, then recover positions/orders and ask the exchange
        about every unfinished order. Any issue keeps entries blocked via the loop's own
        per-tick reconciliation; protection of held positions continues regardless."""
        self._clock.set(now)
        if self._file.exists():
            saved = json.loads(self._file.read_text())
            self._sim.import_state(saved["sim"])
            if saved["fed_until"]:
                self._fed_until = datetime.fromisoformat(saved["fed_until"])
        self.recovery = self._s.positions.recover(self._sim.get_account(), self._rules, now)
        return self.recovery

    def tick(self, now: datetime) -> TickRecord:
        self._clock.set(now)
        try:
            self._refresh(now)
        except Exception:  # noqa: BLE001 - a failed refresh means stale data, which fails closed
            pass
        self._feed_sim(now)
        record = self._s.loop.step(now)
        self._save()
        return record

    def run(
        self,
        *,
        now_fn: Callable[[], datetime],
        sleep: Callable[[float], None],
        should_stop: Callable[[], bool],
        margin_seconds: float,
    ) -> None:
        """Tick shortly after every 15m close until ``should_stop``."""
        while not should_stop():
            now = now_fn()
            boundary = datetime.fromtimestamp((int(now.timestamp()) // 900) * 900, tz=now.tzinfo)
            due = boundary + timedelta(seconds=margin_seconds)
            if now >= due and (self._last is None or boundary > self._last):
                self.tick(boundary)
                self._last = boundary
            else:
                sleep(max(1.0, (due - now).total_seconds() if now < due else 30.0))

    # ------------------------------------------------------------ internals

    def _feed_sim(self, now: datetime) -> None:
        """Quotes from the real book; every stored CLOSED 15m candle not yet fed to the sim
        (including those that closed while the daemon was down). ``_fed_until`` only advances to
        a candle actually fed, so a candle that was late to arrive is still fed later."""
        cutoff = self._fed_until if self._fed_until is not None else now - _STEP
        newest = cutoff
        pairs = self._pairs if self._pairs_fn is None else tuple(self._pairs_fn(now))
        for pair in pairs:
            book = self._market.order_book(pair, now)
            if book is not None and book.best_bid is not None and book.best_ask is not None:
                self._sim.set_quote(pair, book.best_bid.price, book.best_ask.price)
            for candle in self._store.load(
                pair, Timeframe.M15, start=cutoff - _STEP, end=now - _STEP
            ):
                if candle.close_time > cutoff:
                    self._sim.on_candle(candle)
                    newest = max(newest, candle.close_time)
        self._fed_until = newest

    def _save(self) -> None:
        fed = self._fed_until.isoformat() if self._fed_until else None
        body = {"sim": self._sim.export_state(), "fed_until": fed}
        tmp = self._file.with_suffix(".tmp")
        tmp.write_text(json.dumps(body))
        os.replace(tmp, self._file)  # atomic: a crash leaves the old or the new file, never half

    def open_positions(self) -> int:
        return sum(1 for p in self._s.positions.positions() if p.state is not PositionState.CLOSED)


__all__ = ["PaperDaemon"]
