"""Target engine (M6a). Pure: no network, no orders, no clock.

Three candidates are built from the setup, the 15m/1h features and the configured costs:
- STRUCTURE: nearest resistance above entry (1h/15m swing highs and the setup's impulse high),
  minus ``resistance_buffer_atr`` x 15m ATR;
- VOLATILITY: entry + ``volatility_reach_atr`` x 1h ATR;
- R_MULTIPLE: the cheapest price that meets the net reward:risk floor after costs (reference
  only; it never raises the target).
The target is the LOWER of structure and volatility, never the largest. If it misses the net
R:R floor the trade is rejected: no structure support means no trade. The stop is the setup's
invalidation price and is never moved. All numbers are hypotheses (ADR-023).
"""

from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from aate.config.models import ExitConfig
from aate.domain.marketdata import Timeframe
from aate.exits.models import (
    CandidateKind,
    TargetCandidate,
    TargetCode,
    TargetCosts,
    TargetPlan,
    TargetReason,
    TargetResult,
)
from aate.features.models import FeatureName, FeatureSnapshot
from aate.strategy.models import Setup

_BPS = Decimal(10_000)
_HUNDRED = Decimal(100)


def _round(value: Decimal, step: Decimal, mode: str) -> Decimal:
    return (value / step).to_integral_value(rounding=mode) * step


def _economics(
    entry: Decimal, stop: Decimal, target: Decimal, costs: TargetCosts
) -> tuple[Decimal, Decimal]:
    """(gain, loss) per unit of base currency; same formula as ``RiskEngine.assess``."""
    fee = costs.taker_fee_percent / _HUNDRED
    exit_adverse = (costs.exit_slippage_bps + costs.spread_bps / 2) / _BPS
    cost_in = entry * (1 + costs.entry_slippage_bps / _BPS) * (1 + fee)
    loss = cost_in - stop * (1 - exit_adverse) * (1 - fee)
    gain = target * (1 - exit_adverse) * (1 - fee) - cost_in
    return gain, loss


def unit_risk(entry: Decimal, stop: Decimal, costs: TargetCosts) -> Decimal:
    """Net loss per unit if the stop fills (the "1R" of a trade)."""
    return _economics(entry, stop, stop, costs)[1]


def realized_unit_pnl(entry: Decimal, exit_price: Decimal, costs: TargetCosts) -> Decimal:
    """Net PnL per unit of a long entered at ``entry`` and sold at ``exit_price``."""
    return _economics(entry, entry, exit_price, costs)[0]


def net_reward_risk(
    entry: Decimal, stop: Decimal, target: Decimal, costs: TargetCosts
) -> Decimal | None:
    """Net reward:risk after costs, or None if the target does not cover them."""
    gain, loss = _economics(entry, stop, target, costs)
    if gain <= 0 or loss <= 0:
        return None
    return gain / loss


def required_target(entry: Decimal, stop: Decimal, costs: TargetCosts, min_rr: Decimal) -> Decimal:
    """Lowest target price (before tick rounding) whose net reward:risk equals ``min_rr``."""
    fee = costs.taker_fee_percent / _HUNDRED
    exit_adverse = (costs.exit_slippage_bps + costs.spread_bps / 2) / _BPS
    cost_in = entry * (1 + costs.entry_slippage_bps / _BPS) * (1 + fee)
    loss = cost_in - stop * (1 - exit_adverse) * (1 - fee)
    return (cost_in + min_rr * loss) / ((1 - exit_adverse) * (1 - fee))


def _reject(code: TargetCode, detail: str) -> TargetResult:
    return TargetResult(reasons=(TargetReason(code=code, detail=detail),))


