import tomllib
from decimal import Decimal
from pathlib import Path

from scanner_helpers import REF, candle_inputs, market, scanner_cfg, snap

from aate.config import RegimeConfig
from aate.domain import Timeframe
from aate.scanner import RejectCode, full_score, prescore

_RAW = tomllib.loads(
    (Path(__file__).resolve().parents[3] / "config" / "aate.example.toml").read_text(),
    parse_float=Decimal,
)
REGIME = RegimeConfig.model_validate(_RAW["regime"])
CFG = scanner_cfg()


def _codes(score) -> set[RejectCode]:  # type: ignore[no-untyped-def]
    return {b.code for b in score.blockers}


def test_full_score_happy_path_has_transparent_components() -> None:
    s = full_score(market(), REF, candle_inputs(), CFG, REGIME)
    assert not s.blocked and s.stage == "full"
    names = {c.name for c in s.components}
    assert names == {
        "momentum",
        "relative_strength",
        "trend_structure",
        "volume_expansion",
        "cost_efficiency",
    }
    gross = sum(c.points for c in s.components)
    assert s.total == gross - sum(p.points for p in s.penalties)
    assert s.total >= CFG.entry_score_threshold
    assert sum(c.weight for c in s.components).quantize(Decimal("0.01")) == 1


def test_overextension_and_pump_penalties_lower_the_score() -> None:
    base = full_score(market(), REF, candle_inputs(), CFG, REGIME)
    stretched = candle_inputs(
        f1h=snap(ema_fast_distance_atr="5", vwap_distance_atr="6"),
    )
    pumped = full_score(
        market(ret_24h_pct=Decimal(30), ret_7d_pct=Decimal(80)), REF, stretched, CFG, REGIME
    )
    assert {p.name for p in pumped.penalties} >= {"overextension_atr", "pump_24h", "pump_7d"}
    assert sum(p.points for p in pumped.penalties) <= CFG.overextension_max_penalty
    assert pumped.total < base.total


def test_cost_above_atr_ratio_blocks() -> None:
    s = full_score(market(), REF, candle_inputs(round_trip_cost_bps=Decimal(90)), CFG, REGIME)
    assert RejectCode.COST_TOO_HIGH in _codes(s)  # 90/200 = 0.45 >= 0.35


def test_pump_and_dump_needs_volume_price_and_spread_together() -> None:
    hot = candle_inputs(f1h=snap(volume_ratio="8"), ret_1h_pct=Decimal(9))
    assert RejectCode.PUMP_AND_DUMP in _codes(
        full_score(market(spread_bps=Decimal(40)), REF, hot, CFG, REGIME)
    )
    # same volume and price move but a normal spread: not blocked
    assert RejectCode.PUMP_AND_DUMP not in _codes(full_score(market(), REF, hot, CFG, REGIME))


def test_4h_downtrend_blocks_spot_only() -> None:
    down = snap(
        Timeframe.H4, close="90", ema_fast="95", ema_slow="100", plus_di="10", minus_di="30"
    )
    s = full_score(market(), REF, candle_inputs(f4h=down), CFG, REGIME)
    assert RejectCode.DOWNTREND in _codes(s)


def test_missing_features_fail_closed() -> None:
    from aate.features.models import FeatureName, MissingFeature, MissingReason

    broken = snap(
        adx=None,
        plus_di=None,
        minus_di=None,
        missing=(MissingFeature(name=FeatureName.ADX, reason=MissingReason.INSUFFICIENT_HISTORY),),
    )
    s = full_score(market(), REF, candle_inputs(f1h=broken), CFG, REGIME)
    assert RejectCode.FEATURES_MISSING in _codes(s)
    assert s.total == 0


def test_prescore_is_pure_and_prefers_relative_strength() -> None:
    a = prescore(market(ret_24h_pct=Decimal(4)), REF, CFG)
    b = prescore(market(ret_24h_pct=Decimal(-4)), REF, CFG)
    assert a == prescore(market(ret_24h_pct=Decimal(4)), REF, CFG)
    assert a.total > b.total and a.stage == "prescore"
