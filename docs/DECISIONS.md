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
