# AATE v1.1 — Formal Strategy and Feature Specification

## 1. Objective
Build an adaptive, cost-aware, AI-assisted autonomous spot trading engine for Indodax IDR pairs. The system seeks positive risk-adjusted expectancy, not a guaranteed daily or per-trade return.

## 2. Operating profile
- Capital: below Rp1,000,000.
- Horizon: 15m–4h intraday.
- Risk profile: moderate.
- Exchange: Indodax, spot only.
- Implementation: Python.
- Target 2–5%: aspirational reference only.

## 3. Decision pipeline
Market Data → Universe Filter → Features → Regime + AI/ML → Strategy Selector → Setup Evaluator → Cost/Exit Planner → Risk Veto → Execution → Position Manager → Journal.

## 4. Adaptive strategy
Regime set: TREND_UP, TREND_DOWN, RANGE, HIGH_VOLATILITY, ABNORMAL, UNKNOWN.
Initial enabled strategy: Trend-Pullback long in TREND_UP.
All other regimes default to WAIT or defensive position management until a dedicated strategy has passed regime-specific validation.
Selector uses confidence, persistence, hysteresis and cooldown to avoid regime/strategy thrashing.

## 5. Flexible target planner
Inputs: structure levels, ATR/volatility, entry price, stop distance, liquidity, spread, estimated slippage, fee schedule and minimum net R:R.
Outputs: stop, target, expected net reward, expected net risk, estimated costs and reason codes.
The planner may reject a trade when the market cannot support an adequate target. Never widen stop after entry.

## 6. Early AI/ML
Initial models may classify regime, score entries and estimate target-before-stop probability. Use chronological validation, triple-barrier labels, calibration, model registry and drift monitoring. Rule-only fallback remains available. Model failure cannot loosen safety rules.

## 7. Core features
- All-IDR-pair scanner with active/liquidity filters.
- Liquidity, spread, depth and slippage analyzer.
- Multi-timeframe feature engine.
- Regime detector and adaptive selector.
- Trend-Pullback setup analyzer.
- Anti-FOMO and re-entry lock.
- Flexible target/exit planner.
- Risk engine and daily circuit breaker.
- Execution state machine and position manager.
- Trade journal, audit trail and monitoring.

## 8. Later/conditional features
Range strategy, breakout-retest strategy, advanced order flow, correlation-aware portfolio limits, adaptive parameter optimization and more complex ML models. Each requires evidence and separate acceptance criteria.

## 9. Excluded from v1.1
Reinforcement learning, unrestricted autonomous agents, leverage, shorting, martingale, averaging down, social sentiment scraping as a primary signal, and deep learning without demonstrated benefit.

## 10. Initial risk hypotheses
0.5% risk/trade; 1% aggregate open risk; max 2 positions; 3 preferred and 5 hard max entries/day; 2% daily loss limit; net R:R >=1.5. These are test values, not optimized facts.

## 11. Release gates
Backtest, walk-forward, paper, small-capital pilot. Every stage includes realistic transaction costs, minimum order rules, partial fills, API faults and recovery tests.
