"""M7c: TradingLoop.step over the REAL managers and a SimulatedGateway. Mock data only."""

import sys
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

_TESTS = Path(__file__).parents[1]
sys.path.insert(0, str(_TESTS / "execution"))
sys.path.insert(0, str(_TESTS / "strategy"))
from exec_helpers import CFG  # noqa: E402
from strategy_helpers import (  # noqa: E402
    BTC,
    FCFG,
    NOW,
    REENTRY,
    WINDOW,
    h1,
    m15,
    regime,
    tp_config,
)

from aate.accounting import DailyPnLTracker, DayBoundary, SqliteAccountingStore  # noqa: E402
from aate.config import (  # noqa: E402
    ExitConfig,
    FeeConfig,
    RegimeConfig,
    RiskConfig,
    SelectorConfig,
    StrategyRegistryConfig,
)
from aate.domain import OrderBook, OrderBookLevel, PairRules, Timeframe  # noqa: E402
from aate.execution import (  # noqa: E402
    ExecutionManager,
    OrderLedger,
    OrderState,
    PositionManager,
    SqliteExecutionStore,
)
from aate.orchestration import MemoryJournal, Outcome, TradingLoop  # noqa: E402
from aate.reconciliation.reconciler import Reconciler  # noqa: E402
from aate.regime import Regime  # noqa: E402
from aate.risk import RiskEngine  # noqa: E402
from aate.simulation import (  # noqa: E402
    FaultKind,
    Op,
    SimClock,
    SimulatedGateway,
    SimulationConfig,
)
from aate.strategy import (  # noqa: E402
    AdaptiveEntryEvaluator,
    EntryEvaluator,
    MlVerdict,
    SelectorState,
    SqliteReentryStateStore,
    SqliteSelectorStateStore,
    StrategyRegistry,
    StrategySelector,
)

FEES = FeeConfig(maker_fee_percent="0", taker_fee_percent="0")  # keeps the tiny mock prices viable
RULES = PairRules(
    pair=BTC,
    price_precision=0,
    volume_precision=4,
    price_increment=D(1),
    min_order_base=D("0.0001"),
    min_order_quote=D(100),
)
RISK = RiskConfig(
    risk_per_trade_percent="0.5",
    max_open_risk_percent="1",
    max_concurrent_positions=2,
    entries_soft_target=3,
    entries_hard_cap=5,
    daily_loss_limit_percent="2",
    min_net_reward_risk="0.01",  # TEST ONLY: the mock scenario's structure target is small
    min_net_reward_risk_above_soft="0.01",
    max_spread_bps=100,
    max_slippage_bps=100,
)


class Market:
    """Returns MORE than it should (one future candle) to prove the loop filters look-ahead."""

    def __init__(self, with_book: bool = True) -> None:
        self.with_book = with_book

    def candles(self, pair, timeframe, now):  # noqa: ANN001, ANN201
        if timeframe is Timeframe.M15:
            return m15(extra=[(1385, 1390, 1380, 1388)])  # opens at NOW, closes after it
        return h1()

    def order_book(self, pair, now):  # noqa: ANN001, ANN201
        if not self.with_book:
            return None
        return OrderBook(
            pair=BTC,
            bids=(OrderBookLevel(price=D(1384), volume=D(1000)),),
            asks=(OrderBookLevel(price=D(1385), volume=D(1000)),),
            fetched_at=now,
        )


class Veto:
    model_version = "test-model-1"

    def advise(self, pair, regime, now):  # noqa: ANN001, ANN201
        return MlVerdict(pair=pair, decision_time=now, veto=True, detail="entry quality low")


class Broken:
    model_version = "test-model-2"

    def advise(self, pair, regime, now):  # noqa: ANN001, ANN201
        raise RuntimeError("model service down")


@pytest.fixture(autouse=True)
def _regime_is_trend_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "aate.orchestration.loop.detect_regime_from_candles",
        lambda *a, **k: regime(at=k["decision_time"]),
    )


