"""Offline replay of historical setups under several exit variants (M6c). Pure and
deterministic: candles in, report data out. No network, no orders, no persistence.

Pessimistic conventions (same spirit as ``aate.ml.labels``):
- A setup decided at ``t`` is entered with a LIMIT buy at the planned entry price, valid for the
  candle opening at ``t`` only. It fills only if that candle's low reaches the price, and it fills
  AT the price (no price improvement). Otherwise it is counted as unfilled.
- Stop and target are checked against each candle using the stop level at the START of that
  candle. If one candle touches both, the STOP is assumed first. A candle opening at or below the
  stop exits at that open (gap). A target exits at the target price (no gap bonus).
- A trailing stop is evaluated on the candle's close and applies from the next candle.
- Hitting ``horizon_candles`` exits at that candle's close (TIMEOUT). Data ending first leaves
  the trade UNRESOLVED and it is excluded and counted.
- Costs: the same taker-fee/spread/slippage model as the Risk Engine. Net R = realized net PnL
  divided by the net loss at the initial stop.
- One position per pair at a time, per variant. Stop-out cooldowns are NOT replayed.
Results are a report on assumptions, never a profitability claim.
"""

from bisect import bisect_right
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from enum import StrEnum
from typing import Literal

from pydantic import Field

from aate.config.models import ExitConfig, FeaturesConfig, RegimeConfig, TrendPullbackConfig
from aate.config.models import ReentryConfig as ReentryCfg
from aate.domain.base import DomainModel
from aate.domain.errors import DataValidationError
from aate.domain.market import Pair
from aate.domain.marketdata import Candle, OrderBook, OrderBookLevel, Timeframe
from aate.domain.types import NonNegDec, PositiveDec, UtcDatetime
from aate.exits.models import ExitRules, OpenPositionView, TargetCosts
from aate.exits.rules import build_exit_rules, evaluate_exit_rules
from aate.exits.target import net_reward_risk, plan_target, realized_unit_pnl, unit_risk
from aate.features import compute_snapshot
from aate.features.models import FeatureSnapshot
from aate.regime import Regime, RegimeResult
from aate.regime.detector import detect_regime_from_candles
from aate.strategy import evaluate_trend_pullback
from aate.strategy.models import Action, ReentryState, Setup

RegimeFn = Callable[[datetime, Mapping[Timeframe, Sequence[Candle]]], RegimeResult]
VARIANTS = ("fixed_target", "structure", "structure_trailing", "structure_trailing_time")


class ReplayAssumptions(DomainModel):
    """Every value is an explicit assumption (no defaults): historical spread and slippage are
    not in candle data."""

    spread_bps: NonNegDec
    entry_slippage_bps: NonNegDec
    exit_slippage_bps: NonNegDec
    horizon_candles: int = Field(gt=0)  # hard cap on holding time, in 15m candles
    fixed_target_r: PositiveDec  # baseline: target = entry + this x (entry - stop), gross
    window_candles: int = Field(gt=0)
    tick_size: PositiveDec | None = None


class ExitReason(StrEnum):
    STOP = "stop"
    TRAILING_STOP = "trailing_stop"
    TARGET = "target"
    TIME_STOP = "time_stop"
    TIMEOUT = "timeout"


class SimTrade(DomainModel):
    pair: Pair
    setup_id: str
    decision_time: UtcDatetime
    exit_time: UtcDatetime
    entry_price: PositiveDec
    stop_price: PositiveDec
    target_price: PositiveDec
    exit_price: PositiveDec
    exit_reason: ExitReason
    candles_held: int
    net_r: Decimal


class Signal(DomainModel):
    """One Trend-Pullback setup found in history, with the features the target engine needs."""

    setup: Setup
    snapshot_15m: FeatureSnapshot
    snapshot_1h: FeatureSnapshot
    index: int  # index in the 15m series of the confirmation candle


class VariantResult(DomainModel):
    name: str
    trades: tuple[SimTrade, ...] = ()
    target_rejections: dict[str, int] = {}
    blocked: int = 0  # signal skipped: a position of this variant was still open
    unfilled: int = 0
    unresolved: int = 0


class ReplayResult(DomainModel):
    decision_points: int
    trend_up_points: int
    signals: int
    variants: tuple[VariantResult, ...]


def _costs(fee_percent: Decimal, a: ReplayAssumptions) -> TargetCosts:
    return TargetCosts(
        taker_fee_percent=fee_percent,
        spread_bps=a.spread_bps,
        entry_slippage_bps=a.entry_slippage_bps,
        exit_slippage_bps=a.exit_slippage_bps,
    )


