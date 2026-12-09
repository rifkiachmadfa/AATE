# Runbook — pilot live terkontrol (M8e)

Status: dokumen operasional untuk ADR-028. **Belum diuji terhadap Indodax riil** (sandbox tanpa
jaringan dan tanpa API key). Semua ambang adalah hipotesis. Strategi Trend-Pullback masih
`candidate` (ADR-020): sampai ada strategi `validated`, mode live akan WAIT dan tidak membuka posisi.

## 0. Fakta yang menentukan prosedur
1. **Tidak ada stop order di exchange.** Stop dan target dijalankan bot dan hanya bekerja saat
   proses hidup dan order book segar (`execution/positions.py`). Menghentikan bot saat ada posisi
   terbuka berarti posisi itu **tidak terlindungi**.
2. **Halt** (`halt.json`): memblokir entry, membatalkan BUY yang masih OPEN/PARTIALLY_FILLED, dan
   **tidak** menyentuh exit/proteksi. Restart tidak menghapus halt; hanya `resume`.
3. **Shadow tidak mengirim order apa pun, termasuk SELL.** Jangan menjalankan shadow ketika ada
   posisi riil: bot tidak akan menutupnya.
4. Guard tidak pernah memblokir SELL atau cancel. Guard membatasi BUY (whitelist, notional,
   alokasi, entri/hari, saat halt).
5. Perubahan config apa pun mengubah frasa arming; live perlu `--arm` dari `show-arming` terbaru.

## 1. Berkas dan perintah
`state_dir` (`[pilot].state_dir`): `halt.json`, `heartbeat.json`, `alerts.jsonl`,
`reports/daily_<tanggal WIB>.md`, `day_summaries.json`, `shadow_orders.jsonl`, `journal.db`, SQLite state.

| Perintah (`python -m aate.live <cmd> --config PATH`) | Fungsi |
|---|---|
| `show-arming` | cetak frasa arming (terikat ke seluruh config) |
| `run` | shadow; `--live --arm "<frasa>"` untuk live; `--protect-only` agar mulai HALTED jika preflight gagal |
| `status` | status halt + heartbeat |
| `halt --reason "..."` | kill switch manual (juga saat bot mati) |
| `resume` | satu-satunya cara menghapus halt |
| `heartbeat [--notify]` | watchdog: exit 0 hidup, **4** hilang/tidak terbaca/basi/bertanggal masa depan; `--notify` juga mengirim alert CRITICAL ke Telegram/email |
| `evaluate [--start-day YYYY-MM-DD]` | evaluator kriteria pilot (baca-saja): exit 0 SUCCESS, 5 RUNNING, 6 REVIEW_REQUIRED, 7 INCONCLUSIVE, 8 ABORT |
| `adopt-manual-close --reason "..." [--confirm]` | adopsi penutupan manual (dry-run tanpa `--confirm`; bot harus mati; lihat R3) |

Exit code `run`: 3 = start ditolak (alasan di stderr), 2 = error config/argumen.
Pasang `heartbeat --notify` di cron/systemd timer pihak luar (batas basi = `heartbeat_stale_seconds`).

**Notifikasi jaringan (M8f).** Isi lewat environment/`.env` (bukan config): `AATE_NOTIFY_TELEGRAM_BOT_TOKEN` +
`AATE_NOTIFY_TELEGRAM_CHAT_ID`, dan/atau `AATE_NOTIFY_SMTP_HOST`, `_SMTP_PORT` (587, STARTTLS),
`_SMTP_USER`, `_SMTP_PASSWORD`, `_MAIL_FROM`, `_MAIL_TO`; `AATE_NOTIFY_MIN_SEVERITY` (default `warning`).
Channel setengah terisi = start/`heartbeat --notify` error. Pengiriman berjalan di thread latar dan
tidak pernah menunda tick; kegagalan kirim hanya tercatat (`ops_errors`/log), `alerts.jsonl` tetap
sumber kebenaran. Uji sekali sebelum pilot: `AATE_NOTIFY_*` terisi, jalankan `heartbeat --notify`
dengan bot mati dan pastikan pesan tiba.

## 2. Gate sebelum pilot (semua harus terpenuhi dan dicatat)
- [ ] Sign-off pemilik untuk M0-M7; paper `COMPLETE` (jendela dan jumlah trade dari `[paper]`);
      walk-forward `use`; minimal satu strategi `validated` untuk regime yang akan diperdagangkan.
- [ ] `[pilot]` dan `[pilot_criteria]` terisi **sebelum** pilot (bagian 7). Live menolak start tanpa
      `[pilot_criteria]`.
- [ ] Checklist API key lengkap (`docs/CHECKLIST_API_KEY.md`).
- [ ] Shadow dijalankan beberapa hari penuh: tidak ada alert critical yang tidak dipahami, laporan
      harian terbit, `heartbeat` watchdog teruji (matikan bot sebentar, pastikan exit 4).
- [ ] Rencana rollback (bagian 6) dibaca pemilik; ada orang yang dapat menekan halt kapan saja.

