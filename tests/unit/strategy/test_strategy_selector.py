from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from aate.config import AppConfig, SelectorConfig, StrategyRegistryConfig, load_config
from aate.domain import Pair
from aate.domain.errors import DataValidationError
from aate.regime import ReasonCode, Regime, RegimeReason, RegimeResult
from aate.strategy import (
    Selection,
    SelectionCode,
    SelectionReason,
    SelectorState,
    SqliteReentryStateStore,
    SqliteSelectorStateStore,
    StrategyRegistry,
    StrategySelector,
)

BTC = Pair.parse("btc_idr")
T0 = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)
ROOT = Path(__file__).resolve().parents[3] / "config"
CFG = SelectorConfig(
    state_db_path=":memory:",
    min_persistence_candles=3,
    min_regime_score=Decimal("0.5"),
    switch_cooldown_candles=4,
)
REGISTRY = StrategyRegistry.from_config(
    StrategyRegistryConfig.model_validate(
        {
            "strategies": [
                {
                    "id": "trend_pullback",
                    "version": "1",
                    "status": "validated",
                    "regimes": ["TREND_UP", "RANGE"],
                    "evidence_ref": "test",
                }
            ]
        }
    )
)


def rr(label: Regime, n: int, persistence: int = 10, score: str = "0.7") -> RegimeResult:
    at = T0 + timedelta(minutes=15 * n)
    blocked = label in (Regime.ABNORMAL, Regime.UNKNOWN)
    return RegimeResult(
        pair=BTC,
        decision_time=at,
        candle_close_time=at,
        regime=label,
        uncalibrated_score=None if blocked else Decimal(score),
        reasons=(RegimeReason(code=ReasonCode.TREND_UP_ALIGNED, detail="mock"),),
        persistence_candles=persistence,
    )


def selector() -> StrategySelector:
    return StrategySelector(REGISTRY, SqliteSelectorStateStore(":memory:"), CFG)


def codes(s: Selection) -> set[SelectionCode]:
    return {r.code for r in s.reasons}


def test_fresh_pair_starts_its_cooldown_then_selects() -> None:
    sel = selector()
    first = sel.select(rr(Regime.TREND_UP, 0))
    assert not first.selected and SelectionCode.COOLDOWN in codes(first)
    assert not sel.select(rr(Regime.TREND_UP, 3)).selected
    chosen = sel.select(rr(Regime.TREND_UP, 4))
    assert chosen.selected and chosen.strategy_id == "trend_pullback"


def test_every_failed_gate_is_reported() -> None:
    sel = selector()
    sel.select(rr(Regime.TREND_UP, 0))
    result = sel.select(rr(Regime.TREND_UP, 1, persistence=1, score="0.2"))
    assert codes(result) == {
        SelectionCode.PERSISTENCE_PENDING,
        SelectionCode.LOW_CONFIDENCE,
        SelectionCode.COOLDOWN,
    }


def test_leaving_is_immediate_and_reactivation_needs_cooldown() -> None:
    sel = selector()
    sel.select(rr(Regime.TREND_UP, 0))
    assert sel.select(rr(Regime.TREND_UP, 4)).selected
    blocked = sel.select(rr(Regime.ABNORMAL, 5))
    assert not blocked.selected and codes(blocked) == {SelectionCode.BLOCKED_REGIME}
    back = sel.select(rr(Regime.TREND_UP, 6))
    assert not back.selected and SelectionCode.COOLDOWN in codes(back)
    assert sel.select(rr(Regime.TREND_UP, 9)).selected


def test_regime_change_deactivates_and_new_regime_must_earn_activation() -> None:
    sel = selector()
    sel.select(rr(Regime.TREND_UP, 0))
    assert sel.select(rr(Regime.TREND_UP, 4)).selected
    changed = sel.select(rr(Regime.RANGE, 5, persistence=1))
    assert not changed.selected
    assert {SelectionCode.PERSISTENCE_PENDING, SelectionCode.COOLDOWN} <= codes(changed)
    assert sel.select(rr(Regime.RANGE, 9, persistence=5)).selected


