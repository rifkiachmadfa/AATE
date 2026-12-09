"""M8f: automatic pilot evaluator (files only; no network)."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

from live_helpers import BTC, criteria, pilot
from test_live_ops import _order

from aate.accounting import DayBoundary
from aate.domain.enums import Side
from aate.execution.positions import ExitReason, Position, PositionState
from aate.execution.store import SqliteExecutionStore
from aate.live import PilotStatus, evaluate_pilot

DAY = DayBoundary(420)
START = datetime(2026, 12, 1, 3, 0, tzinfo=UTC)  # 10:00 WIB 2026-12-01
CRIT = criteria()  # min 14d, max 28d, 10 trades, abort 5% of 500k = 25k, 3 auto halts
P = pilot()


def _state(
    tmp: Path, *, days=14, pnl="0", halts=0, trades=10, open_pos=0, extra_alerts=(), report=""
) -> Path:  # noqa: ANN001
    tmp.mkdir(parents=True, exist_ok=True)
    alerts = [
        {"at": START.isoformat(), "kind": "started", "severity": "info", "message": "mode=live ok"}
    ]
    alerts += [
        {"at": START.isoformat(), "kind": "halt", "severity": "critical",
         "message": "HALTED (auto:fee_deviation): x"}
        for _ in range(halts)
    ]  # fmt: skip
    alerts += list(extra_alerts)
    (tmp / "alerts.jsonl").write_text("\n".join(json.dumps(a) for a in alerts) + "\n")
    summ = {
        (START + timedelta(days=i)).date().isoformat(): {
            "realized": pnl if i == 0 else "0", "unrealized": "0",
        }
        for i in range(days)
    }  # fmt: skip
    (tmp / "day_summaries.json").write_text(json.dumps(summ))
    with SqliteExecutionStore(tmp / "execution.db") as store:
        for i in range(trades + open_pos):
            closed = i < trades
            cid = f"b{i}"
            store.save_order(_order(Side.BUY, cid, 100, 1, 0, START))
            store.save_position(
                Position(
                    position_id=f"p{i}", pair=BTC, entry_client_order_id=cid, created_at=START,
                    risk_amount=D(1000), stop_price=D(90), target_price=D(120),
                    initial_stop_price=D(90),
                    state=PositionState.CLOSED if closed else PositionState.OPEN,
                    exit_reason=ExitReason.TARGET if closed else None,
                    closed_at=START if closed else None,
                )
            )  # fmt: skip
    if report:
        (tmp / "reports").mkdir()
        (tmp / "reports" / "daily_2026-12-03.md").write_text(report)
    return tmp


def _ev(state: Path, days: int) -> PilotStatus:
    now = START + timedelta(days=days - 1, hours=2)
    return evaluate_pilot(
        criteria=CRIT, pilot=P, state_dir=state, now=now, day_of=DAY.day_of
    ).status


def test_success_when_every_automatic_criterion_is_met(tmp_path) -> None:
    assert _ev(_state(tmp_path / "s"), 14) is PilotStatus.SUCCESS


def test_running_before_min_days_even_when_trades_are_enough(tmp_path) -> None:
    assert _ev(_state(tmp_path / "s", days=5), 5) is PilotStatus.RUNNING


def test_inconclusive_at_max_days_with_too_few_trades_and_never_extended(tmp_path) -> None:
    state = _state(tmp_path / "s", days=28, trades=3)
    assert _ev(state, 20) is PilotStatus.RUNNING
    assert _ev(state, 28) is PilotStatus.INCONCLUSIVE


def test_abort_on_cumulative_loss_even_before_min_days(tmp_path) -> None:
    assert _ev(_state(tmp_path / "s", days=3, pnl="-25000"), 3) is PilotStatus.ABORT
    assert _ev(_state(tmp_path / "t", days=3, pnl="-24999"), 3) is PilotStatus.RUNNING


def test_abort_on_auto_halts_but_manual_halts_do_not_count(tmp_path) -> None:
    assert _ev(_state(tmp_path / "s", halts=3), 14) is PilotStatus.ABORT
    manual = {"at": START.isoformat(), "kind": "halt", "severity": "critical",
              "message": "HALTED (manual): me"}  # fmt: skip
    assert (
        _ev(_state(tmp_path / "t", halts=2, extra_alerts=[manual] * 5), 14) is PilotStatus.SUCCESS
    )


def test_abort_when_a_withdrawal_permission_was_seen(tmp_path) -> None:
    bad = {"at": START.isoformat(), "kind": "start_refused", "severity": "critical",
           "message": "API key has a withdrawal permission enabled"}  # fmt: skip
    assert _ev(_state(tmp_path / "s", extra_alerts=[bad]), 14) is PilotStatus.ABORT


def test_open_position_or_deviation_day_blocks_success(tmp_path) -> None:
    assert _ev(_state(tmp_path / "s", open_pos=1), 14) is PilotStatus.RUNNING
    state = _state(tmp_path / "t", report="| Exit shortfall | DEVIATION |")
    verdict = evaluate_pilot(
        criteria=CRIT, pilot=P, state_dir=state, now=START + timedelta(days=13, hours=2),
        day_of=DAY.day_of,
    )  # fmt: skip
    assert verdict.status is PilotStatus.REVIEW_REQUIRED and verdict.deviation_days == (
        "2026-12-03",
    )


def test_missing_files_fail_closed_never_success(tmp_path) -> None:
    (tmp_path / "s").mkdir()
    v = evaluate_pilot(
        criteria=CRIT, pilot=P, state_dir=tmp_path / "s", now=START, day_of=DAY.day_of
    )
    assert v.status is PilotStatus.RUNNING and "no live start" in v.reasons[0]
    state = _state(tmp_path / "t")
    (state / "execution.db").unlink()
    assert _ev(state, 14) is PilotStatus.RUNNING or _ev(state, 14) is PilotStatus.REVIEW_REQUIRED
    assert _ev(state, 14) is not PilotStatus.SUCCESS


def test_a_manual_adoption_prevents_success(tmp_path) -> None:
    state = _state(tmp_path / "s")
    (state / "adoptions.jsonl").write_text(json.dumps({"at": START.isoformat()}) + "\n")
    assert _ev(state, 14) is PilotStatus.REVIEW_REQUIRED