def build(ml=None, market=None):  # noqa: ANN001, ANN201
    clock = SimClock(NOW)
    sim = SimulatedGateway(
        SimulationConfig(fees=FEES, participation_rate=D(1)),
        clock,
        {"idr": D(1_000_000)},
        {BTC: RULES},
    )
    reentry = SqliteReentryStateStore(":memory:")
    reentry.initialize(NOW.replace(hour=0))
    sel_store = SqliteSelectorStateStore(":memory:")
    sel_store.save(
        SelectorState(
            pair=BTC,
            active_regime=Regime.TREND_UP,
            active_strategy_id="trend_pullback",
            last_deactivated_at=NOW - timedelta(days=1),
            last_seen_close_time=NOW - timedelta(minutes=15),
        )
    )
    registry = StrategyRegistry.from_config(
        StrategyRegistryConfig.model_validate(
            {
                "strategies": [
                    {
                        "id": "trend_pullback",
                        "version": "1",
                        "status": "validated",
                        "regimes": ["TREND_UP"],
                        "evidence_ref": "test",
                    }
                ]
            }
        )
    )
    selector = StrategySelector(
        registry,
        sel_store,
        SelectorConfig(
            state_db_path=":memory:",
            min_persistence_candles=1,
            min_regime_score=D("0.5"),
            switch_cooldown_candles=4,
        ),
    )
    inner = EntryEvaluator(reentry, tp_config(), REENTRY, FCFG, window_candles=WINDOW)
    reconciler = Reconciler(sim, wall_clock=clock)
    execution = ExecutionManager(
        sim, reconciler, OrderLedger(), SqliteExecutionStore(":memory:"), reentry, CFG
    )
    positions = PositionManager(execution, SqliteExecutionStore(":memory:"), reentry, CFG)
    journal = MemoryJournal()
    loop = TradingLoop(
        pairs=[BTC],
        rules={BTC.id: RULES},
        market=market or Market(),
        account=sim,
        reconciler=reconciler,
        tracker=DailyPnLTracker(
            SqliteAccountingStore(":memory:"),
            DayBoundary(0),
            FEES,
            exit_slippage_bps=D(0),
            quantity_tolerance=D("0.00000001"),
        ),
        execution=execution,
        positions=positions,
        evaluator=AdaptiveEntryEvaluator(selector, inner),
        risk=RiskEngine(RISK, FEES),
        risk_config=RISK,
        fees=FEES,
        features_config=FCFG,
        regime_config=RegimeConfig.model_construct(),
        exit_config=ExitConfig.model_validate(
            {"resistance_buffer_atr": "0.25", "volatility_reach_atr": "1.5"}
        ),
        window_candles=WINDOW,
        journal=journal,
        ml=ml,
    )
    return loop, sim, clock, execution, positions, journal


def test_tick_submits_one_entry_and_journals_the_decision() -> None:
    loop, sim, clock, execution, positions, journal = build()
    rec = loop.step(NOW)
    line = rec.pairs[0]
    assert line.outcome is Outcome.SUBMITTED, line.reasons
    assert line.regime is Regime.TREND_UP and line.strategy_id == "trend_pullback"
    assert line.ml_detail == "rule-only" and len(rec.submitted) == 1
    assert len(positions.positions()) == 1 and execution.ledger.active()
    assert journal.records == [rec]
    # same tick again: the pair already has an active entry, so no second (averaging) order
    again = loop.step(NOW)
    assert again.pairs[0].outcome is Outcome.SKIPPED and not again.submitted


def test_data_outage_blocks_entries_but_protection_still_runs() -> None:
    loop, sim, clock, execution, positions, _ = build()
    loop.step(NOW)
    order = execution.ledger.active()[0]
    later = NOW + timedelta(minutes=3)  # past order_timeout_seconds (120)
    clock.set(later)
    sim.inject(Op.READ, FaultKind.RATE_LIMIT, times=50)
    rec = loop.step(later)
    assert rec.entries_blocked and not rec.reconciliation_clean
    assert rec.pairs[0].outcome is Outcome.SKIPPED and not rec.submitted
    assert sim.balance("idr")[1] == 0  # protection ran: the stale order was cancelled
    # the cancel could not be verified during the outage, so the order stays UNKNOWN (fail-closed)
    assert execution.ledger.get(order.client_order_id).state is OrderState.UNKNOWN
    sim._faults[Op.READ].clear()  # the outage ends
    clock.set(later + timedelta(minutes=1))
    rec = loop.step(later + timedelta(minutes=1))  # outage over: resolved, entries evaluated again
    assert execution.ledger.get(order.client_order_id).state is OrderState.CANCELLED
    assert rec.reconciliation_clean and rec.entries_blocked is None


def test_missing_order_book_means_no_entry() -> None:
    loop, *_ = build(market=Market(with_book=False))
    rec = loop.step(NOW)
    assert rec.pairs[0].outcome is Outcome.NO_DATA and not rec.submitted


def test_ml_can_only_veto_and_a_failing_model_falls_back_to_rules() -> None:
    loop, *_, journal = build(ml=Veto())
    line = loop.step(NOW).pairs[0]
    assert line.outcome is Outcome.WAIT and line.model_version == "test-model-1"
    assert "entry quality low" in (line.ml_detail or "")
    loop, *_ = build(ml=Broken())
    line = loop.step(NOW).pairs[0]
    assert line.outcome is Outcome.SUBMITTED and line.ml_detail == "ml_error: RuntimeError"
    assert line.model_version == "test-model-2"
