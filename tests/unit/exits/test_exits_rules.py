from decimal import Decimal as D

import pytest
from pydantic import ValidationError

from aate.config import ExitConfig
from aate.exits import (
    ExitRuleCode,
    ExitRules,
    OpenPositionView,
    TimeStopRule,
    TrailingRule,
    build_exit_rules,
    evaluate_exit_rules,
    evaluate_trailing,
)

BASE = {"resistance_buffer_atr": "0.25", "volatility_reach_atr": "1.5"}
TRAIL = TrailingRule(activation_r="1", trail_atr="2")


def pos(**over: object) -> OpenPositionView:
    v: dict[str, object] = {
        "entry_price": "1000",
        "initial_stop": "980",
        "current_stop": "980",
        "high_water": "1000",
        "candles_held": 0,
        "atr": "10",
    }
    return OpenPositionView.model_validate({**v, **over})


def cfg(**extra: object) -> ExitConfig:
    return ExitConfig.model_validate({**BASE, **extra})


def test_rules_are_off_by_default() -> None:
    assert build_exit_rules(None, "backtest") == ExitRules()
    for mode in ("backtest", "live"):
        assert build_exit_rules(cfg(), mode) == ExitRules()  # type: ignore[arg-type]
    res = evaluate_exit_rules(pos(high_water="2000", candles_held=999), ExitRules())
    assert res.new_stop is None and not res.time_exit and res.codes == ()


def test_live_runs_only_validated_rules() -> None:
    c = cfg(
        trailing={"status": "candidate", "activation_r": "1", "trail_atr": "2"},
        time_stop={"status": "validated", "evidence_ref": "ADR-xyz", "max_candles": 16},
    )
    bt, live = build_exit_rules(c, "backtest"), build_exit_rules(c, "live")
    assert bt.trailing is not None and bt.time_stop is not None
    assert live.trailing is None and live.time_stop == TimeStopRule(max_candles=16)


def test_validated_rule_needs_evidence() -> None:
    with pytest.raises(ValidationError):
        cfg(trailing={"status": "validated", "activation_r": "1", "trail_atr": "2"})
    with pytest.raises(ValidationError):
        cfg(time_stop={"status": "validated", "evidence_ref": " ", "max_candles": 4})


def test_trailing_waits_for_activation_then_raises() -> None:
    assert evaluate_trailing(pos(high_water="1019"), TRAIL)[1] is ExitRuleCode.TRAILING_NOT_ACTIVE
    stop, code = evaluate_trailing(pos(high_water="1040"), TRAIL)  # 1040 - 2*10
    assert (stop, code) == (D("1020"), ExitRuleCode.TRAILING_RAISED)


def test_trailing_never_lowers_and_fails_closed_without_atr() -> None:
    p = pos(high_water="1040", current_stop="1030")  # candidate 1020 < current 1030
    assert evaluate_trailing(p, TRAIL) == (None, ExitRuleCode.TRAILING_NO_RAISE)
    for atr in (None, "0"):
        assert evaluate_trailing(pos(high_water="1040", atr=atr), TRAIL)[1] is (
            ExitRuleCode.TRAILING_ATR_MISSING
        )


def test_stop_is_monotonic_over_a_path_with_shrinking_and_growing_atr() -> None:
    highs = ["1000", "1025", "1050", "1050", "1080", "1080", "1100"]
    atrs = ["10", "10", "30", "5", "40", "2", "50"]  # wild ATR swings must not drop the stop
    stop, seen = D("980"), []
    for h, a in zip(highs, atrs, strict=True):
        new, _ = evaluate_trailing(pos(high_water=h, current_stop=stop, atr=a), TRAIL)
        if new is not None:
            assert new > stop
            stop = new
        seen.append(stop)
    assert seen == sorted(seen) and seen[0] >= D("980") and seen[-1] > D("980")


def test_tick_rounds_the_trailing_stop_down() -> None:
    stop, _ = evaluate_trailing(pos(high_water="1043", atr="10"), TRAIL, tick_size=D("5"))
    assert stop == D("1020")  # 1043 - 20 = 1023 -> floor to 1020


def test_time_stop_signals_at_the_limit() -> None:
    rules = ExitRules(time_stop=TimeStopRule(max_candles=16))
    assert not evaluate_exit_rules(pos(candles_held=15), rules).time_exit
    r = evaluate_exit_rules(pos(candles_held=16), rules)
    assert r.time_exit and r.codes == (ExitRuleCode.TIME_STOP,) and r.new_stop is None


def test_position_view_rejects_a_widened_stop_or_bad_levels() -> None:
    for bad in ({"current_stop": "970"}, {"initial_stop": "1000"}, {"high_water": "999"}):
        with pytest.raises(ValidationError):
            pos(**bad)
