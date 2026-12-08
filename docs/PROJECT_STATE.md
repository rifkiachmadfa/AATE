# Project State

Status: **Specification revised to AATE v1.1; implementation status not verified in this document.**

Locked decisions:
- Adaptive strategy selection.
- Flexible profit target.
- AI/ML integrated early as advisory layer.

Implementation tracking (update only with evidence):
| Milestone | Status | Evidence |
|---|---|---|
| M0 Foundation | In progress (stages 1-5 of 6: config, logging, domain, public Indodax adapter, read-only private adapter, reconciliation) | Baseline at commit `b7da17b` (334 tests). Stages 4-5 (committed in `737c63b`): `pytest -q`: 536 passed, 11 deselected (integration, opt-in); `ruff check .` clean; `mypy src` clean (33 files); 2026-12-08. Mutation check: 6 deliberate breaks of safety properties (read-only allowlist, withdraw-permission gate, UNKNOWN verdict, 429 no-retry, unknown-status mapping, not-found handling) each made at least one test fail. Live Indodax tests (`pytest -m integration`, public and private) were NOT run: the sandbox has no network access to indodax.com and no API key; items needing live confirmation are listed in ADR-008. Not done: stage 6 (milestone review/sign-off); wiring reconciliation into Risk/Execution (M3); order submission (M3). |
| M1 Market data | Implemented; offline and live checks passed; NOT yet signed off (review pending) | Patch on top of `737c63b` (branch `m1-market-data-universe`). `pytest -q`: 637 passed, 15 deselected (integration, opt-in); `ruff check .` clean; `mypy src` clean (39 files); 2026-12-08. Added 101 tests (81 marketdata, 20 config). Mutation check: 22 deliberate breaks (store closed-only and immutability, exchange-time skew check, no-look-ahead read, contiguity and staleness checks, rate-limit abort, universe depth/slippage/min-order/tradable/staleness/volume-boundary filters, both-sided slippage, fee and sign errors in liquidity maths) each made at least one test fail; the first run left one survivor (exit-side slippage was untested), fixed by adding a test. Live Indodax tests (`pytest -m integration tests/integration/test_marketdata_live.py -v`) were run by the project owner (Windows, Python 3.14.7, real config): 4 passed in 1.69s (BTC/IDR candle sync into a temporary SQLite file for 15m, 1h and 4h with 50 contiguous closed candles, no gaps and a no-op re-sync; universe scan over all IDR pairs). They do NOT confirm: the real per-request candle cap, whether the forming candle is returned, 4h/1d grid alignment, other pairs' candle history, or how many pairs the default thresholds make eligible (the scan test passes with an empty universe; the eligible list was not captured). See ADR-010. Not done: wiring sync/scan into a scheduler (M2/M7), persistence of universe snapshots, milestone review/sign-off. |
| M2 Rule-based baseline | M2a (feature engine) implemented; NOT signed off. M2b (regime detector) and the rest (Trend-Pullback, anti-FOMO/re-entry lock, WAIT output) not started | Patch on top of `e964ca2` (branch `m2a-feature-engine`). `pytest -q`: 962 passed, 15 deselected (integration, opt-in); `ruff check .` clean; `mypy src` clean (43 files); 2026-12-08. Added 325 tests (296 features, 29 config). Mutation check: 19 deliberate breaks (forming candle treated as closed, as_of filter removed, pivot without right-side confirmation, confirmation time = formation time, stale-history check, history window, candle validation, EMA/volume/VWAP/percentile/ADX/ATR/OBV/distance maths, missing timeframe allowed, snapshot accepting a future candle, config not checking lookback fit) each made at least one test fail; the first run left one survivor (snapshot invariant `last_close_time <= as_of` was masked by the pivot invariant), fixed by a stricter test. RSI(14) checked against the published Wilder/StockCharts example (70.53, 66.32); ADX against a hand-computed period-2 case. No network or live test is involved (pure functions); behaviour on real Indodax candles (grid alignment, history holes) has NOT been exercised. See ADR-011. |
| M3 Risk/execution | Not verified | |
| M4 Early AI/ML | Not verified | |
| M5 Adaptive framework | Not verified | |
| M6 Flexible exits | Not verified | |
| M7 Backtest/paper | Not verified | |
| M8 Live pilot | Not started | |

Do not infer implementation from specification. Record commit, test command, result and date when updating.
