# Strategy Specification — v1.1

## Adaptive approach
AATE selects among strategy modules based on market regime. Adaptive selection is constrained to strategies that have passed regime-specific validation. The initial release uses one active strategy and safe WAIT behavior elsewhere; this avoids pretending multiple strategies are ready before evidence exists.

## Regime map (initial)
| Regime | Initial action |
|---|---|
| TREND_UP | Trend-Pullback long |
| TREND_DOWN | WAIT; protect existing spot positions |
| RANGE | WAIT until Range strategy is validated |
| HIGH_VOLATILITY | WAIT or reduced risk only if separately validated |
| ABNORMAL | Block new entries |
| UNKNOWN | Block new entries |

## Baseline: Trend-Pullback
- 4h: broad market context and regime.
- 1h: trend/market structure confirmation.
- 15m: pullback, reclaim/confirmation and entry timing.
- Long-only spot.
- Entry requires valid liquidity, non-stale data, acceptable spread/slippage, trend alignment, pullback completion and candle-close confirmation.
- Reject extended prices relative to EMA/VWAP measured in ATR units.
- Entry invalidation and stop are defined before order submission.

## Candidate strategies (not enabled until validated)
- Range mean-reversion: only for stable range regime; requires robust range boundaries and volatility filters.
- Breakout-retest: only after volume/close confirmation and false-breakout filtering.
- No short strategy in spot-only v1.1.

## Anti-FOMO
- No market buy solely because price accelerates.
- Require a new setup after exit; stale signal IDs expire.
- Cooldown after stop-out, sharp pump/reversal or anomaly.
- Momentum exhaustion, extension and abnormal volume/spread penalize or block entries.
- A rising price is not itself an entry signal.

## Flexible profit and exit
1. Estimate all-in costs: current exchange fee configuration, spread, expected slippage and applicable taxes/charges.
2. Determine stop from structure plus ATR buffer.
3. Determine target from nearby structure/resistance, volatility and acceptable R multiple.
4. Require net expected reward:risk >= 1.5 initially (test parameter).
5. Target may be below or above 2–5%; reject if expected net reward is insufficient.
6. Exit via stop, target, trailing rule or time stop only when that rule is specified and validated.
7. Never widen stop; no averaging down.

## Order flow and manipulation-like behavior
Monitor executed trades, order-book depth changes, cancellation/appearance rates, spread widening and price/volume divergence. Public order-book data cannot prove spoofing or identify actors. Treat anomalies as uncertainty/risk, not as a standalone buy signal.
