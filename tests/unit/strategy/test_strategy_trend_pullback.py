"""Trend-Pullback pattern, context gates, anti-FOMO and WAIT output (M2c)."""

from datetime import timedelta

import pytest
from strategy_helpers import (
    BASE_15M,
    BTC,
    ETH,
    M15,
    NOW,
    PULLBACK,
    RISE,
    ZIGZAG_1H,
    D,
    evaluate,
    h1,
    m15,
    regime,
)

from aate.regime import Regime
from aate.strategy import Action, Decision, WaitCode

HOLD = (1385, 1390, 1380, 1388)  # closes above the fast EMA after the reclaim


def test_setup_values() -> None:
    result = evaluate()
    assert result.action is Action.SETUP and result.reasons == ()
    setup = result.setup
    assert setup is not None
    assert setup.pair == BTC and setup.strategy_id == "trend_pullback"
    assert setup.impulse_high == 1393 and setup.pullback_low == 1365
    assert setup.confirmation_close == 1385
    assert setup.created_at == NOW
    assert setup.expires_at == NOW + 2 * M15.duration
    assert setup.pullback_started_at == NOW - 3 * M15.duration
    assert setup.invalidation_price == setup.pullback_low - D("0.5") * setup.atr
    assert setup.pullback_depth_atr == (1393 - 1365) / setup.atr


def test_setup_is_deterministic_across_candles_within_its_lifetime() -> None:
    first = evaluate()
    again = evaluate()
    later = evaluate(m15([HOLD]), at=NOW + M15.duration)
    assert first == again
    assert later.setup == first.setup  # identical object, not merely the same id


def test_setup_numbers_do_not_depend_on_a_sliding_history_window() -> None:
    first = evaluate(m15()[-30:], window=30)
    later = evaluate(m15([HOLD])[-30:], at=NOW + M15.duration, window=30)
    assert first.setup is not None
    assert later.setup == first.setup


def test_a_wide_candle_leaving_the_history_does_not_change_the_setup() -> None:
    # A very wide candle near the old edge of the 30-candle window: it enters the ATR seed only
    # if the calculation window is allowed to differ between the two evaluations.
    bars = list(BASE_15M)
    o, _, _, c = bars[-29]
    bars[-29] = (o, c + 500, o - 500, c)
    first = evaluate(m15(bars=bars)[-30:], window=30)
    later = evaluate(m15([HOLD], bars=bars)[-30:], at=NOW + M15.duration, window=30)
    assert first.setup is not None
    assert later.setup == first.setup


def test_setup_expires() -> None:
    result = evaluate(m15([HOLD, (1388, 1392, 1384, 1390)]), at=NOW + 2 * M15.duration)
    assert result.action is Action.WAIT
    assert result.codes == {WaitCode.CONFIRMATION_STALE}


def test_forming_and_future_candles_are_ignored() -> None:
    with_future = m15([(1385, 9000, 100, 200), (200, 9000, 100, 8000)])
    assert evaluate(with_future) == evaluate()


def test_rising_price_without_a_pullback_is_not_a_signal() -> None:
    result = evaluate(m15(bars=RISE))
    assert result.action is Action.WAIT
    assert WaitCode.CONFIRMATION_STALE in result.codes


def test_no_reclaim_yet() -> None:
    result = evaluate(m15(bars=[*RISE, *PULLBACK]))
    assert result.codes == {WaitCode.CONFIRMATION_MISSING}


@pytest.mark.parametrize(
    ("override", "code"),
    [
        ({"min_pullback_depth_atr": "3"}, WaitCode.PULLBACK_TOO_SHALLOW),
        ({"max_pullback_depth_atr": "1.2"}, WaitCode.PULLBACK_TOO_DEEP),
        ({"pullback_max_candles": 2}, WaitCode.PULLBACK_TOO_LONG),
        ({"max_extension_ema_atr": "0.1"}, WaitCode.EXTENDED_FROM_EMA),
        ({"max_extension_vwap_atr": "1"}, WaitCode.EXTENDED_FROM_VWAP),
    ],
)
def test_limits(override: dict[str, object], code: WaitCode) -> None:
    result = evaluate(**override)
    assert result.action is Action.WAIT
    assert result.codes == {code}


def test_extension_is_measured_on_the_newest_close() -> None:
    # The setup was fine at the reclaim; price then runs away within the lifetime.
    result = evaluate(m15([(1385, 1432, 1384, 1430)]), at=NOW + M15.duration)
    assert result.codes == {WaitCode.EXTENDED_FROM_EMA}


