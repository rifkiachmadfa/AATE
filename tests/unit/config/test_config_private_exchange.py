from pathlib import Path

import pytest

from aate.config import AppConfig, PrivateExchangeConfig, load_config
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

PRIVATE = """
[private_exchange]
base_url = "https://api.exchange.test"
timeout_seconds = 10
rate_limit_per_minute = 120
recv_window_ms = 5000
max_history_range_days = 7
max_history_limit = 1000
"""


def _load(tmp_path: Path, text: str) -> AppConfig:
    path = tmp_path / "aate.toml"
    path.write_text(text, encoding="utf-8")
    return load_config(path)


def test_private_section_is_optional(tmp_path: Path) -> None:
    assert _load(tmp_path, BASE).private_exchange is None


def test_private_section_loads(tmp_path: Path) -> None:
    cfg = _load(tmp_path, BASE + PRIVATE).private_exchange
    assert isinstance(cfg, PrivateExchangeConfig)
    assert cfg.rate_limit_per_minute == 120 and cfg.recv_window_ms == 5000
    assert cfg.max_history_range_days == 7 and cfg.max_history_limit == 1000


@pytest.mark.parametrize(
    "key",
    [
        "base_url",
        "timeout_seconds",
        "rate_limit_per_minute",
        "recv_window_ms",
        "max_history_range_days",
        "max_history_limit",
    ],
)
def test_private_values_have_no_defaults(tmp_path: Path, key: str) -> None:
    text = "\n".join(line for line in PRIVATE.splitlines() if not line.startswith(key))
    with pytest.raises(ConfigError, match=key):
        _load(tmp_path, BASE + text)


def test_private_base_url_must_be_https(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="https"):
        _load(tmp_path, BASE + PRIVATE.replace("https://api", "http://api"))


@pytest.mark.parametrize(
    "key,bad",
    [
        ("recv_window_ms", "0"),
        ("recv_window_ms", "60001"),
        ("rate_limit_per_minute", "0"),
        ("max_history_range_days", "-1"),
        ("max_history_limit", "0"),
        ("timeout_seconds", "0"),
    ],
)
def test_private_bounds(tmp_path: Path, key: str, bad: str) -> None:
    lines = [f"{key} = {bad}" if line.startswith(key) else line for line in PRIVATE.splitlines()]
    with pytest.raises(ConfigError):
        _load(tmp_path, BASE + "\n".join(lines))


def test_secret_in_private_section_is_rejected_without_echo(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as err:
        _load(tmp_path, BASE + PRIVATE + 'api_secret = "supersecretvalue"\n')
    assert "supersecretvalue" not in str(err.value)


def test_example_file_declares_a_valid_private_section(tmp_path: Path) -> None:
    text = EXAMPLE.read_text(encoding="utf-8").replace("CHANGE_ME", "0.30")
    cfg = _load(tmp_path, text).private_exchange
    assert cfg is not None and str(cfg.base_url).startswith("https://")