def simulate_trade(
    *,
    pair: Pair,
    setup_id: str,
    decision_time: datetime,
    entry: Decimal,
    stop: Decimal,
    target: Decimal,
    atr: Decimal,
    future: Sequence[Candle],  # future[0] is the candle opening at decision_time
    costs: TargetCosts,
    rules: ExitRules,
    horizon: int,
    tick_size: Decimal | None = None,
) -> tuple[Literal["trade", "unfilled", "unresolved"], SimTrade | None]:
    if not future or future[0].low > entry:
        return ("unfilled", None) if future else ("unresolved", None)
    risk = unit_risk(entry, stop, costs)
    current_stop, high_water = stop, entry

    def done(i: int, price: Decimal, reason: ExitReason) -> tuple[Literal["trade"], SimTrade]:
        pnl = realized_unit_pnl(entry, price, costs)
        return "trade", SimTrade(
            pair=pair, setup_id=setup_id, decision_time=decision_time,
            exit_time=future[i].close_time, entry_price=entry, stop_price=stop,
            target_price=target, exit_price=price, exit_reason=reason,
            candles_held=i + 1, net_r=pnl / risk,
        )  # fmt: skip

    for i, c in enumerate(future[:horizon]):
        stop_reason = ExitReason.TRAILING_STOP if current_stop > stop else ExitReason.STOP
        if c.open <= current_stop:
            return done(i, c.open, stop_reason)
        if c.low <= current_stop:
            return done(i, current_stop, stop_reason)
        if c.high >= target:
            return done(i, target, ExitReason.TARGET)
        high_water = max(high_water, c.high)
        view = OpenPositionView(
            entry_price=entry, initial_stop=stop, current_stop=current_stop,
            high_water=high_water, candles_held=i + 1, atr=atr,
        )  # fmt: skip
        res = evaluate_exit_rules(view, rules, tick_size=tick_size)
        if res.time_exit:
            return done(i, c.close, ExitReason.TIME_STOP)
        if i + 1 == horizon:
            return done(i, c.close, ExitReason.TIMEOUT)
        if res.new_stop is not None:
            current_stop = res.new_stop
    return "unresolved", None


def make_regime_fn(
    regime_config: RegimeConfig,
    features_config: FeaturesConfig,
    assumptions: ReplayAssumptions,
    pair: Pair,
) -> RegimeFn:
    """Regime from candles with a SYNTHETIC order book at the assumed spread (history has no
    book). Spread-based ABNORMAL detection is therefore neutralized in replay."""

    def fn(at: datetime, by_tf: Mapping[Timeframe, Sequence[Candle]]) -> RegimeResult:
        last = [c for c in by_tf[Timeframe.M15] if c.close_time <= at][-1].close
        half = last * assumptions.spread_bps / 20_000
        book = OrderBook(
            pair=pair,
            bids=(OrderBookLevel(price=last - half, volume=1),),
            asks=(OrderBookLevel(price=last + half, volume=1),),
            fetched_at=at,
        )
        return detect_regime_from_candles(
            by_tf, book, regime_config, features_config, pair=pair, decision_time=at,
            window_candles=assumptions.window_candles,
            baseline_spread_bps=assumptions.spread_bps,
        )  # fmt: skip

    return fn


def scan_signals(
    candles: Mapping[Timeframe, Sequence[Candle]],
    *,
    pair: Pair,
    tp_config: TrendPullbackConfig,
    reentry_config: ReentryCfg,
    features_config: FeaturesConfig,
    assumptions: ReplayAssumptions,
    regime_fn: RegimeFn,
    start: datetime,
    end: datetime,
) -> tuple[list[Signal], int, int]:
    """Walk every closed 15m candle in [start, end]; return (signals, points, trend_up_points).
    Signals are the first setup of each pullback (later confirmations of it are dropped)."""
    c15, c1h, c4h = (candles[tf] for tf in (Timeframe.M15, Timeframe.H1, Timeframe.H4))
    close1h = [c.close_time for c in c1h]
    close4h = [c.close_time for c in c4h]
    w = assumptions.window_candles
    state = ReentryState(pair=pair, tracking_since=c15[0].open_time)
    signals: list[Signal] = []
    seen: set[str] = set()
    points = trend_up = 0
    for i, c in enumerate(c15):
        t = c.close_time
        if t < start or t > end or i + 1 < features_config.min_candles_ema_slow:
            continue
        w15 = c15[max(0, i + 1 - w) : i + 1]
        n1, n4 = bisect_right(close1h, t), bisect_right(close4h, t)
        by_tf = {
            Timeframe.M15: w15,
            Timeframe.H1: c1h[max(0, n1 - w) : n1],
            Timeframe.H4: c4h[max(0, n4 - w) : n4],
        }
        points += 1
        reg = regime_fn(t, by_tf)
        if reg.regime is not Regime.TREND_UP:
            continue
        trend_up += 1
        decision = evaluate_trend_pullback(
            w15, by_tf[Timeframe.H1], reg, state, tp_config, reentry_config, features_config,
            pair=pair, decision_time=t, window_candles=w,
        )  # fmt: skip
        if decision.action is not Action.SETUP or decision.setup is None:
            continue
        setup = decision.setup
        if setup.pullback_id in seen:
            continue
        seen.add(setup.pullback_id)
        try:
            s15 = compute_snapshot(w15, Timeframe.M15, features_config, as_of=t, window_candles=w)
            s1h = compute_snapshot(
                by_tf[Timeframe.H1], Timeframe.H1, features_config, as_of=t, window_candles=w
            )
        except DataValidationError:
            continue
        signals.append(Signal(setup=setup, snapshot_15m=s15, snapshot_1h=s1h, index=i))
    return signals, points, trend_up


