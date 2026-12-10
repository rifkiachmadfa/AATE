"""M9e: watchlist lifecycle (hysteresis, min stay, churn, cooldown, dead coins, restart)."""

import tomllib
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError
from scanner_helpers import NOW, scanner_cfg

from aate.config import AppConfig, WatchlistConfig
from aate.domain import Pair
from aate.scanner import (
    EventKind,
    MemoryLifecycleStore,
    SqliteLifecycleStore,
    Watchlist,
    WatchlistManager,
)
from aate.scanner.models import Blocker, PairScore, RejectCode, ScanRejection, Stage

_EXAMPLE = Path(__file__).resolve().parents[3] / "config" / "aate.example.toml"
_RAW = tomllib.loads(_EXAMPLE.read_text(encoding="utf-8"), parse_float=Decimal)


def wcfg(**kw: object) -> WatchlistConfig:
    return WatchlistConfig.model_validate({**_RAW["watchlist"], **kw})


def P(n: int) -> Pair:
    return Pair.parse(f"c{n}_idr")


def score(n: int, total: str, *, volume: str = "5000000000", spread: str = "10", blockers=()):
    return PairScore(
        pair=P(n), stage="full", total=total, components=(), blockers=tuple(blockers),
        last="1000", spread_bps=spread, volume_quote_24h=volume, ret_24h_pct="1",
    )  # fmt: skip


def raw(*scores: PairScore, complete: bool = True, rejected=(), at=NOW) -> Watchlist:
    return Watchlist(
        created_at=at, complete=complete, error=None if complete else "boom",
        config_hash="h", estimated_requests=10, max_age_seconds=1800,
        rejected=tuple(rejected), scores=tuple(scores),
    )  # fmt: skip


def mgr(store=None, **kw: object) -> WatchlistManager:
    return WatchlistManager(
        wcfg(**kw), scanner_cfg(watchlist_size=3, full_score_candidates=12),
        store or MemoryLifecycleStore(),
    )  # fmt: skip


def step(m: WatchlistManager, i: int, *scores: PairScore, held=(), **kw):
    return m.update(raw(*scores, **kw), held, NOW + timedelta(minutes=15 * i))


def test_first_scan_fills_all_slots_despite_churn_limit() -> None:
    m = mgr(max_churn_per_scan=1)
    res = step(m, 0, *(score(i, "80") for i in range(5)))
    assert len(res.watchlist.entries) == 3  # K=3, bootstrap is not limited by churn
    assert res.watchlist.allows_new_entries(NOW, res.watchlist.pairs[0])


def test_hysteresis_member_stays_above_retain_nonmember_needs_entry() -> None:
    m = mgr(min_stay_scans=1)
    step(m, 0, score(1, "70"))
    res = step(m, 1, score(1, "55"), score(2, "55"))  # retain 50 <= 55 < entry 60
    assert res.watchlist.pairs == (P(1),)


def test_min_stay_then_removal_and_cooldown() -> None:
    m = mgr(min_stay_scans=3, cooldown_after_removal_seconds=3600)
    step(m, 0, score(1, "70"))
    r1 = step(m, 1, score(1, "40"))  # scans_in 2 < 3 -> kept
    assert P(1) in r1.watchlist.pairs
    assert any(e.kind is EventKind.KEPT_MIN_STAY for e in r1.events)
    r2 = step(m, 2, score(1, "40"))  # scans_in 3 -> leaves
    assert r2.watchlist.pairs == ()
    r3 = step(m, 3, score(1, "90"))  # strong again but on cooldown
    assert r3.watchlist.pairs == ()
    assert any(e.kind is EventKind.COOLDOWN_BLOCKED for e in r3.events)
    r4 = m.update(raw(score(1, "90")), (), NOW + timedelta(hours=2))
    assert r4.watchlist.pairs == (P(1),)  # cooldown over


def test_churn_limits_voluntary_removals_and_additions() -> None:
    m = mgr(min_stay_scans=1, max_churn_per_scan=1)
    step(m, 0, score(1, "70"), score(2, "70"), score(3, "70"))
    res = step(m, 1, score(1, "40"), score(2, "41"), score(3, "42"), score(4, "90"), score(5, "90"))
    assert set(res.watchlist.pairs) == {P(2), P(3), P(4)}  # one out (worst), one in
    assert any(e.kind is EventKind.CHURN_DEFERRED for e in res.events)


