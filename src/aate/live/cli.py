"""Operator CLI (M8): ``python -m aate.live <command> --config PATH``.

Commands: run, halt, resume, status, show-arming, heartbeat.

``heartbeat`` is the external watchdog check (M8d): exit 0 = the runner is beating, exit 4 =
missing/unreadable/stale heartbeat. Run it from cron/systemd and alert on a non-zero exit.

``run`` is SHADOW unless ``--live --arm "<phrase>"`` is given; the phrase comes from
``show-arming`` and binds to the current config, so any config edit disarms it. ``halt`` works
from a second terminal while the bot runs (the bot reads the halt file every tick) and also when
the bot is down. ``resume`` is the ONLY way to clear a halt.
"""

import argparse
import signal
import sys
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from aate.config import load_config, load_credentials
from aate.config.models import AppConfig
from aate.domain.errors import AateError, ConfigError
from aate.exchange.indodax.private import IndodaxPrivateReadClient
from aate.exchange.indodax.public import IndodaxPublicClient
from aate.exchange.indodax.trade import IndodaxTradeClient
from aate.exchange.timing import SystemWallClock
from aate.live.daemon import LiveStartRefused
from aate.live.guard import HaltController, arming_phrase
from aate.live.ops import check_heartbeat
from aate.live.runner import Mode, assemble_live
from aate.logging import configure_logging
from aate.marketdata.store import SqliteCandleStore


def _load(path: str) -> AppConfig:
    app = load_config(path)
    if app.pilot is None:
        raise ConfigError("config has no [pilot] section")
    return app


def _heartbeat(app: AppConfig):  # type: ignore[no-untyped-def]
    assert app.pilot is not None
    return check_heartbeat(
        Path(app.pilot.state_dir) / "heartbeat.json",
        datetime.now(UTC),
        app.pilot.heartbeat_stale_seconds,
    )


def check_arming(app: AppConfig, live: bool, arm: str | None) -> Mode:
    """Live only with the config switch on AND the exact arming phrase; anything else is shadow
    (no phrase) or an error (wrong phrase / switch off)."""
    if not live:
        if arm:
            raise ConfigError("--arm given without --live")
        return Mode.SHADOW
    assert app.execution is not None
    if not app.execution.live_orders_enabled:
        raise ConfigError("--live needs execution.live_orders_enabled = true in the config")
    if arm != arming_phrase(app):
        raise ConfigError("arming phrase missing or wrong (use `show-arming`; config edits disarm)")
    return Mode.LIVE


def _run(app: AppConfig, mode: Mode, protect_only: bool) -> int:
    creds = load_credentials()
    if not creds.configured:
        raise ConfigError("AATE_INDODAX_API_KEY / AATE_INDODAX_API_SECRET are not set")
    redactor = configure_logging(level=app.logging.level, json_output=app.logging.json_output)
    for secret in creds.secret_values():
        redactor.register(secret)
    assert app.private_exchange is not None and app.market_data is not None
    stop = {"flag": False}
    signal.signal(signal.SIGINT, lambda *_: stop.update(flag=True))
    signal.signal(signal.SIGTERM, lambda *_: stop.update(flag=True))
    wall = SystemWallClock()
    with (
        IndodaxPublicClient(app.exchange) as public,
        IndodaxPrivateReadClient(app.private_exchange, creds) as reader,
    ):
        trade = (
            IndodaxTradeClient(app.private_exchange, creds, live_orders_enabled=True)
            if mode is Mode.LIVE
            else None  # shadow mode never even constructs a trade client
        )
        try:
            bundle = assemble_live(
                app=app,
                mode=mode,
                public=public,
                reader=reader,
                trade=trade,
                store=SqliteCandleStore(app.market_data.history_db_path),
                wall_clock=wall,
            )
            issues = bundle.daemon.start(wall.utcnow(), protect_only=protect_only)
        except LiveStartRefused as exc:
            print("REFUSED TO START:\n- " + "\n- ".join(exc.issues), file=sys.stderr)
            return 3
        if issues:
            print("started HALTED (protect-only):\n- " + "\n- ".join(issues), file=sys.stderr)
        print(f"AATE live runner started, mode={mode.value}")
        try:
            bundle.daemon.run(
                now_fn=wall.utcnow, sleep=time.sleep, should_stop=lambda: stop["flag"]
            )
        finally:
            if trade is not None:
                trade.close()
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="aate.live", description=__doc__)
    ap.add_argument(
        "command", choices=["run", "halt", "resume", "status", "show-arming", "heartbeat"]
    )
    ap.add_argument("--config", required=True)
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--arm")
    ap.add_argument("--protect-only", action="store_true")
    ap.add_argument("--reason", default="manual halt")
    args = ap.parse_args(argv)
    try:
        app = _load(args.config)
        assert app.pilot is not None
        halt = HaltController(Path(app.pilot.state_dir))
        if args.command == "show-arming":
            print(arming_phrase(app))
        elif args.command == "halt":
            st = halt.halt(args.reason, "manual", datetime.now(UTC))
            print(f"HALTED: {st.reason} (source {st.source})")
        elif args.command == "resume":
            halt.resume()
            print("halt cleared; the next start re-runs the full start-up reconciliation")
        elif args.command == "status":
            st = halt.status()
            print(f"halted={st.halted} source={st.source} reason={st.reason} at={st.at}")
            print("heartbeat: " + _heartbeat(app).detail)
        elif args.command == "heartbeat":
            check = _heartbeat(app)
            print(f"{'OK' if check.ok else 'STALE'}: {check.detail} (halted={check.halted})")
            return 0 if check.ok else 4
        else:
            return _run(app, check_arming(app, args.live, args.arm), args.protect_only)
    except AateError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
