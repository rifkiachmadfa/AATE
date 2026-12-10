"""Paper-trading CLI (M7h): ``python -m aate.paper <command> --config PATH``.

Commands: ``run`` (real public data, simulated fills, no API key needed) and ``report``
(observation status + decision summary from the paper journal; never a profitability claim).

``run`` evaluates ``candidate`` strategies only with ``--evaluate-candidates`` (ADR-026/027): the
flag is recorded in ``paper_meta.json`` and cannot change mid-run. Without it a candidate-only
registry means every tick is WAIT, which is the correct fail-closed behaviour.
"""

import argparse
import signal
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from aate.config import load_config
from aate.config.models import AppConfig
from aate.domain.errors import AateError, ConfigError
from aate.exchange.indodax.public import IndodaxPublicClient
from aate.exchange.timing import SystemWallClock
from aate.execution import PositionState, SqliteExecutionStore
from aate.logging import configure_logging
from aate.logging.setup import supports_color
from aate.marketdata.store import SqliteCandleStore
from aate.paper.console import Console, format_banner, next_due
from aate.paper.journal import SqliteJournal
from aate.paper.report import observation_status, render_html, render_markdown
from aate.paper.runner import assemble_paper, read_meta


def _pairs(app: AppConfig, arg: str | None) -> tuple[str, ...]:
    if arg and arg.strip().lower() == "auto":
        return ()  # M9f: the scanner chooses the pairs (see _is_auto)
    if arg:
        return tuple(p.strip() for p in arg.split(",") if p.strip())
    if app.pilot is not None:
        return tuple(app.pilot.pairs)
    raise ConfigError("give --pairs (e.g. btc_idr) or declare [pilot].pairs")


def _is_auto(arg: str | None) -> bool:
    return bool(arg) and str(arg).strip().lower() == "auto"


def _margin(app: AppConfig, arg: str | None) -> float:
    if arg is not None:
        return float(Decimal(arg))
    if app.pilot is not None:
        return float(app.pilot.tick_margin_seconds)
    raise ConfigError("give --margin-seconds or declare [pilot].tick_margin_seconds")


def _account_text(bundle) -> tuple[str, str]:  # type: ignore[no-untyped-def]
    account = bundle.sim.get_account()
    idr = account.balance_of("idr")
    cash = f"Rp {idr.total:,.0f}".replace(",", ".") if idr else "Rp 0"
    others = [
        f"{b.currency} {b.total.normalize():f}"
        for b in account.balances
        if b.currency != "idr" and b.total > 0
    ]
    return cash, ", ".join(others)


def _run(app: AppConfig, args: argparse.Namespace) -> int:
    assert app.market_data is not None and app.paper is not None
    pretty = args.log_format == "pretty" or (
        args.log_format == "config" and not app.logging.json_output
    )
    color = supports_color(sys.stdout) and not args.no_color
    configure_logging(
        level=args.log_level or app.logging.level,
        json_output=app.logging.json_output,
        pretty=pretty,
        color=supports_color(sys.stderr) and not args.no_color,
    )
    stop = {"flag": False}
    signal.signal(signal.SIGINT, lambda *_: stop.update(flag=True))
    signal.signal(signal.SIGTERM, lambda *_: stop.update(flag=True))
    wall = SystemWallClock()
    margin = _margin(app, args.margin_seconds)
    holder: dict[str, object] = {}
    console = Console(
        sys.stdout,
        color=color,
        interactive=sys.stdout.isatty() and not args.no_color,
        wall_now=wall.utcnow,
        margin_seconds=margin,
        account_fn=lambda: _account_text(holder["bundle"]),
    )
    with IndodaxPublicClient(app.exchange) as public:
        bundle = assemble_paper(
            app=app,
            public=public,
            store=SqliteCandleStore(app.market_data.history_db_path),
            wall_clock=wall,
            pair_ids=_pairs(app, args.pairs),
            auto_pairs=_is_auto(args.pairs),
            research_candidates=args.evaluate_candidates,
            on_record=console.on_record,
        )
        holder["bundle"] = bundle
        recovery = bundle.daemon.start(bundle.clock.utcnow())
        console.print(
            format_banner(
                pairs=["auto (scanner watchlist)"]
                if bundle.auto_pairs
                else [p.id for p in bundle.pairs],
                research=bundle.research_candidates,
                state_dir=str(bundle.state_dir),
                margin_seconds=margin,
                started_at=bundle.started_at,
                first_tick=next_due(wall.utcnow(), margin),
                issues=recovery.issues,
                color=color,
            )
        )
        try:
            bundle.daemon.run(
                now_fn=wall.utcnow,
                sleep=lambda sec: console.sleep(sec, lambda: stop["flag"]),
                should_stop=lambda: stop["flag"],
                margin_seconds=margin,
            )
        finally:
            console.close()
            bundle.close()
            print("paper runner dihentikan; state tersimpan.")
    return 0


def _closed_trades(state_dir: Path) -> int:
    path = state_dir / "execution.db"
    if not path.exists():
        return 0
    with SqliteExecutionStore(path) as store:
        return sum(1 for p in store.load_positions() if p.state is PositionState.CLOSED)


def _report(app: AppConfig, args: argparse.Namespace) -> int:
    assert app.paper is not None
    state_dir = Path(app.paper.state_dir)
    journal_path = state_dir / "journal.db"
    meta = read_meta(state_dir)
    if meta is None or not journal_path.exists():
        raise ConfigError(f"no paper run found in {state_dir} (run `python -m aate.paper run`)")
    journal = SqliteJournal(journal_path)
    try:
        records = journal.records()
    finally:
        journal.close()
    started = datetime.fromisoformat(str(meta["started_at"]))
    obs = observation_status(app.paper, started, datetime.now(UTC), _closed_trades(state_dir))
    text = render_markdown(records, obs)
    if meta["research_candidates"]:
        text += (
            "\n\n> research mode: candidate strategies were evaluated (ADR-026/027). "
            "This is an observation, NOT validation or a profitability claim."
        )
    print(text)
    if args.html:
        Path(args.html).write_text(render_html(text), encoding="utf-8")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="aate.paper", description=__doc__)
    ap.add_argument("command", choices=["run", "report"])
    ap.add_argument("--config", required=True)
    ap.add_argument(
        "--pairs",
        help="comma-separated pair ids, or 'auto' (scanner watchlist; needs [scanner] and "
        "[watchlist]); default [pilot].pairs",
    )
    ap.add_argument("--margin-seconds", help="delay after each 15m close; default [pilot]")
    ap.add_argument("--evaluate-candidates", action="store_true")
    ap.add_argument(
        "--log-format",
        choices=["pretty", "json", "config"],
        default="pretty",
        help="run: pretty (default, readable), json, or config (follow [logging].json_output)",
    )
    ap.add_argument("--log-level", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    ap.add_argument("--no-color", action="store_true", help="run: plain text, no colours/countdown")
    ap.add_argument("--html", help="report: also write a static HTML file")
    args = ap.parse_args(argv)
    try:
        app = load_config(args.config)
        if app.paper is None or app.market_data is None:
            raise ConfigError("config needs [paper] and [market_data]")
        return _run(app, args) if args.command == "run" else _report(app, args)
    except AateError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
