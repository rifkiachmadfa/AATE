from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import pytest

from aate.config import FeeConfig, RiskConfig
from aate.domain import Pair, PairRules
from aate.risk import (
    ApprovedEntry,
    DailyLossBreaker,
    PositionRisk,
    RejectCode,
    RiskContext,
    RiskEngine,
    TradeProposal,
)

BTC, ETH = Pair.parse("btc_idr"), Pair.parse("eth_idr")
NOW = datetime(2026, 12, 8, 3, 0, tzinfo=UTC)
CFG = RiskConfig.model_validate(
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
FEES = FeeConfig(maker_fee_percent="0.2", taker_fee_percent="0.3")  # test values, not real fees
RULES = PairRules(
    pair=BTC, price_precision=0, volume_precision=8, min_order_base="0", min_order_quote="10000"
)


def proposal(**over: object) -> TradeProposal:
    v: dict[str, object] = {
        "pair": BTC,
        "setup_id": "s1",
        "pullback_id": "p1",
        "strategy_id": "trend_pullback",
        "strategy_version": "1",
        "created_at": NOW,
        "expires_at": NOW + timedelta(minutes=30),
        "entry_price": "1000000",
        "stop_price": "980000",
        "target_price": "1050000",
        "best_bid": "999900",
        "best_ask": "1000000",
        "est_entry_slippage_bps": "2",
        "est_exit_slippage_bps": "2",
    }
    return TradeProposal.model_validate({**v, **over})


def context(**over: object) -> RiskContext:
    v: dict[str, object] = {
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
    return RiskContext.model_validate({**v, **over})


def assess(p: TradeProposal | None = None, c: RiskContext | None = None, rules: PairRules = RULES):
    return RiskEngine(CFG, FEES).assess(p or proposal(), rules, c or context())


def test_approval_respects_risk_budget_and_net_rr() -> None:
    decision = assess()
    a = decision.approved
    assert a is not None, decision.reasons
    assert a.risk_amount <= D("5000")  # 0.5% of 1,000,000
    assert a.net_reward_risk >= D("1.5")
    assert a.cash_required <= D("1000000")


def test_approved_entry_cannot_be_edited() -> None:
    a = assess().approved
    assert a is not None
    with pytest.raises(ValueError, match="authorization_id"):
        ApprovedEntry.model_validate({**a.model_dump(), "quantity": a.quantity * 2})


def test_costs_can_make_a_trade_unviable() -> None:
    # gross R:R is 1.6 but fees, spread and slippage push it below 1.5
    d = assess(proposal(target_price="1032000"))
    assert RejectCode.NET_RR_TOO_LOW in d.codes


def test_min_order_above_risk_budget_is_rejected_not_enlarged() -> None:
    rules = RULES.model_copy(update={"min_order_base": D("1")})
    assert RejectCode.MIN_ORDER_EXCEEDS_RISK_BUDGET in assess(rules=rules).codes


def test_insufficient_funds_rejects() -> None:
    assert RejectCode.INSUFFICIENT_FUNDS in assess(c=context(available_quote="5000")).codes


@pytest.mark.parametrize(
    ("over", "code"),
    [
        ({"reconciliation_clean": False}, RejectCode.RECONCILIATION_NOT_CLEAN),
        ({"unknown_order_count": 1}, RejectCode.UNKNOWN_ORDER_STATE),
        ({"entries_today": 5}, RejectCode.ENTRIES_HARD_CAP),
        ({"realized_net_pnl_today": "-20000"}, RejectCode.DAILY_LOSS_BREAKER),
        ({"open_positions": [PositionRisk(pair=BTC, risk_amount=1)]}, RejectCode.PAIR_ALREADY_HELD),
        (
            {"open_positions": [PositionRisk(pair=ETH, risk_amount=1)] * 2},
            RejectCode.MAX_POSITIONS,
        ),
        (
            {"open_positions": [PositionRisk(pair=ETH, risk_amount=D("6000"))]},
            RejectCode.OPEN_RISK_LIMIT,
        ),
    ],
)
def test_gates_reject(over: dict[str, object], code: RejectCode) -> None:
    d = assess(c=context(**over))
    assert not d.is_approved and code in d.codes


def test_unrealized_loss_counts_toward_breaker() -> None:
    assert (
        RejectCode.DAILY_LOSS_BREAKER in assess(c=context(unrealized_net_pnl_today="-20000")).codes
    )


def test_above_soft_target_needs_higher_rr() -> None:
    p = proposal(target_price="1055000")  # net R:R about 1.83: between 1.5 and 2
    assert assess(p, context(entries_today=2)).is_approved
    assert RejectCode.NET_RR_TOO_LOW in assess(p, context(entries_today=3)).codes


def test_expired_wide_spread_and_slippage_reject() -> None:
    assert RejectCode.PROPOSAL_EXPIRED in assess(c=context(now=NOW + timedelta(hours=1))).codes
    assert RejectCode.SPREAD_TOO_WIDE in assess(proposal(best_bid="990000")).codes
    assert RejectCode.SLIPPAGE_TOO_HIGH in assess(proposal(est_exit_slippage_bps="30")).codes


def test_breaker_latches_for_the_day_and_resets_next_day() -> None:
    b = DailyLossBreaker(D("2"))
    d1, d2 = date(2026, 12, 8), date(2026, 12, 9)
    assert not b.evaluate(d1, D("1000000"), D("-19999"))
    assert b.evaluate(d1, D("1000000"), D("-20000"))
    assert b.evaluate(d1, D("1000000"), D("0"))  # recovery does not unblock
    assert b.evaluate(date(2026, 12, 7), D("1000000"), D("0"))  # clock went backwards
    assert not b.evaluate(d2, D("1000000"), D("0"))
