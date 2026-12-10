# State Log (arsip bukti verifikasi, jangan dibaca kecuali perlu audit)

Salinan penuh PROJECT_STATE.md sebelum dipadatkan. Dibaca hanya saat audit/sign-off milestone.
Ringkasan aktif ada di `docs/PROJECT_STATE.md`.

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
| M2 Rule-based baseline | M2a (feature engine), M2b (regime detector) and M2c (Trend-Pullback, anti-FOMO/re-entry lock, WAIT output) implemented; NOT signed off | Patch on top of `e964ca2` (branch `m2a-feature-engine`). `pytest -q`: 962 passed, 15 deselected (integration, opt-in); `ruff check .` clean; `mypy src` clean (43 files); 2026-12-08. Added 325 tests (296 features, 29 config). Mutation check: 19 deliberate breaks (forming candle treated as closed, as_of filter removed, pivot without right-side confirmation, confirmation time = formation time, stale-history check, history window, candle validation, EMA/volume/VWAP/percentile/ADX/ATR/OBV/distance maths, missing timeframe allowed, snapshot accepting a future candle, config not checking lookback fit) each made at least one test fail; the first run left one survivor (snapshot invariant `last_close_time <= as_of` was masked by the pivot invariant), fixed by a stricter test. RSI(14) checked against the published Wilder/StockCharts example (70.53, 66.32); ADX against a hand-computed period-2 case. No network or live test is involved (pure functions); behaviour on real Indodax candles (grid alignment, history holes) has NOT been exercised. See ADR-011. **M2b** (patch on top of `62cba5e`, branch `m2b-regime-detector`): `pytest -q`: 1029 passed, 15 deselected (integration, opt-in); `ruff check .` clean; `mypy src` clean (46 files); 2026-12-08. Added 67 tests (50 regime, 17 config). Mutation check: 23 deliberate breaks (jump measured against the diluted ATR, volume/jump/spread boundaries, UNKNOWN checked before ABNORMAL, persistence continuing across skipped candles / same candle / label change, origin label not carried, forming candle not filtered, 4h ignored, ADX gray zone treated as trend, stale/future/other-pair order book accepted, volatility conditions unused, feature-input error propagating, stale or non-contiguous 15m candle accepted, score allowed on ABNORMAL) each made at least one test fail. No network or live test is involved; the thresholds are untuned hypotheses and behaviour on real Indodax data has NOT been exercised. See ADR-012. **M2c** (patch on top of `3a20e03`, branch `m2c-trend-pullback`): `pytest -q`: 1111 passed, 15 deselected (integration, opt-in); `ruff check .` clean; `mypy src` clean (51 files); 2026-12-08. Added 82 tests (60 strategy, 22 config), including one offline chain from the real regime detector to a consumed setup. Mutation check from a green baseline: 40 deliberate breaks of entry gates, re-entry lock, cooldowns, state store and config checks each made at least one test fail (earlier runs left 3 survivors, fixed by stronger tests). Exit data is MOCK only; nothing calls the evaluator yet; no backtest or live data. See ADR-013. |
| M3 Risk/execution | M3a-M3e implemented behind the `live_orders_enabled` switch (default off); NOT signed off; NOT run against the real exchange | Patch on top of `953d1a6` (branch `m3c-m3e-execution`). `pytest -q`: 1155 passed, 15 deselected (integration, opt-in); `ruff check .` clean; `mypy src` clean (63 files); 2026-12-08. Added 18 tests on purpose (6 trade client, 8 Execution Manager, 4 Position Manager), all against fakes or respx mocks. NO mutation check was run and edge cases are thin (partial fills across several exits, cancel races, SQLite failure paths, every illegal transition, rounding on coarse ticks). `ruff format --check` still reports 3 test files from earlier milestones. M3c: Execution Manager (pre-submit checks, `consume_setup` before send, persisted order state, UNKNOWN on any ambiguity, resolver-based refresh, timeout cancel), see ADR-016. M3d: Position Manager (stop/target enforced by this process because Indodax has no stop orders, base-fee-aware sellable quantity, record_exit to the re-entry lock, restart recovery, risk inputs), see ADR-017. M3e: `IndodaxTradeClient` for POST/DELETE `/api/v2/order` written from the official docs, see ADR-018. NOT verified: any real request. The sandbox cannot reach api.indodax.com, so signing of POST bodies, DELETE parameter placement, `-2010` behaviour and `fullOrderId` equality are unconfirmed. Not done: trailing/time exits and the exit target source (M6), start-of-day equity and PnL tracking, scheduler/orchestration (M7), live pilot (M8). |
| M4 Early AI/ML | Not verified | |
| M5 Adaptive framework | Not verified | |
| M6 Flexible exits | Not verified | |
| M7 Backtest/paper | Not verified | |
| M8 Live pilot | Not started | |

