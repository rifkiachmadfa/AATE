"""M8f: Telegram/e-mail alert sinks (fake transport/SMTP only; no network)."""

import json
import time
from datetime import UTC, datetime
from email.message import EmailMessage

import httpx
import pytest

from aate.domain.errors import ConfigError
from aate.live import AsyncAlertSink, EmailAlertSink, TelegramAlertSink, load_notify_settings
from aate.live.notify import NotifyError, NotifySettings, build_sinks
from aate.live.ops import Alert

NOW = datetime(2026, 12, 9, 3, 0, tzinfo=UTC)
TOKEN = "123456:SECRET-TOKEN"


def _alert(sev="critical", kind="halt", msg="HALTED (auto:x): y") -> Alert:
    return Alert(NOW, kind, sev, msg)


def _tg(handler, **kw) -> TelegramAlertSink:  # noqa: ANN001, ANN003
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return TelegramAlertSink(TOKEN, "42", client=client, **kw)


def test_telegram_posts_the_alert_and_filters_below_min_severity() -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"ok": True})

    sink = _tg(handler)
    sink.send(_alert("info", "started"))  # below the default "warning"
    assert seen == []
    sink.send(_alert())
    body = json.loads(seen[0].content)
    assert body["chat_id"] == "42" and "HALTED" in body["text"] and "CRITICAL" in body["text"]


@pytest.mark.parametrize("failure", ["http500", "network"])
def test_telegram_failure_raises_without_leaking_the_token(failure) -> None:  # noqa: ANN001
    def handler(req: httpx.Request) -> httpx.Response:
        if failure == "network":
            raise httpx.ConnectError("boom", request=req)
        return httpx.Response(500)

    with pytest.raises(NotifyError) as err:
        _tg(handler).send(_alert())
    assert "SECRET" not in str(err.value) and "api.telegram.org" not in str(err.value)


class FakeSmtp:
    def __init__(self, fail: bool = False) -> None:
        self.calls: list[str] = []
        self.msg: EmailMessage | None = None
        self._fail = fail

    def starttls(self) -> None:
        self.calls.append("starttls")

    def login(self, user: str, password: str) -> None:
        self.calls.append("login")

    def send_message(self, msg: EmailMessage) -> None:
        if self._fail:
            raise OSError("down")
        self.calls.append("send")
        self.msg = msg

    def quit(self) -> None:
        self.calls.append("quit")


def test_email_uses_starttls_before_login_and_sends() -> None:
    smtp = FakeSmtp()
    sink = EmailAlertSink(
        host="h", port=587, sender="a@x", recipient="b@x", user="u", password="p",
        smtp_factory=lambda *_: smtp,
    )  # fmt: skip
    sink.send(_alert())
    assert smtp.calls == ["starttls", "login", "send", "quit"]
    assert smtp.msg is not None and "[AATE CRITICAL] halt" in smtp.msg["Subject"]


def test_email_failure_is_a_notify_error() -> None:
    sink = EmailAlertSink(
        host="h", port=587, sender="a@x", recipient="b@x", smtp_factory=lambda *_: FakeSmtp(True)
    )
    with pytest.raises(NotifyError):
        sink.send(_alert())


def test_async_sink_never_blocks_never_raises_and_flushes_on_close() -> None:
    got: list[str] = []

    class Flaky:
        def send(self, alert: Alert) -> None:
            if alert.kind == "bad":
                raise NotifyError("x")
            time.sleep(0.01)
            got.append(alert.kind)

    sink = AsyncAlertSink(Flaky())
    for kind in ("a", "bad", "b"):
        sink.send(_alert(kind=kind))
    sink.close()
    assert got == ["a", "b"] and sink.failures == 1  # one failure did not stop the worker


def test_async_sink_drops_the_oldest_when_full() -> None:
    gate_open = False
    got: list[str] = []

    class Slow:
        def send(self, alert: Alert) -> None:
            while not gate_open:
                time.sleep(0.005)
            got.append(alert.kind)

    sink = AsyncAlertSink(Slow(), max_pending=2)
    for kind in ("k1", "k2", "k3", "k4", "k5"):
        sink.send(_alert(kind=kind))  # must return immediately even though the worker is stuck
    gate_open = True
    sink.close()
    assert got[-1] == "k5" and len(got) <= 3  # newest kept


def test_settings_half_configured_channels_are_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "SMTP_HOST", "MAIL_FROM", "MAIL_TO"):
        monkeypatch.delenv(f"AATE_NOTIFY_{var}", raising=False)
    assert build_sinks(load_notify_settings(None)) == []  # nothing configured = no sinks
    monkeypatch.setenv("AATE_NOTIFY_TELEGRAM_BOT_TOKEN", TOKEN)
    with pytest.raises(ConfigError, match="together"):
        load_notify_settings(None)
    monkeypatch.setenv("AATE_NOTIFY_TELEGRAM_CHAT_ID", "42")
    settings = load_notify_settings(None)
    assert len(build_sinks(settings)) == 1 and TOKEN in settings.secret_values()
    monkeypatch.setenv("AATE_NOTIFY_SMTP_HOST", "smtp.example")
    with pytest.raises(ConfigError, match="e-mail needs"):
        load_notify_settings(None)
    assert isinstance(settings, NotifySettings)
