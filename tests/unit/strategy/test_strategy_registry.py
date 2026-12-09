from pathlib import Path

import pytest
from pydantic import ValidationError

from aate.config import StrategyRegistryConfig, load_config
from aate.regime import Regime
from aate.strategy import (
    LookupCode,
    StrategyRegistry,
    StrategyRegistryError,
    StrategySpec,
    StrategyStatus,
)

ROOT = Path(__file__).resolve().parents[3] / "config"


def _entry(**kw: object) -> dict[str, object]:
    base: dict[str, object] = {
        "id": "trend_pullback",
        "version": "1",
        "status": "validated",
        "regimes": ["TREND_UP"],
        "evidence_ref": "ADR-0XX",
    }
    base.update(kw)
    return base


def _registry(**kw: object) -> StrategyRegistry:
    cfg = StrategyRegistryConfig.model_validate({"strategies": [_entry(**kw)]})
    return StrategyRegistry.from_config(cfg)


def test_validated_strategy_is_selected_for_its_regime() -> None:
    result = _registry().lookup(Regime.TREND_UP)
    assert result.selected and result.strategy is not None
    assert result.strategy.strategy_id == "trend_pullback"


def test_candidate_never_selected() -> None:
    result = _registry(status="candidate", evidence_ref=None).lookup(Regime.TREND_UP)
    assert not result.selected
    assert result.code is LookupCode.NO_VALIDATED_STRATEGY


def test_no_config_selects_nothing_in_any_regime() -> None:
    registry = StrategyRegistry.from_config(None)
    assert all(not registry.lookup(r).selected for r in Regime)


def test_unmapped_regimes_wait_and_blocked_regimes_block() -> None:
    registry = _registry()
    assert registry.lookup(Regime.RANGE).code is LookupCode.NO_VALIDATED_STRATEGY
    assert registry.lookup(Regime.HIGH_VOLATILITY).code is LookupCode.NO_VALIDATED_STRATEGY
    assert registry.lookup(Regime.TREND_DOWN).code is LookupCode.DEFENSIVE_REGIME
    assert registry.lookup(Regime.ABNORMAL).code is LookupCode.BLOCKED_REGIME
    assert registry.lookup(Regime.UNKNOWN).code is LookupCode.BLOCKED_REGIME


def test_config_rejects_untradeable_regimes_and_missing_evidence() -> None:
    for regime in ("ABNORMAL", "UNKNOWN", "TREND_DOWN"):
        with pytest.raises(ValidationError):
            StrategyRegistryConfig.model_validate({"strategies": [_entry(regimes=[regime])]})
    with pytest.raises(ValidationError):
        StrategyRegistryConfig.model_validate({"strategies": [_entry(evidence_ref=" ")]})


def test_config_rejects_two_validated_for_same_regime_and_duplicate_ids() -> None:
    with pytest.raises(ValidationError):
        StrategyRegistryConfig.model_validate({"strategies": [_entry(), _entry(id="other")]})
    with pytest.raises(ValidationError):
        StrategyRegistryConfig.model_validate(
            {"strategies": [_entry(status="candidate"), _entry(status="candidate")]}
        )


def test_registry_rejects_unknown_strategy_and_version_drift() -> None:
    with pytest.raises(StrategyRegistryError):
        _registry(id="mystery")
    with pytest.raises(StrategyRegistryError):
        _registry(version="2")


def test_registry_defends_itself_without_config_layer() -> None:
    spec = StrategySpec(
        strategy_id="trend_pullback",
        version="1",
        status=StrategyStatus.VALIDATED,
        regimes=(Regime.ABNORMAL,),
        evidence_ref="x",
    )
    with pytest.raises(StrategyRegistryError):
        StrategyRegistry((spec,))


def test_shipped_configs_register_trend_pullback_as_candidate_only() -> None:
    for name in ("aate.example.toml", "aate.toml"):
        text = (ROOT / name).read_text().replace("CHANGE_ME", "0.3")
        tmp = Path(__file__).parent / f"_tmp_{name}"
        tmp.write_text(text)
        try:
            registry = StrategyRegistry.from_config(load_config(tmp).strategy_registry)
        finally:
            tmp.unlink()
        assert [s.status for s in registry.specs] == [StrategyStatus.CANDIDATE]
        assert not registry.lookup(Regime.TREND_UP).selected
