# Architecture Decision Records

## ADR-001 — Adaptive strategy
Decision: AATE uses adaptive selection by market regime.
Reason: one strategy should not be forced into trend, range and abnormal conditions.
Constraint: only validated strategies may be selected; initial safe behavior outside validated regimes is WAIT.

## ADR-002 — Flexible target
Decision: no fixed 2–5% take-profit rule.
Reason: feasible return varies with volatility, structure, liquidity and costs.
Constraint: compute net reward:risk after costs; reject trades that fail the minimum.

## ADR-003 — Early AI/ML
Decision: introduce ML in early versions for regime and opportunity scoring.
Reason: capture useful market context from the beginning and build data/model governance early.
Constraint: advisory only; no order authority; must prove incremental out-of-sample value.

## ADR-004 — Risk Engine authority
Decision: Risk Engine can veto every entry and cannot be overridden by AI or strategy modules.
Reason: deterministic safety boundary.

## ADR-005 — Spot-only and least privilege
Decision: spot only; API permissions View and Spot Trading; no withdrawal.
Reason: constrain operational and financial risk.

## ADR-006 — Configuration, fees and secrets
Decision: non-secret configuration is a versioned TOML file validated at startup; secrets come only from environment variables (or a git-ignored `.env`).
Reason: exchange-dependent values (endpoint, fees, rate limits) can change and must not be hidden in code; secrets must never enter the repository.
Constraints:
- Exchange-dependent values (`base_url`, timeout, rate limit, maker/taker fee) are required and have no defaults; a missing or invalid value aborts startup (`ConfigError`).
- Unknown keys are rejected, so a secret placed in the config file fails startup.
- Numeric values are `Decimal`; floats are rejected in domain models and TOML floats are parsed as `Decimal`.
- `base_url` must use https.
- Log output redacts sensitive keys and any registered secret value.
- The example file ships fee placeholders (`CHANGE_ME`) that fail validation until replaced.

## ADR-007 — Synchronous HTTP client for exchange adapters (M0)
Decision: the Indodax adapter uses synchronous `httpx.Client`; `MarketDataSource` is a synchronous `Protocol`.
Reason: M0 is REST-only with no WebSocket; a synchronous client is simpler to reason about and to test deterministically (injected clock, sleeper and wall clock; respx mocks). The Protocol is small, so a later async variant (M3/M7, if concurrency is needed) is a contained change.
Constraints:
- Every request passes the configurable sliding-window rate limiter; the limit comes from `ExchangeConfig.public_rate_limit_per_minute`, never from code.
- Only idempotent GET is retried (bounded, exponential backoff). HTTP 429 is never retried. Timeouts and connection failures map to `ExchangeTimeoutError` (outcome unknown).
- Redirects are not followed; error messages carry only the endpoint path.
- `max_quote_age_seconds` is a required config value (no default); quotes outside it are rejected as stale.
- Bulk responses (pairs, all tickers, summaries, price increments) drop bad records into `rejected` with a reason; a pair absent from a snapshot must be treated as not tradable.
- Zero-volume candles are rejected by default (validator option `allow_zero_volume`).
Revisit: when an async consumer or WebSocket feed is introduced.

## ADR-008 — Read-only private adapter on Trade API v2 (M0)
Decision: the private adapter (`IndodaxPrivateReadClient`) uses Indodax Trade API v2 (`https://api.indodax.com`, GET, HMAC-SHA256 over the query string, `X-APIKEY`/`Sign` headers), not the legacy `/tapi` POST API.
Reason: the official docs state the legacy `tradeHistory` and `orderHistory` methods were decommissioned on 2026-04-07 in favour of `GET /api/v2/myTrades` and `GET /api/v2/order/histories`. Reconciliation needs fills, so v2 is the only supported path. v2 also provides stable trade ids.
Constraints:
- Requires a dedicated TAPI v2 key; legacy keys do not work (official docs).
- Read-only by construction: only GET, only the allowlist `ALLOWED_READ_PATHS` (account, openOrders, order, order/histories, myTrades). Any other path raises `PermissionNotAllowedError` before a request is built. The client has no method that places or cancels an order or moves funds; order submission belongs to the M3 Execution Manager behind a separate interface.
- Private settings live in an optional `[private_exchange]` section. When present, every value is required with no default (ADR-006): base_url (https), timeout, rate limit, recvWindow, max history range and page size.
- Each attempt is re-signed with a fresh timestamp. Only GET is retried; HTTP 429 / code -1003 is never retried.
- History queries always send an explicit window (default: the maximum configured range) because the exchange default is only the last 24 hours and would silently hide older fills.
- `Order.order_id` is always the FULL id (`btcidr-limit-6423`); the numeric id is derived only when calling `/api/v2/order`.
- Unrecognised order status maps to `OrderStatus.UNKNOWN`; unparseable list records go to `rejected`; both must be treated as unknown exposure by consumers.
- Documented but unverified offline (confirm with `pytest -m integration`): get-order accepts exactly one of `orderId`/`origClientOrderId` (docs table says both mandatory, note says either); an empty history is `{"data": []}` not `null`; open orders list carries `fullOrderId` on every record; the 300/min-per-IP limit applies across these endpoints.