Do not infer implementation from specification. Record commit, test command, result and date when updating.

## 2026-12-09 M4a/M4b
src/aate/ml/{models,dataset,labels}.py; tests/unit/ml (12 tes). `pytest tests/unit/ml -q`: 12 passed; ruff+mypy src/aate/ml bersih. Data sintetis saja; belum ada dependensi ML.

## 2026-12-09 M4 review + fix
Base 379f940 (berisi juga M4c-e: baseline.py, contracts.py, profile.py, regime_model.py). Fix: label stop pada gap-down terisi di open; `EvalReport.adoptable` wajib `beats_rule is True`. 2 tes baru gagal sebelum fix, lolos sesudahnya. `pytest`: 1176 passed, 16 deselected. Data sintetis saja.

## 2026-12-09 M4 review #2
Base 351bd93. Fix: `SplitConfig` menolak `embargo_rows < label_horizon_rows` (kebocoran label train->calib); `baseline.dataset_hash` -> `matrix_hash` (nama bentrok dengan `ml.dataset.dataset_hash`). +1 tes. `pytest` penuh hijau, ruff+mypy bersih.
- 2026-12-09 M5a: registry + config [[strategy_registry.strategies]]; tes: tests/unit/strategy/test_strategy_registry.py + tests/unit/config lolos (sandbox).
- 2026-12-09 M5b: selector + selector_state + [selector] config; tes: tests/unit/strategy + tests/unit/config lolos; 1 bug cooldown-origin ditemukan tes dan diperbaiki (sandbox).
- 2026-12-09 M5c: adaptive evaluator + ml gate + [ml_gate]; tes: tests/unit/strategy, tests/unit/ml/test_ml_gate.py, tests/unit/config lolos (sandbox).

## 2026-12-09 M6a/M6b (di atas e924825)
Tambah aate.exits (target, rules), ExitConfig, [exits] di toml, ADR-023. Tes: tests/unit/exits + config.

## 2026-12-09 M6c (di atas 2d7b649 = M6a/b)
Tambah exits.replay/report/compare (CLI), ADR-024. Smoke CLI pada SQLite sintetis 23 hari: jalan ~19s, 1 sinyal, 0 trade.

## 2026-12-09 M6d (di atas m6c-wip)
PositionManager: exit_rules, high_water/opened_at/initial_stop_price, stop hanya naik, TRAILING_STOP/TIME_STOP. ADR-025. Tes: tests/unit/execution/test_execution_trailing.py.

## 2026-12-09 M7a+M7b
Added aate.accounting (tracker, SQLite store, RiskContext builder) and aate.simulation (SimulatedGateway, faults). Tests: tests/unit/accounting, tests/unit/simulation; ruff+mypy clean.

## 2026-12-09 — M7c/M7d
- Baru: `src/aate/orchestration` (TradingLoop.step, jurnal per tick), `src/aate/backtest` (StoreMarketView, run_backtest, metrik + hash config/data/hasil).
- Tes: `pytest tests/unit/orchestration tests/unit/backtest` = 8 passed; suite penuh 1284 passed, 16 deselected.
- Catatan: `ruff check .` 1 temuan I001 lama di tests/unit/simulation/test_simulated_gateway.py (M7b); `mypy src` penuh gagal di stub numpy (versi Python), bukan di kode proyek.

## 2026-12-09 — M7e/M7f/M7g
- Baru: `aate.walkforward` (windows, compare/gate), `aate.paper` (stack file-backed, daemon, SqliteJournal, LiveMarketView, report), `SimulatedGateway.export_state/import_state`, `BacktestSetup.ml`, `[paper]` config.
- Tes: tests/unit/walkforward (4), tests/unit/paper (8 daemon+report, 6 fault injection); suite penuh 1302 passed, 16 deselected. Bukan bukti profit; semua data sintetis.
- Terbuka: daemon belum punya CLI yang menyambungkan CandleService+API publik (tanpa jaringan di sandbox); runner ML/flexible untuk walk-forward belum dirangkai pada data riil; mutation check tidak dijalankan.

