"""M8f: stop notice, mode in the start alert, CLI watchdog paging and evaluate exit codes."""

import json
from datetime import UTC, datetime
from decimal import Decimal as D

import pytest
from live_helpers import BTC, START, _app, criteria, paper, pilot
from strategy_helpers import regime
from test_live_daemon import _bundle
from test_live_ops import NOW, _alerts

from aate.execution.positions import Position, PositionState
from aate.live import Mode, cli
from aate.live.ops import Alert, write_heartbeat


@pytest.fixture(autouse=True)
def _regime_is_trend_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "aate.orchestration.loop.detect_regime_from_candles",
        lambda *a, **k: regime(at=k["decision_time"]),
    )


def _open_position(daemon) -> None:  # noqa: ANN001
    daemon._s.positions._put(  # noqa: SLF001
        Position(
            position_id="p1", pair=BTC, entry_client_order_id="b1", created_at=START,
            risk_amount=D(1000), stop_price=D(90), target_price=D(120), state=PositionState.OPEN,
        )
    )  # fmt: skip


def test_start_alert_names_the_mode_and_stop_notice_is_info_when_flat(tmp_path) -> None:
    _, b = _bundle(tmp_path, at=START)
    b.daemon.start(START)
    assert b.daemon.stop_notice(START) == 0
    alerts = _alerts(tmp_path / "live")
    assert "mode=shadow" in alerts[0]["message"]
    assert (alerts[1]["kind"], alerts[1]["severity"]) == ("stopped", "info")


def test_stop_with_an_open_live_position_is_a_critical_unprotected_alert(tmp_path) -> None:
    _, b = _bundle(tmp_path, Mode.LIVE, at=START)
    b.daemon.start(START)
    _open_position(b.daemon)
    assert b.daemon.stop_notice(START) == 1
    last = _alerts(tmp_path / "live")[-1]
    assert (last["kind"], last["severity"]) == ("stopped_with_open_position", "critical")
    assert "NOT protected" in last["message"] and "btc_idr" in last["message"]


def _cli_app(tmp_path):  # noqa: ANN001, ANN202
    return _app(pilot=pilot(str(tmp_path)), paper=paper(), pilot_criteria=criteria())


def test_heartbeat_notify_pages_only_when_the_check_fails(tmp_path, monkeypatch, capsys) -> None:  # noqa: ANN001
    monkeypatch.setattr(cli, "_load", lambda _p: _cli_app(tmp_path))
    paged: list[Alert] = []

    class Sink:
        def send(self, alert: Alert) -> None:
            paged.append(alert)

    monkeypatch.setattr(cli, "build_sinks", lambda _s: [Sink()])
    monkeypatch.setattr(cli, "load_notify_settings", lambda *a, **k: object())
    assert cli.main(["heartbeat", "--config", "x", "--notify"]) == 4  # no heartbeat file
    assert [a.kind for a in paged] == ["watchdog_heartbeat_stale"] and paged[
        0
    ].severity == "critical"
    paged.clear()
    write_heartbeat(tmp_path / "heartbeat.json", {"at": datetime.now(UTC).isoformat()})
    assert cli.main(["heartbeat", "--config", "x", "--notify"]) == 0
    assert paged == []
    capsys.readouterr()


def test_evaluate_command_exit_code_and_missing_criteria(tmp_path, monkeypatch, capsys) -> None:  # noqa: ANN001
    app = _cli_app(tmp_path)
    monkeypatch.setattr(cli, "_load", lambda _p: app)
    (tmp_path / "alerts.jsonl").write_text(
        json.dumps({"at": NOW.isoformat(), "kind": "started", "severity": "info",
                    "message": "mode=live"}) + "\n"
    )  # fmt: skip
    assert cli.main(["evaluate", "--config", "x"]) in (5, 8)  # RUNNING (or ABORT), never 0
    assert "PILOT VERDICT" in capsys.readouterr().out
    monkeypatch.setattr(cli, "_load", lambda _p: app.model_copy(update={"pilot_criteria": None}))
    assert cli.main(["evaluate", "--config", "x"]) == 2


def test_adopt_command_requires_a_reason(tmp_path, monkeypatch, capsys) -> None:  # noqa: ANN001
    monkeypatch.setattr(cli, "_load", lambda _p: _cli_app(tmp_path))
    assert cli.main(["adopt-manual-close", "--config", "x"]) == 2
    assert "--reason" in capsys.readouterr().err
