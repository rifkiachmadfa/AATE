"""Data models of the early ML pipeline (M4a dataset, M4b labels). Advisory use only.

Nothing here can create orders or change risk. Costs come from configuration; there are no
defaults, so a label can never be computed with silently assumed fees.
"""

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated

from pydantic import BeforeValidator, Field, model_validator

from aate.domain.base import DomainModel
from aate.domain.market import Pair
from aate.domain.types import PositiveDec, UtcDatetime, to_decimal

NonNegDecimal = Annotated[Decimal, BeforeValidator(to_decimal), Field(ge=0)]
SignedDecimal = Annotated[Decimal, BeforeValidator(to_decimal)]


class FeatureSchema(DomainModel):
    """Ordered feature names. Any change of names or order is a new schema (new hash)."""

    names: tuple[str, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique(self) -> "FeatureSchema":
        if len(set(self.names)) != len(self.names):
            raise ValueError("duplicate feature names")
        return self


class DatasetRow(DomainModel):
    """Feature vector of one pair at one decision instant (closed candles only)."""

    pair: Pair
    decision_time: UtcDatetime
    values: tuple[SignedDecimal | None, ...]


class FeatureDataset(DomainModel):
    schema_: FeatureSchema = Field(alias="schema")
    rows: tuple[DatasetRow, ...]
    skipped: dict[str, int] = Field(default_factory=dict)  # reason -> count

    @model_validator(mode="after")
    def _check(self) -> "FeatureDataset":
        width = len(self.schema_.names)
        previous: dict[Pair, datetime] = {}
        for row in self.rows:
            if len(row.values) != width:
                raise ValueError("row width differs from schema")
            last = previous.get(row.pair)
            if last is not None and row.decision_time <= last:
                raise ValueError("rows of a pair must be strictly increasing in time")
            previous[row.pair] = row.decision_time
        return self


class LabelConfig(DomainModel):
    """Triple-barrier parameters. PROXY barriers (ATR multiples), NOT the M6 exit engine.

    All values are initial hypotheses. Fee, spread and slippage must come from the exchange
    fee configuration and measured liquidity; they are required and have no defaults.
    """

    target_atr_multiple: PositiveDec
    stop_atr_multiple: PositiveDec
    max_holding_candles: int = Field(gt=0)
    taker_fee_percent: Annotated[Decimal, BeforeValidator(to_decimal), Field(ge=0, lt=100)]
    spread_bps: NonNegDecimal
    slippage_bps: NonNegDecimal


class BarrierOutcome(StrEnum):
    TARGET = "target"
    STOP = "stop"
    TIMEOUT = "timeout"


class BarrierLabel(DomainModel):
    outcome: BarrierOutcome
    entry_price: PositiveDec  # assumed fill: open of the next candle plus adverse cost
    exit_price: PositiveDec  # assumed fill after adverse cost
    net_return: SignedDecimal  # after fees on both legs, spread and slippage
    net_r_multiple: SignedDecimal  # net PnL / (planned net risk at the stop)
    candles_held: int = Field(gt=0)
    label_end_time: UtcDatetime  # close of the last candle used; basis for purging


class LabeledSample(DomainModel):
    pair: Pair
    decision_time: UtcDatetime
    values: tuple[SignedDecimal | None, ...]
    label: BarrierLabel


class DatasetSplit(DomainModel):
    train: tuple[LabeledSample, ...]
    validation: tuple[LabeledSample, ...]
    test: tuple[LabeledSample, ...]
    purged: int
    embargoed: int
