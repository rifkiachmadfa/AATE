"""Typed application configuration.

Every value that depends on the exchange (endpoint, fees, rate limits) is REQUIRED and has
no default, so a missing value aborts startup instead of silently using a stale guess.
Secrets never appear here; see aate.config.credentials.
"""

from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    HttpUrl,
    field_validator,
    model_validator,
)

from aate.domain.marketdata import Timeframe
from aate.domain.types import NonNegDec, PositiveDec, to_decimal

SUPPORTED_CONFIG_VERSION = 1

# Timeframes the Trend-Pullback baseline reads (15m entry, 1h structure, 4h regime). The feature
# configuration must fit the candle history of every one of them.
FEATURE_TIMEFRAMES: tuple[Timeframe, ...] = (Timeframe.M15, Timeframe.H1, Timeframe.H4)

PercentDec = Annotated[Decimal, BeforeValidator(to_decimal), Field(ge=0, lt=100)]
# Strictly positive percent, below 100 (risk limits).
PositivePercentDec = Annotated[Decimal, BeforeValidator(to_decimal), Field(gt=0, lt=100)]
# Basis points: 1 bp = 0.01%. Upper bound 10_000 bp = 100%.
BpsDec = Annotated[Decimal, BeforeValidator(to_decimal), Field(gt=0, le=10_000)]


class ConfigModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ExchangeConfig(ConfigModel):
    base_url: HttpUrl
    timeout_seconds: PositiveDec
    public_rate_limit_per_minute: int = Field(gt=0)
    # Maximum tolerated |local UTC now - exchange quote timestamp|. Required; no default.
    max_quote_age_seconds: PositiveDec

    @field_validator("base_url")
    @classmethod
    def _require_https(cls, value: HttpUrl) -> HttpUrl:
        if value.scheme != "https":
            raise ValueError("base_url must use https")
        return value


class PrivateExchangeConfig(ConfigModel):
    """Read-only private API settings (Indodax Trade API v2).

    Optional section as a whole (public-data-only mode works without it), but when present every
    value is REQUIRED and has no default, so exchange-dependent values never hide in code.
    """

    base_url: HttpUrl
    timeout_seconds: PositiveDec
    rate_limit_per_minute: int = Field(gt=0)
    # Request validity window sent with every signed call. Local safety cap, not an exchange rule.
    recv_window_ms: int = Field(gt=0, le=60_000)
    # History endpoints cap the queried interval and the page size (current official docs).
    max_history_range_days: int = Field(gt=0)
    max_history_limit: int = Field(gt=0)

    @field_validator("base_url")
    @classmethod
    def _require_https(cls, value: HttpUrl) -> HttpUrl:
        if value.scheme != "https":
            raise ValueError("base_url must use https")
        return value


class FeeConfig(ConfigModel):
    """Trading fees in percent (0.30 means 0.30%).

    Must be set explicitly from the current fee schedule; there are no defaults.
    """

    maker_fee_percent: PercentDec
    taker_fee_percent: PercentDec


class MarketDataConfig(ConfigModel):
    """Local candle history (SQLite) and incremental sync settings (M1).

    Optional section as a whole; when present every value is REQUIRED (ADR-006).
    """

    # SQLite file. ``:memory:`` is accepted for tests only. Parent directories are created.
    history_db_path: str = Field(min_length=1)
    # Upper bound of candles requested per HTTP call; the exchange's own cap is not hardcoded.
    max_candles_per_request: int = Field(gt=0)
    # Candles fetched on first sync, and the furthest back an interrupted sync resumes from.
    history_lookback_candles: int = Field(gt=0)


class UniverseConfig(ConfigModel):
    """Liquidity filters for the tradable universe (M1).

    All values are INITIAL HYPOTHESES, not optimized; validate in backtest and paper trading.
    Optional section as a whole; when present every value is REQUIRED (ADR-006).
    """

    # Minimum 24h traded value in quote currency (IDR).
    min_volume_quote_24h: PositiveDec
    # Maximum best-bid/best-ask spread relative to mid price.
    max_spread_bps: BpsDec
    # Hypothetical order size used for depth, slippage and minimum-order checks. It is NOT the
    # position size (sizing is the Risk Engine's job, M3).
    reference_notional: PositiveDec
    # Depth is measured within +/- this distance of the mid price, on each side.
    depth_band_bps: BpsDec
    # Quote value inside the band must be at least this multiple of ``reference_notional``.
    min_depth_multiple: PositiveDec
    # Maximum slippage versus the best price for a market-style fill of ``reference_notional``.
    max_slippage_bps: BpsDec
    # Maximum age of an order book snapshot (local retrieval time) when evaluated.
    max_order_book_age_seconds: PositiveDec


