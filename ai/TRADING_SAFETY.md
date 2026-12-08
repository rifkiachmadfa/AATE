# Trading Safety and Risk Policy

## Initial risk parameters (hypotheses)
- 0.5% equity risk per trade.
- 1% maximum aggregate open risk.
- Maximum 2 concurrent positions.
- 3 entries/day preferred initial cap; 5 hard cap.
- 2% daily loss circuit breaker.
- Minimum net reward:risk 1:1.5.
All require validation and may be tightened; never loosen automatically based on model confidence.

## Position sizing
Calculate size from equity risk budget, entry-to-stop distance, fees, spread, slippage, precision and minimum order size. Reject if the minimum valid order breaches risk budget. Do not force a trade with a larger size.

## Daily loss
Use start-of-day equity as reference. Include realized and unrealized PnL net of fees. On limit breach, block new entries; continue managing and protecting open positions.

## Execution
- Prefer bounded limit orders where appropriate.
- Estimate slippage and depth before entry.
- Track partial fills and actual fees.
- An API success response is not proof of full fill.
- On timeout, state is unknown: query/reconcile before retrying.
- Prevent duplicate orders.
- Reconcile balances, orders and fills on startup and after disconnect.

## Credentials
Use API permissions View + Spot Trading only. Never enable withdrawal. Keep secrets out of source, frontend, logs and commits. Use least privilege and IP restrictions if supported.

## Fail-closed
Block new entries on stale data, exchange/API uncertainty, model failure where model is required, risk state mismatch, unknown open order state or abnormal market conditions. Do not abandon open-position protection.
