"""Observation gate and static report for paper trading (M7f). CLI-free: returns Markdown/HTML.

The window and minimum trade count come from ``[paper]`` config, fixed before any result. The
report states a status, never a verdict on profitability."""

import html
from collections import Counter
from datetime import datetime, timedelta
from enum import StrEnum

from aate.config.models import PaperConfig
from aate.domain.base import DomainModel
from aate.orchestration import Outcome, TickRecord


class ObservationStatus(StrEnum):
    RUNNING = "running"  # window not over yet
    COMPLETE = "complete"  # window over AND minimum closed trades reached
    INSUFFICIENT_TRADES = "insufficient_trades"  # window over, too few trades: NO conclusion


class Observation(DomainModel):
    status: ObservationStatus
    days_elapsed: int
    closed_trades: int
    detail: str


def observation_status(
    cfg: PaperConfig, started_at: datetime, now: datetime, closed_trades: int
) -> Observation:
    elapsed = now - started_at
    days = max(0, elapsed.days)
    if elapsed < timedelta(days=cfg.observation_days):
        status, why = ObservationStatus.RUNNING, f"{days}/{cfg.observation_days} days"
    elif closed_trades >= cfg.min_closed_trades:
        status, why = ObservationStatus.COMPLETE, "window and minimum trades reached"
    else:
        status = ObservationStatus.INSUFFICIENT_TRADES
        why = f"{closed_trades} < {cfg.min_closed_trades} closed trades: no conclusion possible"
    return Observation(status=status, days_elapsed=days, closed_trades=closed_trades, detail=why)


def render_markdown(records: list[TickRecord], obs: Observation, *, top_reasons: int = 8) -> str:
    outcomes: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    regimes: Counter[str] = Counter()
    blocked = 0
    for r in records:
        blocked += r.entries_blocked is not None
        if r.entries_blocked:
            reasons[f"tick: {r.entries_blocked}"] += 1
        for p in r.pairs:
            outcomes[p.outcome.value] += 1
            regimes[p.regime.value if p.regime else "none"] += 1
            if p.outcome in (Outcome.REJECTED, Outcome.WAIT):
                for reason in p.reasons[:1]:
                    reasons[reason[:80]] += 1
    sub = sum(len(r.submitted) for r in records)
    lines = [
        "# Paper trading report",
        "",
        f"Status: **{obs.status.value}** ({obs.detail}). This is not a profitability claim.",
        "",
        f"- ticks: {len(records)}; ticks with entries blocked: {blocked}",
        f"- entries submitted: {sub}; closed trades counted: {obs.closed_trades}",
        "- outcomes: " + (", ".join(f"{k}={v}" for k, v in sorted(outcomes.items())) or "none"),
        "- regimes seen: " + (", ".join(f"{k}={v}" for k, v in sorted(regimes.items())) or "none"),
        "",
        "## Top wait/reject/block reasons",
        *[f"- {n} x {text}" for text, n in reasons.most_common(top_reasons)],
    ]
    return "\n".join(lines)


def render_html(markdown: str) -> str:
    """Static page: the Markdown in a <pre>, escaped. No scripts, no network."""
    return (
        "<!doctype html><meta charset=utf-8><title>AATE paper report</title>"
        f"<pre style='font:14px/1.4 monospace;white-space:pre-wrap'>{html.escape(markdown)}</pre>"
    )


__all__ = [
    "Observation",
    "ObservationStatus",
    "observation_status",
    "render_html",
    "render_markdown",
]