def test_defensive_and_unmapped_regimes_wait() -> None:
    sel = selector()
    assert codes(sel.select(rr(Regime.TREND_DOWN, 0))) == {SelectionCode.DEFENSIVE_REGIME}
    assert codes(sel.select(rr(Regime.HIGH_VOLATILITY, 1))) == {SelectionCode.NO_VALIDATED_STRATEGY}


def test_same_candle_is_idempotent_and_older_candle_is_stale() -> None:
    sel = selector()
    sel.select(rr(Regime.TREND_UP, 0))
    assert sel.select(rr(Regime.TREND_UP, 4)).selected
    assert sel.select(rr(Regime.TREND_UP, 4)).selected
    stale = sel.select(rr(Regime.ABNORMAL, 2))
    assert codes(stale) == {SelectionCode.STALE_INPUT}
    assert sel.select(rr(Regime.TREND_UP, 5)).selected  # the stale call changed nothing


def test_missing_or_failing_state_means_wait() -> None:
    assert codes(StrategySelector(REGISTRY, None, CFG).select(rr(Regime.TREND_UP, 0))) == {
        SelectionCode.STATE_UNAVAILABLE
    }

    class Broken:
        def load(self, pair: Pair) -> SelectorState | None:
            return None

        def save(self, state: SelectorState) -> None:
            raise DataValidationError("disk full")

    result = StrategySelector(REGISTRY, Broken(), CFG).select(rr(Regime.TREND_UP, 9))
    assert not result.selected and codes(result) == {SelectionCode.STATE_UNAVAILABLE}


def test_state_and_cooldown_survive_a_restart(tmp_path: Path) -> None:
    path = tmp_path / "sel.sqlite"
    with SqliteSelectorStateStore(path) as store:
        s = StrategySelector(REGISTRY, store, CFG)
        s.select(rr(Regime.TREND_UP, 0))
        assert s.select(rr(Regime.TREND_UP, 4)).selected
        s.select(rr(Regime.UNKNOWN, 5))
    with SqliteSelectorStateStore(path) as store:
        s = StrategySelector(REGISTRY, store, CFG)
        assert not s.select(rr(Regime.TREND_UP, 6)).selected
        assert s.select(rr(Regime.TREND_UP, 9)).selected


def test_store_refuses_foreign_files_and_backwards_writes(tmp_path: Path) -> None:
    other = tmp_path / "reentry.sqlite"
    with SqliteReentryStateStore(other):
        pass
    with pytest.raises(DataValidationError):
        SqliteSelectorStateStore(other)
    with SqliteSelectorStateStore(":memory:") as store:
        store.save(SelectorState(pair=BTC, last_seen_close_time=T0 + timedelta(hours=1)))
        with pytest.raises(DataValidationError):
            store.save(SelectorState(pair=BTC, last_seen_close_time=T0))


def test_selection_model_rejects_inconsistent_results() -> None:
    reason = SelectionReason(code=SelectionCode.SELECTED, detail="x")
    with pytest.raises(ValidationError):
        Selection(pair=BTC, candle_close_time=T0, regime=Regime.TREND_UP, reasons=(reason,))
    with pytest.raises(ValidationError):
        Selection(
            pair=BTC,
            candle_close_time=T0,
            regime=Regime.TREND_UP,
            strategy_id="trend_pullback",
            strategy_version="1",
            reasons=(SelectionReason(code=SelectionCode.COOLDOWN, detail="x"),),
        )


def _load(name: str, extra: str = "") -> AppConfig:
    text = (ROOT / name).read_text().replace("CHANGE_ME", "0.3") + extra
    tmp = Path(__file__).parent / f"_tmp_sel_{name}"
    tmp.write_text(text)
    try:
        return load_config(tmp)
    finally:
        tmp.unlink()


def test_shipped_configs_enable_selector_and_reject_shared_state_file() -> None:
    for name in ("aate.example.toml", "aate.toml"):
        assert _load(name).selector is not None
    text = (ROOT / "aate.toml").read_text()
    shared = text.replace("data/selector_state.sqlite", "data/strategy_state.sqlite")
    tmp = Path(__file__).parent / "_tmp_sel_shared.toml"
    tmp.write_text(shared.replace("CHANGE_ME", "0.3"))
    try:
        with pytest.raises(Exception, match="own file"):
            load_config(tmp)
    finally:
        tmp.unlink()
