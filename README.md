# AATE v1.1 — Adaptive Autonomous Trading Engine

Dokumentasi revisi resmi berdasarkan keputusan:
- Strategy: **Adaptive**
- Profit target: **Flexible**
- AI/ML: **Early**

AATE ditujukan untuk trading spot Indodax pada pasangan IDR, modal awal di bawah Rp1 juta, gaya intraday 15 menit–4 jam, dan profil risiko moderat. Tujuan 2–5% per transaksi bersifat aspiratif, bukan jaminan atau target wajib.

## Prinsip utama
1. Default keputusan adalah `WAIT`.
2. AI/ML memberi skor/probabilitas dan konteks; bukan otoritas eksekusi.
3. Strategy Selector memilih strategi yang telah lolos validasi untuk regime saat ini.
4. Flexible exits dihitung dari struktur pasar, volatilitas, biaya, dan risk/reward.
5. Risk Engine memiliki hak veto mutlak.
6. Paper trading dan validasi out-of-sample wajib sebelum live.

## Struktur
- `PROJECT_INSTRUCTIONS.md`: instruksi ringkas untuk coding assistant.
- `PROJECT_CONTEXT.md`: sumber kebenaran spesifikasi.
- `CLAUDE.md`: entry point untuk Claude.
- `ai/`: aturan kerja, arsitektur, strategi, AI/ML, keselamatan, testing, review.
- `docs/`: roadmap, status, keputusan, dan spesifikasi v1.1.
- `prompts/`: prompt untuk tugas implementasi dan review.

Mulai dengan membaca `PROJECT_INSTRUCTIONS.md`, `PROJECT_CONTEXT.md`, lalu hanya file `ai/` yang relevan dengan tugas.