## 3. Memulai
1. Pastikan akun tidak punya posisi/order di pair pilot yang tidak dikenal bot.
2. `show-arming` -> catat frasa. Set `execution.live_orders_enabled = true` **sebelum** `show-arming`
   (mengedit config mengubah frasa).
3. `python -m aate.live run --config PATH --live --arm "<frasa>"`.
4. Start-up memeriksa: key tanpa withdraw dan ber-Spot Trading, selisih jam, recovery posisi,
   rekonsiliasi order, saldo aset pilot, candle 15m segar. Satu isu = **start ditolak**. Jangan
   memaksa start; selesaikan penyebabnya.
5. Setelah start: `status`, `heartbeat` OK, alert `started` muncul di `alerts.jsonl`.

## 4. Operasi harian
- Pagi (WIB): baca `reports/daily_<kemarin>.md`; cek `alerts.jsonl`; `heartbeat`.
- Tabel **Live vs paper**: baris Fee dan Exit shortfall memakai batas yang sama dengan auto-halt;
  `DEVIATION` berarti asumsi biaya paper tidak berlaku live (selidiki, jangan abaikan).
  Baris perilaku (entri/100 tick, tick terblokir, porsi WAIT) hanya informatif.
- Tidak mengubah limit saat pilot berjalan. Melonggarkan limit = akhiri pilot dan buka milestone baru.

## 5. Alert dan tindakan
| Alert | Arti | Tindakan |
|---|---|---|
| `halt` (auto:daily_loss_breaker) | kerugian harian mencapai batas | biarkan halt; posisi tetap dilindungi; tinjau di hari berikutnya |
| `halt` (auto:reconciliation_mismatch / api_errors / stale_data) | bot tidak yakin dengan state/data | cek koneksi dan exchange; **posisi terbuka tetap harus dipantau manual** sampai data pulih |
| `halt` (auto:fee_deviation / slippage_deviation) | biaya live melampaui asumsi paper+toleransi | jangan `resume` sebelum penyebab dipahami; hitung sebagai auto-halt untuk kriteria abort |
| `halt` (manual / auto:preflight / auto:halt_file) | operator, start `--protect-only`, atau `halt.json` rusak | cari tahu siapa/apa; file rusak = dianggap halt |
| `start_refused` | preflight menemukan isu | baca isu; jangan paksa; lihat bagian 3 |
| `start_protect_only` | start HALTED dengan isu terbuka | posisi dilindungi, tidak ada entry; selesaikan isu |
| `anomaly:*` (warning) | refresh gagal, akun tak terbaca, rekonsiliasi tidak bersih, semua pair basi, regime ABNORMAL | pantau; counter auto-halt mengambil alih jika berlanjut |
| watchdog `heartbeat` exit 4 (`watchdog_heartbeat_stale`) | proses mati/hang atau disk bermasalah | **segera** bagian 6 jika ada posisi terbuka |
| `stopped_with_open_position` (critical) | runner berhenti saat ada posisi terbuka; **tidak terlindungi** | start ulang segera atau tutup manual (R2b) |
| `manual_close_adopted` (warning) | `adopt-manual-close` dijalankan | baca `adoptions.jsonl`; bot HALTED sampai `resume` |

## 6. Rollback
Urutan tingkat; mulai dari yang teringan yang cukup.

**R1 — Halt (respons pertama untuk hampir semua kasus).**
`python -m aate.live halt --reason "alasan"` (dari terminal kedua; bot membaca setiap tick, dan
heartbeat memunculkan alert dalam satu interval). Efek: tidak ada entry baru, BUY terbuka dibatalkan,
proteksi posisi tetap berjalan. Bot harus **tetap hidup** (mode live) selama ada posisi.

**R2 — Tutup posisi.** Hanya jika posisi terbuka dan perlu diakhiri (abort, bot tidak bisa dijaga):
1. R1 dulu.
2. Pilih: (a) biarkan bot keluar lewat stop/target/time-stop selagi hidup dan dipantau; atau
   (b) tutup manual di Indodax: batalkan order SELL milik bot, lalu jual. Catat waktu dan harga.
3. Setelah flat, konfirmasi di Indodax: saldo aset pilot ~0 dan tidak ada order terbuka.

