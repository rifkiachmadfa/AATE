"""Re-entry lock, cooldowns, persistence and the stateful evaluator (M2c, mock exits)."""

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from strategy_helpers import (
    BASE_15M,
    BTC,
    ETH,
    FCFG,
    M15,
    NOW,
    REENTRY,
    WINDOW,
    evaluate,
    h1,
    known_state,
    m15,
    regime,
    tp_config,
)

from aate.domain import DataValidationError
from aate.marketdata.store import SqliteCandleStore
from aate.regime import Regime
from aate.strategy import (
    Action,
    Decision,
    EntryEvaluator,
    ExitKind,
    Setup,
    SetupNotUsableError,
    SqliteReentryStateStore,
    WaitCode,
)

STARTED = NOW - 3 * M15.duration  # first candle of the pullback in the base scenario
LONG_AGO = NOW - timedelta(days=1)
US = timedelta(microseconds=1)


def a_setup() -> Setup:
    setup = evaluate().setup
    assert setup is not None
    return setup


def ready_store(path: str | Path = ":memory:") -> SqliteReentryStateStore:
    store = SqliteReentryStateStore(path)
    store.initialize(LONG_AGO)
    return store


# ------------------------------------------------------------------ pure guard


@pytest.mark.parametrize("state", [None, known_state(pair=ETH)])
def test_unknown_state_blocks(state: object) -> None:
    assert evaluate(state=state).codes == {WaitCode.REENTRY_STATE_UNKNOWN}


@pytest.mark.parametrize(
    ("field", "code"),
    [
        ("last_exit_at", WaitCode.PULLBACK_BEFORE_LAST_EXIT),
        ("tracking_since", WaitCode.PULLBACK_BEFORE_TRACKING),
    ],
)
def test_the_whole_pullback_must_come_after_exit_and_tracking(field: str, code: WaitCode) -> None:
    assert evaluate(state=known_state(**{field: STARTED})).action is Action.SETUP
    assert evaluate(state=known_state(**{field: STARTED + US})).codes == {code}


def test_sold_at_310_then_320_is_not_a_reason_to_buy() -> None:
    exit_at = NOW  # sold; price then only climbs
    climb = [(1385 + 12 * i, 1399 + 12 * i, 1383 + 12 * i, 1397 + 12 * i) for i in range(6)]
    for n in range(1, len(climb) + 1):
        result = evaluate(
            m15(climb[:n]), at=NOW + n * M15.duration, state=known_state(last_exit_at=exit_at)
        )
        assert result.action is Action.WAIT


def test_a_new_pullback_after_the_exit_is_accepted() -> None:
    exit_at = NOW - 4 * M15.duration  # close of the impulse high candle
    result = evaluate(state=known_state(last_exit_at=exit_at))
    assert result.action is Action.SETUP


@pytest.mark.parametrize(
    ("field", "candles", "code"),
    [
        ("last_stop_out_at", 4, WaitCode.COOLDOWN_STOP_OUT),
        ("last_abnormal_at", 6, WaitCode.COOLDOWN_ABNORMAL),
    ],
)
def test_cooldown_boundary(field: str, candles: int, code: WaitCode) -> None:
    ends_now = NOW - candles * M15.duration
    assert evaluate(state=known_state(**{field: ends_now})).action is Action.SETUP
    assert evaluate(state=known_state(**{field: ends_now + US})).codes == {code}


def test_a_second_confirmation_of_a_used_pullback_is_blocked() -> None:
    first = a_setup()
    # Close back below the fast EMA, then reclaim again without a new impulse high.
    again = [(1385, 1386, 1368, 1370), (1370, 1388, 1369, 1386)]
    at = NOW + 2 * M15.duration
    fresh = evaluate(m15(again), at=at)
    assert fresh.setup is not None
    assert fresh.setup.setup_id != first.setup_id
    assert fresh.setup.pullback_id == first.pullback_id
    used = known_state(consumed_pullback_ids=frozenset({first.pullback_id}))
    assert evaluate(m15(again), at=at, state=used).codes == {WaitCode.SETUP_ALREADY_USED}


# ------------------------------------------------------------------ store


def test_new_file_is_unknown_until_initialized_once(tmp_path: Path) -> None:
    with SqliteReentryStateStore(tmp_path / "s" / "state.sqlite") as store:
        assert store.load_state(BTC) is None
        store.initialize(LONG_AGO)
        state = store.load_state(BTC)
        assert state is not None and state.tracking_since == LONG_AGO
        with pytest.raises(DataValidationError, match="already"):
            store.initialize(NOW)


def test_state_survives_restart_and_a_deleted_file_is_unknown(tmp_path: Path) -> None:
    path = tmp_path / "state.sqlite"
    setup = a_setup()
    with ready_store(path) as store:
        store.consume_setup(setup, NOW)
        store.record_exit(BTC, NOW + US, ExitKind.STOP_OUT)
        store.record_exit(BTC, NOW + 2 * US, ExitKind.OTHER)
        store.record_abnormal(BTC, NOW + 3 * US)
    with SqliteReentryStateStore(path) as store:
        state = store.load_state(BTC)
        assert state is not None
        assert state.last_stop_out_at == NOW + US  # microseconds kept
        assert state.last_exit_at == NOW + 2 * US
        assert state.last_abnormal_at == NOW + 3 * US
        assert state.consumed_pullback_ids == {setup.pullback_id}
        other = store.load_state(ETH)
        assert other is not None and other.last_exit_at is None
    for file in tmp_path.glob("state.sqlite*"):
        file.unlink()
    with SqliteReentryStateStore(path) as store:
        assert store.load_state(BTC) is None


