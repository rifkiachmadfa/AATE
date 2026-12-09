"""M8d: heartbeat, alerts, daily report and live-vs-paper comparison (fakes only, no network)."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest
from live_helpers import BTC, START, _app, paper, pilot
from strategy_helpers import regime
from test_live_daemon import Reader, _bundle  # noqa: F401  (Reader re-exported for symmetry)

from aate.accounting import DayBoundary
from aate.config import PilotConfig
from aate.domain.enums import Side
from aate.domain.orders import Fill
from aate.execution.orders import ManagedOrder, OrderState
from aate.execution.positions import ExitReason, Position, PositionState
from aate.live import (
    Alert,
    HaltController,
    LiveStartRefused,
    OpsMonitor,
    TickHealth,
    build_daily_report,
    check_heartbeat,
)
from aate.live.ops import write_heartbeat
from aate.orchestration import Outcome, PairJournal, TickRecord
from aate.regime import Regime

NOW = datetime(2026, 12, 9, 3, 0, tzinfo=UTC)  # 10:00 WIB on 2026-12-09
YESTERDAY = NOW - timedelta(days=1)
OK = TickHealth(False, False, True, False)
DAY = DayBoundary(420)


@pytest.fixture(autouse=True)
def _regime_is_trend_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "aate.orchestration.loop.detect_regime_from_candles",
        lambda *a, **k: regime(at=k["decision_time"]),
    )


def _record(at, *, clean=True, regime_=Regime.RANGE, outcome=Outcome.WAIT, blocked=None):  # noqa: ANN001, ANN202
    return TickRecord(
        now=at, reconciliation_clean=clean, entries_blocked=blocked,
        pairs=(PairJournal(pair=BTC, outcome=outcome, regime=regime_),),
    )  # fmt: skip


def _ops(tmp_path, records=(), paper_records=None, sinks=()):  # noqa: ANN001, ANN202
    app = _app(pilot=pilot(str(tmp_path)), paper=paper())
    ops = OpsMonitor(
        state_dir=tmp_path, mode="shadow", pilot=app.pilot, fees=app.fees, paper=app.paper,
        day=DAY, records_fn=lambda: list(records),
        paper_records_fn=None if paper_records is None else (lambda: list(paper_records)),
        extra_sinks=sinks,
    )  # fmt: skip
    return ops, HaltController(tmp_path)


def _tick(ops, halt, at=NOW, *, record=None, health=OK, orders=(), positions=()):  # noqa: ANN001, ANN202
    ops.on_tick(
        at, record=record or _record(at), health=health, halt=halt.status(), context=None,
        orders=orders, positions=positions,
    )  # fmt: skip


def _alerts(tmp_path):  # noqa: ANN001, ANN202
    path = tmp_path / "alerts.jsonl"
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def _order(side, cid, price, qty, fee, at, fee_cur="idr"):  # noqa: ANN001, ANN202
    f = Fill(
        fill_id=f"f-{cid}", order_id=f"x-{cid}", pair=BTC, side=side, price=D(price),
        quantity=D(qty), fee=D(fee), fee_currency=fee_cur, timestamp=at,
    )  # fmt: skip
    return ManagedOrder(
        client_order_id=cid, authorization_id="a1", pair=BTC, side=side, price=D(price),
        quantity=D(qty), state=OrderState.FILLED, exchange_order_id=f"x-{cid}", fills=(f,),
        created_at=at, updated_at=at,
    )  # fmt: skip


def _closed_stop_position(at, exit_cid="e1"):  # noqa: ANN001, ANN202
    return Position(
        position_id="p1", pair=BTC, entry_client_order_id="b1", created_at=at, risk_amount=D(1000),
        stop_price=D(100), target_price=D(200), initial_stop_price=D(100),
        state=PositionState.CLOSED, exit_reason=ExitReason.STOP, exit_client_order_ids=(exit_cid,),
        closed_at=at,
    )  # fmt: skip


# ------------------------------------------------------------------ heartbeat


def test_heartbeat_is_ok_when_fresh_even_if_the_bot_is_halted(tmp_path) -> None:
    path = tmp_path / "heartbeat.json"
    write_heartbeat(path, {"at": NOW.isoformat(), "halted": True})
    chk = check_heartbeat(path, NOW + timedelta(seconds=30), D(300))
    assert chk.ok and chk.halted is True  # a halted bot that beats is alive


@pytest.mark.parametrize("case", ["missing", "garbage", "naive", "stale", "future"])
def test_heartbeat_check_fails_closed(tmp_path, case) -> None:  # noqa: ANN001
    path = tmp_path / "heartbeat.json"
    if case == "garbage":
        path.write_text("{not json")
    elif case == "naive":
        write_heartbeat(path, {"at": "2026-12-09T03:00:00"})
    elif case == "stale":
        write_heartbeat(path, {"at": (NOW - timedelta(seconds=301)).isoformat()})
    elif case == "future":
        write_heartbeat(path, {"at": (NOW + timedelta(hours=1)).isoformat()})
    assert check_heartbeat(path, NOW, D(300)).ok is False


def test_beat_writes_state_and_alerts_once_for_a_manual_halt_and_its_resume(tmp_path) -> None:
    ops, halt = _ops(tmp_path)
    ops.beat(NOW, halt.status())
    body = json.loads((tmp_path / "heartbeat.json").read_text())
    assert body["halted"] is False and body["mode"] == "shadow" and body["ops_errors"] == 0

    halt.halt("operator pulled the plug", "manual", NOW)
    ops.beat(NOW + timedelta(seconds=60), halt.status())
    ops.beat(NOW + timedelta(seconds=120), halt.status())  # same halt: no second alert
    halt.resume()
    ops.beat(NOW + timedelta(seconds=180), halt.status())
    kinds = [(a["kind"], a["severity"]) for a in _alerts(tmp_path)]
    assert kinds == [("halt", "critical"), ("halt_cleared", "info")]


def test_a_halt_that_survived_a_restart_is_alerted_on_the_first_beat(tmp_path) -> None:
    HaltController(tmp_path).halt("auto earlier", "auto:api_errors", NOW)
    ops, halt = _ops(tmp_path)
    ops.beat(NOW, halt.status())
    assert [a["kind"] for a in _alerts(tmp_path)] == ["halt"]


# ------------------------------------------------------------------ anomalies


def test_anomaly_alerts_on_the_rising_edge_only_and_reports_the_clear(tmp_path) -> None:
    ops, halt = _ops(tmp_path)
    unclean = TickHealth(False, False, False, False)
    _tick(ops, halt, NOW, health=unclean)
    _tick(ops, halt, NOW + timedelta(minutes=15), health=unclean)  # still unclean: silent
    _tick(ops, halt, NOW + timedelta(minutes=30), health=OK)
    kinds = [a["kind"] for a in _alerts(tmp_path)]
    assert kinds == ["anomaly:reconciliation_unclean", "anomaly_cleared:reconciliation_unclean"]


def test_abnormal_regime_and_stale_data_raise_warnings(tmp_path) -> None:
    ops, halt = _ops(tmp_path)
    _tick(
        ops, halt, record=_record(NOW, regime_=Regime.ABNORMAL),
        health=TickHealth(True, False, True, True),
    )  # fmt: skip
    kinds = {a["kind"] for a in _alerts(tmp_path)}
    assert {"anomaly:abnormal_regime", "anomaly:all_pairs_stale", "anomaly:refresh_failed"} <= kinds
    assert all(a["severity"] == "warning" for a in _alerts(tmp_path))


def test_a_broken_sink_is_counted_and_never_raises(tmp_path) -> None:
    class Broken:
        def send(self, alert: Alert) -> None:
            raise OSError("webhook down")

    ops, halt = _ops(tmp_path, sinks=(Broken(),))
    _tick(ops, halt, health=TickHealth(False, False, False, False))  # must not raise
    assert ops.errors >= 1
    assert _alerts(tmp_path), "the file sink still got the alert"
    assert json.loads((tmp_path / "heartbeat.json").read_text())["ops_errors"] >= 1


def test_a_failing_journal_is_swallowed_and_the_heartbeat_still_beats(tmp_path) -> None:
    app = _app(pilot=pilot(str(tmp_path)), paper=paper())

    def boom():  # noqa: ANN202
        raise RuntimeError("journal locked")

    ops = OpsMonitor(
        state_dir=tmp_path, mode="live", pilot=app.pilot, fees=app.fees, paper=app.paper,
        day=DAY, records_fn=boom,
    )  # fmt: skip
    _tick(ops, HaltController(tmp_path))
    assert ops.errors == 1 and (tmp_path / "heartbeat.json").exists()


# ------------------------------------------------------------------ daily report


def test_report_is_written_once_for_a_finished_day_and_never_for_today(tmp_path) -> None:
    records = [_record(YESTERDAY), _record(YESTERDAY + timedelta(minutes=15)), _record(NOW)]
    ops, halt = _ops(tmp_path, records)
    _tick(ops, halt)
    report = tmp_path / "reports" / "daily_2026-12-08.md"
    assert report.exists() and not (tmp_path / "reports" / "daily_2026-12-09.md").exists()
    assert "ticks: 2" in report.read_text()
    assert [a["kind"] for a in _alerts(tmp_path)].count("daily_report") == 1

    report.write_text("SENTINEL")  # a restarted bot must not rewrite an existing report
    ops2, halt2 = _ops(tmp_path, records)
    _tick(ops2, halt2)
    assert report.read_text() == "SENTINEL"


def test_report_flags_fee_and_exit_slippage_deviations_against_paper_assumptions() -> None:
    app = _app(pilot=pilot(), paper=paper())
    at = YESTERDAY
    orders = [
        _order(Side.BUY, "b1", "100", "10", "50", at),  # fee 5% of notional
        _order(Side.SELL, "e1", "90", "10", "1", at),  # stopped at 100, sold at 90 = 1000 bps
    ]
    text = build_daily_report(
        day=DAY.day_of(at), mode="live", ticks=[_record(at)], summary=None, orders=orders,
        positions=[_closed_stop_position(at)], alerts=[], day_of=DAY.day_of, fees=app.fees,
        paper=app.paper, pilot=app.pilot, paper_ticks=None,
    )  # fmt: skip
    assert text.count("DEVIATION") == 2
    assert "paper journal not found" in text and "not a profitability claim" in text
    assert "closed trades: 1" in text


def test_report_marks_costs_ok_when_live_matches_paper_and_uses_paper_rates() -> None:
    app = _app(pilot=pilot(), paper=paper())
    at = YESTERDAY
    taker = app.fees.taker_fee_percent
    orders = [_order(Side.BUY, "b1", "100", "10", str(D(1000) * taker / D(100)), at)]
    paper_ticks = [_record(at, outcome=Outcome.SUBMITTED), _record(at, outcome=Outcome.WAIT)]
    paper_ticks[0] = paper_ticks[0].model_copy(update={"submitted": ("a1",)})
    text = build_daily_report(
        day=DAY.day_of(at), mode="shadow", ticks=[_record(at)], summary={"equity": "900000"},
        orders=orders, positions=[], alerts=[], day_of=DAY.day_of, fees=app.fees,
        paper=app.paper, pilot=app.pilot, paper_ticks=paper_ticks,
    )  # fmt: skip
    assert "DEVIATION" not in text and "paper, same day" in text
    assert "equity: 900000" in text
    assert "| 50.00 |" in text  # paper submitted 1 entry in 2 ticks = 50 per 100 ticks


# ------------------------------------------------------------------ daemon wiring


def test_start_and_tick_write_heartbeat_and_alerts(tmp_path) -> None:
    env, b = _bundle(tmp_path, at=START)
    assert b.daemon.start(START) == []
    b.daemon.tick(START)
    body = json.loads((tmp_path / "live" / "heartbeat.json").read_text())
    assert body["mode"] == "shadow" and body["halted"] is False and body["ticks"] == 1
    assert body["last_tick"] is not None
    assert [a["kind"] for a in _alerts(tmp_path / "live")] == ["started"]


def test_refused_start_is_alerted_before_it_raises(tmp_path) -> None:
    env, b = _bundle(tmp_path)
    env.sim.submit_limit(
        pair=BTC, side=Side.BUY, price=D(1000), quantity=D(1), client_order_id="stranger"
    )
    with pytest.raises(LiveStartRefused):
        b.daemon.start(START)
    alerts = _alerts(tmp_path / "live")
    assert [(a["kind"], a["severity"]) for a in alerts] == [("start_refused", "critical")]


def test_auto_halt_during_a_tick_raises_one_critical_alert(tmp_path) -> None:
    env, b = _bundle(tmp_path, at=START, max_unclean_ticks=1)
    b.daemon.start(START)
    b.halt.halt("operator", "manual", START)
    b.daemon.tick(START)
    b.daemon.tick(START + timedelta(minutes=15))
    kinds = [a["kind"] for a in _alerts(tmp_path / "live")]
    assert kinds.count("halt") == 1


def test_an_ops_failure_never_stops_the_trading_tick(tmp_path, monkeypatch) -> None:  # noqa: ANN001
    env, b = _bundle(tmp_path, at=START)
    b.daemon.start(START)

    def boom(*a, **k):  # noqa: ANN002, ANN003, ANN202
        raise RuntimeError("disk full")

    monkeypatch.setattr(OpsMonitor, "on_tick", boom)
    record = b.daemon.tick(START)
    assert isinstance(record, TickRecord)


def test_run_loop_beats_every_iteration_and_caps_its_sleep(tmp_path) -> None:
    env, b = _bundle(
        tmp_path, at=START, heartbeat_interval_seconds="5", heartbeat_stale_seconds="10"
    )
    b.daemon.start(START)
    sleeps: list[float] = []
    state = {"n": 0}

    def should_stop() -> bool:
        state["n"] += 1
        return state["n"] > 3

    b.daemon.run(now_fn=lambda: START, sleep=sleeps.append, should_stop=should_stop)
    assert (tmp_path / "live" / "heartbeat.json").exists()
    assert sleeps and max(sleeps) <= 5.0


# ------------------------------------------------------------------ config + CLI


def test_stale_threshold_must_exceed_the_interval() -> None:
    with pytest.raises(ValueError, match="heartbeat_stale_seconds"):
        pilot(heartbeat_interval_seconds="60", heartbeat_stale_seconds="60")
    assert isinstance(pilot(), PilotConfig)


def test_cli_heartbeat_exit_codes(tmp_path, capsys) -> None:  # noqa: ANN001
    from pathlib import Path

    from aate.live.cli import main

    src = Path(__file__).parents[3] / "config" / "aate.example.toml"
    state = tmp_path / "state"
    cfg = tmp_path / "cfg.toml"
    text = src.read_text().replace('"CHANGE_ME"', '"0.3"')  # fee placeholders are never defaults
    cfg.write_text(text.replace('state_dir = "data/live"', f'state_dir = "{state.as_posix()}"'))
    assert main(["heartbeat", "--config", str(cfg)]) == 4  # nothing beating yet
    write_heartbeat(
        state / "heartbeat.json", {"at": datetime.now(UTC).isoformat(), "halted": False}
    )
    assert main(["heartbeat", "--config", str(cfg)]) == 0
    assert "OK" in capsys.readouterr().out


# ------------------------------------------------------------------ M8e: declared pilot criteria


def _example_cfg(tmp_path, *, drop_pilot=False, edit=None):  # noqa: ANN001, ANN202
    from pathlib import Path

    text = (Path(__file__).parents[3] / "config" / "aate.example.toml").read_text()
    text = text.replace('"CHANGE_ME"', '"0.3"').replace("data/live", (tmp_path / "state").as_posix())
    if drop_pilot:
        head, rest = text.split("[pilot]\n", 1)
        text = head + "\n# M8e pilot success" + rest.split("\n# M8e pilot success", 1)[1]
    if edit:
        text = edit(text)
    path = tmp_path / "cfg.toml"
    path.write_text(text)
    return path


def test_example_config_declares_criteria_and_they_bind_to_the_arming_phrase(tmp_path) -> None:
    from aate.config import load_config
    from aate.live import arming_phrase

    app = load_config(_example_cfg(tmp_path))
    assert app.pilot_criteria is not None and app.pilot_criteria.max_days >= 14
    edited = load_config(
        _example_cfg(
            tmp_path,
            edit=lambda t: t.replace("abort_max_auto_halts = 3", "abort_max_auto_halts = 9"),
        )
    )
    assert arming_phrase(app) != arming_phrase(edited)  # editing criteria disarms live orders


def test_criteria_window_must_be_ordered_and_need_a_pilot_section(tmp_path) -> None:
    from live_helpers import criteria

    from aate.config import load_config
    from aate.domain.errors import ConfigError

    with pytest.raises(ValueError, match="max_days"):
        criteria(min_days=20, max_days=10)
    with pytest.raises(ConfigError, match=r"requires the \[pilot\] section"):
        load_config(_example_cfg(tmp_path, drop_pilot=True))


def test_live_mode_refuses_without_declared_criteria_but_shadow_does_not(tmp_path) -> None:
    from live_helpers import FakePublic, make_env

    from aate.domain.errors import ConfigError
    from aate.live import Mode, assemble_live

    env = make_env(tmp_path / "e")
    env.clock.set(START)
    app = _app(pilot=pilot(str(tmp_path / "l")), paper=paper())
    app = app.model_copy(
        update={
            "execution": app.execution.model_copy(update={"live_orders_enabled": True}),
            "pilot_criteria": None,  # do not depend on what the local config/aate.toml declares
        }
    )
    kw = dict(public=FakePublic(env), reader=env.sim, store=env.store, wall_clock=env.clock)
    with pytest.raises(ConfigError, match="pilot_criteria"):
        assemble_live(app=app, mode=Mode.LIVE, trade=env.sim, **kw)
    assert assemble_live(app=app, mode=Mode.SHADOW, trade=None, **kw).mode is Mode.SHADOW
