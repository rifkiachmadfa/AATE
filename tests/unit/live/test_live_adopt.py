"""M8f: adopt a manual close (simulated exchange; no network)."""

import json
from datetime import timedelta
from decimal import Decimal as D

import pytest
from live_helpers import BTC, END, RULES, make_env
from test_live_daemon import Reader
from test_live_ops import _order

from aate.domain.enums import Side
from aate.execution.positions import ExitReason, Position, PositionState
from aate.execution.store import SqliteExecutionStore
from aate.live import HaltController, adopt_manual_close
from aate.live.ops import write_heartbeat
from aate.simulation import SimulatedGateway

NOW = END + timedelta(hours=1)


def _setup(tmp_path, *, btc="0", open_order=False, can_withdraw=False):  # noqa: ANN001, ANN202
    env = make_env(tmp_path / "env")
    env.clock.set(NOW)
    sim = SimulatedGateway(
        env.sim._cfg,
        env.clock,
        {"idr": D(1_000_000), "btc": D(btc)},
        {BTC: RULES},  # noqa: SLF001
    )
    if open_order:
        sim.submit_limit(
            pair=BTC, side=Side.BUY, price=D(1000), quantity=D(1), client_order_id="stranger"
        )
    state = tmp_path / "state"
    state.mkdir()
    with SqliteExecutionStore(state / "execution.db") as store:
        store.save_order(_order(Side.BUY, "b1", 100, 1, 0, END))
        store.save_position(
            Position(
                position_id="p1", pair=BTC, entry_client_order_id="b1", created_at=END,
                risk_amount=D(1000), stop_price=D(90), target_price=D(120),
                initial_stop_price=D(90), state=PositionState.OPEN,
            )
        )  # fmt: skip
    return state, Reader(sim, can_withdraw=can_withdraw)


def _adopt(state, reader, *, confirm=True, reason="sold by hand at 100"):  # noqa: ANN001, ANN202
    return adopt_manual_close(
        state_dir=state, reader=reader, pairs=[BTC], rules={BTC.id: RULES}, now=NOW,
        heartbeat_stale_seconds=D(300), quantity_tolerance=D("0.00000001"),
        reason=reason, confirm=confirm,
    )  # fmt: skip


def _positions(state):  # noqa: ANN001, ANN202
    with SqliteExecutionStore(state / "execution.db") as store:
        return store.load_positions()


def test_confirmed_adoption_closes_audits_backs_up_and_halts(tmp_path) -> None:
    state, reader = _setup(tmp_path)
    res = _adopt(state, reader)
    assert res.ok and res.applied and res.adopted == ("p1",)
    (p,) = _positions(state)
    assert p.state is PositionState.CLOSED and p.exit_reason is ExitReason.MANUAL
    assert p.stop_price == D(90) and p.initial_stop_price == D(90)  # stop never touched
    assert (state / "adopt_backups").glob("execution_*.db").__next__().exists()
    audit = json.loads((state / "adoptions.jsonl").read_text())
    assert audit["pnl_in_ledger"] is False and "sold by hand" in audit["reason"]
    assert HaltController(state).status().source == "manual:adopt"  # no entries until `resume`
    assert "manual_close_adopted" in (state / "alerts.jsonl").read_text()


def test_dry_run_changes_nothing(tmp_path) -> None:
    state, reader = _setup(tmp_path)
    res = _adopt(state, reader, confirm=False)
    assert res.ok and not res.applied and res.adopted == ("p1",)
    assert _positions(state)[0].state is PositionState.OPEN
    assert not (state / "adoptions.jsonl").exists() and not HaltController(state).status().halted


@pytest.mark.parametrize("case", ["alive", "holds_btc", "open_order", "withdraw", "no_reason"])
def test_refuses_and_changes_nothing_when_a_precondition_fails(tmp_path, case) -> None:  # noqa: ANN001
    state, reader = _setup(
        tmp_path,
        btc="0.5" if case == "holds_btc" else "0",
        open_order=case == "open_order",
        can_withdraw=case == "withdraw",
    )
    if case == "alive":
        write_heartbeat(state / "heartbeat.json", {"at": NOW.isoformat()})
    res = _adopt(state, reader, reason=" " if case == "no_reason" else "x")
    assert not res.ok and not res.applied
    assert _positions(state)[0].state is PositionState.OPEN
    assert not (state / "adoptions.jsonl").exists() and not HaltController(state).status().halted


def test_nothing_to_adopt_is_an_issue(tmp_path) -> None:
    state, reader = _setup(tmp_path)
    assert _adopt(state, reader).ok
    res = _adopt(state, reader)  # already closed
    assert not res.ok and "no open or pending" in res.issues[0]
