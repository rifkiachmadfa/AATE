from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from aate.config import MlGateConfig, load_config
from aate.domain import Pair
from aate.ml.contracts import Advice, ModelStatus
from aate.ml.gate import ml_verdict

BTC = Pair.parse("btc_idr")
AT = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)
CFG = MlGateConfig(
    entry_quality_veto_below=Decimal("0.4"),
    anomaly_penalty_start=Decimal("0.5"),
    anomaly_block_at=Decimal("0.8"),
    block_on_ood=True,
)
ROOT = Path(__file__).resolve().parents[3] / "config"


def ok(value: float) -> Advice:
    return Advice(ModelStatus.OK, value, "v1")


def down(status: ModelStatus) -> Advice:
    return Advice(status, None, "v1", "x")


def test_good_advice_neither_vetoes_nor_blocks() -> None:
    v = ml_verdict(BTC, AT, ok(0.9), ok(0.1), CFG)
    assert (v.veto, v.block) == (False, False)


def test_low_entry_quality_vetoes_and_high_anomaly_blocks() -> None:
    assert ml_verdict(BTC, AT, ok(0.3), ok(0.1), CFG).veto
    assert ml_verdict(BTC, AT, ok(0.9), ok(0.8), CFG).block
    assert not ml_verdict(BTC, AT, ok(0.9), ok(0.6), CFG).block  # penalty zone only


def test_unavailable_stale_invalid_advice_is_neutral_but_ood_anomaly_blocks() -> None:
    for status in (ModelStatus.UNAVAILABLE, ModelStatus.STALE, ModelStatus.INVALID):
        v = ml_verdict(BTC, AT, down(status), down(status), CFG)
        assert (v.veto, v.block) == (False, False)
    assert ml_verdict(BTC, AT, ok(0.9), down(ModelStatus.OOD), CFG).block


def test_config_relations_and_shipped_files() -> None:
    with pytest.raises(ValidationError):
        MlGateConfig(
            entry_quality_veto_below=Decimal("0.4"),
            anomaly_penalty_start=Decimal("0.9"),
            anomaly_block_at=Decimal("0.8"),
            block_on_ood=True,
        )
    for name in ("aate.example.toml", "aate.toml"):
        tmp = Path(__file__).parent / f"_tmp_gate_{name}"
        tmp.write_text((ROOT / name).read_text().replace("CHANGE_ME", "0.3"))
        try:
            assert load_config(tmp).ml_gate is not None
        finally:
            tmp.unlink()
