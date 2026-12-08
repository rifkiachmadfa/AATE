# Project State

Status: **Specification revised to AATE v1.1; implementation status not verified in this document.**

Locked decisions:
- Adaptive strategy selection.
- Flexible profit target.
- AI/ML integrated early as advisory layer.

Implementation tracking (update only with evidence):
| Milestone | Status | Evidence |
|---|---|---|
| M0 Foundation | In progress (stages 1-3 of 6: config, logging, domain, public Indodax adapter) | Baseline at commit `8c4ede5` (151 tests). Stage 3 (uncommitted patch on top of `8c4ede5`): `pytest -q`: 334 passed, 6 deselected (integration, opt-in); `ruff check .` clean; `mypy src` clean (27 files); 2026-12-08. Live Indodax tests (`pytest -m integration`) were NOT run: the sandbox has no network access to indodax.com. Stages 4-6 (read-only private adapter, reconciliation, review) not started. |
| M1 Market data | Not verified | |
| M2 Rule-based baseline | Not verified | |
| M3 Risk/execution | Not verified | |
| M4 Early AI/ML | Not verified | |
| M5 Adaptive framework | Not verified | |
| M6 Flexible exits | Not verified | |
| M7 Backtest/paper | Not verified | |
| M8 Live pilot | Not started | |

Do not infer implementation from specification. Record commit, test command, result and date when updating.
