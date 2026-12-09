"""Walk-forward evaluation and baseline comparison (M7e)."""

from aate.walkforward.compare import (
    Comparison,
    GateConfig,
    Runner,
    Score,
    Verdict,
    WalkForwardReport,
    render_markdown,
    run_walk_forward,
    score_backtest,
    score_replay,
)
from aate.walkforward.windows import WalkForwardConfig, Window, make_windows

__all__ = [
    "Comparison", "GateConfig", "Runner", "Score", "Verdict", "WalkForwardConfig",
    "WalkForwardReport", "Window", "make_windows", "render_markdown", "run_walk_forward",
    "score_backtest", "score_replay",
]  # fmt: skip
