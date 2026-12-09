"""Automatic pilot evaluator (M8f): applies ``[pilot_criteria]`` to the files the pilot wrote.

READ-ONLY. It never sends an order, halts, resumes or edits state, and needs no network.
Inputs: ``alerts.jsonl``, ``day_summaries.json``, ``reports/daily_*.md``, ``adoptions.jsonl`` and
the execution store. Verdicts are OPERATIONAL (plumbing, costs, loss budget), never a claim of
profitability. Anything a program cannot judge (is a DEVIATION explained? was an order sent
outside the whitelist?) is surfaced as ``REVIEW_REQUIRED``, never silently passed.

Precedence: ABORT > RUNNING > INCONCLUSIVE > REVIEW_REQUIRED > SUCCESS.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from pathlib import Path

from aate.config.models import PilotConfig, PilotCriteriaConfig
from aate.execution.positions import ExitReason, Position, PositionState
from aate.execution.store import SqliteExecutionStore

_HUNDRED = Decimal(100)
_LIVE_START_KINDS = ("started", "start_protect_only")


class PilotStatus(StrEnum):
    RUNNING = "RUNNING"
    ABORT = "ABORT"
    INCONCLUSIVE = "INCONCLUSIVE"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    SUCCESS = "SUCCESS"


EXIT_CODES = {
    PilotStatus.SUCCESS: 0,
    PilotStatus.RUNNING: 5,
    PilotStatus.REVIEW_REQUIRED: 6,
    PilotStatus.INCONCLUSIVE: 7,
    PilotStatus.ABORT: 8,
}


@dataclass(frozen=True)
class PilotVerdict:
    status: PilotStatus
    reasons: tuple[str, ...]
    days_elapsed: int
    closed_trades: int
    auto_halts: int
    cumulative_net_pnl: Decimal
    loss_limit: Decimal
    open_positions: int
    deviation_days: tuple[str, ...] = ()
    manual_checks: tuple[str, ...] = field(default=())

    def render(self) -> str:
        lines = [
            f"PILOT VERDICT: {self.status.value}",
            f"days elapsed (WIB): {self.days_elapsed}",
            f"closed trades: {self.closed_trades}",
            f"auto halts: {self.auto_halts}",
            f"cumulative net PnL (IDR): {self.cumulative_net_pnl} (abort at -{self.loss_limit})",
            f"open positions: {self.open_positions}",
            "reasons:",
            *(f"  - {r}" for r in self.reasons),
            "manual checks the evaluator cannot do:",
            *(f"  - {c}" for c in self.manual_checks),
        ]
        return "\n".join(lines)


MANUAL_CHECKS = (
    "no order outside the whitelist/limits reached the exchange (compare exchange history)",
    "every balance/order mismatch was explained",
    "no suspected key leak or unknown activity on the account",
    "every DEVIATION day in the daily reports was investigated and explained",
)


def _read_jsonl(path: Path) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            body = json.loads(line)
        except ValueError:
            continue
        if isinstance(body, dict):
            out.append(body)
    return out


def _load_positions(state_dir: Path) -> tuple[list[Position], dict[str, Decimal]] | None:
    """Positions plus filled entry quantity per entry order id; None if unreadable/missing."""
    path = state_dir / "execution.db"
    if not path.exists():
        return None
    try:
        store = SqliteExecutionStore(path)
    except Exception:  # noqa: BLE001 - an unreadable store is reported, never guessed
        return None
    try:
        positions = list(store.load_positions())
        filled = {o.client_order_id: o.filled_quantity for o in store.load_orders()}
    except Exception:  # noqa: BLE001
        return None
    finally:
        store.close()
    return positions, filled


def evaluate_pilot(
    *,
    criteria: PilotCriteriaConfig,
    pilot: PilotConfig,
    state_dir: Path,
    now: datetime,
    day_of: Callable[[datetime], date],
    start_day: date | None = None,
) -> PilotVerdict:
    alerts = _read_jsonl(state_dir / "alerts.jsonl")
    reasons: list[str] = []
    review: list[str] = []
    abort: list[str] = []

    # --- window start: first LIVE start alert unless the operator names the day
    if start_day is None:
        for a in alerts:
            if a.get("kind") in _LIVE_START_KINDS and "mode=live" in str(a.get("message", "")):
                try:
                    start_day = day_of(datetime.fromisoformat(str(a["at"])))
                except (ValueError, KeyError):
                    continue
                break
    today = day_of(now)
    if start_day is None:
        elapsed = 0
        reasons.append("no live start found in alerts.jsonl (use --start-day to name it)")
    else:
        elapsed = max((today - start_day).days + 1, 0)

    # --- cumulative net PnL (realized + unrealized per WIB day, net of fees), live window only
    pnl = Decimal(0)
    try:
        summaries = json.loads((state_dir / "day_summaries.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        summaries = {}
        review.append("day_summaries.json missing or unreadable: cumulative PnL unknown")
    for day_s, body in sorted(summaries.items()):
        try:
            if start_day is not None and date.fromisoformat(day_s) < start_day:
                continue
            pnl += Decimal(body["realized"]) + Decimal(body["unrealized"])
        except (ValueError, KeyError, ArithmeticError, TypeError):
            review.append(f"day summary {day_s} unreadable: cumulative PnL may be incomplete")
    if criteria.max_days > 60:
        review.append("pilot_criteria.max_days > 60: old day summaries are pruned, PnL undercounts")
    loss_limit = pilot.allocation_cap_quote * criteria.abort_cumulative_loss_percent / _HUNDRED
    if -pnl >= loss_limit:
        abort.append(f"cumulative net loss {-pnl} >= {loss_limit} IDR (abort limit)")

    # --- automatic halts (manual halts do not count)
    auto_halts = sum(
        1
        for a in alerts
        if a.get("kind") == "halt" and str(a.get("message", "")).startswith("HALTED (auto:")
    )
    if auto_halts >= criteria.abort_max_auto_halts:
        abort.append(f"{auto_halts} automatic halts >= {criteria.abort_max_auto_halts}")

    # --- unconditional abort that IS visible in alerts: withdrawal permission on the key
    if any("withdrawal permission" in str(a.get("message", "")).lower() for a in alerts):
        abort.append("a withdrawal permission was detected on the API key")

    # --- trades and exposure
    loaded = _load_positions(state_dir)
    closed = open_positions = 0
    if loaded is None:
        review.append("execution.db missing or unreadable: trades and open positions unknown")
    else:
        positions, filled = loaded
        for p in positions:
            if p.state is not PositionState.CLOSED:
                open_positions += 1
            elif (
                p.entry_counted
                and p.exit_reason is not ExitReason.MANUAL
                and filled.get(p.entry_client_order_id, Decimal(0)) > 0
                and (start_day is None or day_of(p.created_at) >= start_day)
            ):
                closed += 1
    adopted = _read_jsonl(state_dir / "adoptions.jsonl")
    if adopted:
        review.append(
            f"{len(adopted)} manual close(s) adopted: their PnL is NOT in the ledger, so the "
            "cumulative PnL and the trade count exclude them; reconcile against exchange history"
        )

    # --- DEVIATION days in the daily reports
    deviation_days: list[str] = []
    for report in sorted((state_dir / "reports").glob("daily_*.md")):
        try:
            if "DEVIATION" in report.read_text(encoding="utf-8"):
                deviation_days.append(report.stem.removeprefix("daily_"))
        except OSError:
            review.append(f"{report.name} unreadable")
    if deviation_days:
        review.append("DEVIATION in daily reports: " + ", ".join(deviation_days))

    # --- verdict
    if abort:
        status = PilotStatus.ABORT
        reasons = abort
    elif start_day is None:
        status = PilotStatus.RUNNING
    elif elapsed < criteria.min_days:
        status = PilotStatus.RUNNING
        reasons.append(f"window not reached: day {elapsed} of min {criteria.min_days}")
    elif closed < criteria.min_closed_trades:
        if elapsed >= criteria.max_days:
            status = PilotStatus.INCONCLUSIVE
            reasons.append(
                f"{closed} closed trades < {criteria.min_closed_trades} at max_days "
                f"({criteria.max_days}); do NOT extend the window"
            )
        else:
            status = PilotStatus.RUNNING
            reasons.append(f"{closed} closed trades < {criteria.min_closed_trades} so far")
    elif open_positions:
        status = PilotStatus.RUNNING if elapsed < criteria.max_days else PilotStatus.REVIEW_REQUIRED
        reasons.append(f"{open_positions} position(s) still open: success needs a flat account")
    elif review:
        status = PilotStatus.REVIEW_REQUIRED
    else:
        status = PilotStatus.SUCCESS
        reasons.append("all automatic criteria met (operational result, not a profit claim)")
    if elapsed > criteria.max_days and status is not PilotStatus.ABORT:
        reasons.append(f"window exceeded: decision was due at day {criteria.max_days}")
    reasons.extend(review)
    return PilotVerdict(
        status=status,
        reasons=tuple(reasons) or ("no issue found",),
        days_elapsed=elapsed,
        closed_trades=closed,
        auto_halts=auto_halts,
        cumulative_net_pnl=pnl,
        loss_limit=loss_limit,
        open_positions=open_positions,
        deviation_days=tuple(deviation_days),
        manual_checks=MANUAL_CHECKS,
    )


__all__ = ["EXIT_CODES", "MANUAL_CHECKS", "PilotStatus", "PilotVerdict", "evaluate_pilot"]
