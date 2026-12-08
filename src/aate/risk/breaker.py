"""Daily loss circuit breaker (M3a). Latches for the rest of the trading day."""

from datetime import date
from decimal import Decimal


class DailyLossBreaker:
    """Trips when net PnL (realized + unrealized, after fees) reaches the loss limit.

    Once tripped it stays tripped for that trading day even if unrealized PnL recovers. A trading
    day earlier than the latched one (clock moved backwards) is treated as tripped. State is in
    memory only: a restart forgets it (known gap, see ADR-014), so the caller must pass the
    day's true realized PnL after a restart, which re-trips it on the first evaluation.
    Tripping blocks NEW entries only; protecting open positions is the Position Manager's job.
    """

    def __init__(self, limit_percent: Decimal) -> None:
        if not Decimal(0) < limit_percent < Decimal(100):
            raise ValueError("limit_percent must be between 0 and 100 (exclusive)")
        self._limit_percent = limit_percent
        self._day: date | None = None
        self._tripped = False

    @property
    def tripped(self) -> bool:
        return self._tripped

    def evaluate(self, day: date, start_of_day_equity: Decimal, net_pnl: Decimal) -> bool:
        """Return True when new entries are blocked."""
        if self._day is not None and day < self._day:
            return True
        if self._day != day:
            self._day = day
            self._tripped = False
        limit = start_of_day_equity * self._limit_percent / Decimal(100)
        if not self._tripped and -net_pnl >= limit:
            self._tripped = True
        return self._tripped
