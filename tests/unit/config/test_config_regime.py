from pathlib import Path

import pytest

from aate.config import AppConfig, RegimeConfig, load_config
from aate.domain import ConfigError

EXAMPLE = Path(__file__).resolve().parents[3] / "config" / "aate.example.toml"

BASE = """
config_version = 1

[exchange]
base_url = "https://exchange.test"
timeout_seconds = 10
public_rate_limit_per_minute = 100
max_quote_age_seconds = 20

[fees]
maker_fee_percent = 0.25
taker_fee_percent = 0.40
"""

FEATURES = """
[features]
ema_fast_period = 20
ema_slow_period = 50
atr_period = 14
adx_period = 14
rsi_period = 14
vwap_window_hours = 24
volume_period = 20
obv_period = 20
swing_left = 3
swing_right = 3
volatility_percentile_lookback = 100
warmup_multiple = 3
"""

REGIME = """
[regime]
abnormal_volume_ratio = 5
abnormal_jump_atr = 4
abnormal_spread_bps = 100
abnormal_spread_multiple = 3
max_spread_age_seconds = 10
high_vol_percentile = 90
high_vol_atr_pct = 0.02
trend_adx_min = 25
range_adx_max = 20
"""

KEYS = [line.split(" =")[0] for line in REGIME.strip().splitlines()[1:]]


def _load(tmp_path: Path, text: str) -> AppConfig:
    path = tmp_path / "aate.toml"
    path.write_text(text, encoding="utf-8")
    return load_config(path)


def test_section_is_optional_and_loads(tmp_path: Path) -> None:
    assert _load(tmp_path, BASE).regime is None
    cfg = _load(tmp_path, BASE + FEATURES + REGIME)
    assert isinstance(cfg.regime, RegimeConfig)
    assert cfg.regime.trend_adx_min == 25


def test_example_config_regime_section_is_valid() -> None:
    text = EXAMPLE.read_text(encoding="utf-8").replace("CHANGE_ME", "0.3")
    assert _load_text(text).regime is not None


def _load_text(text: str) -> AppConfig:
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        return _load(Path(d), text)


@pytest.mark.parametrize("key", KEYS)
def test_every_value_is_required_no_defaults(tmp_path: Path, key: str) -> None:
    text = "\n".join(
        line for line in REGIME.splitlines() if not line.replace(" ", "").startswith(key + "=")
    )
    with pytest.raises(ConfigError, match=key):
        _load(tmp_path, BASE + FEATURES + text)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("range_adx_max = 20", "range_adx_max = 25"),  # not below trend_adx_min
        ("abnormal_spread_multiple = 3", "abnormal_spread_multiple = 1"),
        ("high_vol_percentile = 90", "high_vol_percentile = 0"),
        ("trend_adx_min = 25", "trend_adx_min = 101"),
        ("abnormal_spread_bps = 100", "abnormal_spread_bps = 0"),
    ],
)
def test_invalid_values_abort_startup(tmp_path: Path, old: str, new: str) -> None:
    with pytest.raises(ConfigError):
        _load(tmp_path, BASE + FEATURES + REGIME.replace(old, new))


def test_regime_requires_features(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="features"):
        _load(tmp_path, BASE + REGIME)
