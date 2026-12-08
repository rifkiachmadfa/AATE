"""Logging setup: JSON or text output, correlation IDs, and redaction on every line."""

import json
import logging
import sys
from datetime import UTC, datetime
from typing import Any, TextIO

from aate.logging.context import get_correlation_id
from aate.logging.redaction import Redactor

_HANDLER_MARK = "_aate_handler"
# Third-party HTTP libraries log full request URLs (and, at DEBUG, headers) at INFO/DEBUG.
# They live outside the 'aate' namespace, so they are capped explicitly.
_NOISY_LOGGERS = ("httpx", "httpcore")
_STANDARD_ATTRS = frozenset(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {
    "message",
    "asctime",
    "taskName",
}


def _message(record: logging.LogRecord) -> str:
    try:
        return record.getMessage()
    except Exception:  # a broken format string must never crash logging
        return str(record.msg)


def _extra_fields(record: logging.LogRecord) -> dict[str, Any]:
    return {k: v for k, v in record.__dict__.items() if k not in _STANDARD_ATTRS}


def _timestamp(record: logging.LogRecord) -> str:
    return datetime.fromtimestamp(record.created, UTC).isoformat()


class JsonFormatter(logging.Formatter):
    def __init__(self, redactor: Redactor) -> None:
        super().__init__()
        self._redactor = redactor

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": _timestamp(record),
            "level": record.levelname,
            "logger": record.name,
            "message": self._redactor.scrub_text(_message(record)),
            "correlation_id": get_correlation_id(),
        }
        fields = _extra_fields(record)
        if fields:
            payload["fields"] = self._redactor.redact(fields)
        if record.exc_info:
            payload["exception"] = self._redactor.scrub_text(self.formatException(record.exc_info))
        return json.dumps(payload, default=str, ensure_ascii=False)


class TextFormatter(logging.Formatter):
    def __init__(self, redactor: Redactor) -> None:
        super().__init__()
        self._redactor = redactor

    def format(self, record: logging.LogRecord) -> str:
        cid = get_correlation_id() or "-"
        line = (
            f"{_timestamp(record)} {record.levelname} {record.name} [{cid}] "
            f"{self._redactor.scrub_text(_message(record))}"
        )
        fields = _extra_fields(record)
        if fields:
            line += " " + json.dumps(self._redactor.redact(fields), default=str, ensure_ascii=False)
        if record.exc_info:
            line += "\n" + self._redactor.scrub_text(self.formatException(record.exc_info))
        return line


def configure_logging(
    *,
    level: str = "INFO",
    json_output: bool = True,
    redactor: Redactor | None = None,
    stream: TextIO | None = None,
) -> Redactor:
    """Configure the 'aate' logger. Safe to call repeatedly; returns the active Redactor.

    Register secrets on the returned Redactor before logging anything that could contain them.
    """
    active = redactor if redactor is not None else Redactor()
    logger = logging.getLogger("aate")
    logger.setLevel(level)
    logger.propagate = False
    for handler in list(logger.handlers):
        if getattr(handler, _HANDLER_MARK, False):
            logger.removeHandler(handler)
    new_handler = logging.StreamHandler(stream if stream is not None else sys.stderr)
    new_handler.setFormatter(JsonFormatter(active) if json_output else TextFormatter(active))
    setattr(new_handler, _HANDLER_MARK, True)
    logger.addHandler(new_handler)
    _cap_http_library_loggers()
    return active


def _cap_http_library_loggers() -> None:
    """Keep httpx/httpcore at WARNING or higher so URLs and headers never reach the logs."""
    for name in _NOISY_LOGGERS:
        lib = logging.getLogger(name)
        if lib.level == logging.NOTSET or lib.level < logging.WARNING:
            lib.setLevel(logging.WARNING)


def get_logger(name: str) -> logging.Logger:
    """Return a logger under the 'aate' namespace."""
    return logging.getLogger(name if name == "aate" or name.startswith("aate.") else f"aate.{name}")
