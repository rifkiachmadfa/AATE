"""Human-readable console output for the paper runner (M7i).

Pure formatting (``format_tick``, ``format_wait``, ``format_banner``) plus a small ``Console`` that
prints one block per 15m tick and, on a real terminal, a single self-updating countdown line while
waiting. Nothing here can influence trading: the tick hook swallows its own errors, and the
countdown sleep only returns early when the stop flag is set.
"""

import time
from collections import Counter
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta, timezone
from typing import TextIO

from aate.orchestration import Outcome, PairJournal, TickRecord

_WIB = timezone(timedelta(hours=7))
_RESET = "\033[0m"
_STYLE = {
    "dim": "90",
    "green": "32",
    "yellow": "33",
    "red": "31",
    "cyan": "36",
    "bold": "1",
}
_LABEL = {
    Outcome.NO_DATA: ("NO DATA", "red"),
    Outcome.WAIT: ("WAIT", "yellow"),
    Outcome.REJECTED: ("DITOLAK", "yellow"),
    Outcome.SUBMITTED: ("ORDER", "green"),
    Outcome.SKIPPED: ("SKIP", "dim"),
}


def wib(at: datetime) -> str:
    return at.astimezone(_WIB).strftime("%H:%M:%S")


def clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def paint(text: str, style: str, color: bool) -> str:
    return f"\033[{_STYLE[style]}m{text}{_RESET}" if color else text


def next_due(now: datetime, margin_seconds: float) -> datetime:
    """The next tick time, mirroring ``PaperDaemon.run`` (15m boundary + margin)."""
    boundary = datetime.fromtimestamp((int(now.timestamp()) // 900) * 900, tz=now.tzinfo)
    due = boundary + timedelta(seconds=margin_seconds)
    return due if now < due else due + timedelta(minutes=15)


def format_wait(seconds: float) -> str:
    total = max(0, int(seconds))
    return f"{total // 60:02d}:{total % 60:02d}"


def _pair_line(p: PairJournal, color: bool) -> list[str]:
    label, style = _LABEL.get(p.outcome, (p.outcome.value.upper(), "dim"))
    regime = p.regime.value if p.regime else "-"
    strategy = p.strategy_id or "-"
    tag = paint(f"{label:<8}", style, color)
    head = f"  {p.pair.id:<10} {tag} regime={regime:<14} strategi={strategy}"
    lines = [head]
    for reason in p.reasons[:2]:
        lines.append(paint(f"             └ {clip(reason, 100)}", "dim", color))
    if len(p.reasons) > 2:
        lines.append(paint(f"             └ (+{len(p.reasons) - 2} alasan lain)", "dim", color))
    return lines


def format_tick(
    record: TickRecord,
    *,
    index: int,
    totals: Counter[str],
    idr: str | None = None,
    holdings: str | None = None,
    color: bool = False,
) -> str:
    title = f" Tick #{index} · {wib(record.now)} WIB "
    lines = [paint(f"━━{title}{'━' * max(2, 58 - len(title))}", "cyan", color)]
    for p in record.pairs:
        lines.extend(_pair_line(p, color))
    recon = (
        paint("OK", "green", color)
        if record.reconciliation_clean
        else paint("TIDAK BERSIH", "red", color)
    )
    blocked = record.entries_blocked
    lines.append(
        f"  rekonsiliasi: {recon} · posisi dilindungi: {record.protected_positions}"
        f" · order dikirim: {len(record.submitted)}"
    )
    if blocked:
        lines.append(paint(f"  entry diblokir: {clip(blocked, 100)}", "yellow", color))
    if idr is not None:
        lines.append(f"  saldo simulasi: {idr}" + (f" · aset: {holdings}" if holdings else ""))
    summary = " · ".join(f"{k}={v}" for k, v in sorted(totals.items())) or "-"
    lines.append(paint(f"  total sejak start: {summary}", "dim", color))
    return "\n".join(lines)


def format_banner(
    *,
    pairs: Sequence[str],
    research: bool,
    state_dir: str,
    margin_seconds: float,
    started_at: datetime,
    first_tick: datetime,
    issues: Sequence[str],
    color: bool = False,
) -> str:
    mode = (
        "RISET (strategi candidate dievaluasi)" if research else "normal (hanya strategi validated)"
    )
    lines = [
        paint("━━ AATE paper trading · data publik riil, fill simulasi ━━━━━━━━━━━", "cyan", color),
        f"  pair        : {', '.join(pairs)}",
        f"  mode        : {mode}",
        f"  observasi   : mulai {started_at.astimezone(_WIB):%Y-%m-%d %H:%M} WIB",
        f"  state       : {state_dir}",
        f"  tick        : tiap 15 menit + {margin_seconds:g} dtk"
        f" · berikutnya {wib(first_tick)} WIB",
        "  berhenti    : Ctrl+C (restart aman, state dipulihkan)",
    ]
    if issues:
        lines.append(
            paint("  masalah pemulihan (entry diblokir): " + "; ".join(issues), "red", color)
        )
    return "\n".join(lines)


class Console:
    """Prints tick blocks and the waiting line. ``out`` is injected so tests capture it."""

    def __init__(
        self,
        out: TextIO,
        *,
        color: bool,
        interactive: bool,
        wall_now: Callable[[], datetime],
        margin_seconds: float,
        account_fn: Callable[[], tuple[str, str]] | None = None,
    ) -> None:
        self._out = out
        self._color = color
        self._interactive = interactive
        self._now = wall_now
        self._margin = margin_seconds
        self._account = account_fn
        self._ticks = 0
        self._totals: Counter[str] = Counter()
        self._line_open = False

    def _clear_line(self) -> None:
        if self._line_open:
            self._out.write("\r\033[2K")
            self._line_open = False

    def print(self, text: str) -> None:
        self._clear_line()
        self._out.write(text + "\n")
        self._out.flush()

    def on_record(self, record: TickRecord) -> None:
        """Journal hook. Never raises: a console problem must not touch the trading tick."""
        try:
            self._ticks += 1
            for p in record.pairs:
                self._totals[p.outcome.value] += 1
            self._totals["tick"] = self._ticks
            idr, holdings = self._account() if self._account else (None, None)
            self.print(
                format_tick(
                    record,
                    index=self._ticks,
                    totals=self._totals,
                    idr=idr,
                    holdings=holdings or None,
                    color=self._color,
                )
            )
        except Exception:  # noqa: BLE001
            pass

    def sleep(self, seconds: float, should_stop: Callable[[], bool]) -> None:
        """Wait ``seconds``; on a terminal show a live countdown, and return early on stop."""
        end = time.monotonic() + seconds
        while not should_stop():
            left = end - time.monotonic()
            if left <= 0:
                return
            if self._interactive:
                due = next_due(self._now(), self._margin)
                eta = (due - self._now()).total_seconds()
                line = (
                    f"  ⏳ tick berikutnya {wib(due)} WIB — {format_wait(eta)} lagi"
                    f" · tick: {self._ticks} · Ctrl+C untuk berhenti"
                )
                self._out.write("\r\033[2K" + paint(line, "dim", self._color))
                self._out.flush()
                self._line_open = True
            time.sleep(min(1.0, left))

    def close(self) -> None:
        self._clear_line()
        self._out.flush()


__all__ = [
    "Console", "clip", "format_banner", "format_tick", "format_wait", "next_due", "wib",
]  # fmt: skip
