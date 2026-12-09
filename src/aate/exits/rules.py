"""Open-position exit rules (M6b): trailing stop and time stop. Pure; nothing is persisted or
sent here (wiring into the Position Manager is M6d and needs its own approval).

Both rules are OFF by default. ``build_exit_rules`` enables a configured rule in ``backtest``
mode whatever its status (candidates may be evaluated offline) but in ``live`` mode only when
its status is ``validated`` (which requires ``evidence_ref``). The stop can only rise: it is
never below the initial stop, and a computed level at or below the current stop changes nothing.
"""

from decimal import ROUND_FLOOR, Decimal
from typing import Literal

from aate.config.models import ExitConfig
from aate.exits.models import (
    ExitRuleCode,
    ExitRuleResult,
    ExitRules,
    OpenPositionView,
    TimeStopRule,
    TrailingRule,
)


def build_exit_rules(config: ExitConfig | None, mode: Literal["backtest", "live"]) -> ExitRules:
    """Rules allowed to run in ``mode``. No config means no rules."""
    if config is None:
        return ExitRules()

    def allowed(status: str) -> bool:
        return mode == "backtest" or status == "validated"

    trailing = config.trailing
    time_stop = config.time_stop
    return ExitRules(
        trailing=(
            TrailingRule(activation_r=trailing.activation_r, trail_atr=trailing.trail_atr)
            if trailing is not None and allowed(trailing.status)
            else None
        ),
        time_stop=(
            TimeStopRule(max_candles=time_stop.max_candles)
            if time_stop is not None and allowed(time_stop.status)
            else None
        ),
    )


def ratchet_stop(current: Decimal, proposed: Decimal) -> Decimal:
    """The only way a stop level may change: it takes the higher of the two."""
    return max(current, proposed)


def evaluate_trailing(
    position: OpenPositionView, rule: TrailingRule, *, tick_size: Decimal | None = None
) -> tuple[Decimal | None, ExitRuleCode]:
    """Return (new_stop or None, reason). ``new_stop`` is strictly above the current stop."""
    risk = position.entry_price - position.initial_stop  # > 0 by the position's validation
    if position.high_water < position.entry_price + rule.activation_r * risk:
        return None, ExitRuleCode.TRAILING_NOT_ACTIVE
    if position.atr is None or position.atr <= 0:
        return None, ExitRuleCode.TRAILING_ATR_MISSING
    level = position.high_water - rule.trail_atr * position.atr
    if tick_size is not None:
        level = (level / tick_size).to_integral_value(rounding=ROUND_FLOOR) * tick_size
    if level <= 0 or ratchet_stop(position.current_stop, level) == position.current_stop:
        return None, ExitRuleCode.TRAILING_NO_RAISE
    return level, ExitRuleCode.TRAILING_RAISED


def evaluate_exit_rules(
    position: OpenPositionView, rules: ExitRules, *, tick_size: Decimal | None = None
) -> ExitRuleResult:
    """Apply the active rules to one open position. With no active rule nothing changes."""
    codes: list[ExitRuleCode] = []
    new_stop: Decimal | None = None
    if rules.trailing is not None:
        new_stop, code = evaluate_trailing(position, rules.trailing, tick_size=tick_size)
        codes.append(code)
    time_exit = rules.time_stop is not None and position.candles_held >= rules.time_stop.max_candles
    if time_exit:
        codes.append(ExitRuleCode.TIME_STOP)
    return ExitRuleResult(new_stop=new_stop, time_exit=time_exit, codes=tuple(codes))