## 2026-12-09 — M8a/M8b/M8c
- Baru: `aate.live` (guard: HaltController/GuardedGateway/ShadowGateway/arming_phrase; monitor: HaltMonitor; daemon: LiveDaemon + LiveStartRefused; runner: assemble_live; cli: run/halt/resume/status/show-arming), `[pilot]` config, `TradingLoop(entry_gate=, last_context)`, `build_stack(live_orders_enabled=, entry_gate=)`, ADR-028.
- Tes: tests/unit/live (34); `pytest` penuh 1336 passed, 16 deselected; ruff + mypy bersih untuk live/paper/orchestration/config. 5 pelanggaran terarah (halt/whitelist/cap diabaikan, halt membatalkan exit, start tidak pernah menolak) semuanya ditangkap tes.
- Terbuka: tidak diuji ke Indodax riil (tanpa jaringan/API key); CLI `_run` hanya diuji lewat `check_arming`/assemble dengan fake; counter halt in-memory; slippage entry tidak terukur (limit BUY); M8d (monitoring/laporan) dan M8e (runbook, checklist key) belum dikerjakan.

## 2026-12-09 M8d-e
Baru: `aate.live.ops` (OpsMonitor, heartbeat + `check_heartbeat`, `FileAlertSink`/`AlertSink`, `build_daily_report`), CLI `heartbeat`, `[pilot]` + `heartbeat_interval_seconds`/`heartbeat_stale_seconds`, `[pilot_criteria]` (arming hash, wajib untuk live), `docs/RUNBOOK_LIVE_PILOT.md`, `docs/CHECKLIST_API_KEY.md`, ADR-028 diperluas. Tes: `tests/unit/live/test_live_ops.py` (25 tes: heartbeat fail-closed, alert tepi-naik, sink rusak, laporan restart-safe, DEVIATION fee/slippage, wiring daemon, kriteria). Hasil: `pytest -m "not integration"`: 1361 passed, 16 deselected; `ruff check`+`ruff format --check`+`mypy` bersih untuk src/aate/live, src/aate/config, tests/unit/live. Sandbox tanpa jaringan ke Indodax dan tanpa API key; tidak ada mutation check. Cek dokumentasi Indodax: izin view/trade/withdraw; IP whitelist tidak disebut di dokumen resmi (dibaca lewat mirror GitHub btcid).

## 2026-12-09 — M8f (ADR-029)
Tambah: `aate.live.notify`, `evaluator`, `adopt`; CLI `evaluate`, `adopt-manual-close`, `heartbeat --notify`; `LiveDaemon.stop_notice`; `ExitReason.MANUAL`.
Tes baru: tests/unit/live/test_live_{notify,evaluator,adopt,m8f_wiring}.py (fake transport/SMTP/simulated exchange). Full suite non-integration hijau; ruff check bersih; mypy src bersih; `ruff format --check` masih melaporkan 3 file lama (pra-ada).
Tidak dijalankan: Telegram/SMTP/Indodax riil, mutation check.

## 2026-12-09 M7h
Baru: `aate.paper.runner` (`assemble_paper`, `floor_15m`), `aate.paper.cli` + `__main__` (`run`, `report`), script `aate-paper`; CandleService terhubung sebagai `refresh` PaperDaemon. Tes: tests/unit/paper/test_paper_runner.py (9, fake data). ruff+mypy bersih untuk `aate.paper`. Terbuka: belum dijalankan ke Indodax riil; meta/pairs terkunci per run.

## 2026-12-09 M7i
Baru: log konsol terbaca (`ConsoleFormatter`, `configure_logging(pretty=True)`: jam WIB, nama logger pendek, field kosong dibuang, daftar `rejected` diringkas, redaksi tetap), `aate.paper.console` (banner, blok per tick, hitung mundur interaktif di terminal), hook `on_record` di `assemble_paper`. CLI `aate.paper run`: `--log-format pretty|json|config`, `--log-level`, `--no-color`. Tes: test_paper_console.py (9) + 1 di test_paper_runner. Hanya tampilan; tidak mengubah keputusan trading. Terbuka: belum dilihat di terminal riil Windows.

## 2026-12-10 — M9e/M9f (ADR-032)
Baru: `[watchlist]` config, `aate.scanner.lifecycle` (+`lifecycle_store`, `feed`), `PairSelection`/`PairProvider` + `TradingLoop(pair_provider=)`, `PaperDaemon(pairs_fn=)`, `assemble_paper(auto_pairs=)`, CLI `--pairs auto`, `TickRecord.monitored/selection_note`.
Tes: tests/unit/scanner/test_watchlist_{lifecycle,feed}.py, tests/unit/paper/test_paper_auto_pairs.py. Suite non-integration hijau. Pelanggaran terarah (held pair tidak ikut monitored) ditangkap 5 tes. Terbuka: tanpa data riil; live (M9i) dan replay (M9g) belum; tanpa displacement member sehat oleh kandidat lebih baik.
