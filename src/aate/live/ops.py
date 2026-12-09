"""Operational monitoring (M8d): heartbeat, alerts, daily report, live-vs-paper comparison.

OBSERVABILITY ONLY. Nothing here sends an order, changes a limit, or clears a halt. A failure in
this module is logged and counted but never stops the trading tick: protecting open positions
matters more than reporting. Alerts go to ``alerts.jsonl`` (plus any extra sink); there is no
network call, so a notifier (Telegram, e-mail, ...) is an extra ``AlertSink`` supplied by the
operator, and the external watchdog is ``python -m aate.live heartbeat``.

Reports are derived from the persistent tick journal, the order ledger and positions, so they
survive a restart. Nothing in a report is a profitability claim.
"""

import json
import logging
import os
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Protocol, cast

from aate.accounting import DayBoundary
from aate.config.models import FeeConfig, PaperConfig, PilotConfig
from aate.domain.orders import Fill
from aate.execution.orders import ManagedOrder
from aate.execution.positions import ExitReason, Position
from aate.live.guard import HaltStatus
from aate.live.monitor import TickHealth
from aate.orchestration import Outcome, TickRecord
from aate.regime import Regime
from aate.risk import RiskContext

_log = logging.getLogger(__name__)
_HUNDRED = Decimal(100)
_BPS = Decimal(10_000)
_FUTURE_SKEW_SECONDS = 60.0
_KEEP_SUMMARY_DAYS = 60


# ---------------------------------------------------------------- alerts


@dataclass(frozen=True)
class Alert:
    at: datetime
    kind: str
    severity: str  # "critical" | "warning" | "info"
    message: str

    def as_json(self) -> str:
        return json.dumps(
            {
                "at": self.at.isoformat(),
                "kind": self.kind,
                "severity": self.severity,
                "message": self.message[:500],
            }
        )


class AlertSink(Protocol):
    def send(self, alert: Alert) -> None: ...


