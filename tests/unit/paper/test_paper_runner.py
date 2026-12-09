"""M7h: paper runner assembly + CLI report. Mock data only (no network, no API key)."""

import sys
from argparse import Namespace
from pathlib import Path

import pytest

_UNIT = Path(__file__).parents[1]
sys.path.insert(0, str(_UNIT / "live"))
from live_helpers import FakePublic, paper  # noqa: E402
from paper_helpers import BTC, START, TICKS, make_env  # noqa: E402
from strategy_helpers import regime  # noqa: E402
from test_backtest_engine import _app, _registry  # noqa: E402

from aate.domain import Timeframe  # noqa: E402
from aate.domain.errors import ConfigError  # noqa: E402
from aate.paper import assemble_paper, floor_15m  # noqa: E402
from aate.paper.cli import _report  # noqa: E402


@pytest.fixture(autouse=True)
def _regime_is_trend_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "aate.orchestration.loop.detect_regime_from_candles",
        lambda *a, **k: regime(at=k["decision_time"]),
    )


def _make(tmp_path, *, status="validated", research=False, pairs=(BTC.id,), public=None):  # noqa: ANN001, ANN202
    env = make_env(tmp_path / "env")
    env.clock.set(START)
    cfg = paper().model_copy(update={"state_dir": str(tmp_path / "paper")})
    app = _app(paper=cfg)
    bundle = assemble_paper(
        app=app, public=public or FakePublic(env), store=env.store, wall_clock=env.clock,
        pair_ids=pairs, research_candidates=research, registry=_registry(status),
    )  # fmt: skip
    return env, app, bundle


def _drive(env, bundle) -> None:  # noqa: ANN001
    bundle.daemon.start(bundle.clock.utcnow())
    for t in TICKS:
        env.clock.set(t)
        bundle.daemon.tick(t)


def test_floor_15m_is_a_boundary_at_or_before_now() -> None:
    assert floor_15m(START) <= START and floor_15m(START).minute % 15 == 0


def test_the_candle_service_is_wired_as_the_daemon_refresh(tmp_path, monkeypatch) -> None:  # noqa: ANN001
    calls: list[tuple[tuple[str, ...], tuple[Timeframe, ...]]] = []

    def spy(self, pairs, timeframes):  # noqa: ANN001, ANN202
        calls.append((tuple(p.id for p in pairs), tuple(timeframes)))
        return ()

    monkeypatch.setattr("aate.paper.runner.CandleService.sync_many", spy)
    env, _, bundle = _make(tmp_path)
    bundle.daemon.start(bundle.clock.utcnow())
    env.clock.set(TICKS[0])
    bundle.daemon.tick(TICKS[0])
    assert calls == [((BTC.id,), (Timeframe.M15, Timeframe.H1, Timeframe.H4))]


def test_a_failing_sync_does_not_stop_the_tick(tmp_path, monkeypatch) -> None:  # noqa: ANN001
    def boom(self, pairs, timeframes):  # noqa: ANN001, ANN202
        raise RuntimeError("exchange down")

    monkeypatch.setattr("aate.paper.runner.CandleService.sync_many", boom)
    env, _, bundle = _make(tmp_path)
    bundle.daemon.start(bundle.clock.utcnow())
    env.clock.set(TICKS[0])
    assert bundle.daemon.tick(TICKS[0]).now == TICKS[0]  # decided on stored data, no crash


def test_validated_strategy_trades_in_paper_on_the_scenario(tmp_path) -> None:  # noqa: ANN001
    env, _, bundle = _make(tmp_path)
    _drive(env, bundle)
    assert sum(len(r.submitted) for r in bundle.journal.records()) > 0


def test_candidate_only_waits_unless_research_is_explicit(tmp_path) -> None:  # noqa: ANN001
    env, _, plain = _make(tmp_path / "a", status="candidate")
    _drive(env, plain)
    assert sum(len(r.submitted) for r in plain.journal.records()) == 0  # fail-closed default
    env2, _, research = _make(tmp_path / "b", status="candidate", research=True)
    _drive(env2, research)
    assert sum(len(r.submitted) for r in research.journal.records()) > 0


def test_a_restart_cannot_change_pairs_or_research_flag_mid_observation(tmp_path) -> None:  # noqa: ANN001
    env, app, first = _make(tmp_path, research=True)
    again = assemble_paper(
        app=app, public=FakePublic(env), store=env.store, wall_clock=env.clock,
        pair_ids=(BTC.id,), research_candidates=True, registry=_registry("candidate"),
    )  # fmt: skip
    assert again.started_at == first.started_at
    with pytest.raises(ConfigError, match="mid-run"):
        assemble_paper(
            app=app, public=FakePublic(env), store=env.store, wall_clock=env.clock,
            pair_ids=(BTC.id,), research_candidates=False, registry=_registry("candidate"),
        )  # fmt: skip


def test_unknown_or_untradable_pair_is_refused(tmp_path) -> None:  # noqa: ANN001
    with pytest.raises(ConfigError, match="not tradable"):
        _make(tmp_path, pairs=("nope_idr",))
    env = make_env(tmp_path / "x")
    env.clock.set(START)
    app = _app(paper=paper().model_copy(update={"state_dir": str(tmp_path / "p2")}))
    with pytest.raises(ConfigError, match="not tradable"):
        assemble_paper(
            app=app, public=FakePublic(env, enabled=False), store=env.store,
            wall_clock=env.clock, pair_ids=(BTC.id,), registry=_registry(),
        )  # fmt: skip


def test_report_states_status_and_research_mode(tmp_path, capsys) -> None:  # noqa: ANN001
    env, app, bundle = _make(tmp_path, status="candidate", research=True)
    _drive(env, bundle)
    bundle.journal.close()
    assert _report(app, Namespace(html=str(tmp_path / "r.html"))) == 0
    out = capsys.readouterr().out
    assert "Paper trading report" in out and "research mode" in out
    assert "not a profitability claim" in out.lower() or "not validation" in out.lower()
    assert (tmp_path / "r.html").exists()


def test_report_without_a_run_fails_closed(tmp_path) -> None:  # noqa: ANN001
    app = _app(paper=paper().model_copy(update={"state_dir": str(tmp_path / "none")}))
    with pytest.raises(ConfigError, match="no paper run"):
        _report(app, Namespace(html=None))


def test_on_record_hook_sees_every_tick_and_cannot_break_the_journal(tmp_path) -> None:  # noqa: ANN001
    seen: list[object] = []

    def hook(record) -> None:  # noqa: ANN001
        seen.append(record)
        raise RuntimeError("display bug")

    env = make_env(tmp_path / "env")
    env.clock.set(START)
    app = _app(paper=paper().model_copy(update={"state_dir": str(tmp_path / "paper")}))
    bundle = assemble_paper(
        app=app, public=FakePublic(env), store=env.store, wall_clock=env.clock,
        pair_ids=(BTC.id,), registry=_registry(), on_record=hook,
    )  # fmt: skip
    _drive(env, bundle)
    assert len(seen) == len(TICKS) == len(bundle.journal.records())