## ADR-009 — Fail-closed reconciliation (M0)
Decision: `Reconciler` compares exchange state (balances, open orders, fills) with an `ExpectedState` supplied by the engine and returns a `ReconciliationReport` with status CLEAN, MISMATCH (state known, differs) or UNKNOWN (state could not be established). `entries_allowed` is true only for CLEAN.
Reason: ai/TRADING_SAFETY.md requires blocking new entries on unknown open-order state, risk-state mismatch or exchange/API uncertainty, and reconciling on startup and after ambiguous outcomes.
Constraints:
- Read-only: the reconciler uses `PrivateReadSource` and cannot place, amend or cancel orders.
- "Order not found" is never evidence of absence (the exchange may not expose a fresh order). It yields UNKNOWN / `NOT_FOUND`, never permission to resubmit. A "not found" conclusion also requires complete searches (get-order, open orders, history); rejected records or truncated history make it UNKNOWN.
- A fresh start with an empty `ExpectedState` treats every open order as unexpected, so leftover orders block entries until acknowledged.
- Fills are cross-checked against each order's executed quantity; any inconsistency, truncation or unparseable record is UNKNOWN.
- Auth errors, clock skew and a withdrawal-capable key (ADR-005) are not recoverable by retry and propagate as exceptions instead of becoming report entries.
- Balance tolerance is an explicit parameter, strict (zero) by default.
- The report never blocks protection of open positions; that is the Position Manager's concern (M3). Wiring the report into the Risk Engine is M3 scope and is not done.

