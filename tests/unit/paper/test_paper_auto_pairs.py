"""M9f: dynamic pair set in loop + paper (`--pairs auto`). Fake data, scanner stubbed."""

import sys
import tomllib
from decimal import Decimal
from pathlib import Path

import pytest

_UNIT = Path(__file__).parents[1]
sys.path.insert(0, str(_UNIT / "live"))
sys.path.insert(0, str(_UNIT / "scanner"))
from live_helpers import FakePublic, paper  # noqa: E402
from paper_helpers import BTC, START, TICKS, make_env  # noqa: E402
from scanner_helpers import scanner_cfg  # noqa: E402
from strategy_helpers import regime  # noqa: E402
from test_backtest_engine import _app, _registry  # noqa: E402

from aate.config import UniverseConfig, WatchlistConfig  # noqa: E402
from aate.domain.errors import ConfigError  # noqa: E402
from aate.execution import PositionState  # noqa: E402
from aate.paper import assemble_paper  # noqa: E402
from aate.paper.cli import _is_auto, _pairs  # noqa: E402
from aate.scanner.models import PairScore, Watchlist  # noqa: E402

_RAW = tomllib.loads(
    (Path(__file__).resolve().parents[3] / "config" / "aate.example.toml").read_text(),
    parse_float=Decimal,
)


@pytest.fixture(autouse=True)
def _regime_is_trend_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "aate.orchestration.loop.detect_regime_from_candles",
        lambda *a, **k: regime(at=k["decision_time"]),
    )
    monkeypatch.setattr("aate.paper.runner.CandleService.sync_many", lambda *a, **k: ())


class Scan:
    """Replaces ScannerService.scan: BTC is on the watchlist while ``listed`` is True."""

    def __init__(self, env) -> None:  # noqa: ANN001
        self.env, self.listed = env, True

    def __call__(self) -> Watchlist:
        scores = ()
        if self.listed:
            scores = (
                PairScore(
                    pair=BTC, stage="full", total="80", components=(), last="1000",
                    spread_bps="5", volume_quote_24h="5000000000", ret_24h_pct="1",
                ),
            )  # fmt: skip
        return Watchlist(
            created_at=self.env.clock.utcnow(), complete=True, config_hash="h",
            estimated_requests=1, max_age_seconds=1800, scores=scores,
        )  # fmt: skip


def _auto(tmp_path, monkeypatch, **over):  # noqa: ANN001, ANN202
    env = make_env(tmp_path / "env")
    env.clock.set(START)
    cfg = paper().model_copy(update={"state_dir": str(tmp_path / "paper")})
    base = _app(paper=cfg)
    app = base.model_copy(
        update={
            "universe": base.universe or UniverseConfig.model_validate(_RAW["universe"]),
            "scanner": scanner_cfg(),
            "watchlist": WatchlistConfig.model_validate(_RAW["watchlist"]),
            **over,
        }
    )
    scan = Scan(env)
    monkeypatch.setattr("aate.paper.runner.ScannerService.scan", lambda _self: scan())
    bundle = assemble_paper(
        app=app, public=FakePublic(env), store=env.store, wall_clock=env.clock,
        pair_ids=(), auto_pairs=True, research_candidates=False, registry=_registry(),
    )  # fmt: skip
    return env, app, bundle, scan


def _tick(env, bundle, t):  # noqa: ANN001, ANN202
    env.clock.set(t)
    return bundle.daemon.tick(t)


def test_auto_enters_watchlist_pair_and_still_manages_it_after_it_leaves(
    tmp_path, monkeypatch
) -> None:  # noqa: ANN001
    env, _, bundle, scan = _auto(tmp_path, monkeypatch)
    bundle.daemon.start(bundle.clock.utcnow())
    submitted_at = None
    for t in TICKS:
        rec = _tick(env, bundle, t)
        if rec.submitted:
            submitted_at = t
            break
    assert submitted_at is not None, "a watchlist pair must be able to get an entry"
    assert rec.monitored and BTC in rec.monitored
    # BTC drops off the watchlist (absent from the scan => dead coin) while the position is open
    scan.listed = False
    later = [t for t in TICKS if t > submitted_at]
    saw_open = False
    for t in later:
        # monitored is decided at the START of a tick, so judge it by the state BEFORE the tick
        held_before = any(
            p.state is not PositionState.CLOSED for p in bundle.daemon._s.positions.positions()
        )
        rec = _tick(env, bundle, t)
        if held_before:
            saw_open = True
            assert BTC in rec.monitored  # SAFETY: a held pair stays monitored off the watchlist
        elif saw_open:
            assert BTC not in rec.monitored  # released once nothing is held
        assert not rec.submitted  # no NEW entry for a pair that left the watchlist
    assert saw_open, "scenario must keep the position open after the pair left the watchlist"
    assert bundle.feed is not None and BTC not in bundle.feed.manager.members()


def test_no_scan_result_means_no_entries(tmp_path, monkeypatch) -> None:  # noqa: ANN001
    env, _, bundle, scan = _auto(tmp_path, monkeypatch)
    scan.listed = False
    bundle.daemon.start(bundle.clock.utcnow())
    for t in TICKS:
        assert not _tick(env, bundle, t).submitted


def test_meta_locks_config_hash_not_the_pair_list(tmp_path, monkeypatch) -> None:  # noqa: ANN001
    env, app, first, _ = _auto(tmp_path, monkeypatch)
    meta = (Path(app.paper.state_dir) / "paper_meta.json").read_text()
    assert '"pairs": "auto"' in meta and "scanner_config_hash" in meta
    again = assemble_paper(
        app=app, public=FakePublic(env), store=env.store, wall_clock=env.clock,
        pair_ids=(), auto_pairs=True, registry=_registry(),
    )  # fmt: skip
    assert again.started_at == first.started_at
    changed = app.model_copy(update={"scanner": scanner_cfg(entry_score_threshold=65)})
    with pytest.raises(ConfigError, match="mid-run"):
        assemble_paper(
            app=changed, public=FakePublic(env), store=env.store, wall_clock=env.clock,
            pair_ids=(), auto_pairs=True, registry=_registry(),
        )  # fmt: skip
    with pytest.raises(ConfigError, match="mid-run"):  # fixed pairs vs an auto observation
        assemble_paper(
            app=app, public=FakePublic(env), store=env.store, wall_clock=env.clock,
            pair_ids=(BTC.id,), registry=_registry(),
        )  # fmt: skip


def test_auto_refuses_explicit_pairs_and_missing_sections(tmp_path, monkeypatch) -> None:  # noqa: ANN001
    env, app, _, _ = _auto(tmp_path, monkeypatch)
    with pytest.raises(ConfigError, match="cannot be combined"):
        assemble_paper(
            app=app, public=FakePublic(env), store=env.store, wall_clock=env.clock,
            pair_ids=(BTC.id,), auto_pairs=True, registry=_registry(),
        )  # fmt: skip
    bare = app.model_copy(update={"watchlist": None})
    with pytest.raises(ConfigError, match=r"\[watchlist\]"):
        assemble_paper(
            app=bare, public=FakePublic(env), store=env.store, wall_clock=env.clock,
            pair_ids=(), auto_pairs=True, registry=_registry(),
        )  # fmt: skip


def test_cli_pairs_auto_parsing() -> None:
    assert (
        _is_auto("auto") and _is_auto(" AUTO ") and not _is_auto("btc_idr") and not _is_auto(None)
    )
    assert _pairs(None, "auto") == ()  # type: ignore[arg-type]
