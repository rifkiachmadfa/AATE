"""Network alert sinks (M8f): Telegram and e-mail as ``AlertSink`` implementations.

Secrets (bot token, SMTP password) come from the environment / git-ignored ``.env`` only
(``AATE_NOTIFY_*``), never from config files. A notifier is observability only: it never sends
an order, changes a limit or clears a halt. ``AsyncAlertSink`` puts the network on a worker
thread, so a slow or dead network can never delay a trading tick (protecting open positions
matters more than telling someone about it); ``close`` flushes what is queued.

Errors are sanitised before they leave this module: an ``httpx`` error message contains the
request URL, which for Telegram embeds the bot token.
"""

import logging
import queue
import smtplib
import threading
from collections.abc import Callable
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Literal, Protocol

import httpx
from pydantic import SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from aate.domain.errors import ConfigError
from aate.live.ops import Alert, AlertSink

_log = logging.getLogger(__name__)
_RANK = {"info": 0, "warning": 1, "critical": 2}
_TIMEOUT_SECONDS = 10.0
_TELEGRAM_URL = "https://api.telegram.org/bot{token}/sendMessage"
_TELEGRAM_LIMIT = 4000  # the API allows 4096 characters


class NotifyError(Exception):
    """Delivery failed. The message never contains a URL or a secret."""


class NotifySettings(BaseSettings):
    """``AATE_NOTIFY_*``. Every channel is optional; a half-configured channel is an error."""

    model_config = SettingsConfigDict(
        env_prefix="AATE_NOTIFY_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
    )

    min_severity: Literal["info", "warning", "critical"] = "warning"
    telegram_bot_token: SecretStr | None = None
    telegram_chat_id: str | None = None
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_user: str | None = None
    smtp_password: SecretStr | None = None
    mail_from: str | None = None
    mail_to: str | None = None

    @field_validator(
        "telegram_bot_token", "telegram_chat_id", "smtp_host", "smtp_user", "smtp_password",
        "mail_from", "mail_to", mode="before",
    )  # fmt: skip
    @classmethod
    def _empty_is_unset(cls, value: Any) -> Any:
        return None if isinstance(value, str) and not value.strip() else value

    @property
    def telegram_configured(self) -> bool:
        return self.telegram_bot_token is not None and self.telegram_chat_id is not None

    @property
    def email_configured(self) -> bool:
        return all((self.smtp_host, self.mail_from, self.mail_to))

    def validate_channels(self) -> None:
        if (self.telegram_bot_token is None) != (self.telegram_chat_id is None):
            raise ConfigError("AATE_NOTIFY_TELEGRAM_BOT_TOKEN and _CHAT_ID must be set together")
        if any((self.smtp_host, self.mail_from, self.mail_to)) and not self.email_configured:
            raise ConfigError("e-mail needs AATE_NOTIFY_SMTP_HOST, _MAIL_FROM and _MAIL_TO")
        if (self.smtp_user is None) != (self.smtp_password is None):
            raise ConfigError("AATE_NOTIFY_SMTP_USER and _SMTP_PASSWORD must be set together")

    def secret_values(self) -> list[str]:
        """Raw secrets, only for the log redactor."""
        out = []
        if self.telegram_bot_token is not None:
            out.append(self.telegram_bot_token.get_secret_value())
        if self.smtp_password is not None:
            out.append(self.smtp_password.get_secret_value())
        return out


def load_notify_settings(env_file: str | Path | None = ".env") -> NotifySettings:
    try:
        settings = NotifySettings(_env_file=env_file)
    except ValidationError as exc:
        raise ConfigError(
            f"invalid AATE_NOTIFY_* settings: {exc.error_count()} problem(s)"
        ) from exc
    settings.validate_channels()
    return settings


def format_alert(alert: Alert) -> str:
    head = f"[AATE {alert.severity.upper()}] {alert.kind}"
    return f"{head}\n{alert.at.isoformat()}\n{alert.message[:500]}"


class _Filtered:
    """Drops alerts below ``min_severity`` (an unknown severity is treated as critical)."""

    def __init__(self, min_severity: str) -> None:
        self._min = _RANK[min_severity]

    def wanted(self, alert: Alert) -> bool:
        return _RANK.get(alert.severity, _RANK["critical"]) >= self._min


