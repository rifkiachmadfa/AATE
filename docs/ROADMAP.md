# AATE v1.1 Roadmap

## M0 — Foundation and exchange safety
Configuration, logging, domain models, secure secret handling, Indodax public data adapter, private read-only reconciliation.

## M1 — Market data and universe
IDR pair discovery, candle builder, data validation, liquidity/spread/depth/slippage filters.

## M2 — Rule-based baseline
Feature engine, regime detector, Trend-Pullback strategy, anti-FOMO, WAIT behavior.

## M3 — Risk and execution
Cost-aware sizing, circuit breakers, order state machine, partial fill and timeout reconciliation, position manager.

## M4 — Early AI/ML support
Dataset pipeline, chronological labels/splits, regime model and opportunity score; compare to rule-only baseline. ML stays advisory.

## M5 — Adaptive strategy framework
Strategy registry, validated regime mappings, hysteresis/cooldown. Enable additional strategy only after independent validation.

## M6 — Flexible exit engine
Structure/ATR target candidates, net R multiple, trailing/time exit experiments and walk-forward comparison.

## M7 — Backtest and paper trading
End-to-end simulation, live-data paper mode, dashboards/journal, failure injection and restart recovery.

## M8 — Controlled live pilot
Only after sign-off. Small allocation, strict limits, manual monitoring and rollback plan.

Milestones are sequential unless dependencies are explicitly documented. Do not mark future milestones complete based on design documents.
