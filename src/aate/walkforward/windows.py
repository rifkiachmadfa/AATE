"""Chronological walk-forward windows (M7e): train -> embargo -> validation -> embargo -> test.

Pure arithmetic on instants. Train is for fitting (e.g. an ML advisor), validation for
calibration/selection, test is scored ONLY. Test segments never overlap each other, and each
window's data ends before its test starts, so nothing is evaluated on data it was fitted on.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

from aate.domain.errors import ConfigError

_STEP = timedelta(minutes=15)


@dataclass(frozen=True)
class WalkForwardConfig:
    """All durations are explicit (no defaults) and multiples of 15 minutes."""

    train: timedelta
    validation: timedelta
    test: timedelta
    embargo: timedelta  # gap between segments; must cover the longest label/holding horizon
    step: timedelta  # how far the next window moves; >= test so test segments never overlap
    label_horizon: timedelta  # longest label or holding time (ML label / time barrier)

    def __post_init__(self) -> None:
        for name in ("train", "validation", "test", "embargo", "step", "label_horizon"):
            value = getattr(self, name)
            if value <= timedelta(0) or value % _STEP != timedelta(0):
                raise ConfigError(f"walk-forward {name} must be a positive multiple of 15m")
        if self.embargo < self.label_horizon:
            raise ConfigError("embargo must be >= label_horizon (label leakage)")
        if self.step < self.test:
            raise ConfigError("step must be >= test so test segments do not overlap")


@dataclass(frozen=True)
class Window:
    index: int
    train_start: datetime
    train_end: datetime  # exclusive
    validation_start: datetime
    validation_end: datetime  # exclusive
    test_start: datetime  # first decision instant of the test segment
    test_end: datetime  # last decision instant, inclusive


def make_windows(start: datetime, end: datetime, cfg: WalkForwardConfig) -> tuple[Window, ...]:
    """Windows that fit entirely inside [start, end]. Empty tuple when none fit (fail-closed)."""
    if start.utcoffset() is None or end.utcoffset() is None:
        raise ConfigError("walk-forward start/end must be timezone-aware")
    out: list[Window] = []
    cursor = start
    while True:
        train_end = cursor + cfg.train
        val_start = train_end + cfg.embargo
        val_end = val_start + cfg.validation
        test_start = val_end + cfg.embargo
        test_last = test_start + cfg.test - _STEP
        if test_last > end:
            break
        out.append(Window(len(out), cursor, train_end, val_start, val_end, test_start, test_last))
        cursor += cfg.step
    return tuple(out)


__all__ = ["Window", "WalkForwardConfig", "make_windows"]
