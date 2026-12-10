# Project State (ringkas; bukti lengkap di docs/STATE_LOG.md)

Aturan update: ubah baris milestone yang disentuh + "Verifikasi terakhir". Maks 3 baris per sesi.
Jangan menyimpulkan "selesai" dari spesifikasi. Catat commit, perintah tes, hasil, tanggal.

Keputusan terkunci: adaptive selection, flexible target, AI/ML advisory awal. Detail: `docs/DECISIONS.md`.

| Milestone | Status | ADR | Catatan kunci |
|---|---|---|---|
| M0 Foundation | Stage 1-5/6; belum sign-off | 006-009 | Config, logging, domain, adapter publik+private read-only, reconciliation. Tes live Indodax belum dijalankan (ADR-008). |
| M1 Market data | Implemented; tes live lolos (owner); belum sign-off | 010 | SQLite candle store + universe filter fail-closed. Belum terkonfirmasi: cap candle riil, forming candle, grid 4h/1d. |
| M2 Rule-based | M2a fitur, M2b regime, M2c Trend-Pullback implemented; belum sign-off | 011-013 | Ambang batas = hipotesis belum tuning; belum diuji pada data riil; exit masih MOCK; belum ada backtest. |
| M3 Risk/execution | M3a-e implemented di balik `live_orders_enabled` (default off); belum sign-off | 014-018 | Belum dites ke exchange riil (signing POST, DELETE, `-2010`, `fullOrderId`). Tanpa mutation check; edge case tipis. |
| M4 Early AI/ML | M4a-f implemented (dataset -> label -> purged split -> trained model); modul terpisah, belum sign-off | 019 | Hanya data sintetis/random-walk; belum ada data riil, tidak ada klaim edge. `aate.ml` belum dipakai alur trading (integrasi = M5). Regime model masih split berbasis baris. |
| M5 Adaptive framework | M5a registry, M5b selector, M5c adaptive evaluator + ML veto implemented; belum sign-off | 020-022 | Trend-Pullback `candidate` (bukan validated); belum dipanggil orkestrator (M7); ambang = hipotesis; penalti anomali & ML regime belum dipakai. |
| M6 Flexible exits | M6a target, M6b rules, M6c replay offline, M6d trailing/time di PositionManager (off by default, live hanya `validated`) implemented; belum sign-off | 023-025 | Ambang = hipotesis; replay baru diuji dengan data sintetis, belum data riil; belum dipanggil alur trading; trailing/time off by default, live hanya `validated`. |
| M7 Backtest/paper | M7a akuntansi, M7b `SimulatedGateway`, M7c `TradingLoop.step` (`aate.orchestration`), M7d backtest end-to-end (`aate.backtest`), M7e walk-forward (`aate.walkforward`), M7f paper daemon/report (`aate.paper`), M7g fault-injection tests, M7h paper CLI (`python -m aate.paper run|report`, CandleService terhubung), M7i log/console terbaca implemented; belum sign-off | 026-027, 030 | Batas hari = WIB (ADR-026); M7f belum dijalankan dengan data publik riil (sandbox tanpa jaringan; M7h menghubungkan sync ke daemon lewat CLI, belum diuji ke Indodax riil); M7e belum ada data riil; backtest `research_candidates` hanya untuk riset, bukan bukti validasi. Fill model, participation_rate, spread/depth sintetis = hipotesis; belum ada data riil. |
| M8 Live pilot | M8a runner (`aate.live`), M8b `[pilot]`+guard+shadow+arming, M8c halt/auto-halt, M8d monitoring (`aate.live.ops`: heartbeat, alert, laporan harian, live vs paper), M8e dokumen + `[pilot_criteria]`, M8f notifier Telegram/email, `evaluate`, `adopt-manual-close`, stop notice implemented; belum sign-off | 028-029 | Tes hanya dengan fake/sim; belum dijalankan ke Indodax riil. Strategi masih `candidate` -> live tetap WAIT. Default `python -m aate.live run` = shadow. |
| M9 Opportunity Scanner | M9a config+ADR, M9b scoring, M9c `ScannerService`, M9d `SqliteScanStore`, M9e watchlist lifecycle (`aate.scanner.lifecycle`, `[watchlist]`), M9f himpunan pair dinamis di loop + paper (`--pairs auto`, `WatchlistFeed`) implemented; belum sign-off | 031-032 | Loop/paper memakai watchlist hanya lewat `--pairs auto`; live belum (M9i). Bobot/ambang = hipotesis; hanya data sintetis; tidak ada klaim edge. Trend memakai FeatureSnapshot 1h/4h, bukan RegimeDetector (ADR-031). Belum dijalankan ke Indodax riil. |

## Verifikasi terakhir
M6a/M6b: lihat docs/STATE_LOG.md (2026-12-09), di atas commit e924825.
`pytest -m "not integration"`: 1302 passed, 16 deselected; ruff+mypy bersih untuk walkforward/paper/simulation/backtest; 2026-12-09, di atas commit 8fe87aa + patch M7e-g (belum di-commit).
`pytest -m "not integration"`: 1361 passed, 16 deselected; ruff+mypy bersih untuk `aate.live`/`aate.config`; 2026-12-09, M8d-e di atas commit 03fd674 (belum di-commit). Detail: docs/STATE_LOG.md.
Sandbox tidak punya akses jaringan ke indodax.com dan tidak ada API key.
M8f (ADR-029): `pytest -m "not integration"` hijau, ruff/mypy bersih untuk `src`; 2026-12-09 di atas commit e1fb106 (belum di-commit; patch `aate_m8f.patch`). Belum dites ke Telegram/SMTP/Indodax riil.

## Gap terbuka (M8)
Tidak ada stop order di exchange (tidak dapat diperbaiki dari kode); IP whitelist = verifikasi manual; Trend-Pullback `candidate` -> live WAIT; PnL penjualan manual tidak masuk ledger.

## Gap terbuka (M3)
Partial fill di beberapa exit, cancel race, jalur gagal SQLite, transisi ilegal, pembulatan tick kasar,
`ruff format --check` melaporkan 3 file tes lama.

M7h: `pytest -m "not integration"` lulus penuh di sandbox; ruff+mypy bersih untuk `aate.paper`; 2026-12-09. Detail: docs/STATE_LOG.md.

M9a-d: `pytest -m "not integration"` lulus penuh (termasuk 23 tes scanner baru); ruff+mypy bersih untuk seluruh `src`; 2026-12-10, di atas commit 4562a7e (belum di-commit; patch `aate_m9a-d.patch`).

M9e-f: `pytest -m "not integration"` lulus penuh; ruff+mypy bersih untuk `src`; 2026-12-10, di atas commit 6ef9871 (belum di-commit; patch `aate_m9e-f.patch`). Belum dijalankan ke Indodax riil; scanner di-stub pada tes paper.