class FileAlertSink:
    """Append-only JSON lines. Always on, because the daily report counts these."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def send(self, alert: Alert) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as fh:
            fh.write(alert.as_json() + "\n")
        level = logging.ERROR if alert.severity == "critical" else logging.WARNING
        _log.log(level, "ALERT %s: %s", alert.kind, alert.message)


# ---------------------------------------------------------------- heartbeat


@dataclass(frozen=True)
class HeartbeatCheck:
    ok: bool
    detail: str
    age_seconds: float | None = None
    halted: bool | None = None


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def write_heartbeat(path: Path, body: Mapping[str, object]) -> None:
    _atomic_write(path, json.dumps(dict(body)))


def check_heartbeat(path: Path, now: datetime, max_age_seconds: Decimal) -> HeartbeatCheck:
    """Fail-closed watchdog check: missing, unreadable, future-dated or old = NOT ok. A halted bot
    that still beats is alive (ok=True, halted=True): halting is not a crash."""
    if not path.exists():
        return HeartbeatCheck(False, "no heartbeat file")
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
        at = datetime.fromisoformat(str(body["at"]))
        if at.tzinfo is None:
            raise ValueError("naive timestamp")
        halted = bool(body.get("halted"))
    except (OSError, ValueError, KeyError, TypeError):
        return HeartbeatCheck(False, "heartbeat unreadable")
    age = (now - at).total_seconds()
    if age < -_FUTURE_SKEW_SECONDS:
        return HeartbeatCheck(False, f"heartbeat is {-age:.0f}s in the future", age, halted)
    if Decimal(str(age)) > max_age_seconds:
        return HeartbeatCheck(
            False, f"heartbeat is {age:.0f}s old (> {max_age_seconds}s)", age, halted
        )
    return HeartbeatCheck(True, f"alive, {max(age, 0.0):.0f}s old", age, halted)


# ---------------------------------------------------------------- report


def _fee_quote(fill: Fill) -> Decimal | None:
    if fill.fee_currency == fill.pair.quote:
        return fill.fee
    if fill.fee_currency == fill.pair.base:
        return fill.fee * fill.price
    return None


def _exit_shortfalls_bps(
    positions: Sequence[Position],
    orders: Mapping[str, ManagedOrder],
    day: date,
    day_of: Callable[[datetime], date],
) -> list[Decimal]:
    """Exit shortfall versus the level that triggered the exit (same definition as the halt
    monitor: stop for stop exits, target for target exits; time stops have no reference)."""
    out: list[Decimal] = []
    for p in positions:
        if p.exit_reason in (None, ExitReason.TIME_STOP, ExitReason.MANUAL) or p.closed_at is None:
            continue
        if day_of(p.closed_at) != day:
            continue
        ref = p.target_price if p.exit_reason is ExitReason.TARGET else p.stop_price
        for cid in p.exit_client_order_ids:
            order = orders.get(cid)
            if order is None or not order.fills or not order.is_terminal:
                continue
            qty = sum((f.quantity for f in order.fills), Decimal(0))
            avg = sum((f.notional for f in order.fills), Decimal(0)) / qty
            out.append((ref - avg) / ref * _BPS)
    return out


@dataclass(frozen=True)
class _Rates:
    ticks: int
    entries_per_100_ticks: Decimal | None
    blocked_share_pct: Decimal | None
    wait_share_pct: Decimal | None


def _rates(ticks: Sequence[TickRecord]) -> _Rates:
    n = len(ticks)
    if n == 0:
        return _Rates(0, None, None, None)
    submitted = sum(len(t.submitted) for t in ticks)
    blocked = sum(1 for t in ticks if t.entries_blocked)
    evals = [p for t in ticks for p in t.pairs if p.outcome is not Outcome.SKIPPED]
    waits = sum(1 for p in evals if p.outcome is Outcome.WAIT)
    return _Rates(
        n,
        Decimal(submitted) * _HUNDRED / n,
        Decimal(blocked) * _HUNDRED / n,
        (Decimal(waits) * _HUNDRED / len(evals)) if evals else None,
    )


def _fmt(value: Decimal | None, unit: str = "") -> str:
    return "n/a" if value is None else f"{value:.2f}{unit}"


def build_daily_report(
    *,
    day: date,
    mode: str,
    ticks: Sequence[TickRecord],
    summary: Mapping[str, str] | None,
    orders: Sequence[ManagedOrder],
    positions: Sequence[Position],
    alerts: Sequence[Mapping[str, object]],
    day_of: Callable[[datetime], date],
    fees: FeeConfig,
    paper: PaperConfig,
    pilot: PilotConfig,
    paper_ticks: Sequence[TickRecord] | None,
) -> str:
    """Markdown report for one trading day (WIB). Pure: every input is passed in."""
    outcomes: Counter[str] = Counter()
    regimes: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    abnormal = unclean = 0
    for t in ticks:
        unclean += not t.reconciliation_clean
        if t.entries_blocked:
            reasons[t.entries_blocked[:80]] += 1
        abnormal += any(p.regime is Regime.ABNORMAL for p in t.pairs)
        for p in t.pairs:
            outcomes[p.outcome.value] += 1
            regimes[p.regime.value if p.regime else "none"] += 1
    submitted = sum(len(t.submitted) for t in ticks)
    closed_today = [p for p in positions if p.closed_at and day_of(p.closed_at) == day]
    by_id = {o.client_order_id: o for o in orders}
    fills = [f for o in orders for f in o.fills if day_of(f.timestamp) == day]

    notional = fee_total = Decimal(0)
    unknown_fee = 0
    for f in fills:
        fq = _fee_quote(f)
        if fq is None:
            unknown_fee += 1
            continue
        notional += f.notional
        fee_total += fq
    live_fee_pct = (fee_total * _HUNDRED / notional) if notional > 0 else None
    shortfalls = _exit_shortfalls_bps(positions, by_id, day, day_of)
    live_slip = (sum(shortfalls, Decimal(0)) / len(shortfalls)) if shortfalls else None

    fee_limit = fees.taker_fee_percent + pilot.fee_tolerance_percent
    slip_limit = paper.exit_slippage_bps + pilot.slippage_tolerance_bps
    fee_flag = (
        "n/a" if live_fee_pct is None else ("DEVIATION" if live_fee_pct > fee_limit else "ok")
    )
    slip_flag = "n/a" if live_slip is None else ("DEVIATION" if live_slip > slip_limit else "ok")
    if unknown_fee:
        fee_flag += f" ({unknown_fee} fills with unknown fee currency excluded)"

    live_rates = _rates(ticks)
    if paper_ticks:
        same_day = [t for t in paper_ticks if day_of(t.now) == day]
        paper_rates, basis = (
            (_rates(same_day), "paper, same day")
            if same_day
            else (_rates(paper_ticks), "paper, all days")
        )
    else:
        paper_rates, basis = _Rates(0, None, None, None), "paper journal not found"

    alert_kinds = Counter(str(a.get("kind")) for a in alerts)
    critical = [a for a in alerts if a.get("severity") == "critical"][:10]
    s = summary or {}
    lines = [
        f"# AATE live daily report - {day.isoformat()} (WIB)",
        "",
        f"Mode: **{mode}**. Operational report, not a profitability claim.",
        "",
        "## Activity",
        f"- ticks: {len(ticks)}; entries submitted: {submitted}; "
        f"closed trades: {len(closed_today)}",
        f"- fills: {len(fills)}; ticks with unclean reconciliation: {unclean}; "
        f"ticks with ABNORMAL regime: {abnormal}",
        "- outcomes: " + (", ".join(f"{k}={v}" for k, v in sorted(outcomes.items())) or "none"),
        "- regimes: " + (", ".join(f"{k}={v}" for k, v in sorted(regimes.items())) or "none"),
        "- top block reasons: "
        + ("; ".join(f"{n}x {r}" for r, n in reasons.most_common(5)) or "none"),
        "",
        "## Account (last tick of the day)",
        f"- equity: {s.get('equity', 'n/a')}; "
        f"start-of-day equity: {s.get('start_of_day_equity', 'n/a')}",
        f"- realized net PnL: {s.get('realized', 'n/a')}; "
        f"unrealized net PnL: {s.get('unrealized', 'n/a')}",
        f"- entries today: {s.get('entries_today', 'n/a')}",
        "",
        "## Alerts",
        "- counts: " + (", ".join(f"{k}={v}" for k, v in sorted(alert_kinds.items())) or "none"),
        *[f"- CRITICAL {a.get('at')}: {a.get('kind')}: {a.get('message')}" for a in critical],
        "",
        f"## Live vs paper (paper basis: {basis})",
        "| Metric | Paper | Live | Check |",
        "|---|---|---|---|",
        f"| Fee % of notional (assumed taker {fees.taker_fee_percent}, limit {fee_limit}) "
        f"| {fees.taker_fee_percent} | {_fmt(live_fee_pct)} | {fee_flag} |",
        f"| Exit shortfall bps (assumed {paper.exit_slippage_bps}, limit {slip_limit}) "
        f"| {paper.exit_slippage_bps} | {_fmt(live_slip)} | {slip_flag} |",
        f"| Entries per 100 ticks | {_fmt(paper_rates.entries_per_100_ticks)} "
        f"| {_fmt(live_rates.entries_per_100_ticks)} | info |",
        f"| Ticks with entries blocked % | {_fmt(paper_rates.blocked_share_pct)} "
        f"| {_fmt(live_rates.blocked_share_pct)} | info |",
        f"| WAIT share of evaluations % | {_fmt(paper_rates.wait_share_pct)} "
        f"| {_fmt(live_rates.wait_share_pct)} | info |",
        "",
        "Fee and exit-shortfall limits are the same ones that auto-halt the bot (ADR-028). "
        "Behaviour rows are informational: a large gap means paper was not representative, "
        "not that either side is right.",
    ]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- monitor


_ANOMALY_TEXT = {
    "refresh_failed": "candle refresh failed this tick (data may be stale)",
    "account_unavailable": "account/balance read failed this tick",
    "reconciliation_unclean": "order/position reconciliation is not clean",
    "all_pairs_stale": "every pilot pair has no fresh 15m candle",
    "abnormal_regime": "a pilot pair is in the ABNORMAL regime",
}


class OpsMonitor:
    def __init__(
        self,
        *,
        state_dir: Path,
        mode: str,
        pilot: PilotConfig,
        fees: FeeConfig,
        paper: PaperConfig,
        day: DayBoundary,
        records_fn: Callable[[], Sequence[TickRecord]],
        paper_records_fn: Callable[[], Sequence[TickRecord]] | None = None,
        extra_sinks: Sequence[AlertSink] = (),
    ) -> None:
        self._dir, self._mode = state_dir, mode
        self._pilot, self._fees, self._paper = pilot, fees, paper
        self._day = day
        self._records_fn, self._paper_fn = records_fn, paper_records_fn
        self._heartbeat = state_dir / "heartbeat.json"
        self._alerts = state_dir / "alerts.jsonl"
        self._reports = state_dir / "reports"
        self._summaries = state_dir / "day_summaries.json"
        self._sinks: list[AlertSink] = [FileAlertSink(self._alerts), *extra_sinks]
        self._active: set[str] = set()
        self._halted: bool | None = None
        self._last_tick: datetime | None = None
        self._ticks = 0
        self.errors = 0  # swallowed failures of this module (visible in the heartbeat)
        self._checked_day: date | None = None

    # ---------------------------------------------------------- alerts

    def alert(self, now: datetime, kind: str, severity: str, message: str) -> None:
        alert = Alert(now, kind, severity, message)
        for sink in self._sinks:
            try:
                sink.send(alert)
            except Exception as exc:  # noqa: BLE001 - one broken sink must not hide the others
                self.errors += 1
                _log.error("alert sink %s failed: %s", type(sink).__name__, exc)

    def _watch_halt(self, now: datetime, halt: HaltStatus) -> None:
        if halt.halted and self._halted is not True:
            self.alert(now, "halt", "critical", f"HALTED ({halt.source}): {halt.reason}")
        elif not halt.halted and self._halted is True:
            self.alert(now, "halt_cleared", "info", "halt cleared by resume")
        self._halted = halt.halted

    def _watch_anomalies(self, now: datetime, record: TickRecord, health: TickHealth) -> None:
        on = {
            "refresh_failed": health.refresh_failed,
            "account_unavailable": health.account_unavailable,
            "reconciliation_unclean": not health.reconciliation_clean,
            "all_pairs_stale": health.all_pairs_stale,
            "abnormal_regime": any(p.regime is Regime.ABNORMAL for p in record.pairs),
        }
        for kind, active in on.items():  # alert on the rising edge only, so no spam
            if active and kind not in self._active:
                self._active.add(kind)
                self.alert(now, f"anomaly:{kind}", "warning", _ANOMALY_TEXT[kind])
            elif not active and kind in self._active:
                self._active.discard(kind)
                self.alert(
                    now, f"anomaly_cleared:{kind}", "info", _ANOMALY_TEXT[kind] + " - cleared"
                )

    # ---------------------------------------------------------- heartbeat

    def beat(self, now: datetime, halt: HaltStatus) -> None:
        """Called on every run-loop iteration (well inside ``heartbeat_stale_seconds``) and after
        every tick. Also notices a manual halt/resume made from a second terminal."""
        self._safe(self._watch_halt, now, halt)
        self._safe(
            write_heartbeat,
            self._heartbeat,
            {
                "at": now.isoformat(),
                "mode": self._mode,
                "halted": halt.halted,
                "halt_reason": halt.reason if halt.halted else None,
                "last_tick": self._last_tick.isoformat() if self._last_tick else None,
                "ticks": self._ticks,
                "ops_errors": self.errors,
            },
        )

    # ---------------------------------------------------------- per tick

    def on_tick(
        self,
        now: datetime,
        *,
        record: TickRecord,
        health: TickHealth,
        halt: HaltStatus,
        context: RiskContext | None,
        orders: Sequence[ManagedOrder],
        positions: Sequence[Position],
    ) -> None:
        self._ticks += 1
        self._last_tick = now
        self._safe(self._watch_anomalies, now, record, health)
        self._safe(self._store_summary, context)
        self.beat(now, halt)
        self._safe(self._daily_reports, now, orders, positions)

    def _safe(self, fn: Callable[..., object], *args: object) -> None:
        try:
            fn(*args)
        except Exception as exc:  # noqa: BLE001 - observability must never stop the tick
            self.errors += 1
            _log.error(
                "ops step %s failed: %s: %s", getattr(fn, "__name__", fn), type(exc).__name__, exc
            )

    # ---------------------------------------------------------- daily report

    def _load_summaries(self) -> dict[str, dict[str, str]]:
        try:
            return cast(
                "dict[str, dict[str, str]]", json.loads(self._summaries.read_text(encoding="utf-8"))
            )
        except (OSError, ValueError):
            return {}

    def _store_summary(self, ctx: RiskContext | None) -> None:
        if ctx is None:
            return
        data = self._load_summaries()
        data[ctx.trading_day.isoformat()] = {
            "equity": str(ctx.equity),
            "start_of_day_equity": str(ctx.start_of_day_equity),
            "realized": str(ctx.realized_net_pnl_today),
            "unrealized": str(ctx.unrealized_net_pnl_today),
            "entries_today": str(ctx.entries_today),
        }
        for old in sorted(data)[:-_KEEP_SUMMARY_DAYS]:
            del data[old]
        _atomic_write(self._summaries, json.dumps(data))

    def _day_alerts(self, day: date) -> list[dict[str, object]]:
        out: list[dict[str, object]] = []
        try:
            lines = self._alerts.read_text(encoding="utf-8").splitlines()
        except OSError:
            return out
        for line in lines:
            try:
                body = json.loads(line)
                if self._day.day_of(datetime.fromisoformat(body["at"])) == day:
                    out.append(body)
            except (ValueError, KeyError, TypeError):
                continue
        return out

    def _daily_reports(
        self, now: datetime, orders: Sequence[ManagedOrder], positions: Sequence[Position]
    ) -> None:
        """Write a report for every finished trading day that has ticks and no report yet. Looked
        up once per day, and again after a failure; survives restarts (journal + report files)."""
        today = self._day.day_of(now)
        if self._checked_day == today:
            return
        by_day: dict[date, list[TickRecord]] = {}
        for r in self._records_fn():
            by_day.setdefault(self._day.day_of(r.now), []).append(r)
        paper_ticks = list(self._paper_fn()) if self._paper_fn is not None else None
        summaries = self._load_summaries()
        for d in sorted(by_day):
            path = self._reports / f"daily_{d.isoformat()}.md"
            if d >= today or path.exists():
                continue
            text = build_daily_report(
                day=d, mode=self._mode, ticks=by_day[d], summary=summaries.get(d.isoformat()),
                orders=orders, positions=positions, alerts=self._day_alerts(d),
                day_of=self._day.day_of, fees=self._fees, paper=self._paper, pilot=self._pilot,
                paper_ticks=paper_ticks,
            )  # fmt: skip
            _atomic_write(path, text)
            self.alert(now, "daily_report", "info", f"report for {d.isoformat()}: {path}")
        self._checked_day = today


__all__ = [
    "Alert",
    "AlertSink",
    "FileAlertSink",
    "HeartbeatCheck",
    "OpsMonitor",
    "build_daily_report",
    "check_heartbeat",
    "write_heartbeat",
]