def plan_target(
    setup: Setup,
    snapshot_15m: FeatureSnapshot,
    snapshot_1h: FeatureSnapshot,
    costs: TargetCosts,
    *,
    min_net_reward_risk: Decimal,
    config: ExitConfig,
    entry_price: Decimal | None = None,
    tick_size: Decimal | None = None,
) -> TargetResult:
    """Pick a target for ``setup`` or reject. ``entry_price`` defaults to the confirmation
    close; ``tick_size`` rounds the way the Risk Engine does (entry up, stop and target down)."""
    for snap, tf in ((snapshot_15m, Timeframe.M15), (snapshot_1h, Timeframe.H1)):
        if snap.pair != setup.pair or snap.timeframe is not tf:
            return _reject(TargetCode.INPUT_MISMATCH, f"expected {setup.pair.id} {tf.value}")
    if not snapshot_15m.is_available(FeatureName.SWING) or not snapshot_1h.is_available(
        FeatureName.SWING, FeatureName.ATR
    ):
        return _reject(TargetCode.FEATURE_MISSING, "swing (15m, 1h) or 1h ATR unavailable")
    atr_1h = snapshot_1h.atr
    if atr_1h is None or atr_1h <= 0:
        return _reject(TargetCode.FEATURE_MISSING, "1h ATR is zero")

    entry = entry_price if entry_price is not None else setup.confirmation_close
    stop = setup.invalidation_price
    if tick_size is not None:
        entry = _round(entry, tick_size, ROUND_CEILING)
        stop = _round(stop, tick_size, ROUND_FLOOR)
    if stop <= 0 or not stop < entry:
        return _reject(TargetCode.INVALID_PRICES, f"stop {stop}, entry {entry}")

    def floor(price: Decimal) -> Decimal:
        return price if tick_size is None else _round(price, tick_size, ROUND_FLOOR)

    # --- candidates -------------------------------------------------------------------------
    levels = [setup.impulse_high]
    levels += [p.price for p in (*snapshot_15m.swing_highs, *snapshot_1h.swing_highs)]
    above = [lv for lv in levels if lv > entry]
    structure: Decimal | None = None
    if above:
        resistance = min(above)
        structure = floor(resistance - config.resistance_buffer_atr * setup.atr)
        if structure <= entry:
            return _reject(
                TargetCode.STRUCTURE_NO_ROOM,
                f"resistance {resistance} leaves no room above entry {entry} after the buffer",
            )
    volatility = floor(entry + config.volatility_reach_atr * atr_1h)

    candidates = [
        TargetCandidate(
            kind=CandidateKind.STRUCTURE,
            price=structure,
            note="nearest resistance minus ATR buffer"
            if structure is not None
            else "no resistance above entry",
        ),
        TargetCandidate(kind=CandidateKind.VOLATILITY, price=volatility, note="entry + k x 1h ATR"),
    ]
    needed = required_target(entry, stop, costs, min_net_reward_risk)
    if tick_size is not None:
        needed = _round(needed, tick_size, ROUND_CEILING)
    candidates.append(
        TargetCandidate(
            kind=CandidateKind.R_MULTIPLE,
            price=needed,
            note=f"lowest price meeting net R:R {min_net_reward_risk}; reference only",
        )
    )

    # --- choose the most conservative, then test it -----------------------------------------
    if structure is not None and structure <= volatility:
        target, source = structure, CandidateKind.STRUCTURE
    else:
        target, source = volatility, CandidateKind.VOLATILITY
    rr = net_reward_risk(entry, stop, target, costs)
    if rr is None:
        return _reject(TargetCode.NO_NET_REWARD, f"target {target} does not cover costs")
    if rr < min_net_reward_risk:
        return _reject(
            TargetCode.NET_RR_TOO_LOW,
            f"{source.value} target {target} gives net R:R {rr:.2f} < {min_net_reward_risk}; "
            f"needs {needed}",
        )
    return TargetResult(
        plan=TargetPlan(
            pair=setup.pair,
            setup_id=setup.setup_id,
            entry_price=entry,
            stop_price=stop,
            target_price=target,
            source=source,
            candidates=tuple(candidates),
            net_reward_risk=rr,
            required_net_reward_risk=min_net_reward_risk,
        )
    )
