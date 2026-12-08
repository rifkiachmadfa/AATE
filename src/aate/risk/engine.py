"""Risk Engine (M3a): cost-aware sizing, net reward:risk, exposure limits, daily breaker.

Pure and deterministic; no network. Every rounding goes in the conservative direction (entry up,
stop and target down, quantity down). The engine never enlarges a position to satisfy a minimum
order: if the exchange minimum cannot be met inside the risk budget, the trade is rejected.

Cost model (hypotheses, not validated):
- Fees: the taker fee applies to entry and exit (conservative; limit orders that rest would pay
  the lower maker fee). Fee percent comes from configuration.
- Entry fills at the limit price plus the caller's entry slippage estimate.
- Exit (stop or target) fills at its price minus the exit slippage estimate and half the spread.
"""

from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from aate.config.models import FeeConfig, RiskConfig
from aate.domain.market import PairRules
from aate.risk.breaker import DailyLossBreaker
from aate.risk.models import (
    ApprovedEntry,
    RejectCode,
    RejectReason,
    RiskContext,
    RiskDecision,
    TradeProposal,
    compute_authorization_id,
)

_BPS = Decimal(10_000)
_HUNDRED = Decimal(100)


def _tick(rules: PairRules) -> Decimal:
    return rules.price_increment or Decimal(1).scaleb(-rules.price_precision)


def _round(value: Decimal, step: Decimal, mode: str) -> Decimal:
    return (value / step).to_integral_value(rounding=mode) * step


