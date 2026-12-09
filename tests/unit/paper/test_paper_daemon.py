"""M7f: paper daemon restart equivalence, observation gate, live-view staleness. Mock data."""

from datetime import timedelta
from decimal import Decimal as D

import pytest
from paper_helpers import BTC, START, STEP, TICKS, boot, make_env
from strategy_helpers import NOW, regime

from aate.config import PaperConfig
from aate.domain import Timeframe
from aate.paper import (
    LiveMarketView,
    ObservationStatus,
    observation_status,
    render_html,
    render_markdown,
)


@pytest.fixture(autouse=True)
def _regime_is_trend_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "aate.orchestration.loop.detect_regime_from_candles",
        lambda *a, **k: regime(at=k["decision_time"]),
    )


def _run(env, ticks):  # noqa: ANN001, ANN202
    return [env.daemon.tick(t) for t in ticks]


def test_restart_in_the_middle_gives_the_same_result_as_an_uninterrupted_run(tmp_path) -> None:
    a = boot(make_env(tmp_path / "a"), START)
    _run(a, TICKS)
    b = boot(make_env(tmp_path / "b"), START)
    _run(b, TICKS[:6])
    boot(b, TICKS[5])  # crash + restart: new objects, same files, same exchange
    _run(b, TICKS[6:])
    assert a.sim.export_state() == b.sim.export_state()
    assert [r.now for r in a.journal.records()] == [r.now for r in b.journal.records()]
    assert any(r.submitted for r in a.journal.records())  # the scenario really traded


def test_sim_state_survives_a_process_restart_via_file(tmp_path) -> None:
    env = boot(make_env(tmp_path), START)
    _run(env, TICKS[:8])
    state = env.sim.export_state()
    fresh = make_env(tmp_path)  # new exchange object: only the saved file can restore it
    fresh.journal = env.journal
    boot(fresh, TICKS[7])
    assert fresh.sim.export_state() == state


def test_observation_gate_is_fixed_by_config_not_by_results() -> None:
    cfg = PaperConfig(
        observation_days=14, min_closed_trades=30, state_dir="x", initial_capital="900000",
        participation_rate="0.1", exit_slippage_bps="10", quantity_tolerance="0",
        max_candle_age_seconds="1800",
    )  # fmt: skip
    t0 = NOW
    assert (
        observation_status(cfg, t0, t0 + timedelta(days=3), 99).status is ObservationStatus.RUNNING
    )
    late = observation_status(cfg, t0, t0 + timedelta(days=15), 29)
    assert late.status is ObservationStatus.INSUFFICIENT_TRADES  # no conclusion, no extension
    assert (
        observation_status(cfg, t0, t0 + timedelta(days=15), 30).status
        is ObservationStatus.COMPLETE
    )


def test_report_is_static_and_makes_no_profit_claim(tmp_path) -> None:
    env = boot(make_env(tmp_path), START)
    _run(env, TICKS[:6])
    cfg = PaperConfig(
        observation_days=14, min_closed_trades=30, state_dir="x", initial_capital="900000",
        participation_rate="0.1", exit_slippage_bps="10", quantity_tolerance="0",
        max_candle_age_seconds="1800",
    )  # fmt: skip
    md = render_markdown(env.journal.records(), observation_status(cfg, START, TICKS[5], 0))
    assert "not a profitability claim" in md and "ticks: 6" in md
    page = render_html("<script>x</script>" + md)
    assert "<script>" not in page and "&lt;script&gt;" in page


def test_live_view_returns_no_candles_when_the_newest_is_stale(tmp_path) -> None:
    env = make_env(tmp_path)
    view = LiveMarketView(env.store, None, window_candles=50, max_candle_age_seconds=D(1800))  # type: ignore[arg-type]
    fresh = view.candles(BTC, Timeframe.M15, NOW + 6 * STEP)
    assert fresh  # data exists and is recent
    assert view.candles(BTC, Timeframe.M15, NOW + 40 * STEP) == ()  # same store, hours later
