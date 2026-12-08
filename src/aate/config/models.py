"""Typed application configuration.

Every value that depends on the exchange (endpoint, fees, rate limits) is REQUIRED and has
no default, so a missing value aborts startup instead of silently using a stale guess.
Secrets never appear here; see aate.config.credentials.
"""

from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, HttpUrl, field_validator

from aate.domain.types import PositiveDec, to_decimal

SUPPORTED_CONFIG_VERSION = 1

PercentDec = Annotated[Decimal, BeforeValidator(to_decimal), Field(ge=0, lt=100)]


class ConfigModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ExchangeConfig(ConfigModel):
    base_url: HttpUrl
    timeout_seconds: PositiveDec
    public_rate_limit_per_minute: int = Field(gt=0)
    # Maximum tolerated |local UTC now - exchange quote timestamp|. Required; no default.
    max_quote_age_seconds: PositiveDec

    @field_validator("base_url")
    @classmethod
    def _require_https(cls, value: HttpUrl) -> HttpUrl:
        if value.scheme != "https":
            raise ValueError("base_url must use https")
        return value


class PrivateExchangeConfig(ConfigModel):
    """Read-only private API settings (Indodax Trade API v2).

    Optional section as a whole (public-data-only mode works without it), but when present every
    value is REQUIRED and has no default, so exchange-dependent values never hide in code.
    """

    base_url: HttpUrl
    timeout_seconds: PositiveDec
    rate_limit_per_minute: int = Field(gt=0)
    # Request validity window sent with every signed call. Local safety cap, not an exchange rule.
    recv_window_ms: int = Field(gt=0, le=60_000)
    # History endpoints cap the queried interval and the page size (current official docs).
    max_history_range_days: int = Field(gt=0)
    max_history_limit: int = Field(gt=0)

    @field_validator("base_url")
    @classmethod
    def _require_https(cls, value: HttpUrl) -> HttpUrl:
        if value.scheme != "https":
            raise ValueError("base_url must use https")
        return value


class FeeConfig(ConfigModel):
    """Trading fees in percent (0.30 means 0.30%).

    Must be set explicitly from the current fee schedule; there are no defaults.
    """

    maker_fee_percent: PercentDec
    taker_fee_percent: PercentDec


class LoggingConfig(ConfigModel):
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    json_output: bool = True


class AppConfig(ConfigModel):
    config_version: int
    exchange: ExchangeConfig
    fees: FeeConfig
    private_exchange: PrivateExchangeConfig | None = None
    logging: LoggingConfig = Field(default_factory=LoggingConfig)

    @field_validator("config_version")
    @classmethod
    def _check_version(cls, value: int) -> int:
        if value != SUPPORTED_CONFIG_VERSION:
            raise ValueError(
                f"unsupported config_version {value}; "
                f"this build supports {SUPPORTED_CONFIG_VERSION}"
            )
        return value
