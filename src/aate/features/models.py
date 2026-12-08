"""Result models of the feature engine (M2a).

A feature that cannot be computed is ``None`` and listed in ``missing`` with a reason. The
engine never fills, pads or approximates; consumers (the M2b regime detector) must treat a
missing feature they need as UNKNOWN.
"""

from decimal import Decimal
from enum import StrEnum
from typing import Annotated

from pydantic import BeforeValidator, Field, model_validator

from aate.domain.base import DomainModel
from aate.domain.market import Pair
from aate.domain.marketdata import Timeframe
from aate.domain.types import PositiveDec, UtcDatetime, to_decimal

SignedDec = Annotated[Decimal, BeforeValidator(to_decimal)]


class FeatureName(StrEnum):
    """Feature groups. A group is missing or available as a whole."""

    EMA_FAST = "ema_fast"
    EMA_SLOW = "ema_slow"
    ATR = "atr"  # atr and atr_pct
    ADX = "adx"  # adx, plus_di and minus_di
    RSI = "rsi"
    VWAP = "vwap"
    VOLUME_RATIO = "volume_ratio"
    OBV_FLOW = "obv_flow_ratio"
    SWING = "swing"  # swing_highs and swing_lows
    VOLATILITY_PERCENTILE = "atr_pct_percentile"
    EMA_FAST_DISTANCE = "ema_fast_distance_atr"
    EMA_SLOW_DISTANCE = "ema_slow_distance_atr"
    VWAP_DISTANCE = "vwap_distance_atr"


class MissingReason(StrEnum):
    INSUFFICIENT_HISTORY = "insufficient_history"  # warm-up not reached
    ZERO_DENOMINATOR = "zero_denominator"  # e.g. ATR or volume baseline is exactly zero
    DEPENDENCY_MISSING = "dependency_missing"  # an input feature is itself missing


class MissingFeature(DomainModel):
    name: FeatureName
    reason: MissingReason
    have: int | None = None  # closed candles available (insufficient history only)
    need: int | None = None  # closed candles required (insufficient history only)


class SwingPoint(DomainModel):
    """A confirmed pivot. ``confirmed_at`` is when it first became knowable (close of the
    candle ``swing_right`` positions after it), never earlier."""

    open_time: UtcDatetime
    price: PositiveDec
    confirmed_at: UtcDatetime


# Which snapshot fields belong to which feature group (used to check internal consistency).
_GROUP_FIELDS: dict[FeatureName, tuple[str, ...]] = {
    FeatureName.EMA_FAST: ("ema_fast",),
    FeatureName.EMA_SLOW: ("ema_slow",),
    FeatureName.ATR: ("atr", "atr_pct"),
    FeatureName.ADX: ("adx", "plus_di", "minus_di"),
    FeatureName.RSI: ("rsi",),
    FeatureName.VWAP: ("vwap",),
    FeatureName.VOLUME_RATIO: ("volume_ratio",),
    FeatureName.OBV_FLOW: ("obv_flow_ratio",),
    FeatureName.VOLATILITY_PERCENTILE: ("atr_pct_percentile",),
    FeatureName.EMA_FAST_DISTANCE: ("ema_fast_distance_atr",),
    FeatureName.EMA_SLOW_DISTANCE: ("ema_slow_distance_atr",),
    FeatureName.VWAP_DISTANCE: ("vwap_distance_atr",),
}


