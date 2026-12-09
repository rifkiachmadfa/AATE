from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from aate.config import ExitConfig, FeeConfig, RiskConfig
from aate.domain import Pair, PairRules, Timeframe
from aate.exits import (
    CandidateKind,
    TargetCode,
    TargetCosts,
    net_reward_risk,
    plan_target,
    required_target,
)
from aate.features.models import (
    FeatureName,
    FeatureSnapshot,
    MissingFeature,
    MissingReason,
    SwingPoint,
)
from aate.risk import RiskEngine, TradeProposal
from aate.strategy.models import Setup

BTC, ETH = Pair.parse("btc_idr"), Pair.parse("eth_idr")
NOW = datetime(2026, 12, 8, 3, 0, tzinfo=UTC)
CFG = ExitConfig(resistance_buffer_atr="0.25", volatility_reach_atr="1.5")
COSTS = TargetCosts(
    taker_fee_percent="0.3", spread_bps="10", entry_slippage_bps="5", exit_slippage_bps="5"
)
MIN_RR = D("1.5")


def setup(**over: object) -> Setup:
    v: dict[str, object] = {
        "setup_id": "s1",
        "pullback_id": "p1",
        "pair": BTC,
        "created_at": NOW,
        "expires_at": NOW + timedelta(minutes=30),
        "pullback_started_at": NOW - timedelta(hours=1),
        "impulse_high": "1100",
        "pullback_low": "985",
        "confirmation_close": "1000",
        "invalidation_price": "980",
        "atr": "10",
        "pullback_depth_atr": "1.5",
    }
    return Setup.model_validate({**v, **over})


def snap(
    tf: Timeframe,
    *,
    atr: str = "40",
    highs: tuple[str, ...] = (),
    pair: Pair = BTC,
    swing_missing: bool = False,
) -> FeatureSnapshot:
    keep = {FeatureName.ATR, FeatureName.SWING}
    missing = [
        MissingFeature(name=n, reason=MissingReason.INSUFFICIENT_HISTORY, have=1, need=2)
        for n in FeatureName
        if n not in keep or (swing_missing and n is FeatureName.SWING)
    ]
    points = tuple(
        SwingPoint(
            open_time=NOW - timedelta(hours=3), price=h, confirmed_at=NOW - timedelta(hours=2)
        )
        for h in highs
    )
    return FeatureSnapshot.model_validate(
        {
            "pair": pair,
            "timeframe": tf,
            "as_of": NOW,
            "last_open_time": NOW - tf.duration,
            "last_close_time": NOW,
            "candles_used": 100,
            "close": "1000",
            "atr": atr,
            "atr_pct": "0.04",
            "swing_highs": () if swing_missing else points,
            "missing": tuple(missing),
        }
    )


def plan(s: Setup | None = None, m15=None, h1=None, costs=COSTS, **kw):
    return plan_target(
        s or setup(),
        m15 or snap(Timeframe.M15),
        h1 or snap(Timeframe.H1, highs=("1200",)),
        costs,
        min_net_reward_risk=kw.pop("min_rr", MIN_RR),
        config=kw.pop("config", CFG),
        **kw,
    )


def test_volatility_target_when_structure_is_farther() -> None:
    r = plan()
    p = r.plan
    assert p is not None, r.reasons
    assert p.target_price == D("1060")  # 1000 + 1.5 * 40, below resistance 1100 - 2.5
    assert p.source is CandidateKind.VOLATILITY
    assert p.stop_price == D("980")  # the invalidation price, untouched
    assert p.net_reward_risk >= MIN_RR
    assert {c.kind for c in p.candidates} == set(CandidateKind)


def test_structure_target_is_chosen_when_it_is_lower_not_larger() -> None:
    p = plan(setup(impulse_high="1060")).plan
    assert p is not None
    assert (p.target_price, p.source) == (D("1057.5"), CandidateKind.STRUCTURE)


def test_resistance_without_room_is_rejected() -> None:
    r = plan(setup(impulse_high="1002"))
    assert r.plan is None and TargetCode.STRUCTURE_NO_ROOM in r.codes


def test_structure_that_cannot_pay_the_net_floor_is_rejected() -> None:
    r = plan(setup(impulse_high="1030"))  # target 1027.5: gross 1.4R, net lower
    assert r.plan is None and TargetCode.NET_RR_TOO_LOW in r.codes


def test_nearest_resistance_wins_across_sources() -> None:
    h1 = snap(Timeframe.H1, highs=("1200", "1060"))  # 1060 is nearer than the impulse high 1100
    p = plan(h1=h1).plan
    assert p is not None and p.target_price == D("1057.5")


def test_no_resistance_falls_back_to_volatility_reach() -> None:
    p = plan(setup(impulse_high="900"), h1=snap(Timeframe.H1)).plan
    assert p is not None and p.source is CandidateKind.VOLATILITY
    assert next(c for c in p.candidates if c.kind is CandidateKind.STRUCTURE).price is None


