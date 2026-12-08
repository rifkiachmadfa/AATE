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
