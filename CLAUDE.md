# AATE v1.1 — Entry Point (hemat token)

Prioritas: patch harus terkirim. Kode kecil yang jalan > kode lengkap yang tidak terkirim.

## Baca (urut, berhenti jika sudah cukup)
1. `docs/PROJECT_STATE.md` (ringkas). Jangan menganggap fitur ada hanya karena dispesifikasikan.
2. Satu file `ai/` yang relevan (lihat `ai/INDEX.md`). Spesifikasi produk sudah ada di project knowledge; tidak ada `PROJECT_CONTEXT.md` di repo.
3. ADR hanya yang disebut state/tugas: `awk '/^## ADR-016/{f=1;next} /^## ADR-/{f=0} f' docs/DECISIONS.md`. Jangan `cat` DECISIONS.md atau STATE_LOG.md.

## Aturan keras
- Indodax spot IDR; tanpa leverage, martingale, averaging down. Default `WAIT`.
- AI/ML advisory saja; tidak boleh mengirim order. Selector hanya memilih strategi `validated`.
- Risk Engine = gerbang terakhir, fail-closed. Execution Manager satu-satunya jalur order.
- Fee, minimum order, rate limit dari config/API, bukan hardcode. Target dihitung setelah fee, spread, slippage.
- Tanpa secret di kode/log/repo; izin key hanya View + Spot Trading.
- Jangan klaim profitable tanpa hasil yang dapat direproduksi. Satu milestone per tugas.

## Alur
plan (maks 5 baris) → implement (str_replace, bukan tulis ulang) → test terarah → patch → report (maks 10 baris).

## Anggaran tes
- Tulis tes hanya untuk logika baru: happy path + 1-3 kasus fail-closed.
- Jalankan hanya tes terkait: `pytest tests/unit/<modul> -q -x --tb=short 2>&1 | tail -15`.
- Suite penuh, `ruff`, `mypy`: sekali di akhir (`... | tail -5`), atau serahkan ke CI/lokal.
- Maks 2 siklus perbaikan; jika masih gagal, lapor dan kirim patch.
- Mutation check TIDAK dijalankan kecuali diminta; untuk `risk/` dan `execution/` cukup maks 5 pelanggaran terarah.
- Backtest/integration hanya jika milestone memang tentangnya; data sintetis kecil. Tes `-m integration` tidak dijalankan di sandbox.

## Checkpoint
Buat patch segera setelah inti jalan, sebelum tes tambahan/polesan: `git diff > aate_<milestone>.patch` (file `*.patch` sudah di-gitignore). Jika sisa token menipis: berhenti, kirim patch + sisa pekerjaan.
Update `docs/PROJECT_STATE.md` 2-3 baris; bukti panjang taruh di `docs/STATE_LOG.md` (append, jangan dibaca ulang).

## Output
Pakai `-q`, `| tail`, `--stat`; jangan tampilkan file/log besar.
