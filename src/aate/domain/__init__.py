"""Domain models (Decimal-based). No network or exchange-specific code here."""

from aate.domain.account import Balance
from aate.domain.enums import OrderStatus, OrderType, Side, TimeInForce
from aate.domain.errors import (
    AateError,
    ConfigError,
    DataValidationError,
    ExchangeAuthError,
    ExchangeError,
    ExchangeProtocolError,
    ExchangeRateLimitError,
    ExchangeTimeoutError,
    PermissionNotAllowedError,
)
from aate.domain.market import Pair, PairRules
from aate.domain.marketdata import (
    Candle,
    OrderBook,
    OrderBookLevel,
    PairInfo,
    PairsSnapshot,
    PublicTrade,
    Rejection,
    Summaries,
    Ticker,
    TickersSnapshot,
    Timeframe,
)
from aate.domain.orders import Fill, Order

__all__ = [
    "AateError",
    "Balance",
    "Candle",
    "ConfigError",
    "DataValidationError",
    "ExchangeAuthError",
    "ExchangeError",
    "ExchangeProtocolError",
    "ExchangeRateLimitError",
    "ExchangeTimeoutError",
    "Fill",
    "Order",
    "OrderBook",
    "OrderBookLevel",
    "OrderStatus",
    "OrderType",
    "Pair",
    "PairInfo",
    "PairRules",
    "PairsSnapshot",
    "PermissionNotAllowedError",
    "PublicTrade",
    "Rejection",
    "Side",
    "Summaries",
    "Ticker",
    "TickersSnapshot",
    "TimeInForce",
    "Timeframe",
]
