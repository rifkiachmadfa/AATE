"""M9f: WatchlistFeed (PairProvider): wall-clock freshness, fail-closed, stop-out cooldown."""

from datetime import timedelta

import pytest
from scanner_helpers import NOW
from test_watchlist_lifecycle import P, mgr, raw, score

from aate.scanner import WatchlistFeed


class Wall:
    def __init__(self) -> None:
        self.now = NOW

    def utcnow(self):  # noqa: ANN201
        return self.now


class StubScanner:
    def __init__(self, wall: Wall) -> None:
        self.wall, self.scores, self.complete, self.error = wall, [score(1, "80")], True, None
        self.calls = 0

    def scan(self):  # noqa: ANN201
        self.calls += 1
        if self.error is not None:
            raise self.error
        return raw(*self.scores, complete=self.complete, at=self.wall.utcnow())


def make(**kw):  # noqa: ANN003, ANN202
    wall = Wall()
    scanner = StubScanner(wall)
    feed = WatchlistFeed(scanner, mgr(**kw), interval_seconds=900, wall_clock=wall)  # type: ignore[arg-type]
    return feed, scanner, wall


def test_entry_only_for_members_and_tick_time_before_scan_is_not_stale() -> None:
    feed, _, wall = make()
    tick = NOW - timedelta(seconds=40)  # the 15m boundary is BEFORE the scan finished
    feed.refresh(tick)
    sel = feed.selection(tick)
    assert sel.entry == (P(1),) and sel.note is None  # wall clock decides, not the tick time
    assert P(2) not in sel.entry
    wall.now += timedelta(seconds=1900)  # older than watchlist_max_age_seconds (1800)
    stale = feed.selection(tick)
    assert stale.entry == () and "stale" in (stale.note or "")
    assert P(1) in stale.monitored  # still monitored


def test_no_scan_yet_means_no_entries() -> None:
    feed, _, _ = make()
    sel = feed.selection(NOW)
    assert sel.entry == () and "no watchlist" in (sel.note or "")


def test_scan_cadence_follows_interval() -> None:
    feed, scanner, _ = make()
    feed.refresh(NOW)
    feed.refresh(NOW + timedelta(seconds=300))
    assert scanner.calls == 1
    feed.refresh(NOW + timedelta(seconds=900))
    assert scanner.calls == 2


def test_scanner_exception_fails_closed_and_never_raises() -> None:
    feed, scanner, _ = make()
    feed.attach(lambda: [P(7)], lambda: [])
    feed.refresh(NOW)
    scanner.error = RuntimeError("boom")
    feed.refresh(NOW + timedelta(seconds=900))  # must not raise
    sel = feed.selection(NOW)
    assert sel.entry == () and "boom" in (sel.note or "")
    assert P(7) in sel.monitored  # held pair still monitored


def test_incomplete_scan_gives_no_entries() -> None:
    feed, scanner, _ = make()
    scanner.complete = False
    feed.refresh(NOW)
    assert feed.selection(NOW).entry == ()


def test_stop_out_cooldown_blocks_entry_and_dedups() -> None:
    feed, _, _ = make(cooldown_after_stop_out_seconds=14400)
    feed.attach(lambda: [], lambda: [("pos-1", P(1), NOW)])
    feed.refresh(NOW)  # P1 would be admitted, but the stop-out cooldown runs first
    assert feed.selection(NOW).entry == ()
    assert feed.manager.in_cooldown(P(1), NOW + timedelta(hours=1))


@pytest.mark.parametrize("held_pair", [P(1), P(5)])
def test_held_pairs_are_always_monitored(held_pair) -> None:  # noqa: ANN001
    feed, _, _ = make()
    feed.attach(lambda: [held_pair], lambda: [])
    feed.refresh(NOW)
    assert held_pair in feed.selection(NOW).monitored
