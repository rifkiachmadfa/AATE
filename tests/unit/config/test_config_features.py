from pathlib import Path

import pytest

from aate.config import FEATURE_TIMEFRAMES, AppConfig, FeaturesConfig, load_config
from aate.domain import ConfigError, Timeframe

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

MARKET_DATA = """
[market_data]
history_db_path = "data/h.sqlite"
max_candles_per_request = 200
history_lookback_candles = 500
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

KEYS = [line.split(" =")[0] for line in FEATURES.strip().splitlines()[1:]]


def _load(tmp_path: Path, text: str) -> AppConfig:
    path = tmp_path / "aate.toml"
    path.write_text(text, encoding="utf-8")
    return load_config(path)


def test_section_is_optional(tmp_path: Path) -> None:
    assert _load(tmp_path, BASE).features is None


def test_loads_and_computes_warmup(tmp_path: Path) -> None:
    cfg = _load(tmp_path, BASE + MARKET_DATA + FEATURES)
    f = cfg.features
    assert isinstance(f, FeaturesConfig)
    assert f.min_candles_ema_slow == 150
    assert f.min_candles_atr == 43
    assert f.min_candles_adx == 56
    assert f.min_candles_volatility_percentile == 142
    assert f.vwap_candles(Timeframe.M15) == 96
    assert f.vwap_candles(Timeframe.H1) == 24
    assert f.vwap_candles(Timeframe.H4) == 6
    assert [f.required_candles(t) for t in FEATURE_TIMEFRAMES] == [150, 150, 150]


@pytest.mark.parametrize("key", KEYS)
def test_every_value_is_required_no_defaults(tmp_path: Path, key: str) -> None:
    text = "\n".join(
        line for line in FEATURES.splitlines() if not line.replace(" ", "").startswith(key + "=")
    )
    with pytest.raises(ConfigError, match=key):
        _load(tmp_path, BASE + MARKET_DATA + text)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("ema_fast_period = 20", "ema_fast_period = 50"),  # fast >= slow
        ("ema_fast_period = 20", "ema_fast_period = 1"),
        ("atr_period = 14", "atr_period = 0"),
        ("swing_left = 3", "swing_left = 0"),
        ("swing_right = 3", "swing_right = 0"),
        ("warmup_multiple = 3", "warmup_multiple = 0"),
        ("volatility_percentile_lookback = 100", "volatility_percentile_lookback = 1"),
        ("vwap_window_hours = 24", "vwap_window_hours = 0"),
        ("rsi_period = 14", "rsi_period = 14.5"),
    ],
)
def test_rejects_invalid_values(tmp_path: Path, old: str, new: str) -> None:
    with pytest.raises(ConfigError):
        _load(tmp_path, BASE + MARKET_DATA + FEATURES.replace(old, new))


def test_rejects_unknown_key(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        _load(tmp_path, BASE + MARKET_DATA + FEATURES + "api_secret = 1\n")


def test_periods_must_fit_history_lookback(tmp_path: Path) -> None:
    small = MARKET_DATA.replace("= 500", "= 149")  # slow EMA needs 150
    with pytest.raises(ConfigError, match="features need 150"):
        _load(tmp_path, BASE + small + FEATURES)
    ok = MARKET_DATA.replace("= 500", "= 150")
    assert _load(tmp_path, BASE + ok + FEATURES).features is not None


def test_a_period_that_cannot_fit_500_candles_is_rejected(tmp_path: Path) -> None:
    # EMA 200 with a 3x warm-up needs 600 candles: more than the 500 stored.
    text = FEATURES.replace("ema_slow_period = 50", "ema_slow_period = 200")
    with pytest.raises(ConfigError, match="features need 600"):
        _load(tmp_path, BASE + MARKET_DATA + text)
    # with a 2x warm-up it needs 400 and fits
    text = text.replace("warmup_multiple = 3", "warmup_multiple = 2")
    assert _load(tmp_path, BASE + MARKET_DATA + text).features is not None


def test_vwap_window_must_be_whole_candles_on_every_feature_timeframe(tmp_path: Path) -> None:
    # 6h is a whole number of 15m and 1h candles but not of 4h candles
    text = FEATURES.replace("vwap_window_hours = 24", "vwap_window_hours = 6")
    with pytest.raises(ConfigError, match="whole number"):
        _load(tmp_path, BASE + MARKET_DATA + text)


def test_vwap_window_counts_against_the_15m_history(tmp_path: Path) -> None:
    # 200h = 800 candles on 15m (> 500 stored), whole on every timeframe
    text = FEATURES.replace("vwap_window_hours = 24", "vwap_window_hours = 200")
    with pytest.raises(ConfigError, match="features need 800"):
        _load(tmp_path, BASE + MARKET_DATA + text)


def test_example_file_declares_a_valid_features_section(tmp_path: Path) -> None:
    text = EXAMPLE.read_text(encoding="utf-8").replace("CHANGE_ME", "0.30")
    cfg = _load(tmp_path, text)
    assert cfg.features is not None
    assert cfg.market_data is not None
    for tf in FEATURE_TIMEFRAMES:
        assert cfg.features.required_candles(tf) <= cfg.market_data.history_lookback_candles
