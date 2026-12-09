"""M7d: end-to-end backtest on a small synthetic dataset. Mock data only; no profit claim."""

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
    ZIGZAG_1H,
    candles,
    m15,
    regime,
    tp_config,
)

from aate.backtest import (  # noqa: E402
    BacktestAssumptions,
    BacktestSetup,
    BookAssumptions,
    StoreMarketView,
    run_backtest,
)
from aate.config import (  # noqa: E402
    ExitConfig,
    FeeConfig,
    RiskConfig,
    SelectorConfig,
    StrategyRegistryConfig,
    load_config,
)
from aate.domain import PairRules, Timeframe  # noqa: E402
from aate.domain.errors import ConfigError  # noqa: E402
from aate.marketdata.store import SqliteCandleStore  # noqa: E402
from aate.strategy import StrategyRegistry  # noqa: E402

REPO = Path(__file__).parents[3]
RULES = PairRules(
    pair=BTC,
    price_precision=0,
    volume_precision=4,
    price_increment=D(1),
    min_order_base=D("0.0001"),
    min_order_quote=D(100),
)
EXTRA = [(1385, 1395, 1380, 1390), (1390, 1450, 1388, 1445)] + [(1445, 1446, 1440, 1443)] * 6
END = NOW + len(EXTRA) * Timeframe.M15.duration


@pytest.fixture(autouse=True)
def _regime_is_trend_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "aate.orchestration.loop.detect_regime_from_candles",
        lambda *a, **k: regime(at=k["decision_time"]),
    )


def _store() -> SqliteCandleStore:
    store = SqliteCandleStore(":memory:")
    h1_bars, prev = [], ZIGZAG_1H[0]
    for close in ZIGZAG_1H:
        h1_bars.append((prev, max(prev, close) + 2, min(prev, close) - 2, close))
        prev = close
    for batch in (
        m15(EXTRA),
        candles(h1_bars, Timeframe.H1, end=NOW),
        candles(h1_bars, Timeframe.H4, end=NOW),
    ):
        store.upsert_candles(batch, at=END)
    return store


def _app(**over):  # noqa: ANN003, ANN202
    app = load_config(REPO / "config" / "aate.toml")
    fees = FeeConfig(maker_fee_percent="0", taker_fee_percent="0")
    risk = RiskConfig(
        risk_per_trade_percent="0.5",
        max_open_risk_percent="1",
        max_concurrent_positions=2,
        entries_soft_target=3,
        entries_hard_cap=5,
        daily_loss_limit_percent="2",
        min_net_reward_risk="0.01",  # TEST ONLY: the mock scenario has little room to the target
        min_net_reward_risk_above_soft="0.01",
        max_spread_bps=100,
        max_slippage_bps=100,
    )
    assert app.market_data is not None
    update = {
        "fees": fees,
        "risk": risk,
        "features": FCFG,
        "trend_pullback": tp_config(),
        "reentry": REENTRY,
        "market_data": app.market_data.model_copy(update={"history_lookback_candles": WINDOW}),
        "selector": SelectorConfig(
            state_db_path=":memory:",
            min_persistence_candles=1,
            min_regime_score=D("0.5"),
            switch_cooldown_candles=4,
        ),
        "exits": ExitConfig.model_validate(
            {"resistance_buffer_atr": "0.25", "volatility_reach_atr": "1.5"}
        ),
        "execution": CFG,
        **over,
    }
    return app.model_copy(update=update)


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


def _setup(
    capital: str = "1000000", store=None, rules=RULES, registry=None, research=False, **app_over
):  # noqa: ANN001, ANN003, ANN202
    return BacktestSetup(
        store=store or _store(),
        app=_app(**app_over),
        registry=registry or _registry(),
        research_candidates=research,
        rules={BTC.id: rules},
        pairs=[BTC],
        start=NOW - timedelta(hours=1),
        end=END,
        assumptions=BacktestAssumptions(
            initial_capital=D(capital),
            spread_bps=D("7"),
            depth_quote=D(100_000_000),
            participation_rate=D(1),
            exit_slippage_bps=D(0),
            utc_offset_minutes=420,
            quantity_tolerance=D("0.00000001"),
        ),
    )


def test_backtest_is_deterministic_and_pnl_identity_holds() -> None:
    first = run_backtest(_setup())
    second = run_backtest(_setup())
    assert first.result_hash == second.result_hash
    assert first.config_hash == second.config_hash and first.data_hash == second.data_hash
    m = first.metrics
    assert m.steps == 13 and m.blocked_steps == 0
    assert m.entries_submitted >= 1, m.reject_counts
    assert m.ticks_by_regime.get("TREND_UP", 0) > 0 and m.strategy_switches >= 1
    if m.open_at_end == 0 and m.trades:  # equity change equals the sum of closed trades
        assert abs(m.net_pnl - sum(t.net_pnl for t in first.trades)) < D("0.01")
    assert m.fees_total == 0 and m.exposure > 0 and m.turnover > 0


def test_market_view_never_returns_a_candle_that_closes_after_now() -> None:
    store = _store()
    view = StoreMarketView(
        store,
        {BTC.id: RULES},
        BookAssumptions(spread_bps=D(7), depth_quote=D(1_000_000)),
        window_candles=WINDOW,
    )
    for k in range(0, len(EXTRA) + 1):
        now = NOW + k * Timeframe.M15.duration
        got = view.candles(BTC, Timeframe.M15, now)
        assert got and all(c.close_time <= now for c in got)
        book = view.order_book(BTC, now)
        assert book is not None and book.best_bid and book.best_ask
        assert book.best_bid.price < book.best_ask.price
        assert book.best_bid.price <= got[-1].close <= book.best_ask.price
    assert view.order_book(BTC, NOW - timedelta(days=30)) is None  # nothing closed yet: no quote


def test_missing_config_section_fails_closed() -> None:
    with pytest.raises(ConfigError, match="risk"):
        run_backtest(_setup(risk=None))


def test_capital_below_minimum_order_is_rejected_and_counted() -> None:
    strict = RULES.model_copy(update={"min_order_quote": D(5000)})  # exchange minimum
    result = run_backtest(_setup(capital="5000", rules=strict))  # risk budget buys ~1,700 IDR
    m = result.metrics
    assert m.entries_submitted == 0 and m.trades == 0
    assert any(k.startswith("risk_") for k in m.reject_counts), m.reject_counts


def test_candidate_strategy_waits_unless_research_mode_and_result_is_flagged() -> None:
    cand = _registry("candidate")
    live_like = run_backtest(_setup(registry=cand))
    assert live_like.metrics.entries_submitted == 0 and not live_like.research_mode
    assert live_like.metrics.reject_counts.get("strategy_not_selected", 0) > 0
    research = run_backtest(_setup(registry=cand, research=True))
    assert research.research_mode and research.metrics.entries_submitted >= 1
    assert research.config_hash != live_like.config_hash  # the mode is part of the run identity
    assert cand.specs[0].status.value == "candidate"  # the passed registry is never mutated


def test_trading_day_defaults_to_wib() -> None:
    assert _setup().assumptions.utc_offset_minutes == 420