def run_variant(
    name: str,
    signals: Sequence[Signal],
    c15: Sequence[Candle],
    *,
    costs: TargetCosts,
    assumptions: ReplayAssumptions,
    exit_config: ExitConfig,
    min_net_reward_risk: Decimal,
    rules: ExitRules,
) -> VariantResult:
    tick = assumptions.tick_size
    trades: list[SimTrade] = []
    rejected: Counter[str] = Counter()
    blocked = unfilled = unresolved = 0
    free_at: datetime | None = None
    for sig in signals:
        s = sig.setup
        if free_at is not None and s.created_at < free_at:
            blocked += 1
            continue
        if name == "fixed_target":
            entry, stop = s.confirmation_close, s.invalidation_price
            if tick is not None:
                entry = (entry / tick).to_integral_value(ROUND_CEILING) * tick
                stop = (stop / tick).to_integral_value(ROUND_FLOOR) * tick
            if not stop < entry:
                rejected["invalid_prices"] += 1
                continue
            target = entry + assumptions.fixed_target_r * (entry - stop)
            if tick is not None:
                target = (target / tick).to_integral_value(ROUND_FLOOR) * tick
            rr = net_reward_risk(entry, stop, target, costs)
            if rr is None or rr < min_net_reward_risk:
                rejected["net_rr_too_low"] += 1
                continue
        else:
            res = plan_target(
                s, sig.snapshot_15m, sig.snapshot_1h, costs,
                min_net_reward_risk=min_net_reward_risk, config=exit_config, tick_size=tick,
            )  # fmt: skip
            if res.plan is None:
                rejected.update(code.value for code in res.codes)
                continue
            entry, stop, target = res.plan.entry_price, res.plan.stop_price, res.plan.target_price
        status, trade = simulate_trade(
            pair=s.pair, setup_id=s.setup_id, decision_time=s.created_at, entry=entry, stop=stop,
            target=target, atr=s.atr, future=c15[sig.index + 1 :], costs=costs, rules=rules,
            horizon=assumptions.horizon_candles, tick_size=tick,
        )  # fmt: skip
        if trade is None:
            unfilled += status == "unfilled"
            unresolved += status == "unresolved"
            continue
        trades.append(trade)
        free_at = trade.exit_time
    return VariantResult(
        name=name, trades=tuple(trades), target_rejections=dict(rejected), blocked=blocked,
        unfilled=unfilled, unresolved=unresolved,
    )  # fmt: skip


def run_replay(
    candles: Mapping[Timeframe, Sequence[Candle]],
    *,
    pair: Pair,
    tp_config: TrendPullbackConfig,
    reentry_config: ReentryCfg,
    features_config: FeaturesConfig,
    exit_config: ExitConfig,
    taker_fee_percent: Decimal,
    min_net_reward_risk: Decimal,
    assumptions: ReplayAssumptions,
    regime_fn: RegimeFn,
    start: datetime,
    end: datetime,
) -> ReplayResult:
    """Scan once, then evaluate each variant on the same signals. Trailing/time variants run
    only if configured in ``[exits]`` (candidates are allowed: this is backtest mode)."""
    signals, points, trend_up = scan_signals(
        candles, pair=pair, tp_config=tp_config, reentry_config=reentry_config,
        features_config=features_config, assumptions=assumptions, regime_fn=regime_fn,
        start=start, end=end,
    )  # fmt: skip
    costs = _costs(taker_fee_percent, assumptions)
    full = build_exit_rules(exit_config, "backtest")
    plans: dict[str, ExitRules] = {
        "fixed_target": ExitRules(),
        "structure": ExitRules(),
        "structure_trailing": ExitRules(trailing=full.trailing),
        "structure_trailing_time": full,
    }
    skip = set()
    if full.trailing is None:
        skip |= {"structure_trailing", "structure_trailing_time"}
    elif full.time_stop is None:
        skip.add("structure_trailing_time")
    results = tuple(
        run_variant(
            name, signals, candles[Timeframe.M15], costs=costs, assumptions=assumptions,
            exit_config=exit_config, min_net_reward_risk=min_net_reward_risk, rules=plans[name],
        )
        for name in VARIANTS
        if name not in skip
    )  # fmt: skip
    return ReplayResult(
        decision_points=points, trend_up_points=trend_up, signals=len(signals), variants=results
    )