def test_costs_alone_can_reject() -> None:
    assert plan().plan is not None  # same prices pass with the normal costs
    heavy = COSTS.model_copy(update={"taker_fee_percent": D("1")})
    r = plan(costs=heavy)
    assert r.plan is None and r.codes <= {TargetCode.NET_RR_TOO_LOW, TargetCode.NO_NET_REWARD}


def test_missing_features_and_mismatch_fail_closed() -> None:
    assert TargetCode.FEATURE_MISSING in plan(m15=snap(Timeframe.M15, swing_missing=True)).codes
    assert TargetCode.FEATURE_MISSING in plan(h1=snap(Timeframe.H1, atr="0")).codes
    assert TargetCode.INPUT_MISMATCH in plan(h1=snap(Timeframe.H1, pair=ETH)).codes
    assert TargetCode.INPUT_MISMATCH in plan(m15=snap(Timeframe.H1)).codes


def test_required_target_hits_the_floor_exactly() -> None:
    t = required_target(D("1000"), D("980"), COSTS, MIN_RR)
    rr = net_reward_risk(D("1000"), D("980"), t, COSTS)
    assert rr is not None and abs(rr - MIN_RR) < D("1e-9")


def test_tick_rounding_is_conservative() -> None:
    p = plan(
        setup(confirmation_close="1000.4", invalidation_price="979.6"),
        tick_size=D("5"),
        h1=snap(Timeframe.H1, atr="60"),
    ).plan
    assert p is not None
    assert (p.entry_price, p.stop_price) == (D("1005"), D("975"))  # entry up, stop down
    assert p.target_price % 5 == 0 and p.target_price == D("1095")  # 1005 + 1.5 * 60 = 1095


def test_plan_agrees_with_the_risk_engine() -> None:
    # same prices and costs through the real Risk Engine: net R:R must match
    entry, stop, bid, ask = D("1000000"), D("980000"), D("999900"), D("1000000")
    spread = (ask - bid) / ((bid + ask) / 2) * D(10_000)
    costs = TargetCosts(
        taker_fee_percent="0.3", spread_bps=spread, entry_slippage_bps="2", exit_slippage_bps="2"
    )
    s = setup(
        confirmation_close=entry,
        invalidation_price=stop,
        pullback_low="985000",
        impulse_high="2000000",
        atr="1000",
    )
    cfg = ExitConfig(resistance_buffer_atr="0.25", volatility_reach_atr="1.5")
    p = plan_target(
        s,
        snap(Timeframe.M15),
        snap(Timeframe.H1, atr="40000"),
        costs,
        min_net_reward_risk=MIN_RR,
        config=cfg,
        tick_size=D(1),
    ).plan
    assert p is not None
    risk_cfg = RiskConfig.model_validate(
        {
            "risk_per_trade_percent": "0.5",
            "max_open_risk_percent": "1",
            "max_concurrent_positions": 2,
            "entries_soft_target": 3,
            "entries_hard_cap": 5,
            "daily_loss_limit_percent": "2",
            "min_net_reward_risk": "1.5",
            "min_net_reward_risk_above_soft": "2",
            "max_spread_bps": 25,
            "max_slippage_bps": 20,
        }
    )
    from datetime import date

    from aate.risk import RiskContext

    prop = TradeProposal.model_validate(
        {
            "pair": BTC,
            "setup_id": "s1",
            "pullback_id": "p1",
            "strategy_id": "trend_pullback",
            "strategy_version": "1",
            "created_at": NOW,
            "expires_at": NOW + timedelta(minutes=30),
            "entry_price": p.entry_price,
            "stop_price": p.stop_price,
            "target_price": p.target_price,
            "best_bid": bid,
            "best_ask": ask,
            "est_entry_slippage_bps": "2",
            "est_exit_slippage_bps": "2",
        }
    )
    ctx = RiskContext.model_validate(
        {
            "now": NOW,
            "trading_day": date(2026, 12, 8),
            "equity": "1000000",
            "start_of_day_equity": "1000000",
            "realized_net_pnl_today": "0",
            "unrealized_net_pnl_today": "0",
            "available_quote": "1000000",
            "entries_today": 0,
            "reconciliation_clean": True,
            "unknown_order_count": 0,
        }
    )
    rules = PairRules(
        pair=BTC, price_precision=0, volume_precision=8, min_order_base="0", min_order_quote="10000"
    )
    d = RiskEngine(risk_cfg, FeeConfig(maker_fee_percent="0.2", taker_fee_percent="0.3")).assess(
        prop, rules, ctx
    )
    assert d.approved is not None, d.reasons
    assert abs(d.approved.net_reward_risk - p.net_reward_risk) < D("1e-9")