def test_close_far_below_slow_ema_breaks_the_value_zone() -> None:
    bars = [*RISE, (1390, 1391, 1320, 1325), (1325, 1395, 1322, 1390)]
    result = evaluate(m15(bars=bars), max_pullback_depth_atr="10", max_extension_ema_atr="10")
    assert WaitCode.VALUE_ZONE_BROKEN in result.codes


def test_long_slide_breaks_the_15m_trend() -> None:
    slide = [(1390 - 8 * i, 1391 - 8 * i, 1380 - 8 * i, 1382 - 8 * i) for i in range(6)]
    bars = [*RISE, *slide, (1342, 1366, 1341, 1362)]
    result = evaluate(
        m15(bars=bars),
        max_pullback_depth_atr="10",
        value_zone_break_atr="10",
        max_extension_ema_atr="10",
    )
    assert result.codes == {WaitCode.TREND_15M_BROKEN}


def test_invalidation_touched_after_confirmation() -> None:
    result = evaluate(m15([(1385, 1390, 1300, 1388)]), at=NOW + M15.duration)
    assert WaitCode.INVALIDATION_BREACHED in result.codes


@pytest.mark.parametrize("label", [r for r in Regime if r is not Regime.TREND_UP])
def test_only_trend_up_can_produce_a_setup(label: Regime) -> None:
    result = evaluate(reg=regime(label))
    assert result.codes == {WaitCode.REGIME_NOT_TREND_UP}


@pytest.mark.parametrize("bad", [regime(pair=ETH), regime(at=NOW - M15.duration)])
def test_regime_for_another_pair_or_instant_is_refused(bad: object) -> None:
    result = evaluate(reg=bad)  # type: ignore[arg-type]
    assert result.codes == {WaitCode.REGIME_INPUT_MISMATCH}


@pytest.mark.parametrize(
    "closes",
    [
        [500 - c for c in ZIGZAG_1H],  # lower highs and lower lows
        ZIGZAG_1H[:6],  # not enough pivots
    ],
)
def test_1h_structure_must_be_confirmed(closes: list[int]) -> None:
    result = evaluate(c1h=h1(closes))
    assert WaitCode.STRUCTURE_UNCONFIRMED in result.codes


@pytest.mark.parametrize(
    "closes",
    [
        # higher low (150 > 130) but LOWER high (167 < 172)
        [*ZIGZAG_1H[:16], 155, 160, 165, 155, 152],
        # higher high (170 > 150) but LOWER low (120 < 130)
        [*ZIGZAG_1H[:14], 140, 120, 150, 165],
    ],
)
def test_1h_needs_both_a_higher_high_and_a_higher_low(closes: list[int]) -> None:
    result = evaluate(c1h=h1(closes))
    assert result.codes == {WaitCode.STRUCTURE_UNCONFIRMED}


def test_1h_close_below_last_swing_low_breaks_structure() -> None:
    result = evaluate(c1h=h1([*ZIGZAG_1H, 120]))
    assert WaitCode.STRUCTURE_BROKEN in result.codes


def test_bad_candles_give_wait_not_an_exception() -> None:
    gappy = m15()
    del gappy[-5]
    assert evaluate(gappy).codes == {WaitCode.DATA_INVALID}
    stale = evaluate(m15(), at=NOW + timedelta(hours=1), reg=regime(at=NOW + timedelta(hours=1)))
    assert stale.codes == {WaitCode.DATA_INVALID}


def test_short_history_gives_wait() -> None:
    result = evaluate(m15()[-8:])
    assert WaitCode.FEATURE_MISSING in result.codes


def test_window_too_small_is_a_caller_bug() -> None:
    with pytest.raises(ValueError, match="window_candles"):
        evaluate(window=15)


def test_every_failing_gate_is_reported() -> None:
    result = evaluate(
        reg=regime(Regime.RANGE), state=None, max_extension_ema_atr="0.1",
        min_pullback_depth_atr="3",
    )  # fmt: skip
    assert result.codes == {
        WaitCode.REGIME_NOT_TREND_UP,
        WaitCode.REENTRY_STATE_UNKNOWN,
        WaitCode.EXTENDED_FROM_EMA,
        WaitCode.PULLBACK_TOO_SHALLOW,
    }


def test_a_decision_defaults_to_wait_and_needs_a_reason() -> None:
    with pytest.raises(ValueError):
        Decision(pair=BTC, decision_time=NOW)
    with pytest.raises(ValueError):
        Decision(pair=BTC, decision_time=NOW, action=Action.SETUP)


def test_setup_carries_no_order_fields() -> None:
    setup = evaluate().setup
    assert setup is not None
    assert not {"quantity", "size", "target", "side"} & set(type(setup).model_fields)
