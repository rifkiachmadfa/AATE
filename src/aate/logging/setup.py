"""Logging setup: JSON or text output, correlation IDs, and redaction on every line."""

import json
import logging
import os
import sys
from datetime import UTC, datetime, timedelta, timezone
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


_WIB = timezone(timedelta(hours=7))
_LEVELS = {
    "DEBUG": "DEBUG",
    "INFO": "INFO ",
    "WARNING": "WARN ",
    "ERROR": "ERROR",
    "CRITICAL": "CRIT ",
}
_COLORS = {"DEBUG": "90", "INFO": "37", "WARNING": "33", "ERROR": "31", "CRITICAL": "1;31"}
_MAX_VALUE = 80


def supports_color(stream: TextIO) -> bool:
    """Colour only on a real terminal, and never when NO_COLOR is set."""
    if os.environ.get("NO_COLOR") or not hasattr(stream, "isatty") or not stream.isatty():
        return False
    if sys.platform == "win32":
        os.system("")  # noqa: S605, S607 - enables ANSI escape handling on Windows consoles
    return True


def _short(value: Any, limit: int = _MAX_VALUE) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str, ensure_ascii=False)
    return text if len(text) <= limit else text[: limit - 1] + "…"


class ConsoleFormatter(logging.Formatter):
    """Human-readable console lines (WIB clock, short logger names, compact ``key=value`` fields).

    Redaction is applied exactly as in the JSON formatter. Empty values are dropped, long values
    are truncated, and a bulk ``rejected`` list becomes one indented summary line.
    """

    def __init__(self, redactor: Redactor, *, color: bool = False) -> None:
        super().__init__()
        self._redactor = redactor
        self._color = color

    def _paint(self, code: str, text: str) -> str:
        return f"\033[{code}m{text}\033[0m" if self._color else text

    def format(self, record: logging.LogRecord) -> str:
        clock = datetime.fromtimestamp(record.created, _WIB).strftime("%H:%M:%S")
        level = _LEVELS.get(record.levelname, record.levelname[:5].ljust(5))
        name = ".".join(record.name.removeprefix("aate.").split(".")[-2:])
        head = f"{clock} {level} {name:<20.20} {self._redactor.scrub_text(_message(record))}"
        fields = self._redactor.redact(_extra_fields(record))
        rejected = fields.pop("rejected", None) if isinstance(fields, dict) else None
        pairs = [
            f"{k}={_short(v)}"
            for k, v in (fields.items() if isinstance(fields, dict) else ())
            if v not in (None, "", [], {}, ())
        ]
        if pairs:
            head += "  " + " ".join(pairs)
        lines = [self._paint(_COLORS.get(record.levelname, "37"), head)]
        if isinstance(rejected, list) and rejected:
            reasons = [str(r.get("reason", r)) if isinstance(r, dict) else str(r) for r in rejected]
            shown = "; ".join(_short(r, 60) for r in reasons[:2])
            more = f" (+{len(reasons) - 2} lagi)" if len(reasons) > 2 else ""
            lines.append(self._paint("90", f"           └ contoh: {shown}{more}"))
        if record.exc_info:
            lines.append(self._redactor.scrub_text(self.formatException(record.exc_info)))
        return "\n".join(lines)


def configure_logging(
    *,
    level: str = "INFO",
    json_output: bool = True,
    redactor: Redactor | None = None,
    stream: TextIO | None = None,
    pretty: bool = False,
    color: bool | None = None,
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
    out = stream if stream is not None else sys.stderr
    new_handler = logging.StreamHandler(out)
    if pretty:  # human console output; the machine formats stay the default
        use_color = supports_color(out) if color is None else color
        new_handler.setFormatter(ConsoleFormatter(active, color=use_color))
    else:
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
