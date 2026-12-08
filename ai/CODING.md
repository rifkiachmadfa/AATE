# Coding Standards

- Python with type hints; small modules and explicit interfaces.
- Separate domain logic from exchange/network/database adapters.
- Use Decimal for money, quantities, tick sizes and fee calculations; avoid binary float for order arithmetic.
- All timestamps UTC internally; persist exchange timestamps and local display timezone separately.
- Validate market data (missing candles, duplicates, out-of-order events, zero volume, stale quotes).
- Make order submission idempotent using client-generated identifiers where supported.
- Retry only safe/idempotent operations. An order-submit timeout is an unknown state; reconcile before retry.
- Use structured logs with correlation IDs; redact credentials and sensitive headers.
- Configuration is typed, validated at startup and versioned. Secrets come from environment/secret manager.
- No network calls in pure strategy/risk calculations; inject interfaces for deterministic tests.