class FeaturesConfig(ConfigModel):
    """Indicator parameters for the feature engine (M2a).

    ALL VALUES ARE INITIAL HYPOTHESES, not optimized; validate in backtest and paper trading.
    Optional section as a whole; when present every value is REQUIRED and has no default
    (ADR-006). The same periods (in candles) apply to every timeframe, so a given period spans a
    very different amount of wall-clock time on 15m than on 4h; ``vwap_window_hours`` is the
    only value expressed in time.

    Warm-up rule: an indicator is unavailable (never filled or extrapolated) until at least
    ``min_candles_*`` closed candles exist. Recursive indicators (EMA, Wilder ATR/RSI/ADX) are
    seeded with a simple average, so ``warmup_multiple`` adds extra candles beyond the minimum
    to let the seed's influence decay. With ``warmup_multiple = 1`` the requirement is the bare
    minimum needed to produce a value at all.
    """

    ema_fast_period: int = Field(gt=1)
    ema_slow_period: int = Field(gt=1)
    atr_period: int = Field(gt=0)
    adx_period: int = Field(gt=0)
    rsi_period: int = Field(gt=0)
    # Rolling VWAP over this many hours of closed candles (not anchored to a day boundary,
    # because the exchange's day/4h alignment is unconfirmed). Must be a whole number of candles
    # on every timeframe in FEATURE_TIMEFRAMES.
    vwap_window_hours: int = Field(gt=0)
    # Volume ratio baseline: mean volume of this many candles BEFORE the newest one.
    volume_period: int = Field(gt=0)
    # OBV net-flow ratio window (candles).
    obv_period: int = Field(gt=0)
    # A swing pivot needs ``swing_left`` lower candles before it and ``swing_right`` candles
    # after it that do not exceed it. It only becomes known ``swing_right`` candles later.
    swing_left: int = Field(gt=0)
    swing_right: int = Field(gt=0)
    # Volatility percentile: rank of the newest ATR/close among this many trailing values.
    volatility_percentile_lookback: int = Field(gt=1)
    # Extra warm-up for recursive indicators, as a multiple of the indicator period (>= 1).
    warmup_multiple: int = Field(ge=1)

    @model_validator(mode="after")
    def _check_relations(self) -> "FeaturesConfig":
        if self.ema_fast_period >= self.ema_slow_period:
            raise ValueError("ema_fast_period must be smaller than ema_slow_period")
        return self

    # ---- warm-up requirements (closed candles needed before the feature is available)

    @property
    def min_candles_ema_fast(self) -> int:
        return self.warmup_multiple * self.ema_fast_period

    @property
    def min_candles_ema_slow(self) -> int:
        return self.warmup_multiple * self.ema_slow_period

    @property
    def min_candles_atr(self) -> int:
        # The first true range needs a previous close, hence the extra candle.
        return self.warmup_multiple * self.atr_period + 1

    @property
    def min_candles_rsi(self) -> int:
        return self.warmup_multiple * self.rsi_period + 1

    @property
    def min_candles_adx(self) -> int:
        # Two smoothing stages: the first ADX needs 2 * period candles (DI seed, then DX seed).
        return (self.warmup_multiple + 1) * self.adx_period

    @property
    def min_candles_volume_ratio(self) -> int:
        return self.volume_period + 1

    @property
    def min_candles_obv(self) -> int:
        return self.obv_period + 1

    @property
    def min_candles_swing(self) -> int:
        return self.swing_left + self.swing_right + 1

    @property
    def min_candles_volatility_percentile(self) -> int:
        # Every ATR value inside the window must itself be past its warm-up.
        return self.warmup_multiple * self.atr_period + self.volatility_percentile_lookback

    def vwap_candles(self, timeframe: Timeframe) -> int:
        """Candles in the rolling VWAP window. Raises ValueError if the window is not whole."""
        window_seconds = self.vwap_window_hours * 3600
        step = int(timeframe.duration.total_seconds())
        if window_seconds % step != 0:
            raise ValueError(
                f"vwap_window_hours={self.vwap_window_hours} is not a whole number of "
                f"{timeframe.value} candles"
            )
        return window_seconds // step

    def required_candles(self, timeframe: Timeframe) -> int:
        """Largest warm-up requirement of any feature on ``timeframe``."""
        return max(
            self.min_candles_ema_fast,
            self.min_candles_ema_slow,
            self.min_candles_atr,
            self.min_candles_rsi,
            self.min_candles_adx,
            self.min_candles_volume_ratio,
            self.min_candles_obv,
            self.min_candles_swing,
            self.min_candles_volatility_percentile,
            self.vwap_candles(timeframe),
        )


