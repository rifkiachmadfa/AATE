"""Structured logging with correlation IDs and credential redaction."""

from aate.logging.context import correlation_scope, get_correlation_id, new_correlation_id
from aate.logging.redaction import REDACTED, Redactor, is_sensitive_key
from aate.logging.setup import (
    ConsoleFormatter,
    JsonFormatter,
    TextFormatter,
    configure_logging,
    get_logger,
)

__all__ = [
    "ConsoleFormatter",
    "REDACTED",
    "JsonFormatter",
    "Redactor",
    "TextFormatter",
    "configure_logging",
    "correlation_scope",
    "get_correlation_id",
    "get_logger",
    "is_sensitive_key",
    "new_correlation_id",
]
