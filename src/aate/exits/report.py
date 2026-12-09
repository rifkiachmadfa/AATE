"""Metrics and Markdown report for a replay (M6c). A description of what happened under stated
assumptions, not a claim that any variant is profitable."""

from collections import Counter
from datetime import datetime
from decimal import Decimal
from statistics import median

from aate.domain.base import DomainModel
from aate.exits.replay import ReplayResult, SimTrade

MIN_TRADES_NOTE = 30  # below this a mean R says very little


class Metrics(DomainModel):
    n: int
    win_rate: Decimal | None = None
    mean_r: Decimal | None = None
    median_r: Decimal | None = None
    total_r: Decimal | None = None
    profit_factor: Decimal | None = None  # None when there is no loss (or no trade)
    max_drawdown_r: Decimal | None = None  # peak-to-trough of cumulative R in trade order
    exits: dict[str, int] = {}


def summarize(trades: list[SimTrade] | tuple[SimTrade, ...]) -> Metrics:
    if not trades:
        return Metrics(n=0)
    ordered = sorted(trades, key=lambda t: t.exit_time)
    rs = [t.net_r for t in ordered]
    gains = sum((r for r in rs if r > 0), Decimal(0))
    losses = -sum((r for r in rs if r < 0), Decimal(0))
    peak = cum = dd = Decimal(0)
    for r in rs:
        cum += r
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    return Metrics(
        n=len(rs),
        win_rate=Decimal(sum(r > 0 for r in rs)) / len(rs),
        mean_r=sum(rs, Decimal(0)) / len(rs),
        median_r=Decimal(median(rs)),
        total_r=sum(rs, Decimal(0)),
        profit_factor=gains / losses if losses > 0 else None,
        max_drawdown_r=dd,
        exits=dict(Counter(t.exit_reason.value for t in ordered)),
    )


def split_segments(
    trades: list[SimTrade] | tuple[SimTrade, ...], k: int, start: datetime, end: datetime
) -> tuple[list[list[SimTrade]], int]:
    """``k`` consecutive time segments of [start, end] by decision time (no shuffling). A trade
    still open at its segment's end is PURGED (dropped, counted) so segments do not overlap."""
    if k < 1 or end <= start:
        raise ValueError("need k >= 1 and end after start")
    width = (end - start) / k
    segments: list[list[SimTrade]] = [[] for _ in range(k)]
    purged = 0
    for t in sorted(trades, key=lambda t: t.decision_time):
        j = min(k - 1, max(0, int((t.decision_time - start) / width)))
        if t.exit_time > start + width * (j + 1) and j < k - 1:
            purged += 1
            continue
        segments[j].append(t)
    return segments, purged


def _f(value: Decimal | None, places: str = "0.01") -> str:
    return "-" if value is None else str(value.quantize(Decimal(places)))


def _row(name: str, m: Metrics) -> str:
    wr = "-" if m.win_rate is None else f"{m.win_rate * 100:.0f}%"
    ex = ", ".join(f"{k}:{v}" for k, v in sorted(m.exits.items())) or "-"
    return (
        f"| {name} | {m.n} | {wr} | {_f(m.mean_r)} | {_f(m.median_r)} | {_f(m.total_r)} "
        f"| {_f(m.profit_factor)} | {_f(m.max_drawdown_r)} | {ex} |"
    )


_HEAD = (
    "| variant | trades | win | mean R | median R | total R | PF | max DD (R) | exits |\n"
    "|---|---|---|---|---|---|---|---|---|"
)


def render_markdown(
    result: ReplayResult, *, start: datetime, end: datetime, segments: int, assumptions: str
) -> str:
    out = ["# Exit variant replay (M6c)", "", f"Period: {start:%Y-%m-%d} to {end:%Y-%m-%d} UTC", ""]
    out += [f"Assumptions: {assumptions}", ""]
    structure = next((v for v in result.variants if v.name == "structure"), None)
    out += ["## Funnel", ""]
    out += [
        f"- 15m decision points: {result.decision_points}",
        f"- regime TREND_UP: {result.trend_up_points}",
        f"- Trend-Pullback signals (first setup per pullback): {result.signals}",
    ]
    for v in result.variants:
        rej = sum(v.target_rejections.values())
        pct = f"{100 * (result.signals - rej) / result.signals:.0f}%" if result.signals else "-"
        codes = ", ".join(f"{k}:{n}" for k, n in sorted(v.target_rejections.items())) or "none"
        out.append(
            f"- {v.name}: passed the target/net R:R gate {pct} (rejected: {codes}); "
            f"blocked by open position {v.blocked}, unfilled {v.unfilled}, "
            f"unresolved {v.unresolved}, simulated {len(v.trades)}"
        )
    out += ["", "## Net R per variant (each on its own accepted trades)", "", _HEAD]
    out += [_row(v.name, summarize(v.trades)) for v in result.variants]

    sets = [{t.setup_id for t in v.trades} for v in result.variants]
    common = set.intersection(*sets) if sets else set()
    out += ["", f"## Same-setup comparison ({len(common)} setups traded by every variant)", ""]
    out += [_HEAD]
    out += [
        _row(v.name, summarize([t for t in v.trades if t.setup_id in common]))
        for v in result.variants
    ]

    out += ["", f"## Chronological segments ({segments}; mean R, trades in brackets)", ""]
    out += ["| variant | " + " | ".join(f"seg {i + 1}" for i in range(segments)) + " | purged |"]
    out += ["|---|" + "---|" * (segments + 1)]
    for v in result.variants:
        segs, purged = split_segments(v.trades, segments, start, end)
        cells = []
        for s in segs:
            m = summarize(s)
            cells.append(f"{_f(m.mean_r)} [{m.n}]")
        out.append(f"| {v.name} | " + " | ".join(cells) + f" | {purged} |")

    small = [v.name for v in result.variants if len(v.trades) < MIN_TRADES_NOTE]
    out += ["", "## Caveats", ""]
    out += [
        "- Fills are pessimistic (stop first on a shared candle; entry only if the next candle "
        "trades down to the limit). Historical spread and slippage are the assumed constants "
        "above; the regime detector saw a synthetic order book at the assumed spread.",
        "- Stop-out cooldowns are not replayed; one position per pair at a time per variant.",
        "- Trailing uses the ATR at entry. Parameters in [exits] are hypotheses.",
        "- Segments with few trades are noise. Nothing here shows an edge or validates a variant.",
    ]
    if small:
        out.append(f"- Fewer than {MIN_TRADES_NOTE} trades: {', '.join(small)}.")
    if structure is not None and result.signals == 0:
        out.append("- No signals were found: widen the period or check the data.")
    return "\n".join(out) + "\n"
