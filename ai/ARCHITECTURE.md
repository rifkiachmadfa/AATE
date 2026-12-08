# Architecture — Adaptive AATE

## Data flow
Exchange Adapter → Market Data Engine → Feature Store → Regime Detector + AI/ML → Opportunity Scanner → Strategy Selector → Strategy Evaluator → Risk Engine → Execution Manager → Position Manager → Journal/Monitoring.

## Core modules
1. Exchange Adapter: public market data, private balances/orders/fills, API health.
2. Data Engine: candles, trades, order book snapshots, validation and resampling.
3. Universe Scanner: active IDR pairs filtered by liquidity, spread, depth and estimated slippage.
4. Feature Engine: EMA, ATR, ADX, RSI, VWAP, volume/OBV, structure and volatility features.
5. Regime Detector: regime label, confidence, transition state and anomaly flags.
6. AI/ML Service: model inference, calibration metadata, model health and fallback.
7. Strategy Registry: versioned strategies and validated regime eligibility.
8. Strategy Selector: chooses one eligible strategy or WAIT; applies hysteresis/cooldown.
9. Strategy Evaluator: emits setup, entry, invalidation, stop and target candidates.
10. Risk Engine: sizing, exposure, loss limits, cost-aware RR and veto.
11. Execution Manager: order placement, fill tracking, partial fills, cancellation and reconciliation.
12. Position Manager: open-position lifecycle, stops, exits and restart recovery.
13. Journal/Monitoring: decision trace, model version, orders, fills, fees and PnL.

## Authority boundaries
- Model/strategy modules produce recommendations, never orders.
- Risk Engine authorizes or rejects a proposed trade.
- Execution Manager submits only authorized orders.
- Position Manager owns existing position protection; a new BUY signal cannot override it.
- On service failure, stale data or unknown state: fail closed for new entries; continue protection/reconciliation of open positions.

## Adaptive selector controls
Use confidence threshold, minimum regime persistence, hysteresis, strategy cooldown and validated mapping. Prevent rapid strategy oscillation. Log regime and selection rationale for every decision.
