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
