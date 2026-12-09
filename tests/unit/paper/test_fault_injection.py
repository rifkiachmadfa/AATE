"""M7g: crash/restart and fault injection through the real stack on file stores. Mock data.

Gate under test: "risk limits and circuit breakers pass fault-injection tests". Each test
simulates a crash by rebuilding the bot over the SAME files and the SAME simulated exchange.
"""

from decimal import Decimal as D

import pytest
from paper_helpers import START, TICKS, boot, make_env
from strategy_helpers import regime

from aate.domain import Side, Timeframe
from aate.execution.positions import PositionState
from aate.orchestration import Outcome
from aate.simulation import FaultKind, Op


@pytest.fixture(autouse=True)
def _regime_is_trend_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "aate.orchestration.loop.detect_regime_from_candles",
        lambda *a, **k: regime(at=k["decision_time"]),
    )


def _until_order(env):  # noqa: ANN001, ANN202
    """Tick until the exchange holds an order; return the index of that tick."""
    for i, t in enumerate(TICKS):
        env.daemon.tick(t)
        if env.sim._recs:
            return i
    raise AssertionError("scenario never placed an order")


def _entry_buys(env):  # noqa: ANN001, ANN202
    return [r for r in env.sim._recs if r.side is Side.BUY]


def test_crash_after_submit_whose_response_was_lost_never_double_submits(tmp_path) -> None:
    env = boot(make_env(tmp_path), START)
    env.sim.inject(Op.SUBMIT, FaultKind.TIMEOUT_AFTER_EFFECT)  # placed, but the bot sees a timeout
    i = _until_order(env)
    assert len(_entry_buys(env)) == 1
    boot(env, TICKS[i])  # crash right after the ambiguous submit
    for t in TICKS[i + 1 :]:
        env.daemon.tick(t)
    assert len(_entry_buys(env)) == 1  # the same intent is never sent twice
    assert not env.stack.execution.ledger.unresolved()  # the ambiguity was resolved by reads


def test_crash_during_partial_fill_recovers_consistent_holdings(tmp_path) -> None:
    env = boot(make_env(tmp_path, participation="0.02"), START)  # small share of volume per candle
    i = _until_order(env)
    boot(env, TICKS[i])
    records = [env.daemon.tick(t) for t in TICKS[i + 1 :]]
    assert env.stack.tracker.state.inconsistent is None
    for p in env.stack.positions.positions():
        if p.state is PositionState.OPEN:
            held = sum(env.sim.balance("btc"))
            assert held >= env.stack.positions.remaining(p)  # never claims more than held
    # While anything was unreconciled the loop blocked entries instead of adding exposure.
    assert all(r.entries_blocked is not None for r in records if not r.reconciliation_clean)
    assert len(_entry_buys(env)) <= 2  # hard cap on concurrent positions


def test_breaker_state_survives_restart_and_keeps_entries_blocked(tmp_path) -> None:
    env = boot(make_env(tmp_path), START)
    for t in TICKS[:3]:  # an unbroken run would enter at TICKS[4]
        env.daemon.tick(t)
    start_equity = env.stack.tracker.state.day.start_equity  # persisted start-of-day equity
    # A realized loss of 5% of equity (beyond the 2% daily limit), recorded in the accounting
    # SQLite only. (Editing the balance would be a withdrawal, which is not PnL.)
    st = env.stack.tracker.state
    lost = st.day.model_copy(update={"realized_net": st.day.realized_net - D(50_000)})
    env.stack.tracker._commit(st.model_copy(update={"day": lost}))
    env.daemon.tick(TICKS[3])
    boot(env, TICKS[3])  # crash while the breaker condition holds
    assert env.stack.tracker.state.day.start_equity == start_equity  # restart did NOT reset it
    rec = env.daemon.tick(TICKS[4])  # the tick that would have entered
    line = rec.pairs[0]
    assert not rec.submitted and not _entry_buys(env)
    blocked = rec.entries_blocked or " ".join(line.reasons)
    assert line.outcome in (Outcome.REJECTED, Outcome.SKIPPED), (line.outcome, blocked)
    assert "loss" in blocked.lower() or "breaker" in blocked.lower(), blocked


def test_stale_data_blocks_entries_and_does_not_crash(tmp_path) -> None:
    base = make_env(tmp_path)

    class Stale:  # newest 15m candle is "too old": no candles, but the book still works
        def candles(self, pair, tf, now):  # noqa: ANN001, ANN201
            return () if tf is Timeframe.M15 else base.market.candles(pair, tf, now)

        def order_book(self, pair, now):  # noqa: ANN001, ANN201
            return base.market.order_book(pair, now)

    env = boot(make_env(tmp_path / "s", view=Stale()), START)
    records = [env.daemon.tick(t) for t in TICKS]
    assert not any(r.submitted for r in records) and not _entry_buys(env)
    assert all(p.outcome is not Outcome.SUBMITTED for r in records for p in r.pairs)


def test_stale_history_is_rejected_by_the_loop_itself(tmp_path) -> None:
    env = boot(make_env(tmp_path), START)  # the mock scenario's 1h candles stop at 11:00
    records = [env.daemon.tick(t) for t in TICKS]
    late = records[8:]
    assert not any(r.submitted for r in late)
    assert all("data_invalid" in " ".join(r.pairs[0].reasons) for r in late)


def test_rate_limited_reads_block_entries_then_recovery_resumes(tmp_path) -> None:
    env = boot(make_env(tmp_path), START)
    env.sim.inject(Op.READ, FaultKind.RATE_LIMIT, times=3)
    first = env.daemon.tick(TICKS[0])
    assert first.entries_blocked is not None and not first.submitted  # unknown state: no entry
    records = [env.daemon.tick(t) for t in TICKS[1:]]
    assert any(r.reconciliation_clean for r in records)  # it recovers once reads work again
    # entries are evaluated again (a lost tick can legitimately shift selector cooldowns)
    assert any(p.outcome is not Outcome.SKIPPED for r in records for p in r.pairs)


def test_ml_free_restart_with_open_position_keeps_protecting_it(tmp_path) -> None:
    env = boot(make_env(tmp_path), START)
    i = _until_order(env)
    held_before = len(
        [p for p in env.stack.positions.positions() if p.state is not PositionState.CLOSED]
    )
    boot(env, TICKS[i])
    held_after = len(
        [p for p in env.stack.positions.positions() if p.state is not PositionState.CLOSED]
    )
    assert held_before == held_after >= 1  # restored from disk, not forgotten
    assert env.daemon.recovery is not None
