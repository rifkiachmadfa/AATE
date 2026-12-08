from pathlib import Path

import pytest
from pydantic import ValidationError

from aate.config import RiskConfig, load_config

ROOT = Path(__file__).resolve().parents[3] / "config"


def test_example_and_active_config_enable_risk() -> None:
    for name in ("aate.example.toml", "aate.toml"):
        text = (ROOT / name).read_text().replace("CHANGE_ME", "0.3")
        tmp = Path(__file__).parent / f"_tmp_{name}"
        tmp.write_text(text)
        try:
            assert load_config(tmp).risk is not None
        finally:
            tmp.unlink()


def test_inconsistent_limits_rejected() -> None:
    base = {
        "risk_per_trade_percent": "2",
        "max_open_risk_percent": "1",
        "max_concurrent_positions": 2,
        "entries_soft_target": 3,
        "entries_hard_cap": 5,
        "daily_loss_limit_percent": "2",
        "min_net_reward_risk": "1.5",
        "min_net_reward_risk_above_soft": "2",
        "max_spread_bps": 25,
        "max_slippage_bps": 20,
    }
    with pytest.raises(ValidationError):
        RiskConfig.model_validate(base)
    with pytest.raises(ValidationError):
        RiskConfig.model_validate(
            {**base, "risk_per_trade_percent": "0.5", "entries_soft_target": 6}
        )
    with pytest.raises(ValidationError):
        RiskConfig.model_validate({k: v for k, v in base.items() if k != "max_spread_bps"})
