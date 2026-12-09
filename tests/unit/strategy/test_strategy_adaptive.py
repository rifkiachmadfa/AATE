import subprocess
import sys
from datetime import timedelta
from decimal import Decimal

from strategy_helpers import BTC, ETH, FCFG, NOW, REENTRY, WINDOW, h1, m15, regime, tp_config

from aate.config import SelectorConfig, StrategyRegistryConfig
from aate.regime import Regime
from aate.strategy import (
    Action,
    AdaptiveEntryEvaluator,
    EntryEvaluator,
    MlVerdict,
    SelectorState,
    SqliteReentryStateStore,
    SqliteSelectorStateStore,
    StrategyRegistry,
    StrategySelector,
    WaitCode,
)

SEL_CFG = SelectorConfig(
    state_db_path=":memory:",
    min_persistence_candles=1,
    min_regime_score=Decimal("0.5"),
    switch_cooldown_candles=4,
)


def _registry(status: str = "validated") -> StrategyRegistry:
    return StrategyRegistry.from_config(
        StrategyRegistryConfig.model_validate(
            {
                "strategies": [
                    {
                        "id": "trend_pullback",
                        "version": "1",
                        "status": status,
                        "regimes": ["TREND_UP"],
                        "evidence_ref": "test" if status == "validated" else None,
                    }
                ]
            }
        )
    )


def _build(
    *, active: bool = True, status: str = "validated"
) -> tuple[AdaptiveEntryEvaluator, SqliteReentryStateStore, SqliteSelectorStateStore]:
    reentry = SqliteReentryStateStore(":memory:")
    reentry.initialize(NOW.replace(hour=0))
    sel_store = SqliteSelectorStateStore(":memory:")
    if active:
        sel_store.save(
            SelectorState(
                pair=BTC,
                active_regime=Regime.TREND_UP,
                active_strategy_id="trend_pullback",
                last_deactivated_at=NOW - timedelta(days=1),
                last_seen_close_time=NOW - timedelta(minutes=15),
            )
        )
    inner = EntryEvaluator(reentry, tp_config(), REENTRY, FCFG, window_candles=WINDOW)
    selector = StrategySelector(_registry(status), sel_store, SEL_CFG)
    return AdaptiveEntryEvaluator(selector, inner), reentry, sel_store


def _run(ev: AdaptiveEntryEvaluator, label: Regime = Regime.TREND_UP, ml: MlVerdict | None = None):  # type: ignore[no-untyped-def]
    return ev.evaluate(m15(), h1(), regime(label), pair=BTC, decision_time=NOW, ml=ml)


def _verdict(**kw: object) -> MlVerdict:
    return MlVerdict.model_validate({"pair": BTC, "decision_time": NOW, **kw})


def test_selected_strategy_with_a_setup_passes() -> None:
    ev, _, _ = _build()
    result = _run(ev)
    assert result.selection.selected
    assert result.decision.action is Action.SETUP, result.decision


def test_unselected_strategy_removes_a_setup_that_the_rules_would_give() -> None:
    ev, reentry, _ = _build(active=False)
    plain = EntryEvaluator(reentry, tp_config(), REENTRY, FCFG, window_candles=WINDOW)
    assert plain.evaluate(m15(), h1(), regime(), pair=BTC, decision_time=NOW).action is Action.SETUP
    result = _run(ev)
    assert not result.selection.selected
    assert result.decision.action is Action.WAIT
    assert result.decision.codes == {WaitCode.STRATEGY_NOT_SELECTED}


def test_candidate_strategy_never_passes_even_with_active_state() -> None:
    ev, _, _ = _build(status="candidate")
    result = _run(ev)
    assert result.decision.codes == {WaitCode.STRATEGY_NOT_SELECTED}


def test_ml_can_only_restrict() -> None:
    ev, _, _ = _build()
    assert _run(ev, ml=_verdict()).decision.action is Action.SETUP
    assert _run(ev, ml=_verdict(veto=True)).decision.codes == {WaitCode.ML_VETO}
    assert _run(ev, ml=_verdict(block=True)).decision.codes == {WaitCode.ML_ANOMALY_BLOCK}
    assert _run(ev, ml=_verdict(veto=True, block=True)).decision.codes == {
        WaitCode.ML_ANOMALY_BLOCK
    }


def test_ml_verdict_for_another_pair_or_instant_fails_closed() -> None:
    ev, _, _ = _build()
    wrong_pair = MlVerdict(pair=ETH, decision_time=NOW)
    wrong_time = MlVerdict(pair=BTC, decision_time=NOW - timedelta(minutes=15))
    for verdict in (wrong_pair, wrong_time):
        assert _run(ev, ml=verdict).decision.codes == {WaitCode.ML_VETO}


def test_ml_cannot_rescue_an_unselected_or_rule_rejected_entry() -> None:
    ev, _, _ = _build(active=False)
    assert _run(ev, ml=_verdict()).decision.codes == {WaitCode.STRATEGY_NOT_SELECTED}
    ev2, _, _ = _build()
    result = ev2.evaluate(m15(), h1(), regime(Regime.RANGE), pair=BTC, decision_time=NOW)
    assert result.decision.action is Action.WAIT


def test_every_regime_result_is_recorded_by_selector_and_reentry_guard() -> None:
    ev, reentry, sel_store = _build()
    result = _run(ev, Regime.ABNORMAL)
    assert result.decision.action is Action.WAIT
    state = reentry.load_state(BTC)
    assert state is not None and state.last_abnormal_at == NOW
    selector_state = sel_store.load(BTC)
    assert selector_state is not None
    assert selector_state.active_regime is Regime.ABNORMAL
    assert selector_state.active_strategy_id is None


def test_missing_selector_store_waits() -> None:
    reentry = SqliteReentryStateStore(":memory:")
    reentry.initialize(NOW.replace(hour=0))
    inner = EntryEvaluator(reentry, tp_config(), REENTRY, FCFG, window_candles=WINDOW)
    ev = AdaptiveEntryEvaluator(StrategySelector(_registry(), None, SEL_CFG), inner)
    assert _run(ev).decision.codes == {WaitCode.STRATEGY_NOT_SELECTED}


def test_strategy_package_does_not_import_optional_ml_dependencies() -> None:
    code = (
        "import sys, aate.strategy; "
        "sys.exit(int('aate.ml' in sys.modules or 'sklearn' in sys.modules))"
    )
    assert subprocess.run([sys.executable, "-c", code]).returncode == 0