class RegimeConfig(ConfigModel):
    """Thresholds of the rule-based regime detector (M2b).

    ALL VALUES ARE INITIAL HYPOTHESES, not optimized; validate in backtest and paper trading.
    Optional section as a whole; when present every value is REQUIRED and has no default
    (ADR-006). Requires the ``[features]`` section (checked by ``AppConfig``).
    """

    # ABNORMAL triggers, evaluated on the newest closed 15m candle and the live order book.
    abnormal_volume_ratio: PositiveDec  # 15m volume ratio at or above this is a spike
    abnormal_jump_atr: PositiveDec  # newest 15m true range / ATR before it, at or above this
    abnormal_spread_bps: BpsDec  # absolute spread ceiling
    abnormal_spread_multiple: PositiveDec  # spread / caller-supplied baseline spread
    max_spread_age_seconds: PositiveDec  # |decision time - order book fetch time| tolerance
    # HIGH_VOLATILITY: either condition on the 15m or the 1h snapshot.
    high_vol_percentile: Annotated[Decimal, BeforeValidator(to_decimal), Field(gt=0, le=100)]
    high_vol_atr_pct: PositiveDec  # ATR / close as a fraction (0.02 = 2%)
    # Trend / range from ADX on 1h and 4h. Between the two thresholds the evidence is ambiguous.
    trend_adx_min: PositiveDec
    range_adx_max: PositiveDec

    @model_validator(mode="after")
    def _check_relations(self) -> "RegimeConfig":
        if self.range_adx_max >= self.trend_adx_min:
            raise ValueError("range_adx_max must be smaller than trend_adx_min")
        if self.abnormal_spread_multiple <= 1:
            raise ValueError("abnormal_spread_multiple must be greater than 1")
        if self.trend_adx_min > 100:
            raise ValueError("trend_adx_min must be at most 100")
        return self


class TrendPullbackConfig(ConfigModel):
    """Rules of the Trend-Pullback long setup (M2c). All counts are 15m candles.

    ALL VALUES ARE INITIAL HYPOTHESES, not optimized; validate in backtest and paper trading.
    Optional section as a whole; when present every value is REQUIRED and has no default
    (ADR-006). Requires ``[features]``, ``[regime]`` and ``[reentry]`` (checked by
    ``AppConfig``). Indicator periods live in ``[features]``; the ADX minimum of the 1h/4h trend
    is ``regime.trend_adx_min``.
    """

    # The impulse high is the highest high of this many candles before the confirmation candle.
    impulse_lookback_candles: int = Field(gt=1)
    # Most candles from just after the impulse high through the confirmation candle.
    pullback_max_candles: int = Field(gt=0)
    # Depth (impulse high - pullback low) in ATR units.
    min_pullback_depth_atr: PositiveDec
    max_pullback_depth_atr: PositiveDec
    # Lower edge of the value zone: no pullback candle may close more than this many ATR below
    # the slow EMA. (The upper edge is the fast EMA, which the reclaim rule already implies.)
    value_zone_break_atr: NonNegDec
    # Anti-FOMO: maximum distance of the newest close above the fast EMA / VWAP, in ATR units.
    max_extension_ema_atr: PositiveDec
    max_extension_vwap_atr: PositiveDec
    # Invalidation = pullback low - this many ATR.
    invalidation_buffer_atr: PositiveDec
    # A setup lives for this many candles counted from the close of its confirmation candle.
    setup_valid_candles: int = Field(gt=0)

    @model_validator(mode="after")
    def _check_relations(self) -> "TrendPullbackConfig":
        if self.min_pullback_depth_atr >= self.max_pullback_depth_atr:
            raise ValueError("min_pullback_depth_atr must be smaller than max_pullback_depth_atr")
        if self.pullback_max_candles >= self.impulse_lookback_candles:
            raise ValueError("pullback_max_candles must be smaller than impulse_lookback_candles")
        return self


class ReentryConfig(ConfigModel):
    """Persistent re-entry guard (M2c). Cooldowns are in 15m candles; they are HYPOTHESES.

    Optional section as a whole; when present every value is REQUIRED (ADR-006).
    """

    # SQLite file, separate from the candle history. ``:memory:`` is for tests only.
    state_db_path: str = Field(min_length=1)
    stop_out_cooldown_candles: int = Field(gt=0)
    abnormal_cooldown_candles: int = Field(gt=0)


# Regimes a strategy may be mapped to. TREND_DOWN (spot-only: no short), ABNORMAL and UNKNOWN can
# never be mapped; a config naming them is rejected by the type itself (fail-closed).
MappableRegime = Literal["TREND_UP", "RANGE", "HIGH_VOLATILITY"]


class StrategyEntryConfig(ConfigModel):
    """One registry entry (M5a). ``validated`` is an operator claim and needs evidence_ref."""

    id: str = Field(min_length=1)
    version: str = Field(min_length=1)
    status: Literal["candidate", "validated"]
    regimes: tuple[MappableRegime, ...] = Field(min_length=1)
    # Pointer to the reproducible validation result (ADR number or report path). Required for
    # ``validated``; ignored for ``candidate``.
    evidence_ref: str | None = None

    @model_validator(mode="after")
    def _check_evidence(self) -> "StrategyEntryConfig":
        if len(set(self.regimes)) != len(self.regimes):
            raise ValueError("regimes must not repeat")
        if self.status == "validated" and not (self.evidence_ref or "").strip():
            raise ValueError("a validated strategy requires evidence_ref")
        return self