## ADR-010 — Local candle history (SQLite) and fail-closed universe (M1)
Decision: M1 adds `aate.marketdata`: a SQLite candle store (`SqliteCandleStore`), a `CandleService` (incremental sync and validated reads), pure order-book liquidity maths and a `UniverseScanner`. History is local SQLite as requested; the store sits behind a small `CandleStore` Protocol.
Reason: M2 (features, regime) and M4 (datasets) need candle history that survives restarts and cannot contain look-ahead; the roadmap requires liquidity/spread/depth/slippage filters before any pair is considered.
Constraints:
- Only CLOSED candles are persisted. `upsert_candles(candles, at)` rejects any candle not complete at `at`.
- History is immutable. Re-inserting an identical candle is a no-op; a different candle for the same (pair, timeframe, open_time) raises `DataValidationError` and rolls back the whole batch. Resolving it is deliberate (`purge`), never automatic.
- Decimals are stored as TEXT (exact), timestamps as integer UTC epoch seconds (sub-second candles are rejected). Schema version is `PRAGMA user_version`; an unknown or different-version database is refused. File databases use WAL. All SQL is parameterized.
- "Closed" is decided with EXCHANGE time (`CandleService.exchange_now`), after verifying that the local clock is within a tolerance of it. The tolerance is passed in by the caller; the intended source is `exchange.max_quote_age_seconds` (the same "local vs exchange clock" meaning). A skewed clock fails closed instead of persisting a forming candle.
- Each incremental sync re-requests the newest stored candle (overlap of one) so an exchange-side revision of history is detected. Requests are chunked by `market_data.max_candles_per_request`; the first sync and any resume are bounded by `market_data.history_lookback_candles`. No exchange limit is hardcoded.
- `get_closed_candles` returns exactly `count` contiguous, non-zero-volume closed candles whose newest member is the most recent one that should exist, otherwise it raises. It never repairs or interpolates. Consequence: a pair with a hole or a zero-volume candle in the window is unusable until the hole leaves the window, and a sync chunk that contains a hole fails as a whole (the existing candle validator rejects gaps). This deliberately excludes illiquid pairs. It can also fail briefly right after a candle boundary until the next sync; that is fail-closed, not a bug.
- Universe scan pipeline (cheapest first, so the one order-book request per candidate is spent only on pairs that passed ticker-level filters): tradable flag -> fresh valid ticker -> 24h quote volume -> ticker spread -> order book (fresh, valid) -> book spread -> reference order meets exchange minimums after precision rounding -> depth within a band on BOTH sides -> fillable -> slippage on BOTH legs.
- Every rejected pair carries a `RejectReason` and detail. A pair absent from `eligible` is not tradable. `eligible` is sorted by pair id and is a filter, not a ranking (ranking belongs to the M2 Opportunity Scanner).
- Failure to list pairs or tickers raises (no universe means WAIT). A per-pair book failure rejects that pair only. Rate limiting stops the scan, marks every remaining candidate `BOOK_UNAVAILABLE` and sets `complete=False`.
- All thresholds are required configuration with no defaults (ADR-006) and are initial hypotheses. `reference_notional` is a hypothetical order size for liquidity checks, NOT the position size (sizing is M3).
- The informational `round_trip_cost_bps` uses the configured taker fee on both legs (conservative) plus spread and slippage. It is not a filter; M3/M6 consume it.
Live result (2026-12-08, owner's machine): `tests/integration/test_marketdata_live.py` 4 passed. Confirmed for BTC/IDR only: sync, validated read-back of 50 contiguous closed candles on 15m/1h/4h, immutable overlap on re-sync, and a universe scan that completes against the real API. Everything listed next remains unconfirmed unless stated otherwise.
Not verified (confirm with `pytest -m integration tests/integration/test_marketdata_live.py`): whether `history_v2` includes the still-forming candle (handled either way: it is dropped); the real per-request candle cap; whether 4h/1d candles align to UTC or to another offset (no grid alignment is assumed anywhere); whether history is ever revised; how many levels `/api/depth` returns (depth and slippage use only visible levels, never extrapolated); that `volume_quote` of the ticker is the 24h traded value in IDR.
Known gaps (out of M1 scope): nothing schedules sync or scans yet (orchestration arrives with M2/M7); universe snapshots are not persisted; sync is sequential; the store assumes a single writing process.

## ADR-011 — Causal feature engine with explicit warm-up (M2a)
Decision: `aate.features` computes EMA, Wilder ATR, ADX/+DI/-DI, Wilder RSI, rolling VWAP, volume ratio, OBV net-flow ratio, confirmed swing pivots, price distance from EMA/VWAP in ATR units and an ATR/close volatility percentile, as pure functions over closed candles in Decimal. Output is a `FeatureSnapshot` per pair/timeframe and a `MultiTimeframeFeatures` per decision instant.
Reason: the regime detector and Trend-Pullback (rest of M2) must not see the future and must not trade on indicators that have not warmed up.
Constraints:
- Only candles with `close_time <= as_of` are used, so a forming candle is ignored even if the caller passes it. Higher timeframes use the SAME `as_of` (the 15m decision time). Closure comes from each candle's own open time and duration; no 1h/4h/1d grid alignment is assumed (unconfirmed on Indodax, see ADR-010).
- Swing pivots need `swing_left` candles before and `swing_right` after; a pivot is reported only once candle `i + swing_right` has closed, and carries `confirmed_at`. Ties: strictly above the left side, at least as high as the right side (a flat top gives one pivot, its first candle).
- Every indicator is causal: element `i` depends on inputs `0..i` only (tested by prefix equality at every cut, and by replacing all future candles with extreme values).
- Warm-up: a feature with too little history is `None` and listed in `missing` (INSUFFICIENT_HISTORY with have/need, ZERO_DENOMINATOR, or DEPENDENCY_MISSING). Nothing is filled, padded or interpolated. Required candles per feature are properties of `FeaturesConfig` (`min_candles_*`); `warmup_multiple` adds convergence candles for the SMA-seeded recursive indicators (1 = bare minimum). Consumers must treat a missing feature they need as UNKNOWN.
- Bad input (gap, duplicate, out of order, zero volume, mixed pair/timeframe) and stale history (newest closed candle a full timeframe or more behind `as_of`) raise `DataValidationError`; they are never repaired. Mapping that to ABNORMAL/UNKNOWN is the M2b regime detector's job.
- Reproducibility: values use at most the newest `window_candles` closed candles (intended: `market_data.history_lookback_candles`), so a backtest with longer history gives the same value as live. Decimal precision is pinned to 28 inside the engine.
- VWAP is rolling over `vwap_window_hours` (typical price, volume weighted), not anchored to a day. The window must be a whole number of candles on 15m, 1h and 4h.
- OBV is exposed as a net-flow ratio (OBV change over `obv_period` candles / volume in them, in [-1, 1]) because raw OBV depends on where the series started. Volume ratio uses the previous `volume_period` candles as baseline, excluding the newest, so a spike cannot dilute its own reference.
- Config: `[features]` is optional as a section but every value is required with no default (ADR-006) and all values are hypotheses. `AppConfig` aborts startup if any feature needs more closed candles than `market_data.history_lookback_candles` on 15m, 1h or 4h, or if `vwap_window_hours` is not whole on any of them. The same periods (in candles) apply to every timeframe: with 500 stored candles, 15m covers about 5 days and 4h about 83 days, so a period that is sensible on 4h may be too short or too long in wall-clock terms on 15m. Per-timeframe periods are a later option if backtests need them.
Not done / not verified: regime detector, strategy, anti-FOMO state (rest of M2); no live data run. The example parameter values (EMA 20/50, ATR/ADX/RSI 14, warm-up 3x, VWAP 24h, swing 3/3, percentile 100) are untuned starting points. The volatility percentile ranks ATR/close among the last 100 values only; on 15m that is about 25 hours of context.

## ADR-012 — Rule-based regime detector, stateless, fail-closed (M2b)
Decision: `aate.regime` labels a pair as TREND_UP, TREND_DOWN, RANGE, HIGH_VOLATILITY, ABNORMAL or UNKNOWN with pure functions (`detect_regime`, `detect_regime_from_candles`). Priority: ABNORMAL > UNKNOWN > HIGH_VOLATILITY > trend/range. Output (`RegimeResult`): label, reasons (code + detail), an uncalibrated score, and a persistence counter.
Reason: the Strategy Selector (M5) needs a label with an explanation and a persistence count, and entries must be blocked whenever the market or the data is not understood.
Constraints:
- ABNORMAL triggers (all fired ones are reported): 15m volume ratio, newest 15m true range in ATR units, spread (absolute ceiling, plus a multiple of a caller-supplied baseline), and inconsistent data (crossed or other-pair order book, order book fetched after the decision instant, 15m candles that do not match the snapshot, or any `DataValidationError` from the feature engine: gap, duplicate, zero volume, stale history). A trigger that fires wins even if other inputs are missing.
- The price jump is measured against the ATR that excludes the newest candle, recovered exactly from Wilder's recurrence (`ATR_prev = (ATR * p - TR) / (p - 1)`), so a spike cannot dilute its own reference. It needs `candles_used >= atr_period + 2`; with fewer, the result is UNKNOWN.
- UNKNOWN: any needed feature missing (warm-up), missing timeframe, fewer than two closed 15m candles, no or stale order book, or complete data with no trend/range rule matching (`AMBIGUOUS`). Nothing is filled or guessed.
- Direction comes from 1h AND 4h only: ADX >= `trend_adx_min` with matching DI and EMA order gives UP/DOWN; ADX <= `range_adx_max` gives RANGE; anything else (in-between ADX, DI/EMA disagreement, 1h and 4h disagreeing) is UNKNOWN. 15m is used for the abnormal and volatility checks only, so a pullback cannot flip the regime.
- HIGH_VOLATILITY: ATR/close percentile or absolute ATR/close level on 15m or 1h.
- `uncalibrated_score` is a heuristic in [0, 1] (ADX relative to its threshold, or volatility rank/level), NOT a probability. It is None for ABNORMAL and UNKNOWN (enforced by the model). Calibrated probabilities are M4 scope.
- Persistence counts consecutive 15m candles with the same label, including the current one. The caller passes the previous result; continuity is claimed only when it is exactly one 15m candle older. Same candle re-evaluated with the same label keeps the count; a skipped candle, an off-grid gap or a label change restarts at 1. `previous_regime` carries the label that the current run replaced. A previous result from the future or another pair raises `ValueError` (caller bug).
- Not here: hysteresis, cooldown and strategy choice (Selector, M5).
- Config: optional `[regime]` section, every value required with no default (ADR-006), all values hypotheses; it requires `[features]`.
Not verified / known gaps: spread "widening" needs a baseline that M1 does not persist yet, so until the caller supplies one only the absolute ceiling applies. Order book `fetched_at` is local time while decision time is exchange time; `max_spread_age_seconds` is the tolerance in both directions. ABNORMAL looks only at the newest closed 15m candle; how long to stay out afterwards is the Selector's cooldown. A stale-history `DataValidationError` is reported as ABNORMAL (data inconsistent) because the feature engine does not distinguish it. No live run; the example thresholds are untuned.

## ADR-013 — Trend-Pullback candidate, WAIT output and persistent re-entry lock (M2c)
Decision: `aate.strategy` adds a pure evaluator (`evaluate_trend_pullback`) that returns a `Decision`: WAIT with reason codes (default) or exactly one `Setup`. `EntryEvaluator` joins it with a re-entry state kept in its own SQLite file (`SqliteReentryStateStore`).
Reason: the baseline needs an explicit, explainable entry rule, and the anti-FOMO lock must survive restarts without mixing into the immutable candle history or migrating its schema.
Rules:
- Context: M2b regime TREND_UP for the same pair and instant (1h and 4h direction, `regime.trend_adx_min`). 1h structure: last two confirmed swing highs rising, last two swing lows rising, newest 1h close above the last swing low.
- Reclaim: a 15m candle closes above the fast EMA after the previous one closed at or below it, within `setup_valid_candles`, and the newest close is still above.
- Pullback: candles after the impulse high (highest high of `impulse_lookback_candles` before the reclaim, first occurrence) through the reclaim. Bounded by `pullback_max_candles` and by min/max depth in ATR. No close more than `value_zone_break_atr` below the slow EMA; fast EMA above slow at the reclaim. The upper edge of the value zone is the fast EMA, already implied by the reclaim, so it has no separate parameter.
- Anti-FOMO: newest close at most `max_extension_ema_atr` above the fast EMA and `max_extension_vwap_atr` above the rolling VWAP.
- Invalidation = pullback low - `invalidation_buffer_atr` x ATR (not rounded to the tick). Price trading there after the reclaim kills the setup.
- Identity: `pullback_id` = hash(strategy, pair, impulse-high candle); `setup_id` adds version and reclaim candle. Consumption is per PULLBACK, so a second reclaim of a used pullback is refused. `pullback_id` excludes the version so an upgrade cannot free a used pullback.
- Determinism: setup values are computed as of the reclaim over a fixed-length window (`history_lookback_candles - setup_valid_candles + 1`).
Re-entry guard:
- The whole pullback must start at or after the last exit and at or after `tracking_since`.
- A new or deleted state file is uninitialized and blocks all entries until `initialize()` is called once.
- Cooldowns after a stop-out and after any ABNORMAL regime result (recorded by `EntryEvaluator`, which must therefore see every regime result).
- Events are append-only; the newest of each kind wins. Unreadable, corrupt or foreign files mean unknown state (WAIT).
- `consume_setup` is atomic and refuses a used, expired or overtaken setup.
Boundaries (not here):
- No size, target, net reward:risk or order: Risk Engine/Execution (M3), exits (M6). The 1:1.5 floor is NOT checked yet, so a `Setup` is not tradable on its own.
- No strategy registry or validated status (M5). Trend-Pullback is NOT validated.
- Liquidity (universe eligibility) is not checked here; the caller must evaluate only eligible pairs.
- Open positions are not known here; blocking a second entry on a held pair (no averaging down) is M3.
Contract for M3: call `initialize()` with current exchange time only after a CLEAN reconciliation; call `record_exit` for every sell that closes or reduces a position (STOP_OUT for stops); call `consume_setup` BEFORE submitting; re-check price extension against the live ask.
Known gaps:
- ABNORMAL moves that happen while the engine is not running are not recorded.
- Any ABNORMAL result starts the cooldown, including data problems such as stale history before the first sync.
- An abnormal observation whose write failed is held in memory (pair stays blocked) and is lost if the process restarts before it is written.
- Once an impulse high leaves the lookback window, a later lower high counts as a new pullback.
- A pullback with expanding candle ranges can raise the 15m ATR percentile enough for M2b to label HIGH_VOLATILITY, which blocks the setup. How often this happens on real data is unmeasured.
- All thresholds are untuned hypotheses. No backtest, no live data, no claim of profitability.

## ADR-014 — Pure Risk Engine with explicit authorization (M3a)
Decision: `aate.risk` adds `RiskEngine.assess(TradeProposal, PairRules, RiskContext)`, which returns a `RiskDecision`: one `ApprovedEntry` (a sized limit buy) or every rejection reason found. Default is rejection. `DailyLossBreaker` latches the daily loss stop.
Reason: ADR-004 makes the Risk Engine the last, deterministic gate; ai/TRADING_SAFETY.md fixes the sizing and loss rules.
Rules:
- Inputs come from the caller; no network, no ML input exists. Limits live in the optional `[risk]` section (every value required, no default, all hypotheses; `AppConfig.risk`). Fees come from `[fees]`.
- Gates (all reasons are reported): reconciliation not CLEAN, any unknown/unsent-outcome order, daily loss breaker, expired proposal, rules of another pair, pair already held (no averaging down), max concurrent positions, entries hard cap, spread and slippage ceilings.
- Rounding is always against the trade: entry up to the tick, stop and target down, quantity down to the lot step. A rounded set that is not stop < entry < target is rejected.
- Cost model (hypothesis): taker fee on entry and exit; entry slippage added to the entry; exit slippage plus half the spread subtracted from stop and target. Net R:R = net gain at target / net loss at stop, per unit.
- Size = (equity x risk_per_trade) / net loss per unit, floored to the lot, then capped by available quote balance. It is NEVER enlarged to reach a minimum order: below `min_order_base`/`min_order_quote` the trade is rejected. Committed risk (open positions and pending entries) plus this trade must stay within `max_open_risk_percent`.
- Above `entries_soft_target` entries today the stricter `min_net_reward_risk_above_soft` applies; at `entries_hard_cap` nothing passes.
- `ApprovedEntry.authorization_id` is a hash of its content and validated on construction, so an edited approval cannot be built. It expires with the setup.
Boundaries / known gaps:
- The target is an INPUT. Setup (M2c) has none and the exit engine is M6, so until then a caller-supplied target is the only source; no target means no proposal.
- The breaker is in memory: after a restart it is re-evaluated from the PnL the caller supplies. Start-of-day equity and the definition of the trading day (UTC date here) are the caller's.
- The engine trusts the caller's `open_positions` risk figures, slippage estimates and `entries_today`; computing them from exchange state is M3c/M3d. Unrealized PnL must already be net of estimated exit costs.
- Fee side is conservative (taker everywhere); the real maker/taker and the fee currency (Indodax charges in the received asset) are not modelled. Nothing here is validated by backtest.

## ADR-015 — Order state machine and ledger (M3b)
Decision: `aate.execution` adds an immutable `ManagedOrder` with a transition table (`OrderState`: CREATED, SUBMIT_SENT, OPEN, PARTIALLY_FILLED, FILLED, CANCEL_SENT, CANCELLED, REJECTED, UNKNOWN) and an in-memory `OrderLedger`. `new_entry_order` is the only constructor path from the trading flow and needs an unexpired `ApprovedEntry`.
Reason: ai/TRADING_SAFETY.md: an API success is not a fill; a timeout is unknown, not a retry; no duplicate orders; actual fees from fills.
Rules:
- The client order id is derived from the approval (`aate-<authorization_id>`): same approval, same id. The ledger refuses a second order for one approval and any new order while another is active for the same pair and side.
- FILLED requires recorded fills that add up to the full quantity. `apply_exchange_view` maps the exchange status only when recorded fills agree with it; otherwise the order becomes UNKNOWN (for example "filled" without fills).
- Fills are merged by id: identical repeats are ignored, a changed fill or a total above the quantity raises. Fees are summed per currency from the fills.
- A timeout is `mark_unknown`. An order that was ever sent (`may_submit` is false) is never submitted again; UNKNOWN resolves only through the exchange view or reconciliation. `ledger.unresolved()` feeds `RiskContext.unknown_order_count`.
- Terminal states (FILLED, CANCELLED, REJECTED) are final. A cancel keeps its partial fills.
Boundaries / known gaps:
- No submission, cancellation or exchange call (M3c, M3e); no sell/exit orders yet (M3d); no position model.
- The ledger is in memory. After a restart it is empty and the Reconciler (M0) treats every exchange order as unexpected, which blocks entries until acknowledged. Persistence belongs with M3c/M3d.
- Not verified against Indodax: the client-order-id format and length limits, and that `Fill.order_id` equals the full order id (a mismatch is refused, fail closed).
