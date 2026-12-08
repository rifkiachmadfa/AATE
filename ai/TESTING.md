# Validation and Testing

## Test ladder
1. Unit tests: indicators, regime logic, strategy rules, sizing, fee math, state machines.
2. Integration tests: exchange adapter, order lifecycle, partial fills, timeout reconciliation.
3. Backtest: realistic fees, spread, slippage, minimum order, liquidity and delisted/inactive pairs.
4. Walk-forward: chronological train/validation/test; no look-ahead or leakage.
5. Paper trading: live market data, simulated fills and full journal.
6. Small-capital live pilot: only after all gates pass and with strict limits.

## Required metrics
Net PnL after all costs, expectancy, profit factor, max drawdown, average win/loss, exposure, turnover, trade count, missed/late entries, false breakouts, stop noise, slippage, fee drag and regime-wise performance.

## Acceptance gates
- Adaptive selector does not oscillate excessively.
- Each enabled strategy has sufficient out-of-sample evidence for its assigned regime.
- Flexible targets improve or preserve net expectancy versus fixed-target baseline.
- ML adds measurable value over rule-only baseline after costs; otherwise disable its influence.
- Risk limits and circuit breakers pass fault-injection tests.
- Restart recovery and ambiguous-order reconciliation pass.
- Paper trading is stable over a predeclared observation window and trade count.

No universal win-rate target is sufficient by itself. Require positive expectancy, acceptable drawdown and robustness across regimes.
