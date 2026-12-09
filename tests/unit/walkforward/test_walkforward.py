"""M7e: windows and comparison gate on mock scores. No profit claim."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from aate.domain.errors import ConfigError
from aate.walkforward import (
    GateConfig,
    Score,
    Verdict,
    WalkForwardConfig,
    make_windows,
    render_markdown,
    run_walk_forward,
)

H = timedelta(hours=1)
T0 = datetime(2026, 1, 1, tzinfo=UTC)
CFG = WalkForwardConfig(
    train=H * 10, validation=H * 4, test=H * 4, embargo=H, step=H * 4, label_horizon=H
)
GATE = GateConfig(min_windows=3, min_trades=4, min_improved_fraction=D("0.6"), min_net_gain=D(0))


def test_windows_are_chronological_and_non_overlapping() -> None:
    ws = make_windows(T0, T0 + H * 40, CFG)
    assert len(ws) >= 3
    for w in ws:
        assert w.train_end + H == w.validation_start and w.validation_end + H == w.test_start
    for a, b in zip(ws, ws[1:], strict=False):
        assert b.test_start > a.test_end  # test segments never overlap


def test_embargo_below_label_horizon_and_overlapping_step_fail_closed() -> None:
    with pytest.raises(ConfigError):
        WalkForwardConfig(H, H, H * 2, H, H * 2, H * 2)  # embargo < label_horizon
    with pytest.raises(ConfigError):
        WalkForwardConfig(H, H, H * 4, H, H * 2, H)  # step < test
    assert make_windows(T0, T0 + H, CFG) == ()  # too short: no windows


def _run(cand_nets: list[str], trades: int = 2):
    ws = make_windows(T0, T0 + H * 40, CFG)[: len(cand_nets)]
    base = {w.index: Score(net=D(0), trades=trades, unit="IDR") for w in ws}
    cand = {
        w.index: Score(net=D(n), trades=trades, unit="IDR")
        for w, n in zip(ws, cand_nets, strict=True)
    }
    return run_walk_forward(
        ws, {"rule": lambda w: base[w.index], "ml": lambda w: cand[w.index]},
        baseline="rule", gate=GATE,
    )  # fmt: skip


def test_candidate_used_only_when_it_adds_net_value_in_enough_windows() -> None:
    good = _run(["10", "5", "-1"])
    assert good.comparisons[0].verdict is Verdict.USE and good.comparisons[0].improved_windows == 2
    assert "not a profitability claim" in render_markdown(good).lower()
    assert _run(["10", "-5", "-5"]).comparisons[0].verdict is Verdict.NOT_PROVEN  # net<=0 + 1/3
    assert (
        _run(["10", "5", "1"], trades=1).comparisons[0].verdict is Verdict.NOT_PROVEN
    )  # 3 < 4 trades
    assert _run(["10", "5"]).comparisons[0].verdict is Verdict.NOT_PROVEN  # too few windows


def test_report_is_deterministic() -> None:
    assert _run(["3", "2", "1"]).report_hash == _run(["3", "2", "1"]).report_hash