def test_late_report_of_an_older_event_never_shortens_a_lock() -> None:
    store = ready_store()
    store.record_exit(BTC, NOW, ExitKind.STOP_OUT)
    store.record_exit(BTC, LONG_AGO, ExitKind.STOP_OUT)
    state = store.load_state(BTC)
    assert state is not None and state.last_stop_out_at == NOW == state.last_exit_at


def test_setup_is_single_use_across_connections(tmp_path: Path) -> None:
    path = tmp_path / "state.sqlite"
    first, second = ready_store(path), SqliteReentryStateStore(path)
    first.consume_setup(a_setup(), NOW)
    with pytest.raises(SetupNotUsableError, match="already used"):
        second.consume_setup(a_setup(), NOW)


@pytest.mark.parametrize("at", [NOW - US, NOW + 2 * M15.duration])
def test_consume_outside_lifetime_is_refused(at: datetime) -> None:
    with pytest.raises(SetupNotUsableError, match="lifetime"):
        ready_store().consume_setup(a_setup(), at)


def test_consume_is_refused_when_overtaken_or_unknown() -> None:
    with pytest.raises(SetupNotUsableError, match="initialized"):
        SqliteReentryStateStore(":memory:").consume_setup(a_setup(), NOW)
    store = ready_store()
    store.record_exit(BTC, NOW, ExitKind.OTHER)
    with pytest.raises(SetupNotUsableError, match="last exit"):
        store.consume_setup(a_setup(), NOW)
    store = ready_store()
    store.record_abnormal(BTC, NOW)
    with pytest.raises(SetupNotUsableError, match="abnormal"):
        store.consume_setup(a_setup(), NOW)


def test_the_two_databases_refuse_each_other(tmp_path: Path) -> None:
    SqliteCandleStore(tmp_path / "h.sqlite").close()
    SqliteReentryStateStore(tmp_path / "s.sqlite").close()
    with pytest.raises(DataValidationError):
        SqliteReentryStateStore(tmp_path / "h.sqlite")
    with pytest.raises(DataValidationError):
        SqliteCandleStore(tmp_path / "s.sqlite")


def test_garbage_file_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "bad.sqlite"
    path.write_bytes(b"not a database" * 100)
    with pytest.raises(DataValidationError):
        SqliteReentryStateStore(path)


@pytest.mark.parametrize("row", [("exit??", 1), ("other", "soon")])
def test_corrupt_rows_raise(tmp_path: Path, row: tuple[str, object]) -> None:
    path = tmp_path / "state.sqlite"
    ready_store(path).close()
    with sqlite3.connect(path) as conn:
        conn.execute("INSERT INTO events (pair, kind, at_us) VALUES ('btc_idr', ?, ?)", row)
    with pytest.raises(DataValidationError):
        SqliteReentryStateStore(path).load_state(BTC)


# ------------------------------------------------------------------ stateful evaluator


def run(evaluator: EntryEvaluator, label: Regime = Regime.TREND_UP, *, n: int = 0) -> Decision:
    """Evaluate ``n`` candles after the reclaim of the base scenario (n <= 0 only for ABNORMAL)."""
    at = NOW + n * M15.duration
    extra = [(1385, 1390, 1380, 1388)] * max(n, 0)
    c15 = m15(extra) if n >= 0 else m15(bars=BASE_15M[:n])
    return evaluator.evaluate(c15, h1(), regime(label, at=at), pair=BTC, decision_time=at)


def make(store: object) -> EntryEvaluator:
    return EntryEvaluator(
        store,  # type: ignore[arg-type]
        tp_config(),
        REENTRY,
        FCFG,
        window_candles=WINDOW,
    )


def test_abnormal_cooldown_outlives_the_condition_and_a_restart(tmp_path: Path) -> None:
    path = tmp_path / "state.sqlite"
    with ready_store(path) as store:
        assert run(make(store), Regime.ABNORMAL, n=-2).action is Action.WAIT
    with SqliteReentryStateStore(path) as store:
        assert run(make(store)).codes == {WaitCode.COOLDOWN_ABNORMAL}


def test_evaluator_happy_path_and_missing_store() -> None:
    assert run(make(ready_store())).action is Action.SETUP
    assert run(make(None)).codes == {WaitCode.REENTRY_STATE_UNKNOWN}


def test_unreadable_store_blocks() -> None:
    store = ready_store()
    store.close()
    assert run(make(store)).codes == {WaitCode.REENTRY_STATE_UNKNOWN}


def test_failed_abnormal_write_keeps_the_pair_blocked_until_it_is_stored() -> None:
    class Flaky(SqliteReentryStateStore):
        fail = True

        def record_abnormal(self, pair: object, at: datetime) -> None:
            if self.fail:
                raise DataValidationError("disk full")
            super().record_abnormal(pair, at)  # type: ignore[arg-type]

    store = Flaky(":memory:")
    store.initialize(LONG_AGO)
    evaluator = make(store)
    run(evaluator, Regime.ABNORMAL, n=-2)
    assert run(evaluator).codes == {WaitCode.REENTRY_STATE_UNKNOWN}
    store.fail = False
    assert run(evaluator).codes == {WaitCode.COOLDOWN_ABNORMAL}
    state = store.load_state(BTC)
    assert state is not None and state.last_abnormal_at == NOW - 2 * M15.duration
