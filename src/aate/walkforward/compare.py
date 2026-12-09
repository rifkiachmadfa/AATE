"""Baseline vs candidate comparison over walk-forward TEST windows (M7e).

The gate is fail-closed: a candidate (ML advisor, flexible exit) is ``USE`` only if it adds net
value out-of-sample by the pre-declared thresholds. Fewer windows/trades than required, or any
failure, gives ``NOT_PROVEN``, and the baseline stays. Thresholds are explicit inputs; set them
BEFORE looking at results (ADR-006 style: no defaults). Nothing here is a profitability claim.
"""

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from enum import StrEnum

from aate.backtest import BacktestResult
from aate.domain.base import DomainModel
from aate.domain.types import NonNegDec
from aate.exits.replay import VariantResult
from aate.walkforward.windows import Window

_ZERO = Decimal(0)


class Score(DomainModel):
    """Net value of one variant on one test window. ``unit`` keeps IDR and R apart."""

    net: Decimal
    trades: int
    unit: str  # "IDR" (backtest) or "R" (exit replay)


class GateConfig(DomainModel):
    min_windows: int
    min_trades: int  # candidate trades summed over all test windows
    min_improved_fraction: NonNegDec  # share of windows where candidate net > baseline net
    min_net_gain: NonNegDec  # candidate total net - baseline total net, in the score unit


class Verdict(StrEnum):
    USE = "use"
    NOT_PROVEN = "not_proven"


class Comparison(DomainModel):
    baseline: str
    candidate: str
    unit: str
    windows: int
    baseline_net: Decimal
    candidate_net: Decimal
    net_gain: Decimal
    improved_windows: int
    candidate_trades: int
    verdict: Verdict
    reasons: tuple[str, ...]


class WalkForwardReport(DomainModel):
    comparisons: tuple[Comparison, ...]
    scores: dict[str, tuple[Score, ...]]  # variant -> per-window scores, window order
    report_hash: str


Runner = Callable[[Window], Score]


def score_backtest(result: BacktestResult) -> Score:
    return Score(net=result.metrics.net_pnl, trades=result.metrics.trades, unit="IDR")


def score_replay(variant: VariantResult) -> Score:
    return Score(
        net=sum((t.net_r for t in variant.trades), _ZERO), trades=len(variant.trades), unit="R"
    )


def _compare(
    base: str, cand: str, scores: Mapping[str, Sequence[Score]], gate: GateConfig
) -> Comparison:
    b, c = scores[base], scores[cand]
    reasons: list[str] = []
    units = {s.unit for s in (*b, *c)}
    if not b or len(units) != 1:
        reasons.append("scores are empty or use different units")
    n = len(b)
    bn, cn = sum((s.net for s in b), _ZERO), sum((s.net for s in c), _ZERO)
    improved = sum(1 for x, y in zip(b, c, strict=True) if y.net > x.net)
    trades = sum(s.trades for s in c)
    gain = cn - bn
    if n < gate.min_windows:
        reasons.append(f"windows {n} < {gate.min_windows}")
    if trades < gate.min_trades:
        reasons.append(f"candidate trades {trades} < {gate.min_trades}")
    if n and Decimal(improved) / n < gate.min_improved_fraction:
        reasons.append(f"improved {improved}/{n} below required fraction")
    if gain <= gate.min_net_gain:
        reasons.append(f"net gain {gain} <= {gate.min_net_gain}")
    return Comparison(
        baseline=base, candidate=cand, unit=next(iter(units)) if len(units) == 1 else "", windows=n,
        baseline_net=bn, candidate_net=cn, net_gain=gain, improved_windows=improved,
        candidate_trades=trades, verdict=Verdict.NOT_PROVEN if reasons else Verdict.USE,
        reasons=tuple(reasons),
    )  # fmt: skip


def run_walk_forward(
    windows: Sequence[Window],
    runners: Mapping[str, Runner],
    *,
    baseline: str,
    gate: GateConfig,
) -> WalkForwardReport:
    """Run every variant on every window (window order, name order: deterministic) and compare
    each non-baseline variant to ``baseline``. Runners must fit only on ``window.train`` and
    calibrate on ``window.validation``; they are scored on ``window.test``."""
    if baseline not in runners or len(runners) < 2:
        raise ValueError("need the baseline plus at least one candidate runner")
    scores = {name: tuple(run(w) for w in windows) for name, run in sorted(runners.items())}
    comps = tuple(_compare(baseline, n, scores, gate) for n in sorted(runners) if n != baseline)
    body = json.dumps(
        {"c": [c.model_dump(mode="json") for c in comps], "windows": len(windows)}, sort_keys=True
    )
    return WalkForwardReport(
        comparisons=comps, scores=scores, report_hash=hashlib.sha256(body.encode()).hexdigest()
    )


def render_markdown(report: WalkForwardReport) -> str:
    lines = [
        "# Walk-forward comparison (test windows only)",
        "",
        "Research output on synthetic or historical data; NOT a profitability claim.",
        "",
        "| candidate vs baseline | windows | base net | cand net | gain | improved "
        "| trades | verdict |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for c in report.comparisons:
        lines.append(
            f"| {c.candidate} vs {c.baseline} | {c.windows} | {c.baseline_net} {c.unit} | "
            f"{c.candidate_net} {c.unit} | {c.net_gain} | {c.improved_windows}/{c.windows} | "
            f"{c.candidate_trades} | {c.verdict.value} |"
        )
    for c in report.comparisons:
        for r in c.reasons:
            lines.append(f"- {c.candidate}: {r}")
    lines.append(f"\nreport_hash: `{report.report_hash}`")
    return "\n".join(lines)


__all__ = [
    "Comparison", "GateConfig", "Runner", "Score", "Verdict", "WalkForwardReport",
    "render_markdown", "run_walk_forward", "score_backtest", "score_replay",
]  # fmt: skip
