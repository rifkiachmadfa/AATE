"""Typed, validated, versioned configuration. Secrets come from the environment only."""

from aate.config.credentials import IndodaxCredentials, load_credentials
from aate.config.loader import load_config
from aate.config.models import (
    SUPPORTED_CONFIG_VERSION,
    AppConfig,
    ExchangeConfig,
    FeeConfig,
    LoggingConfig,
    PrivateExchangeConfig,
)

__all__ = [
    "SUPPORTED_CONFIG_VERSION",
    "AppConfig",
    "ExchangeConfig",
    "FeeConfig",
    "IndodaxCredentials",
    "LoggingConfig",
    "PrivateExchangeConfig",
    "load_config",
    "load_credentials",
]