class TelegramAlertSink(_Filtered):
    def __init__(
        self,
        token: str,
        chat_id: str,
        *,
        min_severity: str = "warning",
        client: httpx.Client | None = None,
    ) -> None:
        super().__init__(min_severity)
        self._token, self._chat = token, chat_id
        self._client = client or httpx.Client(timeout=_TIMEOUT_SECONDS)

    def send(self, alert: Alert) -> None:
        if not self.wanted(alert):
            return
        try:
            resp = self._client.post(
                _TELEGRAM_URL.format(token=self._token),
                json={"chat_id": self._chat, "text": format_alert(alert)[:_TELEGRAM_LIMIT]},
            )
            ok = resp.status_code == 200
        except httpx.HTTPError as exc:  # message would contain the URL, hence the token
            raise NotifyError(f"telegram request failed: {type(exc).__name__}") from None
        if not ok:
            raise NotifyError(f"telegram rejected the message: HTTP {resp.status_code}")


class _SmtpLike(Protocol):
    def starttls(self) -> object: ...
    def login(self, user: str, password: str) -> object: ...
    def send_message(self, msg: EmailMessage) -> object: ...
    def quit(self) -> object: ...


class EmailAlertSink(_Filtered):
    def __init__(
        self,
        *,
        host: str,
        port: int,
        sender: str,
        recipient: str,
        user: str | None = None,
        password: str | None = None,
        min_severity: str = "warning",
        smtp_factory: Callable[[str, int, float], _SmtpLike] | None = None,
    ) -> None:
        super().__init__(min_severity)
        self._host, self._port = host, port
        self._sender, self._to = sender, recipient
        self._user, self._password = user, password
        self._factory = smtp_factory or (lambda h, p, t: smtplib.SMTP(h, p, timeout=t))

    def send(self, alert: Alert) -> None:
        if not self.wanted(alert):
            return
        msg = EmailMessage()
        msg["Subject"] = f"[AATE {alert.severity.upper()}] {alert.kind}"
        msg["From"], msg["To"] = self._sender, self._to
        msg.set_content(format_alert(alert))
        try:
            smtp = self._factory(self._host, self._port, _TIMEOUT_SECONDS)
            try:
                smtp.starttls()  # never send credentials in clear text
                if self._user is not None and self._password is not None:
                    smtp.login(self._user, self._password)
                smtp.send_message(msg)
            finally:
                try:
                    smtp.quit()
                except (smtplib.SMTPException, OSError):
                    pass
        except (smtplib.SMTPException, OSError) as exc:
            raise NotifyError(f"smtp delivery failed: {type(exc).__name__}") from None


class AsyncAlertSink:
    """Runs ``inner.send`` on a worker thread. ``send`` never blocks and never raises; a full
    queue drops the OLDEST pending alert (the newest state matters most)."""

    def __init__(self, inner: AlertSink, *, max_pending: int = 100) -> None:
        self._inner = inner
        self._q: queue.Queue[Alert | None] = queue.Queue(maxsize=max_pending)
        self.failures = 0
        self._thread = threading.Thread(target=self._work, name="aate-notify", daemon=True)
        self._thread.start()

    def send(self, alert: Alert) -> None:
        while True:
            try:
                self._q.put_nowait(alert)
                return
            except queue.Full:
                try:
                    self._q.get_nowait()
                except queue.Empty:
                    pass

    def _work(self) -> None:
        while True:
            item = self._q.get()
            if item is None:
                return
            try:
                self._inner.send(item)
            except Exception as exc:  # noqa: BLE001 - a dead network must not kill the worker
                self.failures += 1
                _log.error("notify %s failed: %s", type(self._inner).__name__, exc)

    def close(self, timeout: float = 15.0) -> None:
        """Flush queued alerts (bounded wait), then stop the worker."""
        self._q.put(None)
        self._thread.join(timeout)


def build_sinks(settings: NotifySettings) -> list[AlertSink]:
    """Direct (blocking) sinks for the configured channels."""
    sinks: list[AlertSink] = []
    if settings.telegram_bot_token is not None and settings.telegram_chat_id is not None:
        sinks.append(
            TelegramAlertSink(
                settings.telegram_bot_token.get_secret_value(),
                settings.telegram_chat_id,
                min_severity=settings.min_severity,
            )
        )
    if settings.email_configured:
        assert settings.smtp_host and settings.mail_from and settings.mail_to
        sinks.append(
            EmailAlertSink(
                host=settings.smtp_host,
                port=settings.smtp_port,
                sender=settings.mail_from,
                recipient=settings.mail_to,
                user=settings.smtp_user,
                password=settings.smtp_password.get_secret_value()
                if settings.smtp_password
                else None,
                min_severity=settings.min_severity,
            )
        )
    return sinks


__all__ = [
    "AsyncAlertSink",
    "EmailAlertSink",
    "NotifyError",
    "NotifySettings",
    "TelegramAlertSink",
    "build_sinks",
    "format_alert",
    "load_notify_settings",
]