class RiskEngine:
    def __init__(
        self, config: RiskConfig, fees: FeeConfig, breaker: DailyLossBreaker | None = None
    ) -> None:
        self._cfg = config
        self._fee = fees.taker_fee_percent / _HUNDRED
        self._breaker = breaker or DailyLossBreaker(config.daily_loss_limit_percent)

    def assess(self, proposal: TradeProposal, rules: PairRules, ctx: RiskContext) -> RiskDecision:
        """Approve a sized limit buy or reject with every reason found."""
        cfg = self._cfg
        reasons: list[RejectReason] = []

        def reject(code: RejectCode, detail: str) -> None:
            reasons.append(RejectReason(code=code, detail=detail))

        # --- state and portfolio gates --------------------------------------------------
        if not ctx.reconciliation_clean:
            reject(RejectCode.RECONCILIATION_NOT_CLEAN, "exchange state is not reconciled")
        if ctx.unknown_order_count > 0:
            reject(RejectCode.UNKNOWN_ORDER_STATE, f"{ctx.unknown_order_count} order(s) unknown")
        net_pnl = ctx.realized_net_pnl_today + ctx.unrealized_net_pnl_today
        if self._breaker.evaluate(ctx.trading_day, ctx.start_of_day_equity, net_pnl):
            reject(RejectCode.DAILY_LOSS_BREAKER, "daily loss limit reached; no new entries")
        if ctx.now >= proposal.expires_at:
            reject(RejectCode.PROPOSAL_EXPIRED, "the setup is no longer valid")
        if rules.pair != proposal.pair:
            reject(RejectCode.PAIR_RULES_MISMATCH, "exchange rules belong to another pair")
        if any(p.pair == proposal.pair for p in ctx.open_positions):
            reject(RejectCode.PAIR_ALREADY_HELD, "position or order exists; no averaging down")
        if len(ctx.open_positions) >= cfg.max_concurrent_positions:
            reject(RejectCode.MAX_POSITIONS, f"limit is {cfg.max_concurrent_positions}")
        if ctx.entries_today >= cfg.entries_hard_cap:
            reject(RejectCode.ENTRIES_HARD_CAP, f"{ctx.entries_today} entries today")

        mid = (proposal.best_bid + proposal.best_ask) / 2
        spread_bps = (proposal.best_ask - proposal.best_bid) / mid * _BPS
        if spread_bps > cfg.max_spread_bps:
            reject(RejectCode.SPREAD_TOO_WIDE, f"{spread_bps:.1f} bps > {cfg.max_spread_bps}")
        worst = max(proposal.est_entry_slippage_bps, proposal.est_exit_slippage_bps)
        if worst > cfg.max_slippage_bps:
            reject(RejectCode.SLIPPAGE_TOO_HIGH, f"{worst:.1f} bps > {cfg.max_slippage_bps}")

        # --- prices on the exchange grid, rounded against us -----------------------------
        tick = _tick(rules)
        entry = _round(proposal.entry_price, tick, ROUND_CEILING)
        stop = _round(proposal.stop_price, tick, ROUND_FLOOR)
        target = _round(proposal.target_price, tick, ROUND_FLOOR)
        if stop <= 0 or not stop < entry < target:
            reject(RejectCode.INVALID_PRICES, f"stop {stop}, entry {entry}, target {target}")
            return RiskDecision(reasons=tuple(reasons))

        # --- net economics per unit of base currency -------------------------------------
        fee = self._fee
        exit_adverse = (proposal.est_exit_slippage_bps + spread_bps / 2) / _BPS
        cost_in = entry * (1 + proposal.est_entry_slippage_bps / _BPS) * (1 + fee)
        loss_unit = cost_in - stop * (1 - exit_adverse) * (1 - fee)
        gain_unit = target * (1 - exit_adverse) * (1 - fee) - cost_in
        if gain_unit <= 0:
            reject(RejectCode.NO_NET_REWARD, "target does not cover costs")
            return RiskDecision(reasons=tuple(reasons))
        net_rr = gain_unit / loss_unit  # loss_unit > 0 because stop < entry and costs only add
        required_rr = (
            cfg.min_net_reward_risk_above_soft
            if ctx.entries_today >= cfg.entries_soft_target
            else cfg.min_net_reward_risk
        )
        if net_rr < required_rr:
            reject(RejectCode.NET_RR_TOO_LOW, f"net R:R {net_rr:.2f} < {required_rr}")

        # --- sizing ----------------------------------------------------------------------
        lot = Decimal(1).scaleb(-rules.volume_precision)
        budget = ctx.equity * cfg.risk_per_trade_percent / _HUNDRED
        qty = _round(budget / loss_unit, lot, ROUND_FLOOR)
        if qty < rules.min_order_base or qty * entry < rules.min_order_quote or qty <= 0:
            reject(
                RejectCode.MIN_ORDER_EXCEEDS_RISK_BUDGET,
                f"size {qty} is below the exchange minimum within a risk budget of {budget:.0f}",
            )
        else:
            affordable = _round(ctx.available_quote / cost_in, lot, ROUND_FLOOR)
            qty = min(qty, affordable)
            if qty < rules.min_order_base or qty * entry < rules.min_order_quote or qty <= 0:
                reject(RejectCode.INSUFFICIENT_FUNDS, "available balance cannot fund the order")
            else:
                risk_amount = qty * loss_unit
                committed = sum((p.risk_amount for p in ctx.open_positions), Decimal(0))
                limit = ctx.equity * cfg.max_open_risk_percent / _HUNDRED
                if committed + risk_amount > limit:
                    reject(
                        RejectCode.OPEN_RISK_LIMIT,
                        f"open risk {committed + risk_amount:.0f} > limit {limit:.0f}",
                    )
                if not reasons:
                    return RiskDecision(
                        approved=ApprovedEntry(
                            authorization_id=compute_authorization_id(
                                setup_id=proposal.setup_id,
                                pair=proposal.pair,
                                limit_price=entry,
                                quantity=qty,
                                stop_price=stop,
                                target_price=target,
                            ),
                            pair=proposal.pair,
                            setup_id=proposal.setup_id,
                            pullback_id=proposal.pullback_id,
                            strategy_id=proposal.strategy_id,
                            strategy_version=proposal.strategy_version,
                            approved_at=ctx.now,
                            expires_at=proposal.expires_at,
                            limit_price=entry,
                            quantity=qty,
                            stop_price=stop,
                            target_price=target,
                            risk_amount=risk_amount,
                            expected_net_reward=qty * gain_unit,
                            net_reward_risk=net_rr,
                            cash_required=qty * cost_in,
                        )
                    )
        return RiskDecision(reasons=tuple(reasons))
