"""Typed, validated, versioned configuration. Secrets come from the environment only."""

from aate.config.credentials import IndodaxCredentials, load_credentials
from aate.config.loader import load_config
from aate.config.models import (
    FEATURE_TIMEFRAMES,
    SUPPORTED_CONFIG_VERSION,
    AppConfig,
    ExchangeConfig,
    ExecutionConfig,
    FeaturesConfig,
    FeeConfig,
    LoggingConfig,
    MarketDataConfig,
    PrivateExchangeConfig,
    ReentryConfig,
    RegimeConfig,
    RiskConfig,
    TrendPullbackConfig,
    UniverseConfig,
)

__all__ = [
    "FEATURE_TIMEFRAMES",
    "SUPPORTED_CONFIG_VERSION",
    "AppConfig",
    "ExchangeConfig",
    "ExecutionConfig",
    "FeaturesConfig",
    "FeeConfig",
    "IndodaxCredentials",
    "LoggingConfig",
    "MarketDataConfig",
    "PrivateExchangeConfig",
    "ReentryConfig",
    "RegimeConfig",
    "RiskConfig",
    "TrendPullbackConfig",
    "UniverseConfig",
    "load_config",
    "load_credentials",
]
