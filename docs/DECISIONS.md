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

## ADR-016 — Execution Manager and persisted ledger (M3c)
Decision: `aate.execution.ExecutionManager` is the only component that sends or cancels orders. It talks to the exchange through `OrderGateway` (`aate.exchange.order_gateway`, separate from the read-only `PrivateReadSource`) and looks orders up through an `OrderResolver` (implemented by `Reconciler.resolve_order`). Orders are persisted in `SqliteExecutionStore` (its own file, `[execution].state_db_path`).
Reason: ai/TRADING_SAFETY.md (timeout = unknown, no duplicates, API success is not a fill) and the ADR-013 contract (`consume_setup` before submit, re-check extension against the live ask).
Rules:
- Entry order of checks: master switch (`execution.live_orders_enabled`) -> approval unexpired and matching setup/pair/book -> no unresolved order in the ledger -> order book fresh -> live ask not above the setup's confirmation close by more than `max_ask_drift_atr` x ATR -> ledger duplicate guard -> `consume_setup` -> persist SUBMIT_SENT -> send. Any failure before the send returns BLOCKED and sends nothing; a refused `consume_setup` cancels the unsent order.
- The CREATED and SUBMIT_SENT states are written to disk BEFORE the network call. A crash therefore leaves a record that the order may exist; nothing here ever resends it.
- Only `OrderRejectedError` (documented validation codes) becomes REJECTED. Any other error, an inconsistent acknowledgement or a timeout becomes UNKNOWN, followed by a lookup. NOT_FOUND from the lookup is not proof, so the order stays UNKNOWN and blocks entries until a later `refresh` or operator action. Auth, clock-skew and permission errors re-raise after the order is marked UNKNOWN.
- Fills come only from the resolver (never from the submit acknowledgement). `refresh` aligns an order with the exchange view; any inconsistency leaves or makes it UNKNOWN.
- `cancel` marks CANCEL_SENT, sends, then refreshes; a cancel whose answer is unclear is UNKNOWN. `cancel_timed_out` cancels resting orders older than `order_timeout_seconds`.
- Exits (`submit_exit`) are gated only by the master switch, not by the entry checks: an open position must always be protectable.
- The client order id format is now enforced by `ManagedOrder` (alphanumeric, `_`, `-`, at most 36 characters, per the official docs). ADR-015 produced `aate-` + 32 hex = 37 characters, which the exchange would refuse; entry ids now use the first 31 hex characters of the authorization id (36 in total). Exit ids are `aatx-` + 31 hex characters of the hash of `exit:<position_id>:<attempt>`.
- `OrderLedger.restore` reloads persisted orders into an empty ledger; `ExecutionManager.tracked_orders()` gives the Reconciler's `ExpectedState.orders` so a recovered ledger can reach a CLEAN report.
Not done / known gaps: the entry-time risk check is not repeated here (the Risk Engine's approval is trusted until it expires); `max_ask_drift_atr` and the other `[execution]` values are untuned hypotheses; a persistent UNKNOWN has no automatic escalation; no mutation check was run (see PROJECT_STATE).

## ADR-017 — Position Manager (M3d)
Decision: `aate.execution.PositionManager` owns the lifecycle of an entry (PENDING -> OPEN -> CLOSED), enforces stop and target, and restores state after a restart. Positions are persisted next to the orders.
Facts from the official docs that drive the design:
- There are no exchange-side stop orders (`STOP_LIMIT` is "not available"). The stop is therefore enforced by this process: when the best bid is at or below the stop (or at or above the target) it sends a limit SELL `exit_price_buffer_bps` below the bid, rounded down to the tick. Protection only works while the process runs and sees an order book younger than `max_book_age_seconds`; a stale or missing bid triggers nothing and logs a warning.
- A buy's fee is charged in the received asset (ADR-014). Held quantity = entry fills minus base-currency fees minus exit fills, and the sell quantity is rounded DOWN to the lot precision. Quantities are derived from ledger fills; the position record only stores identity, levels and bookkeeping.
- The default self-trade prevention mode cancels the resting maker order when a new order would match it. A stop exit may therefore cancel our own resting entry; the manager cancels a still-open entry first anyway and does not wait for the confirmation before protecting.
Rules:
- The position record is written before anything is sent. A blocked or rejected entry closes the record and does not count toward `entries_today`.
- Every sell that reduces a position is reported to the re-entry lock via `record_exit` (STOP_OUT when the exit reason is the stop, otherwise OTHER). `sold` already reported is tracked so nothing is reported twice.
- A position is CLOSED when the entry order is terminal, no exit is working and what is left is dust (zero after rounding or below the exchange minimums at the entry price).
- `recover(account, rules, now)` reloads orders and positions, asks the exchange about every unfinished order, re-derives positions and compares the base balance with what is held. Any issue (no pair rules, balance below the position, unresolved order) returns `entries_allowed = False`. Protection continues in `tick`.
- `risk_inputs(day)` supplies `RiskContext.open_positions`, `entries_today` and `unknown_order_count` from state (the gap noted in ADR-014). Risk of an open position is its full entry-time risk amount (conservative); it is not scaled down after a partial exit.
Not done / known gaps: no trailing or time exit (M6; the target is a plain price trigger); a working exit is not repriced until it times out and is cancelled; a rejected exit is retried on the next tick with a new attempt number (no back-off); no start-of-day equity or PnL tracking (the caller still supplies them); one position per pair (the Risk Engine already forbids averaging down).

## ADR-018 — Indodax order submission client (M3e)
Decision: `aate.exchange.indodax.trade.IndodaxTradeClient` implements `OrderGateway` on Trade API v2 and is separate from the read-only client (ADR-008 is unchanged: that client still cannot trade).
Source: official docs repository `btcid/indodax-official-api-docs` (INDODAX-TradeAPI-2-Private.md), read on 2026-12-08.
Rules:
- `POST /api/v2/order` (form body, signed over the exact body) and `DELETE /api/v2/order` (query string, `origClientOrderId`) are the only allowed (method, path) pairs. Only LIMIT is used; `timeInForce=GTC`; `selfTradePreventionMode` is left at the exchange default.
- Two gates before a request: the constructor flag `live_orders_enabled` (taken from `[execution]`, default false in the shipped config) and the endpoint allowlist.
- No retries at all. Timeout, connection failure, 5xx, an answer that does not parse or that differs from the request (symbol, client id, side, type, price, quantity) are unknown outcomes. `-1130`, `-1102`, `1109`, `-1111`, `-1121`, `-1016` with HTTP 400 are `OrderRejectedError`. `-2010` (balance, rules or duplicate client order id) is NOT a rejection because the first attempt may exist; it surfaces as `ExchangeProtocolError`. Cancel `-2013`/`1112` is `OrderNotFoundError` (unknown, not proof).
- The order id returned to the engine is `fullOrderId` (for example `btcidr-limit-6423`), consistent with ADR-008.
Not verified (needs a live key and a tiny real order; no such test was run): that the exchange accepts the signature over the body for POST and over the query string for DELETE exactly as implemented; that `DELETE` takes its parameters in the query string; that `fullOrderId` equals `Order.order_id` returned by `/api/v2/order`; the real behaviour of `-2010` for a duplicate client order id; whether quantity precision rejections (`-1130`) match the pair rules we round with; the per-pair 20/s and 30/s limits are only covered by the generic per-minute limiter. A tiny live check belongs to M7/M8 gating, not to this milestone.

Live check (opt-in, NOT yet run): `tests/integration/test_exchange_indodax_trade_live.py` places one tiny BUY at half the best bid, looks it up by client id, probes a duplicate client order id, and always cancels. It needs `AATE_LIVE_ORDER_TEST=I_UNDERSTAND_THIS_PLACES_A_REAL_ORDER` and is capped by `AATE_LIVE_ORDER_MAX_IDR` (default 50000). Record its result here when run.

## ADR-019 — ML training pipeline and purged split (M4f)
Decision: `aate.ml.training.train_from_samples` joins M4a (dataset), M4b (triple-barrier labels) and M4c (Logistic + Platt) with ONE split mechanism, `chronological_split` (time based, purge by label end time, embargo). Row-based `chrono_split` remains only for the standalone `train_binary_model` and the regime model.
Rules:
- Targets: `p_target_before_stop` (label = target barrier first) and `entry_quality_score` (label = net return after costs > 0). Labels are proxy ATR barriers, not the M6 exit engine.
- Rows with any missing feature are dropped and counted, never imputed; inference uses `row_dict`, which returns None for a missing feature (no ML contribution, rules stay in force).
- `SplitConfig` rejects `embargo_rows < label_horizon_rows` (label leakage). Hash of the trained matrix is stored in the model and report with the schema hash.
- `EvalReport.adoptable` needs a supplied rule score that the model beats on the untouched test segment; necessary, not sufficient (walk-forward and paper gates remain).
Not done: no real data run, no walk-forward, no hyper-parameter search, no wiring into Selector/Risk (M5); regime model still uses row-based split; anomaly model has no out-of-sample evaluation.

## ADR-020 — Strategy registry and validated regime mapping (M5a)
Decision: `aate.strategy.registry` (`StrategyRegistry.lookup(regime)`) returns a strategy only if it is `validated` for that regime; otherwise a coded WAIT/blocked result. Config: optional `[[strategy_registry.strategies]]` (id, version, status, regimes, evidence_ref), every value required (ADR-006).
Reason: the spec allows the Selector to pick only validated strategies; this makes that rule a data structure, not a convention, before M5b adds hysteresis.
Constraints:
- `validated` needs a non-empty `evidence_ref` (operator claim; not verified here) and is bound to the implemented version: a different version, an unknown id, or a missing section selects nothing / is rejected.
- TREND_DOWN, ABNORMAL, UNKNOWN can never be mapped (rejected by config type and again by the registry). TREND_DOWN -> defensive WAIT; ABNORMAL/UNKNOWN -> blocked.
- At most one validated strategy per regime; ranking between strategies is not implemented.
- Shipped config registers Trend-Pullback as `candidate`, so the Selector would WAIT everywhere. Promotion requires a reproducible walk-forward/paper result and its own ADR.
Not done: Selector, hysteresis, cooldown, persistence across restarts (M5b); wiring into `EntryEvaluator` and ML advice (M5c). Registry is not consulted by any trading path yet. The backtest/paper path (M7) must evaluate candidates directly, since validation is what promotes them.

## ADR-021 — Strategy Selector with hysteresis and cooldown (M5b)
Decision: `aate.strategy.selector` (`StrategySelector.select`, pure `decide`) wraps the registry (ADR-020) with persisted per-pair state (`SqliteSelectorStateStore`, its own SQLite file, schema version 1002). Config: optional `[selector]` (state_db_path, min_persistence_candles, min_regime_score, switch_cooldown_candles), all required, requires `[regime]` and `[strategy_registry]`, file distinct from the candle, re-entry and execution files.
Reason: spec requires regime confidence, hysteresis, cooldown and a validated mapping before a strategy change; unconstrained switching is not allowed.
Constraints:
- Asymmetric: LEAVING a strategy (regime change, ABNORMAL/UNKNOWN, TREND_DOWN, no validated mapping) is immediate. ACTIVATING needs all gates: regime `persistence_candles`, heuristic score (not a probability, may be None -> fail), and cooldown since the last deactivation. Every failed gate is reported.
- The cooldown origin is fixed before the gates, so the candle that deactivates a strategy already counts (a direct regime-to-regime switch waits the full cooldown). Found by a test; kept as a regression test.
- A pair with no stored state starts its cooldown at its first evaluation, so a new or deleted state file never makes a strategy selectable sooner.
- Unreadable store, failed write, or `store=None` -> WAIT `state_unavailable`; a selection is returned only after its state was persisted. Older candle -> WAIT `stale_input`, state untouched; the same candle re-evaluated gives the same result.
- `select` must see EVERY regime result so deactivations are recorded. A selection is not a trade signal and never bypasses `EntryEvaluator` or the Risk Engine.
Not done: wiring into `EntryEvaluator` and ML advice (M5c); thresholds are untuned hypotheses; no backtest of switching behaviour; the regime result's `persistence_candles` is trusted as supplied by the caller. Shipped config still has Trend-Pullback as `candidate`, so the Selector waits everywhere.

## ADR-022 — Adaptive entry evaluation: Selector gate and restrictive-only ML (M5c)
Decision: `aate.strategy.adaptive.AdaptiveEntryEvaluator` calls the Selector (ADR-021) and the Trend-Pullback `EntryEvaluator` for EVERY regime result and returns `AdaptiveDecision(selection, decision)`. A setup survives only if (1) the Selector selected a validated, runnable strategy for this pair and candle, (2) the strategy produced it, and (3) advisory ML did not veto or block it. New WaitCodes: `strategy_not_selected`, `ml_veto`, `ml_anomaly_block`.
ML boundary: `strategy` takes an `MlVerdict` that has only `veto`/`block` fields, so ML structurally cannot allow, enlarge or loosen anything. `aate.ml.gate.ml_verdict` translates `Advice` using `anomaly_decision` and `apply_score_advice`; thresholds come from optional `[ml_gate]` (all required, hypotheses). `aate.strategy` does not import `aate.ml` (which pulls numpy/scikit-learn); a test enforces it, so the rule path never depends on the optional `ml` extra.
Constraints:
- No verdict = rule-only. Unavailable/stale/invalid advice = neutral; OOD anomaly input blocks when `block_on_ood`. A verdict for another pair or instant is a caller bug and fails closed (`ml_veto`).
- ML cannot rescue an unselected or rule-rejected entry (tests). Selection must match the pair, candle and a runnable strategy id, else WAIT.
- The strategy is evaluated even when not selected (output discarded) because evaluation records ABNORMAL cooldowns; skipping it would break that recording.
Not done: the anomaly penalty multiplier is not consumed (a `Setup` carries no score and the Risk Engine has no input for it; `anomaly_penalty_start` is reserved); ML regime advice (`combine_regime`) is not wired into the regime fed to the Selector; no orchestrator calls this class yet (M7); nothing here has run on real data. Shipped config still has Trend-Pullback as `candidate`, so the adaptive path waits everywhere.


## ADR-023 — Target engine and exit rules (M6a, M6b)
Decision: `aate.exits` holds two pure parts. `plan_target` (M6a) turns a `Setup`, 15m/1h `FeatureSnapshot`s, `TargetCosts` and the net R:R floor into a `TargetPlan` or coded rejections. `evaluate_exit_rules` (M6b) returns a ratcheted stop and/or a time-exit signal for an `OpenPositionView`. Config: optional `[exits]` (`resistance_buffer_atr`, `volatility_reach_atr`; optional `[exits.trailing]`, `[exits.time_stop]`).
Reason: the spec wants targets from structure, volatility and R, after costs, with trailing/time exits only when validated. A plan is a pre-filter; the Risk Engine still recomputes and decides.
Constraints:
- Candidates: STRUCTURE (nearest resistance above entry among 1h/15m swing highs and the setup's impulse high, minus buffer x 15m ATR), VOLATILITY (entry + k x 1h ATR), R_MULTIPLE (cheapest price meeting the net floor; reference only, never raises the target). Target = the LOWER of structure and volatility. Resistance too close to leave room, a missing swing group or 1h ATR, or net R:R below the floor all reject. The R_MULTIPLE reading ("cost-aware required price", not a fixed multiple) is an interpretation of the plan; change it only with a new ADR.
- Net R:R uses the Risk Engine's formula (taker fee both legs, entry slippage, exit slippage + half spread). A parity test runs both on the same prices. With `tick_size`, entry rounds up and stop/target down, like the Risk Engine.
- Stop = `invalidation_price`, never moved by M6a. Trailing: stop = high-water - trail_atr x ATR, only after `activation_r` of profit, only if strictly above the current stop; missing/zero ATR changes nothing. `OpenPositionView` refuses `current_stop < initial_stop`.
- Both rules are off unless configured. `build_exit_rules(cfg, "live")` returns only `validated` rules (needs `evidence_ref`, an operator claim); `"backtest"` also returns candidates.
Not done: Position Manager wiring and persisting a raised stop (M6d, separate approval; touches the M3 order path), offline comparison harness (M6c). All parameters are hypotheses; nothing here shows profitability. Fees and spread vs a ~2% stop already cost ~1.5% round trip in the unit tests, so many 15m setups may be rejected: measure it in M6c before building on it.

## ADR-024 — Offline exit-variant replay (M6c)
Decision: `aate.exits.replay` / `report` / `compare` replay historical Trend-Pullback setups from stored 15m/1h/4h candles under four variants: `fixed_target` (entry + `fixed_target_r` x risk), `structure` (M6a), `structure_trailing`, `structure_trailing_time` (the last two only if `[exits.trailing]` / `[exits.time_stop]` exist; candidates allowed, backtest mode). CLI: `python -m aate.exits.compare` (read-only on the candle store). Output is a Markdown report: funnel (share of setups passing each target/net R:R gate), net R per variant, a same-setup comparison, and chronological segments.
Conventions (pessimistic, no look-ahead): limit entry at the planned price, valid for the next candle only, filled at that price; stop first if one candle touches both levels; gap below the stop exits at the open; target exits at the target price; trailing is evaluated at the candle close and applies from the next candle (using the ATR at entry); hard `horizon_candles` timeout at the close; trades without enough data are UNRESOLVED and excluded; stop-out = exactly -1R after costs. Costs reuse the Risk Engine model. One position per pair per variant; stop-out cooldowns are not replayed; only the first setup of each pullback is used.
Assumptions that are NOT in candle data and must be given explicitly (no defaults): spread, entry/exit slippage, horizon, fixed-target R, window. The regime detector sees a synthetic order book at the assumed spread, so its spread-based ABNORMAL check is neutralized.
Segments: consecutive time slices by decision time with purging of trades that outlive their slice. `ml.chronological_split` was not reused: it is bound to `LabeledSample`.
Not done: Position Manager wiring (M6d), walk-forward parameter selection, multiple pairs in one run, cooldown replay, any result on real data (sandbox has no exchange access or history). Nothing here validates a variant; promotion to `validated` still needs a reproducible report on real data and its own ADR.

## ADR-025 — Trailing and time exits in the Position Manager (M6d)
Decision: `PositionManager(..., exit_rules=ExitRules | None)` applies the M6b rules to OPEN positions inside `tick`. The caller passes `build_exit_rules(cfg.exits, "live")`, so only `validated` rules (with `evidence_ref`) can run; None or empty means off, which is the default and leaves ADR-017 behaviour unchanged. `tick(..., atr=)` takes the current 15m ATR per pair id.
Changes to the order path (M3d):
- `Position` gains `initial_stop_price`, `opened_at` (first time a fill was seen held; starts the time-stop clock) and `high_water` (highest FRESH best bid seen while OPEN; ticks can miss spikes, which only makes trailing slower). All default to None, so records written before M6d still load (their stop was never moved).
- `stop_price` is the CURRENT stop and may only rise. Enforced twice: `Position` refuses `stop_price < initial_stop_price`, and `_put` raises on any write below the stored stop. A raised stop is written to the position store before anything else, so it survives a restart.
- `tick` order per OPEN position: sync -> `_track` (high water, trailing raise, time-stop check; needs a fresh bid, a known average fill and `opened_at`) -> `_protect` against the possibly raised stop, so a bid already under the new stop exits in the same tick. Raising a stop sends nothing; exits still go through the same limit sell a buffer below the bid (ADR-017), and only the master switch gates them.
- New exit reasons `TRAILING_STOP` and `TIME_STOP`. A trailing stop that still sits below the average entry counts as a stop-out for the re-entry lock; above entry it is reported as an ordinary exit (no stop-out cooldown). Time/target exits are ordinary exits.
- Fail-closed: no ATR, an unusable view (e.g. fill below the initial stop), a stale or missing bid, or no `opened_at` leave the stop unchanged; the original stop and target keep protecting.
Time stop counts 15m candles as elapsed wall time since `opened_at` divided by 15 minutes.
Not done / gaps: `risk_inputs` still counts a position's full entry-time risk after the stop is raised (conservative); a working exit is still not repriced (ADR-017); no orchestrator supplies `atr` or builds the rules yet (M7); nothing here has run against the real exchange, and the rules remain unvalidated hypotheses until a walk-forward report on real data justifies `status = "validated"`.

## ADR-026 — Trading day = WIB; backtest research mode (M7d)
Context: the daily-loss breaker needs a day boundary, and Trend-Pullback is `candidate` so the Selector (correctly) never selects it, which would make every backtest WAIT.
Decision: (1) The trading day is WIB (UTC+7, offset 420, no DST): `aate.accounting.WIB_OFFSET_MINUTES`, default of `BacktestAssumptions.utc_offset_minutes`; paper/live (M7f/M8) use the same value. (2) `BacktestSetup.research_candidates=True` makes `aate.backtest.research_registry` treat candidates as eligible for that backtest run only, with evidence_ref "backtest-research-only: NOT validation evidence". Results carry `research_mode=True` and the flag is part of `config_hash`. Selector, registry and live code are unchanged, so live still selects only `validated` strategies. Promotion to `validated` still needs reproducible walk-forward/paper evidence (M7e/M7f) and its own ADR.

## ADR-027 — Walk-forward gate, paper stack on files, fault-injection harness (M7e-g)
(1) `aate.walkforward`: windows are train -> embargo -> validation -> embargo -> test, `embargo >= label_horizon`, `step >= test`; only TEST windows are scored. `run_walk_forward` compares candidates (ML advisor via `BacktestSetup.ml`, flexible exit via M6c replay `score_replay`) with a baseline under an explicit `GateConfig` (no defaults). Verdict is `use` only if net gain, improved-window share, window count and trade count all pass; otherwise `not_proven` and the baseline stays (fail-closed). (2) `[paper]` config fixes observation days and minimum closed trades BEFORE results; `INSUFFICIENT_TRADES` means no conclusion, never an extended window. (3) `aate.paper.build_stack` is the M7d loop on file SQLite; `SimulatedGateway.export_state/import_state` persist the simulated exchange across daemon restarts. A crash in tests = rebuild the bot over the same files and the same exchange. (4) Breaker PnL comes from fills/books, so editing a balance is a withdrawal, not a loss; breaker tests inject a realized loss into accounting state instead.

## ADR-028 — Controlled live pilot: runner, guard, shadow mode, kill switch, monitoring, criteria (M8a-e)
Context: M8 puts real money behind the M7 loop. Everything must fail closed and stay outside the loop's own logic, because the loop is what could be wrong.
Decision: (1) `aate.live.LiveDaemon` runs the SAME `TradingLoop` (`build_stack`) on the real exchange. Start-up order: key has no withdrawal (and Spot Trading in live mode) -> exchange-time skew -> `positions.recover` -> order reconciliation -> pilot-asset balance check (untracked holdings >= min order, or holdings below a position, are issues) -> fresh 15m candles. ANY issue raises `LiveStartRefused`; `--protect-only` instead starts HALTED so held positions stay protected. Clock-skew bound reuses `exchange.max_quote_age_seconds`. (2) `[pilot]` (no defaults): pair whitelist, allocation cap, max BUY notional, entries/day (<= `risk.entries_hard_cap`), staleness and halt counters, and slippage/fee tolerances ADDED to the paper assumptions. `GuardedGateway` wraps the trade client and refuses (as `OrderRejectedError`, i.e. definitively not sent) any BUY outside the whitelist/limits, while halted, or when exposure cannot be computed; SELLs and cancels are never blocked. Exposure is conservative (full limit notional of working entries, bought amount of finished ones, partial exits ignored). (3) Default mode is SHADOW: the guard sits in front of `ShadowGateway`, which logs the would-be order to `shadow_orders.jsonl` and answers "rejected", so nothing is left UNKNOWN; no trade client is constructed. LIVE needs `execution.live_orders_enabled = true` AND `--arm` equal to `arming_phrase` (hash of the whole config + allocation cap; any config edit disarms). (4) Kill switch: `halt.json` in `state_dir`, read every tick. Missing = not halted; unreadable = halted; first reason wins; only `resume` clears it (a restart does not). Halt = `TradingLoop(entry_gate=...)` blocks all entries, working BUY orders (OPEN/PARTIALLY_FILLED) are cancelled through the Execution Manager, exits and protection are untouched. Auto triggers (`HaltMonitor`): daily-loss breaker on the loop's last risk context, N consecutive unclean reconciliations / API-or-refresh failures / all-pairs-stale ticks, fee rate above `fees.taker_fee_percent + tolerance`, exit shortfall vs stop (stop exits) or target (target exits) above `paper.exit_slippage_bps + tolerance`. Each fill/exit is judged once, so it cannot re-halt after `resume`.
Consequences/limits: entry slippage is not measurable for limit BUYs (they cannot fill above the limit), so only fees and exit shortfall are checked. Counters are in memory and reset on restart. Refusing to start with open positions leaves them unprotected by the bot: use `--protect-only` or close them manually. Nothing here was run against the real exchange (sandbox has no network/API key); Trend-Pullback is still `candidate`, so a live run WAITs until a strategy is `validated` (ADR-020).

Decision (M8d monitoring): (5) `aate.live.ops.OpsMonitor` is observability only: it never sends an order, changes a limit or clears a halt. `heartbeat.json` is rewritten atomically on every run-loop iteration (sleep is capped at `pilot.heartbeat_interval_seconds`) and after every tick (time, mode, halted, last tick, tick count, swallowed ops errors). `python -m aate.live heartbeat` is the external watchdog: exit 0 alive, 4 missing / unreadable / older than `pilot.heartbeat_stale_seconds` / dated in the future; a halted bot that still beats counts as alive. (6) Alerts go to `alerts.jsonl` (always) plus optional extra `AlertSink`s; one failing sink never hides the others. CRITICAL: any halt transition (auto, manual, or one that survived a restart; noticed by the heartbeat within one interval), start refused, start protect-only. WARNING on the rising edge only (no spam) of: candle refresh failure, account failure, unclean reconciliation, every pair stale, ABNORMAL regime; INFO on clear, resume, start and daily report. (7) A daily report per finished WIB day (`reports/daily_<day>.md`) is built from the persistent tick journal, the order ledger/positions, a persisted day summary and the day's alerts, so it survives restarts: an existing report is never rewritten and missed days are back-filled. Its live-vs-paper table flags `DEVIATION` for live fee % of notional and exit shortfall against the SAME limits that auto-halt (taker fee + tolerance, paper exit slippage + tolerance), and compares entries per 100 ticks, blocked-tick share and WAIT share with the paper journal (`<paper.state_dir>/journal.db`; same day if present, else all days, else "not found"). (8) An ops failure is logged, counted and shown in the heartbeat but never stops a tick: protecting open positions outranks reporting. `[pilot]` gains two required values, `heartbeat_interval_seconds` and `heartbeat_stale_seconds` (> interval).
Decision (M8e criteria and documents): (9) `[pilot_criteria]` (`min_days`, `max_days`, `min_closed_trades`, `abort_cumulative_loss_percent` of `pilot.allocation_cap_quote` net of fees, `abort_max_auto_halts`) is declared in config BEFORE the pilot, like `[paper]`. It is covered by the arming hash (editing it disarms live orders), requires `[pilot]`, and live mode refuses to assemble without it (shadow does not need it). Success is operational and never a profitability claim; too few closed trades at `max_days` is INCONCLUSIVE and the window is not extended. (10) Documents: `docs/RUNBOOK_LIVE_PILOT.md` (operation, alert actions, rollback levels R1-R4, resume, evaluation of criteria) and `docs/CHECKLIST_API_KEY.md` (View + Spot Trading only, no withdrawal, IP whitelist if supported, secret handling).
Consequences/limits (M8d-e): no built-in network notifier: the operator wires an `AlertSink`, watches `alerts.jsonl` and runs the watchdog from outside. A heartbeat proves the loop runs, not that data is fresh (stale data has its own alert and halt). The criteria are evaluated by hand from the daily reports; there is no automatic evaluator (auto-halts cover daily loss, costs, reconciliation and API/stale data). Live-vs-paper behaviour rows are informational. The paper journal path is a convention. There is still no automatic "adopt a manual close" procedure: after closing a position by hand on the exchange the next start is expected to be refused (runbook R3). The official Indodax Private REST API doc read on 2026-12-09 lists view / trade / withdraw permissions and does not mention IP whitelisting, so that is a checklist item to verify on the key screen, not a code control. Nothing was run against the real exchange; Trend-Pullback is still `candidate`.

## ADR-029 — M8f: menutup gap operasional pilot
Context: ADR-028 meninggalkan gap: alert hanya ke file, kriteria pilot dievaluasi manual, penutupan manual membuat start berikutnya ditolak tanpa prosedur, dan berhenti saat ada posisi tidak memberi peringatan.
Decision: (1) `aate.live.notify`: `TelegramAlertSink` dan `EmailAlertSink` (STARTTLS sebelum login) sebagai `AlertSink`; secret hanya dari `AATE_NOTIFY_*` (env/.env), didaftarkan ke redactor; error disanitasi (URL Telegram memuat token). `AsyncAlertSink` mengirim di thread latar: tidak pernah memblokir atau melempar, antrean penuh membuang yang terlama, `close` mem-flush. `heartbeat --notify` memanggil channel yang sama secara sinkron saat watchdog gagal. (2) `LiveDaemon.stop_notice` dipanggil saat runner keluar: alert CRITICAL `stopped_with_open_position` bila mode live dan ada posisi tidak CLOSED, selain itu INFO `stopped`; alert `started`/`start_protect_only` kini memuat `mode=`. (3) `aate.live.evaluator` + `evaluate`: menerapkan `[pilot_criteria]` pada file pilot (baca-saja, tanpa jaringan); status RUNNING/ABORT/INCONCLUSIVE/REVIEW_REQUIRED/SUCCESS; hal yang tidak dapat dinilai program dicetak sebagai cek manual dan tidak pernah dianggap lulus. (4) `aate.live.adopt` + `adopt-manual-close`: dry-run default; menolak bila bot hidup, key punya izin withdraw, ada order terbuka di pair pilot, saldo aset >= minimum order, atau tidak ada posisi untuk diadopsi; saat `--confirm`: backup, posisi -> CLOSED dengan `ExitReason.MANUAL` (stop tidak diubah), audit `adoptions.jsonl`, alert, lalu HALT `manual:adopt`. `MANUAL` dikecualikan dari penilaian slippage exit.
Consequences/limits: TIDAK ADA stop order di exchange dan itu tidak dapat diperbaiki dari sisi kode: proteksi hanya hidup selama bot hidup; M8f hanya mempercepat deteksi (watchdog paging, stop notice). Belum dites ke Telegram/SMTP/Indodax riil (sandbox tanpa jaringan; hanya transport/SMTP palsu). PnL penjualan manual tidak masuk ledger dan kunci re-entry tidak mengetahuinya; evaluator memaksa REVIEW_REQUIRED. Evaluator menurunkan awal pilot dari alert `started mode=live` pertama; hitungan trade memakai posisi tertutup ber-entry terisi sejak hari itu. Ringkasan harian dipangkas 60 hari. IP whitelist tetap item verifikasi manual di checklist key (dokumen API resmi tidak menyebutnya), bukan kontrol kode. Trend-Pullback tetap `candidate` (ADR-020): live tetap WAIT sampai ada strategi `validated` lewat backtest/walk-forward/paper yang dapat direproduksi; M8f tidak mengubah status itu.

## ADR-030 — Paper runner on real public data (M7h)
Decision: `aate.paper.assemble_paper` + `python -m aate.paper run|report`. Paper uses public Indodax data only (no API key), a `SimulatedGateway` for fills, and `CandleService.sync_many` (15m/1h/4h) as the daemon's `refresh`.
Reason: M7f left `refresh` a no-op, so paper could not run on real data from the CLI.
Constraints:
- Candidates are evaluated only with explicit `--evaluate-candidates` (ADR-026/027 research path: `research_registry`, never touches the live registry). The flag, the pairs and `started_at` are fixed in `<paper.state_dir>/paper_meta.json`; a restart that changes them is refused.
- A failed sync leaves stored candles; `LiveMarketView` then reports stale data and no entry is made.
- The daemon starts AT the last 15m boundary because `SimClock` cannot go backwards.
- `report` prints status from `[paper]` (window, min trades fixed before results); it is never a profitability claim; research mode is labelled in the report.
Not done: not run against real Indodax (sandbox has no network); no ML advisor wiring in CLI; no automatic promotion to `validated`.

## ADR-031 — Opportunity Scanner: dynamic pair selection (M9a-d)
Decision: a standalone, advisory scanner ranks IDR pairs into a top-K `Watchlist`. It never sends orders and does not touch the trading path in Phase 1 (M9a-d); integration is M9e-f, live is deferred (M9i).
Reason: a fixed pair list cannot adapt; the `Opportunity Scanner` box in ARCHITECTURE.md was unimplemented. Ranking must be transparent, cheap in requests, and consistent with anti-FOMO rules.
Config: `[scanner]` (ADR-006 rules: every value required, unknown keys rejected, all values HYPOTHESES). Requires `[market_data]`, `[universe]`, `[features]`, `[regime]`. Validators: M >= K, retain <= entry threshold, every `*_full` > `*_start`, `max_requests_per_scan` >= estimate (5 + 3M).
`MarketDataSource.get_summaries` already exposes 24h/7d prices (`Summaries`); no new exchange method.
Pipeline (cheapest first): summaries pre-filter (tradable, volume, spread, using `[universe]` thresholds) -> pre-score (24h momentum, relative strength, spread) -> top M -> order-book filter via `UniverseScanner.scan(only=...)` -> 1h/4h candle sync -> full score -> blockers -> entry threshold -> top K.
Score 0-100 = weighted components (momentum 1h/4h/24h, relative strength vs BTC and universe median, trend structure, 1h volume expansion, round-trip cost vs 1h ATR) minus overextension penalties (ATR distance from EMA/VWAP; 24h/7d pump), capped by `overextension_max_penalty`. Every component, penalty and blocker is recorded.
Blockers: cost/ATR >= `max_cost_atr_ratio`; pump-and-dump (1h volume spike AND price jump AND spread >= multiple of universe median, all three); 4h downtrend (spot only); required features missing.
Deviation from the task text: trend structure is computed from the 1h/4h `FeatureSnapshot` (EMA stack, ADX/DI with `[regime].trend_adx_min`), NOT by running `RegimeDetector`, which needs 15m candles and a live order book (more requests). The regime detector and Risk Engine remain the gates at entry time.
Fail-closed: listing/summaries failure, missing BTC reference, or rate-limit abort => `complete=False`, no entries. `Watchlist.allows_new_entries(now, pair)` requires complete + fresh (`watchlist_max_age_seconds`) + pair listed; a future `created_at` counts as stale. A single pair's failure rejects only that pair.
Recording (M9d): `SqliteScanStore` appends every scan (full `Watchlist` JSON + flat score rows) because no historical ticker data exists; needed for out-of-sample validation (M9g). Recording errors are logged and never change the scan result.
Not decided here (later): hysteresis/min-stay/churn/cooldown, open-position pairs always monitored (M9e); dynamic pair set in loop/paper and `--pairs auto` (M9f); replay validation (M9g).
Not validated: weights, thresholds and the whole ranking are untested on real data; no claim that the top-K outperforms anything.

## ADR-032 — Watchlist lifecycle and dynamic pair set (M9e-f)
Decision: the raw scan (ADR-031) passes through `WatchlistManager` (`aate.scanner.lifecycle`) before it reaches trading; `WatchlistFeed` (`aate.scanner.feed`) is the loop's `PairProvider`. Advisory only: no order path is touched; Risk Engine and Execution Manager are unchanged.
Config: optional `[watchlist]` (ADR-006: all values required, unknown keys rejected, ALL HYPOTHESES; requires `[scanner]`): `min_stay_scans`, `max_churn_per_scan`, `cooldown_after_removal_seconds`, `cooldown_after_stop_out_seconds` (>= removal), `dead_volume_fraction`, `dead_spread_multiple` (> 1). The hysteresis band is `[scanner]` entry vs retain threshold.
Lifecycle (complete scans only): (1) dead coin or hard blocker => removed at once, not limited by min stay/churn; (2) member stays while score >= retain; below retain it leaves only after min stay, at most `max_churn_per_scan` per scan, worst first; a member with no score this scan is removed; (3) additions best-first, above entry threshold, not on cooldown, within free slots and churn (unlimited while the list is empty); (4) every removal starts a cooldown, a stop-out (`ExitReason.STOP`, once per position id) a longer one; a shorter cooldown never replaces a longer one. No displacement of healthy members by better candidates (deliberately simple; revisit with M9g data).
Dead coin = pair stopped trading (NOT_TRADABLE / NO_SUMMARY_DATA / absent from summaries), volume below the universe minimum or below `dead_volume_fraction` of its volume at admission, spread above the universe maximum or >= `dead_spread_multiple` x its spread at admission, or the 4h-downtrend blocker (trend lost). All from scan output; no extra requests.
SAFETY (not configurable): a pair with a live position or active/unresolved order is ALWAYS monitored (book, candles, protection) until closed, enforced twice: `WatchlistManager.monitored(held)` and `TradingLoop._plan` (union with held pairs even if a provider omits them or fails). Such a pair gets no NEW entry unless it is a member.
Fail-closed: incomplete scan => membership unchanged, no entries; scan/provider/store exception => no entries, held pairs still monitored; no scan yet or stale watchlist => no entries. Freshness uses the WALL clock: the paper tick time is a 15m boundary earlier than the scan, and `Watchlist.allows_new_entries` treats a future `created_at` as stale.
State: `watchlist.db` (SQLite: members, cooldowns, handled stop-outs, last scan; one transaction per save; unknown schema aborts) so a restart keeps hysteresis and cooldowns. Each scan is also recorded in `scans.db` (ADR-031).
Paper: `--pairs auto` (needs `[scanner]`, `[watchlist]`, `[universe]`, `[features]`, `[regime]`); cannot be combined with explicit pairs. `paper_meta.json` stores `pairs: "auto"` plus the scanner and watchlist config hashes, not the pair list; a restart with a different hash, or fixed pairs vs auto, is refused. Rules are loaded for every tradable IDR pair. `TickRecord` gained `monitored` and `selection_note`.
Not decided/validated: live use (M9i), replay validation (M9g), thresholds. No claim that the lifecycle improves results. Not run against real Indodax.