class StrategyRegistryConfig(ConfigModel):
    """Strategy registry (M5a). Optional section; when present every value is REQUIRED (ADR-006).

    Without this section, or with only ``candidate`` entries, the Selector can only WAIT.
    """

    strategies: tuple[StrategyEntryConfig, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_unique(self) -> "StrategyRegistryConfig":
        ids = [e.id for e in self.strategies]
        if len(set(ids)) != len(ids):
            raise ValueError("strategy ids must be unique")
        taken: dict[str, str] = {}
        for entry in self.strategies:
            if entry.status != "validated":
                continue
            for regime in entry.regimes:
                if regime in taken:
                    raise ValueError(
                        f"regime {regime} has two validated strategies "
                        f"({taken[regime]}, {entry.id}); ranking is not implemented"
                    )
                taken[regime] = entry.id
        return self


class SelectorConfig(ConfigModel):
    """Strategy Selector hysteresis (M5b). Optional section; when present every value is REQUIRED
    (ADR-006). ALL VALUES ARE HYPOTHESES. Requires ``[regime]`` and ``[strategy_registry]``.

    Leaving a strategy (regime change, block, no validated mapping) is immediate; ACTIVATING one
    needs all three gates below. Cooldown is in 15m candles.
    """

    state_db_path: str = Field(min_length=1)  # its own SQLite file
    min_persistence_candles: int = Field(gt=0)  # consecutive 15m candles with the same label
    min_regime_score: Annotated[Decimal, BeforeValidator(to_decimal), Field(ge=0, le=1)]
    switch_cooldown_candles: int = Field(gt=0)  # after a strategy was deactivated


class MlGateConfig(ConfigModel):
    """How advisory ML output may restrict a setup (M5c). Optional section; when present every
    value is REQUIRED (ADR-006). ALL VALUES ARE HYPOTHESES. Without it ML is not consulted.

    ML can only veto or block; nothing here can enable, enlarge or loosen anything.
    """

    entry_quality_veto_below: Annotated[Decimal, BeforeValidator(to_decimal), Field(ge=0, le=1)]
    anomaly_penalty_start: Annotated[Decimal, BeforeValidator(to_decimal), Field(ge=0, le=1)]
    anomaly_block_at: Annotated[Decimal, BeforeValidator(to_decimal), Field(ge=0, le=1)]
    block_on_ood: bool

    @model_validator(mode="after")
    def _check_relations(self) -> "MlGateConfig":
        if self.anomaly_penalty_start >= self.anomaly_block_at:
            raise ValueError("anomaly_penalty_start must be smaller than anomaly_block_at")
        return self


class RiskConfig(ConfigModel):
    """Risk Engine limits (M3a). Optional section; when present every value is REQUIRED (ADR-006).

    ALL VALUES ARE INITIAL HYPOTHESES (not optimized). They may be tightened; nothing in the
    system loosens them automatically.
    """

    risk_per_trade_percent: PositivePercentDec  # of current equity, at the stop, net of costs
    max_open_risk_percent: PositivePercentDec  # aggregate across open positions and entries
    max_concurrent_positions: int = Field(gt=0)
    entries_soft_target: int = Field(gt=0)  # per day; above it a higher reward:risk is required
    entries_hard_cap: int = Field(gt=0)  # per day; absolute
    daily_loss_limit_percent: PositivePercentDec  # of start-of-day equity, net, realized+unrealized
    min_net_reward_risk: PositiveDec
    min_net_reward_risk_above_soft: PositiveDec
    max_spread_bps: BpsDec
    max_slippage_bps: BpsDec  # ceiling for the caller's entry/exit slippage estimates

    @model_validator(mode="after")
    def _check_relations(self) -> "RiskConfig":
        if self.risk_per_trade_percent > self.max_open_risk_percent:
            raise ValueError("risk_per_trade_percent must not exceed max_open_risk_percent")
        if self.entries_soft_target > self.entries_hard_cap:
            raise ValueError("entries_soft_target must not exceed entries_hard_cap")
        if self.min_net_reward_risk_above_soft < self.min_net_reward_risk:
            raise ValueError("min_net_reward_risk_above_soft must be >= min_net_reward_risk")
        return self


class _ExitRuleBase(ConfigModel):
    """Shared gate of the optional exit rules (M6b): live only runs ``validated`` rules."""

    status: Literal["candidate", "validated"]
    # Pointer to the reproducible walk-forward result (ADR number or report path). Required for
    # ``validated``; an operator claim, not verified here (same convention as ADR-020).
    evidence_ref: str | None = None

    @model_validator(mode="after")
    def _check_evidence(self) -> "_ExitRuleBase":
        if self.status == "validated" and not (self.evidence_ref or "").strip():
            raise ValueError("a validated exit rule requires evidence_ref")
        return self


class TrailingRuleConfig(_ExitRuleBase):
    activation_r: PositiveDec  # trailing starts once the high-water mark is this many R in profit
    trail_atr: PositiveDec  # stop = high-water mark minus this many ATR; it can only rise


class TimeStopRuleConfig(_ExitRuleBase):
    max_candles: int = Field(gt=0)  # exit signal once the position has been held this long


class ExitConfig(ConfigModel):
    """Flexible exit engine (M6). Optional section; when present the target values are REQUIRED
    (ADR-006). ALL VALUES ARE HYPOTHESES. ``trailing`` and ``time_stop`` are OFF unless their
    subsection exists, and live only uses them when ``status = "validated"``.
    """

    resistance_buffer_atr: PositiveDec  # structure target sits this many 15m ATR below resistance
    volatility_reach_atr: PositiveDec  # volatility target = entry + this many 1h ATR
    trailing: TrailingRuleConfig | None = None
    time_stop: TimeStopRuleConfig | None = None


class ExecutionConfig(ConfigModel):
    """Execution Manager and Position Manager settings (M3c/M3d). Optional section; when present
    every value is REQUIRED (ADR-006). ALL NUMERIC VALUES ARE HYPOTHESES.

    ``live_orders_enabled`` is the master switch for sending real orders; the exchange client
    refuses to send while it is false. Requires ``[private_exchange]``, ``[reentry]`` and
    ``[risk]``.
    """

    live_orders_enabled: bool
    state_db_path: str = Field(min_length=1)  # orders and positions; separate SQLite file
    max_ask_drift_atr: NonNegDec  # live ask may exceed the setup's confirmation close by this
    max_book_age_seconds: PositiveDec  # order book used for the pre-submit check
    order_timeout_seconds: PositiveDec  # resting order older than this is cancelled
    exit_price_buffer_bps: BpsDec  # exit limit sell is placed this far BELOW the best bid


class PaperConfig(ConfigModel):
    """Paper-trading run (M7f). Optional section; when present every value is REQUIRED (ADR-006).
    The observation window and minimum trade count are fixed HERE, before any result exists, so
    the pass/fail question cannot be adjusted after seeing numbers. ALL VALUES ARE HYPOTHESES.
    """

    observation_days: int = Field(gt=0)
    min_closed_trades: int = Field(gt=0)
    state_dir: str = Field(min_length=1)  # SQLite files and simulated-exchange state
    initial_capital: PositiveDec  # IDR, simulated balance
    participation_rate: PositiveDec  # share of candle volume fillable per candle, (0, 1]
    exit_slippage_bps: NonNegDec  # used by the accounting tracker to value open holdings
    quantity_tolerance: NonNegDec
    max_candle_age_seconds: PositiveDec  # newest closed 15m candle older than this: no entries


class PilotConfig(ConfigModel):
    """Controlled live pilot (M8a-c). Optional section; when present every value is REQUIRED
    (ADR-006). Limits are fixed BEFORE the pilot starts. ALL VALUES ARE HYPOTHESES.

    Requires ``[execution]``, ``[risk]``, ``[paper]`` and ``[market_data]``. The slippage and fee
    tolerances are added on top of the PAPER assumptions (``paper.exit_slippage_bps`` and
    ``fees.taker_fee_percent``): a live deviation larger than that halts the bot.
    """

    pairs: tuple[str, ...] = Field(min_length=1)  # whitelist, e.g. "btc_idr"
    allocation_cap_quote: PositiveDec  # IDR: max notional of open entries at any time
    max_order_notional_quote: PositiveDec  # IDR: max notional of one BUY order
    max_entries_per_day: int = Field(gt=0)  # pilot cap per trading day (WIB)
    state_dir: str = Field(min_length=1)  # live SQLite files, halt file, shadow log
    max_candle_age_seconds: PositiveDec  # newest closed 15m candle older than this: no entries
    tick_margin_seconds: PositiveDec  # tick this long after every 15m close
    max_unclean_ticks: int = Field(gt=0)  # consecutive unclean reconciliations before halt
    max_api_error_ticks: int = Field(gt=0)  # consecutive ticks with API/data-refresh failure
    max_stale_ticks: int = Field(gt=0)  # consecutive ticks with every pilot pair stale
    slippage_tolerance_bps: NonNegDec  # added to paper.exit_slippage_bps
    fee_tolerance_percent: NonNegDec  # added to fees.taker_fee_percent (percentage points)
    heartbeat_interval_seconds: PositiveDec  # M8d: the runner writes heartbeat.json this often
    heartbeat_stale_seconds: PositiveDec  # M8d: watchdog treats an older heartbeat as down

    @field_validator("pairs")
    @classmethod
    def _pairs_are_idr(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for item in value:
            parts = item.split("_")
            if len(parts) != 2 or parts[1] != "idr" or not parts[0] or item != item.lower():
                raise ValueError(f"pilot pair must look like 'btc_idr' (IDR only), got {item!r}")
        if len(set(value)) != len(value):
            raise ValueError("pilot.pairs has duplicates")
        return value

    @model_validator(mode="after")
    def _order_within_allocation(self) -> "PilotConfig":
        if self.max_order_notional_quote > self.allocation_cap_quote:
            raise ValueError("pilot.max_order_notional_quote exceeds pilot.allocation_cap_quote")
        if self.heartbeat_stale_seconds <= self.heartbeat_interval_seconds:
            raise ValueError("pilot.heartbeat_stale_seconds must exceed heartbeat_interval_seconds")
        return self


class PilotCriteriaConfig(ConfigModel):
    """Pilot success and abort criteria (M8e). Fixed BEFORE the pilot starts, like ``[paper]``:
    the section is part of the arming hash, so editing it after ``show-arming`` disarms live
    orders, and live mode refuses to assemble without it. ALL VALUES ARE HYPOTHESES.

    Success is operational (plumbing works, live costs stay within the halt limits, loss stays
    inside the budget). It is never a profitability claim: a sub-Rp1M pilot cannot prove an edge.
    Too few closed trades at ``max_days`` means INCONCLUSIVE, never a longer window.
    """

    min_days: int = Field(gt=0)  # shortest pilot window (WIB days)
    max_days: int = Field(gt=0)  # hard end of the window; decide then, do not extend
    min_closed_trades: int = Field(gt=0)  # below this at max_days: inconclusive
    abort_cumulative_loss_percent: PositiveDec  # of pilot.allocation_cap_quote, net of fees
    abort_max_auto_halts: int = Field(gt=0)  # automatic (non-manual) halts before the pilot ends

    @model_validator(mode="after")
    def _window_is_ordered(self) -> "PilotCriteriaConfig":
        if self.max_days < self.min_days:
            raise ValueError("pilot_criteria.max_days is below pilot_criteria.min_days")
        return self


class LoggingConfig(ConfigModel):
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    json_output: bool = True


class ScannerConfig(ConfigModel):
    """Opportunity Scanner (M9a, ADR-031): dynamic pair selection.

    ALL VALUES ARE INITIAL HYPOTHESES, not optimized; validate in replay (M9g) and paper trading.
    Optional section as a whole; when present every value is REQUIRED (ADR-006). Requires
    ``[market_data]``, ``[universe]``, ``[features]`` and ``[regime]`` (checked by ``AppConfig``).
    Scores are on a 0-100 scale; weights are relative (normalized by their sum).
    """

    # Sizes. K = watchlist size, M = candidates that get candle sync + full score (M >= K).
    watchlist_size: int = Field(gt=0, le=50)
    full_score_candidates: int = Field(gt=0, le=200)
    # Reference pair for relative strength.
    btc_pair: str = Field(pattern=r"^[a-z0-9]{1,20}_idr$")
    # Cadence and fail-closed staleness: an older watchlist allows no new entries.
    scan_interval_seconds: int = Field(gt=0)
    watchlist_max_age_seconds: int = Field(gt=0)
    # Request budget per scan (estimate: 5 listings + M order books + M x 2 candle syncs).
    max_requests_per_scan: int = Field(gt=0)
    # Component weights (relative).
    weight_momentum: PositiveDec
    weight_relative_strength: PositiveDec
    weight_trend_structure: PositiveDec
    weight_volume_expansion: PositiveDec
    weight_cost_efficiency: PositiveDec
    # Entry / retain thresholds (score 0-100). Retain applies from M9e (hysteresis).
    entry_score_threshold: PositiveDec
    retain_score_threshold: PositiveDec
    # Momentum: a return of +/- this percent maps to the full score / zero score.
    momentum_cap_pct: PositiveDec
    # Relative strength: excess return (vs BTC and vs universe median, 24h) saturating at this.
    relative_strength_cap_pct: PositiveDec
    # Volume expansion: 1h volume ratio that earns the full score (ratio 1 earns zero).
    volume_ratio_full: PositiveDec
    # Cost efficiency: round-trip cost / ATR(1h) in bps. Ratio 0 is full score; at or above
    # ``max_cost_atr_ratio`` the pair is rejected (target cannot survive costs).
    max_cost_atr_ratio: PositiveDec
    # Overextension penalty (points subtracted, capped by overextension_max_penalty).
    overext_start_atr: PositiveDec  # |close - EMA/VWAP| in ATR where the penalty starts
    overext_full_atr: PositiveDec  # ... and where it is at its maximum
    pump_24h_start_pct: PositiveDec
    pump_24h_full_pct: PositiveDec
    pump_7d_start_pct: PositiveDec
    pump_7d_full_pct: PositiveDec
    overextension_max_penalty: PositiveDec
    # Pump-and-dump blocker: ALL three must hold (volume spike AND price jump AND wide spread).
    pd_volume_ratio: PositiveDec  # 1h volume ratio at or above
    pd_price_jump_pct: PositiveDec  # 1h return at or above
    pd_spread_multiple: PositiveDec  # spread / universe median spread at or above
    # Pre-score (summaries only) weights momentum24h : relative24h : spread, and the cheap
    # blockers use the same pump thresholds above.
    prescore_spread_cap_bps: BpsDec  # spread at this value earns zero cost score

    @model_validator(mode="after")
    def _consistent(self) -> "ScannerConfig":
        if self.full_score_candidates < self.watchlist_size:
            raise ValueError("full_score_candidates must be >= watchlist_size")
        if self.retain_score_threshold > self.entry_score_threshold:
            raise ValueError("retain_score_threshold must be <= entry_score_threshold")
        if self.entry_score_threshold > 100:
            raise ValueError("entry_score_threshold must be <= 100")
        if self.watchlist_max_age_seconds < self.scan_interval_seconds:
            raise ValueError("watchlist_max_age_seconds must be >= scan_interval_seconds")
        for lo, hi in (
            (self.overext_start_atr, self.overext_full_atr),
            (self.pump_24h_start_pct, self.pump_24h_full_pct),
            (self.pump_7d_start_pct, self.pump_7d_full_pct),
        ):
            if hi <= lo:
                raise ValueError("every *_full value must be greater than its *_start value")
        if self.volume_ratio_full <= 1:
            raise ValueError("volume_ratio_full must be > 1")
        if self.overextension_max_penalty > 100:
            raise ValueError("overextension_max_penalty must be <= 100")
        needed = self.estimated_requests()
        if needed > self.max_requests_per_scan:
            raise ValueError(
                f"max_requests_per_scan {self.max_requests_per_scan} is below the estimated "
                f"minimum {needed} for full_score_candidates={self.full_score_candidates}"
            )
        return self

    def estimated_requests(self) -> int:
        """5 calls (pairs, summaries, universe lists, time) + per candidate: book + 2 syncs."""
        return 5 + self.full_score_candidates * 3

    @property
    def total_weight(self) -> Decimal:
        return (
            self.weight_momentum
            + self.weight_relative_strength
            + self.weight_trend_structure
            + self.weight_volume_expansion
            + self.weight_cost_efficiency
        )


class WatchlistConfig(ConfigModel):
    """Watchlist lifecycle (M9e, ADR-032): hysteresis, min stay, churn, cooldown, dead coins.

    ALL VALUES ARE INITIAL HYPOTHESES, not optimized. Optional section as a whole; when present
    every value is REQUIRED (ADR-006). Requires ``[scanner]`` (its entry/retain thresholds are
    the hysteresis band). Pairs with a position or open order are monitored regardless of any
    value here (safety rule, enforced in code, not configurable).
    """

    min_stay_scans: int = Field(ge=1, le=1000)  # scans a pair stays before a score-based exit
    max_churn_per_scan: int = Field(ge=1, le=50)  # max voluntary additions AND removals per scan
    cooldown_after_removal_seconds: int = Field(ge=0)
    cooldown_after_stop_out_seconds: int = Field(ge=0)
    # Dead-coin detection (never limited by min stay or churn).
    dead_volume_fraction: Annotated[Decimal, BeforeValidator(to_decimal), Field(gt=0, lt=1)]
    dead_spread_multiple: PositiveDec  # spread >= multiple x spread at admission

    @model_validator(mode="after")
    def _consistent(self) -> "WatchlistConfig":
        if self.cooldown_after_stop_out_seconds < self.cooldown_after_removal_seconds:
            raise ValueError("stop-out cooldown must be >= removal cooldown")
        if self.dead_spread_multiple <= 1:
            raise ValueError("dead_spread_multiple must be > 1")
        return self


class AppConfig(ConfigModel):
    config_version: int
    exchange: ExchangeConfig
    fees: FeeConfig
    private_exchange: PrivateExchangeConfig | None = None
    market_data: MarketDataConfig | None = None
    universe: UniverseConfig | None = None
    scanner: ScannerConfig | None = None
    watchlist: WatchlistConfig | None = None
    features: FeaturesConfig | None = None
    regime: RegimeConfig | None = None
    trend_pullback: TrendPullbackConfig | None = None
    reentry: ReentryConfig | None = None
    strategy_registry: StrategyRegistryConfig | None = None
    selector: SelectorConfig | None = None
    ml_gate: MlGateConfig | None = None
    risk: RiskConfig | None = None
    exits: ExitConfig | None = None
    execution: ExecutionConfig | None = None
    paper: PaperConfig | None = None
    pilot: PilotConfig | None = None
    pilot_criteria: PilotCriteriaConfig | None = None
    logging: LoggingConfig = Field(default_factory=LoggingConfig)

    @field_validator("config_version")
    @classmethod
    def _check_version(cls, value: int) -> int:
        if value != SUPPORTED_CONFIG_VERSION:
            raise ValueError(
                f"unsupported config_version {value}; "
                f"this build supports {SUPPORTED_CONFIG_VERSION}"
            )
        return value

    @model_validator(mode="after")
    def _scanner_needs_its_inputs(self) -> "AppConfig":
        if self.scanner is None:
            return self
        for name in ("market_data", "universe", "features", "regime"):
            if getattr(self, name) is None:
                raise ValueError(f"[scanner] requires the [{name}] section")
        return self

    @model_validator(mode="after")
    def _watchlist_needs_scanner(self) -> "AppConfig":
        if self.watchlist is not None and self.scanner is None:
            raise ValueError("[watchlist] requires the [scanner] section")
        return self

    @model_validator(mode="after")
    def _regime_needs_features(self) -> "AppConfig":
        if self.regime is not None and self.features is None:
            raise ValueError("[regime] requires the [features] section")
        return self

    @model_validator(mode="after")
    def _features_fit_history(self) -> "AppConfig":
        """Indicator periods must fit the stored history, or startup aborts (fail-closed)."""
        if self.features is None or self.market_data is None:
            return self
        lookback = self.market_data.history_lookback_candles
        for timeframe in FEATURE_TIMEFRAMES:
            needed = self.features.required_candles(timeframe)  # ValueError -> config error
            if needed > lookback:
                raise ValueError(
                    f"features need {needed} closed {timeframe.value} candles but "
                    f"market_data.history_lookback_candles is {lookback}"
                )
        return self

    @model_validator(mode="after")
    def _trend_pullback_needs_its_inputs(self) -> "AppConfig":
        if self.trend_pullback is None:
            return self
        for name in ("features", "regime", "reentry"):
            if getattr(self, name) is None:
                raise ValueError(f"[trend_pullback] requires the [{name}] section")
        return self

    @model_validator(mode="after")
    def _trend_pullback_fits_history(self) -> "AppConfig":
        """A setup is recomputed as of its confirmation candle, up to
        ``setup_valid_candles - 1`` candles back, so that many candles of history are spare."""
        tp, features, market_data = self.trend_pullback, self.features, self.market_data
        if tp is None or features is None or market_data is None:
            return self
        needed = (
            max(features.required_candles(Timeframe.M15), tp.impulse_lookback_candles + 1)
            + tp.setup_valid_candles
            - 1
        )
        if needed > market_data.history_lookback_candles:
            raise ValueError(
                f"[trend_pullback] needs {needed} closed 15m candles but "
                f"market_data.history_lookback_candles is {market_data.history_lookback_candles}"
            )
        return self

    @model_validator(mode="after")
    def _state_is_separate_from_history(self) -> "AppConfig":
        if self.reentry is None or self.market_data is None:
            return self
        state, history = self.reentry.state_db_path, self.market_data.history_db_path
        if state != ":memory:" and (
            Path(state).expanduser().resolve() == Path(history).expanduser().resolve()
        ):
            raise ValueError("reentry.state_db_path must differ from market_data.history_db_path")
        return self

    @model_validator(mode="after")
    def _execution_needs_its_inputs(self) -> "AppConfig":
        if self.execution is None:
            return self
        if self.private_exchange is None or self.reentry is None or self.risk is None:
            raise ValueError("[execution] requires [private_exchange], [reentry] and [risk]")
        mine = Path(self.execution.state_db_path).expanduser().resolve()
        others = [self.reentry.state_db_path]
        if self.market_data is not None:
            others.append(self.market_data.history_db_path)
        if self.execution.state_db_path != ":memory:" and any(
            o != ":memory:" and Path(o).expanduser().resolve() == mine for o in others
        ):
            raise ValueError("execution.state_db_path must be its own file")
        return self

    @model_validator(mode="after")
    def _pilot_needs_its_inputs(self) -> "AppConfig":
        if self.pilot is None:
            return self
        for name in ("execution", "risk", "paper", "market_data"):
            if getattr(self, name) is None:
                raise ValueError(f"[pilot] requires the [{name}] section")
        assert self.risk is not None
        if self.pilot.max_entries_per_day > self.risk.entries_hard_cap:
            raise ValueError("pilot.max_entries_per_day exceeds risk.entries_hard_cap")
        return self

    @model_validator(mode="after")
    def _pilot_criteria_needs_pilot(self) -> "AppConfig":
        if self.pilot_criteria is not None and self.pilot is None:
            raise ValueError("[pilot_criteria] requires the [pilot] section")
        return self

    @model_validator(mode="after")
    def _selector_needs_inputs(self) -> "AppConfig":
        if self.selector is None:
            return self
        if self.regime is None or self.strategy_registry is None:
            raise ValueError("[selector] requires [regime] and [strategy_registry]")
        mine = self.selector.state_db_path
        others = []
        if self.reentry is not None:
            others.append(self.reentry.state_db_path)
        if self.market_data is not None:
            others.append(self.market_data.history_db_path)
        if self.execution is not None:
            others.append(self.execution.state_db_path)
        resolved = Path(mine).expanduser().resolve()
        if mine != ":memory:" and any(
            o != ":memory:" and Path(o).expanduser().resolve() == resolved for o in others
        ):
            raise ValueError("selector.state_db_path must be its own file")
        return self