class FeatureSnapshot(DomainModel):
    """All features of one pair and timeframe as of one instant, from closed candles only."""

    pair: Pair
    timeframe: Timeframe
    as_of: UtcDatetime
    last_open_time: UtcDatetime
    last_close_time: UtcDatetime
    candles_used: int = Field(gt=0)
    close: PositiveDec

    ema_fast: PositiveDec | None = None
    ema_slow: PositiveDec | None = None
    atr: Annotated[Decimal, BeforeValidator(to_decimal), Field(ge=0)] | None = None
    atr_pct: Annotated[Decimal, BeforeValidator(to_decimal), Field(ge=0)] | None = None
    adx: Annotated[Decimal, BeforeValidator(to_decimal), Field(ge=0, le=100)] | None = None
    plus_di: Annotated[Decimal, BeforeValidator(to_decimal), Field(ge=0, le=100)] | None = None
    minus_di: Annotated[Decimal, BeforeValidator(to_decimal), Field(ge=0, le=100)] | None = None
    rsi: Annotated[Decimal, BeforeValidator(to_decimal), Field(ge=0, le=100)] | None = None
    vwap: PositiveDec | None = None
    volume_ratio: Annotated[Decimal, BeforeValidator(to_decimal), Field(ge=0)] | None = None
    obv_flow_ratio: Annotated[Decimal, BeforeValidator(to_decimal), Field(ge=-1, le=1)] | None = (
        None
    )
    atr_pct_percentile: (
        Annotated[Decimal, BeforeValidator(to_decimal), Field(gt=0, le=100)] | None
    ) = None
    # Signed distance of the close from the reference, in ATR units: (close - ref) / ATR.
    ema_fast_distance_atr: SignedDec | None = None
    ema_slow_distance_atr: SignedDec | None = None
    vwap_distance_atr: SignedDec | None = None

    # Confirmed pivots, oldest first. Empty with the swing group available means "no pivot in
    # the window", which is a fact about the market, not missing data.
    swing_highs: tuple[SwingPoint, ...] = ()
    swing_lows: tuple[SwingPoint, ...] = ()

    missing: tuple[MissingFeature, ...] = ()

    @model_validator(mode="after")
    def _check_consistency(self) -> "FeatureSnapshot":
        if self.last_close_time > self.as_of:
            raise ValueError("last_close_time is after as_of (look-ahead)")
        if self.last_open_time >= self.last_close_time:
            raise ValueError("last_open_time must precede last_close_time")
        names = [m.name for m in self.missing]
        if len(set(names)) != len(names):
            raise ValueError("duplicate entries in missing")
        missing = set(names)
        for group, fields in _GROUP_FIELDS.items():
            none_fields = [f for f in fields if getattr(self, f) is None]
            if group in missing and len(none_fields) != len(fields):
                raise ValueError(f"{group.value} is listed as missing but has values")
            if group not in missing and none_fields:
                raise ValueError(f"{group.value} has no value and is not listed as missing")
        if FeatureName.SWING in missing and (self.swing_highs or self.swing_lows):
            raise ValueError("swing is listed as missing but has pivots")
        for point in (*self.swing_highs, *self.swing_lows):
            if point.confirmed_at > self.as_of:
                raise ValueError("a swing pivot is not yet confirmed at as_of (look-ahead)")
        return self

    @property
    def missing_names(self) -> frozenset[FeatureName]:
        return frozenset(m.name for m in self.missing)

    def is_available(self, *names: FeatureName) -> bool:
        """True only if every named feature group is available."""
        return not (self.missing_names & set(names))

    @property
    def is_complete(self) -> bool:
        return not self.missing

    @property
    def last_swing_high(self) -> SwingPoint | None:
        return self.swing_highs[-1] if self.swing_highs else None

    @property
    def last_swing_low(self) -> SwingPoint | None:
        return self.swing_lows[-1] if self.swing_lows else None


class MultiTimeframeFeatures(DomainModel):
    """Feature snapshots of one pair for one decision instant (typically 15m, 1h and 4h).

    Every snapshot uses only candles that were closed at ``decision_time``.
    """

    pair: Pair
    decision_time: UtcDatetime
    snapshots: dict[Timeframe, FeatureSnapshot]

    @model_validator(mode="after")
    def _check_alignment(self) -> "MultiTimeframeFeatures":
        for timeframe, snap in self.snapshots.items():
            if snap.timeframe != timeframe:
                raise ValueError(f"snapshot filed under {timeframe} is for {snap.timeframe}")
            if snap.pair != self.pair:
                raise ValueError("snapshots of different pairs")
            if snap.as_of != self.decision_time:
                raise ValueError("snapshot as_of differs from decision_time")
        return self

    def get(self, timeframe: Timeframe) -> FeatureSnapshot:
        try:
            return self.snapshots[timeframe]
        except KeyError:
            raise KeyError(f"no snapshot for {timeframe.value}") from None


__all__ = [
    "FeatureName",
    "FeatureSnapshot",
    "MissingFeature",
    "MissingReason",
    "MultiTimeframeFeatures",
    "SwingPoint",
]