@pytest.mark.parametrize(
    "case",
    ["volume", "spread", "trend", "absent", "not_tradable"],
)
def test_dead_coin_removed_at_once_despite_min_stay(case: str) -> None:
    m = mgr(min_stay_scans=10)
    step(m, 0, score(1, "70"))
    rejected = ()
    if case == "volume":
        s = [score(1, "70", volume="1000000000")]  # 20% of 5e9 < 30%
    elif case == "spread":
        s = [score(1, "70", spread="40")]  # 4x of 10 bp
    elif case == "trend":
        s = [score(1, "70", blockers=[Blocker(code=RejectCode.DOWNTREND, detail="x")])]
    elif case == "absent":
        s = []
    else:
        s = []
        rejected = [
            ScanRejection(pair=P(1), stage=Stage.UNIVERSE, code=RejectCode.NOT_TRADABLE, detail="x")
        ]
    res = step(m, 1, *s, rejected=rejected)
    assert res.watchlist.pairs == ()
    assert any(e.kind is EventKind.DEAD and e.pair == P(1) for e in res.events)
    assert m.in_cooldown(P(1), NOW + timedelta(minutes=15))


def test_held_pair_is_monitored_after_leaving_the_watchlist() -> None:
    m = mgr(min_stay_scans=1)
    step(m, 0, score(1, "70"))
    res = step(m, 1, held=(P(1),))  # dead (absent) and removed from the watchlist
    assert res.watchlist.pairs == ()
    assert P(1) in res.monitored  # safety rule: still monitored until closed
    assert not res.watchlist.allows_new_entries(NOW, P(1))  # but no NEW entry


def test_incomplete_scan_changes_nothing_and_blocks_entries() -> None:
    m = mgr()
    step(m, 0, score(1, "70"))
    before = m.state
    res = step(m, 1, complete=False, held=(P(9),))
    assert res.watchlist.entries == ()
    assert not res.watchlist.allows_new_entries(NOW, P(1))
    assert m.state == before
    assert set(res.monitored) == {P(1), P(9)}


def test_state_and_stop_out_cooldown_survive_restart(tmp_path: Path) -> None:
    path = tmp_path / "wl.db"
    with SqliteLifecycleStore(path) as store:
        m = mgr(store, cooldown_after_stop_out_seconds=14400)
        step(m, 0, score(1, "70"), score(2, "70"))
        assert m.record_stop_out("pos-1", P(2), NOW) is not None
        assert m.record_stop_out("pos-1", P(2), NOW) is None  # once per position
    with SqliteLifecycleStore(path) as store:
        m2 = mgr(store)
        assert set(m2.members()) == {P(1), P(2)}
        assert m2.in_cooldown(P(2), NOW + timedelta(hours=3))
        assert not m2.in_cooldown(P(2), NOW + timedelta(hours=5))
        assert m2.record_stop_out("pos-1", P(2), NOW) is None


def test_store_refuses_foreign_database(tmp_path: Path) -> None:
    import sqlite3

    path = tmp_path / "other.db"
    sqlite3.connect(path).executescript("CREATE TABLE x (a); PRAGMA user_version = 7;")
    with pytest.raises(Exception, match="schema version"):
        SqliteLifecycleStore(path)


def test_config_validation() -> None:
    with pytest.raises(ValidationError):
        wcfg(cooldown_after_stop_out_seconds=10, cooldown_after_removal_seconds=3600)
    with pytest.raises(ValidationError):
        wcfg(dead_spread_multiple=1)
    with pytest.raises(ValidationError):
        wcfg(unknown_key=1)
    fees = {"maker_fee_percent": "0.20", "taker_fee_percent": "0.30"}
    body = {k: v for k, v in _RAW.items() if k != "scanner"} | {"fees": fees}
    with pytest.raises(ValidationError, match="requires the \\[scanner\\]"):
        AppConfig.model_validate(body)
