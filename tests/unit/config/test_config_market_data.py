from decimal import Decimal
from pathlib import Path

import pytest

from aate.config import AppConfig, MarketDataConfig, UniverseConfig, load_config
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

MARKET_DATA = """
[market_data]
history_db_path = "data/h.sqlite"
max_candles_per_request = 200
history_lookback_candles = 300
"""

UNIVERSE = """
[universe]
min_volume_quote_24h = 1000000000
max_spread_bps = 25
reference_notional = 300000
depth_band_bps = 50
min_depth_multiple = 5
max_slippage_bps = 20
max_order_book_age_seconds = 10
"""


def _load(tmp_path: Path, text: str) -> AppConfig:
    path = tmp_path / "aate.toml"
    path.write_text(text, encoding="utf-8")
    return load_config(path)


def test_sections_are_optional(tmp_path: Path) -> None:
    cfg = _load(tmp_path, BASE)
    assert cfg.market_data is None and cfg.universe is None


def test_sections_load_with_decimal_values(tmp_path: Path) -> None:
    cfg = _load(tmp_path, BASE + MARKET_DATA + UNIVERSE)
    assert isinstance(cfg.market_data, MarketDataConfig)
    assert cfg.market_data.max_candles_per_request == 200
    assert isinstance(cfg.universe, UniverseConfig)
    assert cfg.universe.reference_notional == Decimal(300000)
    assert cfg.universe.max_spread_bps == Decimal(25)


@pytest.mark.parametrize(
    "key", ["history_db_path", "max_candles_per_request", "history_lookback_candles"]
)
def test_market_data_values_are_required(tmp_path: Path, key: str) -> None:
    text = "\n".join(line for line in MARKET_DATA.splitlines() if not line.startswith(key))
    with pytest.raises(ConfigError, match=key):
        _load(tmp_path, BASE + text)


@pytest.mark.parametrize(
    "key",
    [
        "min_volume_quote_24h",
        "max_spread_bps",
        "reference_notional",
        "depth_band_bps",
        "min_depth_multiple",
        "max_slippage_bps",
        "max_order_book_age_seconds",
    ],
)
def test_universe_values_are_required(tmp_path: Path, key: str) -> None:
    text = "\n".join(line for line in UNIVERSE.splitlines() if not line.startswith(key))
    with pytest.raises(ConfigError, match=key):
        _load(tmp_path, BASE + text)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("max_spread_bps = 25", "max_spread_bps = 0"),
        ("max_spread_bps = 25", "max_spread_bps = 10001"),
        ("reference_notional = 300000", "reference_notional = -1"),
        ("max_slippage_bps = 20", "max_slippage_bps = 0"),
        ("depth_band_bps = 50", "depth_band_bps = 20000"),
        ("min_depth_multiple = 5", "min_depth_multiple = 0"),
    ],
)
def test_universe_rejects_out_of_range_values(tmp_path: Path, old: str, new: str) -> None:
    with pytest.raises(ConfigError):
        _load(tmp_path, BASE + UNIVERSE.replace(old, new))


def test_market_data_rejects_non_positive_and_unknown_keys(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        _load(tmp_path, BASE + MARKET_DATA.replace("= 200", "= 0"))
    with pytest.raises(ConfigError):
        _load(tmp_path, BASE + MARKET_DATA + 'api_secret = "x"\n')
    with pytest.raises(ConfigError):
        _load(tmp_path, BASE + MARKET_DATA.replace("data/h.sqlite", ""))


def test_example_file_declares_valid_sections(tmp_path: Path) -> None:
    text = EXAMPLE.read_text(encoding="utf-8").replace("CHANGE_ME", "0.30")
    cfg = _load(tmp_path, text)
    assert cfg.market_data is not None and cfg.universe is not None
