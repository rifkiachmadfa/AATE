from decimal import Decimal
from pathlib import Path

import pytest

from aate.config import SUPPORTED_CONFIG_VERSION, AppConfig, load_config
from aate.domain import ConfigError

EXAMPLE = Path(__file__).resolve().parents[3] / "config" / "aate.example.toml"

# Arbitrary fixture values for tests only; they are NOT real Indodax fees.
VALID = """
config_version = 1

[exchange]
base_url = "https://exchange.test"
timeout_seconds = 10
public_rate_limit_per_minute = 100
max_quote_age_seconds = 20

[fees]
maker_fee_percent = 0.25
taker_fee_percent = "0.40"

[logging]
level = "DEBUG"
json_output = false
"""


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "aate.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_valid_config_loads(tmp_path: Path) -> None:
    cfg = load_config(_write(tmp_path, VALID))
    assert isinstance(cfg, AppConfig)
    assert cfg.exchange.public_rate_limit_per_minute == 100
    assert cfg.exchange.timeout_seconds == Decimal(10)
    assert cfg.logging.level == "DEBUG"
    assert cfg.logging.json_output is False


def test_toml_floats_are_parsed_as_exact_decimal(tmp_path: Path) -> None:
    cfg = load_config(_write(tmp_path, VALID))
    assert cfg.fees.maker_fee_percent == Decimal("0.25")
    assert cfg.fees.taker_fee_percent == Decimal("0.40")


def test_config_is_frozen(tmp_path: Path) -> None:
    cfg = load_config(_write(tmp_path, VALID))
    with pytest.raises(ValueError):
        cfg.config_version = 2  # type: ignore[misc]


def test_logging_section_is_optional(tmp_path: Path) -> None:
    text = VALID.split("[logging]")[0]
    cfg = load_config(_write(tmp_path, text))
    assert cfg.logging.level == "INFO"
    assert cfg.logging.json_output is True


@pytest.mark.parametrize("missing", ["maker_fee_percent", "taker_fee_percent"])
def test_missing_fee_aborts_startup(tmp_path: Path, missing: str) -> None:
    text = "\n".join(line for line in VALID.splitlines() if not line.startswith(missing))
    with pytest.raises(ConfigError, match=missing):
        load_config(_write(tmp_path, text))


@pytest.mark.parametrize(
    "key", ["base_url", "timeout_seconds", "public_rate_limit_per_minute", "max_quote_age_seconds"]
)
def test_exchange_values_have_no_defaults(tmp_path: Path, key: str) -> None:
    text = "\n".join(line for line in VALID.splitlines() if not line.startswith(key))
    with pytest.raises(ConfigError, match=key):
        load_config(_write(tmp_path, text))


def test_missing_fees_section_aborts(tmp_path: Path) -> None:
    text = VALID.replace("[fees]", "[nofees]")
    with pytest.raises(ConfigError):
        load_config(_write(tmp_path, text))


@pytest.mark.parametrize("bad", ['"-0.1"', '"100"', '"abc"', '"NaN"', "-1"])
def test_invalid_fee_values_rejected(tmp_path: Path, bad: str) -> None:
    text = VALID.replace("maker_fee_percent = 0.25", f"maker_fee_percent = {bad}")
    with pytest.raises(ConfigError, match="maker_fee_percent"):
        load_config(_write(tmp_path, text))


def test_http_base_url_rejected(tmp_path: Path) -> None:
    text = VALID.replace("https://exchange.test", "http://exchange.test")
    with pytest.raises(ConfigError, match="https"):
        load_config(_write(tmp_path, text))


@pytest.mark.parametrize("bad", ["0", "-5"])
def test_rate_limit_must_be_positive(tmp_path: Path, bad: str) -> None:
    text = VALID.replace(
        "public_rate_limit_per_minute = 100", f"public_rate_limit_per_minute = {bad}"
    )
    with pytest.raises(ConfigError):
        load_config(_write(tmp_path, text))


@pytest.mark.parametrize("bad", ["0", "-5", '"abc"'])
def test_max_quote_age_must_be_positive_decimal(tmp_path: Path, bad: str) -> None:
    text = VALID.replace("max_quote_age_seconds = 20", f"max_quote_age_seconds = {bad}")
    with pytest.raises(ConfigError, match="max_quote_age_seconds"):
        load_config(_write(tmp_path, text))


def test_unsupported_version_rejected(tmp_path: Path) -> None:
    text = VALID.replace("config_version = 1", f"config_version = {SUPPORTED_CONFIG_VERSION + 1}")
    with pytest.raises(ConfigError, match="unsupported config_version"):
        load_config(_write(tmp_path, text))


def test_unknown_keys_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_config(_write(tmp_path, VALID + "\nsurprise = 1\n"))


def test_secrets_in_config_file_are_rejected_without_echo(tmp_path: Path) -> None:
    text = VALID.replace(
        "[logging]", '[logging]\napi_key = "super-secret-value-123"'
    )
    with pytest.raises(ConfigError) as info:
        load_config(_write(tmp_path, text))
    assert "super-secret-value-123" not in str(info.value)


def test_invalid_log_level_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="level"):
        load_config(_write(tmp_path, VALID.replace('"DEBUG"', '"CHATTY"')))


def test_missing_file_raises_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="cannot read"):
        load_config(tmp_path / "nope.toml")


def test_malformed_toml_raises_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="invalid TOML"):
        load_config(_write(tmp_path, "config_version = [unclosed"))


def test_example_file_fails_until_fees_are_set() -> None:
    with pytest.raises(ConfigError, match="fee_percent"):
        load_config(EXAMPLE)


def test_example_file_is_valid_once_fees_are_filled(tmp_path: Path) -> None:
    text = EXAMPLE.read_text(encoding="utf-8").replace('"CHANGE_ME"', '"0.20"')
    cfg = load_config(_write(tmp_path, text))
    assert cfg.config_version == SUPPORTED_CONFIG_VERSION