**R3 — Matikan live / kembali ke shadow.** Hanya setelah R2 selesai (**tidak ada posisi riil**).
1. Hentikan bot (SIGTERM/SIGINT; ia berhenti setelah tick; tidak membatalkan atau menutup apa pun).
2. Set `execution.live_orders_enabled = false`; start tanpa `--live` (shadow) bila ingin lanjut mengamati.
3. Penutupan manual di exchange tidak diketahui ledger lokal: start berikutnya **ditolak**
   (fail-closed). Gunakan `adopt-manual-close` (M8f), bukan mengarsipkan state:
   1. Pastikan bot mati (heartbeat basi) dan exchange benar-benar flat: tidak ada order terbuka,
      saldo aset pilot di bawah minimum order.
   2. `python -m aate.live adopt-manual-close --config PATH --reason "jual manual @harga, jam"`
      (dry-run: menampilkan posisi yang akan ditutup dan semua syarat yang gagal).
   3. Ulangi dengan `--confirm`. Efek: backup `adopt_backups/execution_<waktu>.db`, posisi ditandai
      CLOSED/`manual`, baris di `adoptions.jsonl`, alert, dan **HALT** (`manual:adopt`).
   4. Start bot (preflight harus bersih), lalu `resume` sesuai bagian 7.
   Batasan: PnL penjualan manual **tidak** masuk ledger/ringkasan harian; kunci re-entry tidak tahu
   exit manual. Evaluator menandai pilot sebagai REVIEW_REQUIRED (tidak pernah SUCCESS otomatis)
   dan menjumlahkan PnL tanpa penjualan itu; cocokkan dengan riwayat Indodax.

**R4 — Darurat (dugaan key bocor, aktivitas tak dikenal).** Urutan: (1) revoke key di Indodax,
(2) `halt`, (3) cek saldo/order/riwayat di Indodax, (4) tutup posisi manual (R2b),
(5) buat key baru hanya setelah penyebab jelas. Revoke membuat bot gagal cek akun dan menolak start.

**Jangan:**
- `resume` hanya untuk "membersihkan" halt tanpa memahami penyebabnya.
- Menjalankan shadow saat ada posisi riil (fakta 3).
- Memaksa start dengan melemahkan preflight atau mengedit state SQLite.
- Menghentikan bot dengan posisi terbuka tanpa rencana R2.

## 7. Resume
1. Pahami dan catat penyebab halt (field `reason`/`source` di `status`).
2. Hentikan bot, `python -m aate.live resume --config PATH`, lalu start ulang agar rekonsiliasi
   start-up berjalan penuh. (Jika bot dibiarkan hidup, entry dibuka lagi pada tick berikutnya tanpa
   preflight; jangan lakukan itu setelah halt karena mismatch/API.)
3. Fill/exit yang sudah dinilai tidak memicu halt ulang setelah resume.

## 8. Kriteria sukses dan abort
Dideklarasikan di config `[pilot_criteria]` **sebelum** pilot, seperti `[paper]`; ikut hash arming
(mengedit setelah `show-arming` = disarmed). Nilai contoh adalah hipotesis.

| Kriteria (config) | Makna |
|---|---|
| `min_days` / `max_days` | jendela pilot (hari WIB); keputusan di `max_days`, **tidak diperpanjang** |
| `min_closed_trades` | di bawah ini pada `max_days` = **INCONCLUSIVE**, bukan sukses |
| `abort_cumulative_loss_percent` | rugi bersih kumulatif (realized+unrealized, setelah fee) >= persen ini dari `pilot.allocation_cap_quote` -> **ABORT** |
| `abort_max_auto_halts` | jumlah halt otomatis (bukan manual) >= nilai ini -> **ABORT** |

**ABORT tanpa syarat (tidak perlu config):** order di luar whitelist/limit yang sampai ke exchange,
izin withdraw terdeteksi pada key, selisih saldo/order yang tidak bisa dijelaskan, dugaan key bocor.
Abort = R1, lalu R2/R3/R4 sesuai kondisi, lalu post-mortem sebelum pilot apa pun berikutnya.

**SUKSES (operasional, bukan klaim profitabilitas):** jendela >= `min_days` dan <= `max_days`;
trade tertutup >= `min_closed_trades`; tidak ada kriteria abort; tidak ada hari `DEVIATION` yang
tidak dijelaskan pada laporan harian; tidak ada selisih rekonsiliasi yang tidak dijelaskan; tidak
ada posisi terbuka tersisa di akhir. Pilot di bawah Rp1 juta tidak dapat membuktikan edge; ekspansi
alokasi adalah keputusan terpisah dengan persetujuan pemilik dan ADR baru.

Evaluasi: `python -m aate.live evaluate --config PATH` (M8f; baca-saja). Ia menghitung hari WIB sejak
start live pertama (alert `started` dengan `mode=live`; atau `--start-day`), PnL bersih kumulatif
dari `day_summaries.json`, halt otomatis dari `alerts.jsonl`, trade tertutup/posisi terbuka dari
`execution.db`, hari `DEVIATION` di laporan harian, dan adopsi manual. Urutan: ABORT > RUNNING >
INCONCLUSIVE > REVIEW_REQUIRED > SUCCESS. File hilang/tidak terbaca tidak pernah menghasilkan SUCCESS.
**Tidak dapat dinilai program** (cek manual, dicetak di setiap keluaran): order di luar whitelist
sampai exchange, selisih saldo/order yang dijelaskan, dugaan key bocor, penjelasan tiap hari
DEVIATION. Izin withdraw terdeteksi hanya jika muncul di alert. Ringkasan harian hanya disimpan 60
hari: jangan set `max_days` > 60.
