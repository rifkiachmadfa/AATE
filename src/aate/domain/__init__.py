"""Domain models (Decimal-based). No network or exchange-specific code here."""

from aate.domain.account import AccountInfo, Balance
from aate.domain.enums import OrderStatus, OrderType, Side, TimeInForce
from aate.domain.errors import (
    AateError,
    ConfigError,
    DataValidationError,
    ExchangeAuthError,
    ExchangeClockSkewError,
    ExchangeError,
    ExchangeProtocolError,
    ExchangeRateLimitError,
    ExchangeTimeoutError,
    OrderNotFoundError,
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
from aate.domain.orders import Fill, FillsSnapshot, Order, OrdersSnapshot

__all__ = [
    "AateError",
    "AccountInfo",
    "Balance",
    "Candle",
    "ConfigError",
    "DataValidationError",
    "ExchangeAuthError",
    "ExchangeClockSkewError",
    "ExchangeError",
    "ExchangeProtocolError",
    "ExchangeRateLimitError",
    "ExchangeTimeoutError",
    "Fill",
    "FillsSnapshot",
    "Order",
    "OrderBook",
    "OrderBookLevel",
    "OrderNotFoundError",
    "OrderStatus",
    "OrderType",
    "OrdersSnapshot",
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
