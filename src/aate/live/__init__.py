"""Controlled live pilot (M8a-c): live runner, pilot guard, shadow mode, kill switch."""

from aate.live.adopt import AdoptionResult, adopt_manual_close
from aate.live.daemon import LiveDaemon, LiveStartRefused
from aate.live.evaluator import PilotStatus, PilotVerdict, evaluate_pilot
from aate.live.guard import (
    GuardedGateway,
    HaltController,
    HaltStatus,
    LiveExchange,
    ShadowGateway,
    arming_phrase,
)
from aate.live.monitor import HaltMonitor, TickHealth
from aate.live.notify import (
    AsyncAlertSink,
    EmailAlertSink,
    NotifySettings,
    TelegramAlertSink,
    build_sinks,
    load_notify_settings,
)
from aate.live.ops import (
    Alert,
    AlertSink,
    FileAlertSink,
    HeartbeatCheck,
    OpsMonitor,
    build_daily_report,
    check_heartbeat,
)
from aate.live.runner import LiveBundle, Mode, assemble_live

__all__ = [
    "AdoptionResult", "Alert", "AlertSink", "AsyncAlertSink", "EmailAlertSink", "NotifySettings",
    "PilotStatus", "PilotVerdict", "TelegramAlertSink", "adopt_manual_close", "build_sinks",
    "evaluate_pilot", "load_notify_settings", "FileAlertSink", "GuardedGateway", "HaltController",
    "HaltMonitor",
    "HaltStatus", "HeartbeatCheck", "LiveBundle", "LiveDaemon", "LiveExchange", "LiveStartRefused",
    "Mode", "OpsMonitor", "ShadowGateway", "TickHealth", "arming_phrase", "assemble_live",
    "build_daily_report", "check_heartbeat",
]  # fmt: skip
