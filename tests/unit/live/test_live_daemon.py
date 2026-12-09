"""M8a: live runner start-up reconciliation, halt behaviour, shadow mode end to end (fakes only)."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from live_helpers import (
    BTC,
    END,
    RULES,
    START,
    STEP,
    TICKS,
    FakePublic,
    _app,
    _registry,
    criteria,
    make_env,
    paper,
    pilot,
)
from strategy_helpers import regime

from aate.domain.enums import Side
from aate.execution.orders import ManagedOrder, OrderState
from aate.live import (
    HaltController,
    HaltMonitor,
    LiveDaemon,
    LiveStartRefused,
    Mode,
    assemble_live,
)
from aate.orchestration import TickRecord
from aate.simulation import SimulatedGateway


@pytest.fixture(autouse=True)
def _regime_is_trend_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "aate.orchestration.loop.detect_regime_from_candles",
        lambda *a, **k: regime(at=k["decision_time"]),
    )


class Reader:
    """Read-only view of the simulated exchange with an overridable account."""

    def __init__(self, sim: SimulatedGateway, **account_over) -> None:  # noqa: ANN003
        self._sim, self._over = sim, account_over

    def get_account(self):  # noqa: ANN201
        return self._sim.get_account().model_copy(update=self._over)

    def __getattr__(self, name):  # noqa: ANN001, ANN204
        return getattr(self._sim, name)


def _bundle(tmp_path, mode=Mode.SHADOW, *, reader=None, balances=None, at=END, **pilot_over):  # noqa: ANN001, ANN202
    env = make_env(tmp_path / "env")
    env.clock.set(at)
    if balances is not None:
        env.sim = SimulatedGateway(env.sim._cfg, env.clock, balances, {BTC: RULES})  # noqa: SLF001
    app = _app(
        pilot=pilot(str(tmp_path / "live"), **pilot_over), paper=paper(), pilot_criteria=criteria()
    )
    app = app.model_copy(
        update={"execution": app.execution.model_copy(update={"live_orders_enabled": True})}
    )
    b = assemble_live(
        app=app, mode=mode, public=FakePublic(env), reader=reader or env.sim,
        trade=env.sim, store=env.store, wall_clock=env.clock, registry=_registry(),
    )  # fmt: skip
    return env, b


def test_clean_start_succeeds_and_shadow_mode_sends_no_real_order(tmp_path) -> None:
    env, b = _bundle(tmp_path, at=START)
    assert b.daemon.start(START) == []
    for t in TICKS:  # replay the whole scenario
        env.clock.set(t)
        b.daemon.tick(t)
    shadow = tmp_path / "live" / "shadow_orders.jsonl"
    assert shadow.exists() and shadow.read_text().strip(), "the scenario should have wanted a BUY"
    assert env.sim.get_open_orders().orders == ()  # nothing reached the (simulated) exchange
    assert (
        env.sim.get_account().balance_of("btc") is None
        or env.sim.get_account().balance_of("btc").total == 0
    )


def test_start_is_refused_when_the_exchange_has_an_order_we_do_not_know(tmp_path) -> None:
    env, b = _bundle(tmp_path)
    env.sim.submit_limit(
        pair=BTC, side=Side.BUY, price=D(1000), quantity=D(1), client_order_id="stranger"
    )
    with pytest.raises(LiveStartRefused) as err:
        b.daemon.start(END)
    assert any("unexpected_open_order" in i for i in err.value.issues)
    assert b.daemon.started is False


def test_start_is_refused_for_untracked_holdings_of_a_pilot_asset(tmp_path) -> None:
    _, b = _bundle(tmp_path, balances={"idr": D(1_000_000), "btc": D("0.5")})
    with pytest.raises(LiveStartRefused, match="balance: btc"):
        b.daemon.start(END)


def test_start_is_refused_when_the_key_can_withdraw_or_cannot_trade(tmp_path) -> None:
    env = make_env(tmp_path / "w")
    _, b = _bundle(tmp_path / "a", reader=Reader(env.sim, can_withdraw=True))
    with pytest.raises(LiveStartRefused, match="withdraw"):
        b.daemon.start(END)
    _, b2 = _bundle(tmp_path / "b", Mode.LIVE, reader=Reader(env.sim, can_trade=False))
    with pytest.raises(LiveStartRefused, match="Spot Trading"):
        b2.daemon.start(END)


def test_start_is_refused_on_stale_candles(tmp_path) -> None:
    _, b = _bundle(tmp_path)
    with pytest.raises(LiveStartRefused, match="no fresh 15m"):
        b.daemon.start(END + timedelta(days=2))


def test_protect_only_starts_halted_instead_of_refusing(tmp_path) -> None:
    env, b = _bundle(tmp_path)
    env.sim.submit_limit(
        pair=BTC, side=Side.BUY, price=D(1000), quantity=D(1), client_order_id="stranger"
    )
    issues = b.daemon.start(END, protect_only=True)
    assert issues and b.daemon.started
    assert b.halt.status().source == "auto:preflight"
    rec = b.daemon.tick(END)
    assert (rec.entries_blocked or "").startswith("halted")


def test_live_mode_needs_the_config_switch_and_a_trade_gateway(tmp_path) -> None:
    from aate.domain.errors import ConfigError

    env = make_env(tmp_path / "e")
    env.clock.set(END)
    app = _app(pilot=pilot(str(tmp_path / "l")), paper=paper())
    off = app.model_copy(
        update={"execution": app.execution.model_copy(update={"live_orders_enabled": False})}
    )
    kw = dict(public=FakePublic(env), reader=env.sim, store=env.store, wall_clock=env.clock)
    with pytest.raises(ConfigError, match="live_orders_enabled"):
        assemble_live(app=off, mode=Mode.LIVE, trade=env.sim, **kw)
    with pytest.raises(ConfigError, match="trade gateway"):
        assemble_live(app=app, mode=Mode.LIVE, trade=None, **kw)
    with pytest.raises(ConfigError, match="not tradable"):
        assemble_live(
            app=app, mode=Mode.SHADOW, trade=None,
            **{**kw, "public": FakePublic(env, enabled=False)},
        )  # fmt: skip


# ------------------------------------------------------------ halt behaviour (mocked stack)


def _order(side, state, cid):  # noqa: ANN001, ANN202
    from aate.domain.orders import Fill

    now = datetime(2026, 12, 9, tzinfo=UTC)
    fills = ()
    if state is OrderState.PARTIALLY_FILLED:
        fills = (
            Fill(
                fill_id=f"f-{cid}", order_id="x", pair=BTC, side=side, price=D(100),
                quantity=D("0.5"), fee=D(0), fee_currency="idr", timestamp=now,
            ),
        )  # fmt: skip
    return ManagedOrder(
        client_order_id=cid, authorization_id="a", pair=BTC, side=side, price=D(100),
        quantity=D(1), state=state, exchange_order_id="x", fills=fills,
        created_at=now, updated_at=now,
    )  # fmt: skip


def _mock_daemon(tmp_path, candles, **pilot_over):  # noqa: ANN001, ANN202
    app = _app(pilot=pilot(str(tmp_path), **pilot_over), paper=paper())
    halt = HaltController(tmp_path)
    now = datetime(2026, 12, 9, tzinfo=UTC)
    stack = MagicMock()
    stack.loop.step.return_value = TickRecord(now=now, reconciliation_clean=True)
    stack.loop.last_context = None
    stack.execution.ledger.all.return_value = ()
    stack.positions.positions.return_value = ()
    market = MagicMock()
    market.candles.return_value = [object()]  # fresh
    d = LiveDaemon(
        stack=stack, account=MagicMock(), pilot=app.pilot, halt=halt,
        monitor=HaltMonitor(app.pilot, app.risk, app.fees, app.paper, halt),
        market=market, candles=candles, pairs=[BTC], rules={BTC.id: RULES},
        quantity_tolerance=D(0), require_trading=False,
    )  # fmt: skip
    d.started = True
    return d, stack, halt, now


def test_halt_cancels_working_entries_only_and_protection_still_runs(tmp_path) -> None:
    d, stack, halt, now = _mock_daemon(tmp_path, MagicMock())
    stack.execution.ledger.active.return_value = (
        _order(Side.BUY, OrderState.OPEN, "buy-open"),
        _order(Side.BUY, OrderState.PARTIALLY_FILLED, "buy-part"),
        _order(Side.SELL, OrderState.OPEN, "sell-open"),  # an exit: must be left alone
        _order(Side.BUY, OrderState.UNKNOWN, "buy-unknown"),  # not provably working: not touched
    )
    halt.halt("operator", "manual")
    d.tick(now)
    assert [c.args[0] for c in stack.execution.cancel.call_args_list] == ["buy-open", "buy-part"]
    stack.loop.step.assert_called_once()  # protection lives inside step and still ran


def test_nothing_is_cancelled_when_not_halted(tmp_path) -> None:
    d, stack, _, now = _mock_daemon(tmp_path, MagicMock())
    stack.execution.ledger.active.return_value = (_order(Side.BUY, OrderState.OPEN, "b"),)
    d.tick(now)
    stack.execution.cancel.assert_not_called()


def test_repeated_refresh_failures_latch_an_automatic_halt(tmp_path) -> None:
    candles = MagicMock()
    candles.sync_many.side_effect = RuntimeError("boom")
    d, stack, halt, now = _mock_daemon(tmp_path, candles)
    stack.execution.ledger.active.return_value = (_order(Side.BUY, OrderState.OPEN, "b"),)
    d.tick(now)
    assert halt.gate() is None  # one failure is below max_api_error_ticks = 2
    d.tick(now)
    assert halt.status().source == "auto:api_errors"
    assert [c.args[0] for c in stack.execution.cancel.call_args_list] == ["b"]  # same-tick cancel


def test_tick_before_start_is_an_error(tmp_path) -> None:
    d, *_ = _mock_daemon(tmp_path, MagicMock())
    d.started = False
    with pytest.raises(RuntimeError, match="before a successful start"):
        d.tick(datetime(2026, 12, 9, tzinfo=UTC))


def test_unused_names(tmp_path) -> None:
    assert SimpleNamespace and STEP


# ------------------------------------------------------------ the loop's entry gate


def test_entry_gate_blocks_entries_and_an_unreadable_gate_fails_closed(tmp_path) -> None:
    from paper_helpers import boot

    env = boot(make_env(tmp_path / "g"), START)
    loop = env.stack.loop
    loop._entry_gate = lambda: "halted (manual): test"  # noqa: SLF001
    blocked = [env.daemon.tick(t) for t in TICKS]
    assert all((r.entries_blocked or "").startswith("halted") for r in blocked)
    assert not any(r.submitted for r in blocked)

    env2 = boot(make_env(tmp_path / "g2"), START)

    def broken() -> str | None:
        raise OSError("disk")

    env2.stack.loop._entry_gate = broken  # noqa: SLF001
    rec = env2.daemon.tick(TICKS[0])
    assert (rec.entries_blocked or "").startswith("entry gate failed")
