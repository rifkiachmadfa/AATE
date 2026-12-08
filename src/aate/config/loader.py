"""Load and validate the TOML configuration file. Any problem raises ConfigError (fail-closed)."""

import tomllib
from decimal import Decimal
from pathlib import Path

from pydantic import ValidationError

from aate.config.models import AppConfig
from aate.domain.errors import ConfigError


def format_validation_error(exc: ValidationError) -> str:
    """Summarize a validation error WITHOUT echoing input values (they could be secrets)."""
    lines = []
    for err in exc.errors(include_url=False, include_context=False, include_input=False):
        location = ".".join(str(part) for part in err["loc"]) or "<root>"
        lines.append(f"{location}: {err['msg']}")
    return "; ".join(lines)


def load_config(path: str | Path) -> AppConfig:
    """Read a TOML file and return a validated AppConfig.

    Floats in the file are parsed as Decimal so values such as fees are exact.
    """
    config_path = Path(path)
    try:
        text = config_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read config file {config_path}: {exc.strerror}") from exc
    try:
        raw = tomllib.loads(text, parse_float=Decimal)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML in {config_path}: {exc}") from exc
    try:
        return AppConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"invalid config {config_path}: {format_validation_error(exc)}") from exc
