from pathlib import Path

import pytest
from pydantic import ValidationError

from aate.config import ExitConfig, load_config

ROOT = Path(__file__).resolve().parents[3] / "config"


def test_example_and_active_config_enable_exits_with_rules_off() -> None:
    for name in ("aate.example.toml", "aate.toml"):
        text = (ROOT / name).read_text().replace("CHANGE_ME", "0.3")
        tmp = Path(__file__).parent / f"_tmp_exits_{name}"
        tmp.write_text(text)
        try:
            exits = load_config(tmp).exits
        finally:
            tmp.unlink()
        assert exits is not None and exits.trailing is None and exits.time_stop is None


def test_target_values_are_required_and_positive() -> None:
    with pytest.raises(ValidationError):
        ExitConfig.model_validate({"resistance_buffer_atr": "0.25"})
    with pytest.raises(ValidationError):
        ExitConfig.model_validate({"resistance_buffer_atr": "0", "volatility_reach_atr": "1"})
    with pytest.raises(ValidationError):  # unknown keys (e.g. a stray secret) are rejected
        ExitConfig.model_validate(
            {"resistance_buffer_atr": "1", "volatility_reach_atr": "1", "api_key": "x"}
        )
