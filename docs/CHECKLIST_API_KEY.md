# Checklist API key — pilot live AATE (M8e)

Status: dokumen operasional. Belum dijalankan terhadap Indodax riil (sandbox tanpa jaringan/key).
Hipotesis, bukan jaminan. Cek ulang dokumentasi resmi Indodax saat membuat key; fitur dan nama izin
dapat berubah.

Fakta dokumentasi (Private REST API resmi Indodax, dibaca 2026-12-09 lewat mirror GitHub `btcid`):
tiga izin: **view** (info akun, riwayat, open orders), **trade** (trade, cancel), **withdraw**
(penarikan; harus diaktifkan saat key dibuat). Dokumen itu **tidak menyebut IP whitelist**.

## A. Sebelum membuat key
- [ ] Key khusus AATE; tidak dipakai alat lain (spreadsheet, bot lain, aplikasi pajak).
- [ ] Saldo akun Indodax yang dipakai dibatasi ke alokasi pilot (+ ruang fee). Guard AATE membatasi
      order AATE, tetapi **key yang bocor tidak dibatasi guard**; saldo akun adalah batas kerugian
      sebenarnya.
- [ ] `[pilot]` dan `[pilot_criteria]` sudah diisi dan dicatat (lihat runbook, bagian 2).

## B. Saat membuat key (di layar pembuatan key Indodax)
- [ ] Mode **shadow / uji awal**: centang **View saja**. Shadow tidak butuh izin trade
      (`require_trading` hanya aktif di mode live).
- [ ] Mode **live**: centang **View + Trade (Spot Trading)**. 
- [ ] **JANGAN** centang Withdraw. Karena izin withdraw harus diaktifkan saat key dibuat,
      key tanpa withdraw tidak dapat dipakai menarik dana. Verifikasi di layar konfirmasi.
- [ ] IP whitelist: periksa apakah layar pembuatan key menawarkannya (dokumen API resmi tidak
      menyebutnya). Jika ada: whitelist hanya IP egress statis host bot. Jika tidak ada: catat
      "tidak didukung", dan andalkan kontrol pengganti di bagian A (saldo terbatas), D (rotasi),
      dan E (revoke cepat).
- [ ] Catat tanggal pembuatan, izin yang dicentang, dan pemilik key (tanpa menyalin secret).

## C. Penyimpanan secret
- [ ] Hanya lewat environment: `AATE_INDODAX_API_KEY`, `AATE_INDODAX_API_SECRET`.
- [ ] Tidak ada di `config/*.toml`, kode, frontend, log, issue, chat, atau commit
      (`.env` sudah di-gitignore; jangan commit `.env.example` berisi nilai nyata).
- [ ] Berkas env/secret manager hanya dapat dibaca user yang menjalankan bot (mis. mode `600`).
- [ ] `git log -p | grep -i secret` dan pemindaian secret pada repo bersih sebelum pilot.
- [ ] Log: secret terdaftar di redactor saat `python -m aate.live run`; tetap jangan menempel
      log mentah ke tempat publik.

- [ ] Token bot Telegram dan password SMTP (`AATE_NOTIFY_*`) diperlakukan sebagai secret yang sama
      (bagian C); bot Telegram khusus alert, bukan bot lain.

## D. Verifikasi sebelum pilot
- [ ] `heartbeat --notify` diuji dengan bot mati: pesan CRITICAL tiba di Telegram/email.
- [ ] Jalankan `python -m aate.live run --config ...` (shadow). Start-up check harus lolos.
- [ ] Start-up **menolak** key yang melaporkan izin withdraw (`assert_no_withdraw_permission`) dan,
      di mode live, key tanpa Spot Trading. Jangan mengandalkan ini sebagai satu-satunya
      kontrol: izin dikonfirmasi manual di bagian B.
- [ ] `python -m aate.live status` dan `python -m aate.live heartbeat` berjalan dan mengembalikan
      hasil yang masuk akal.
- [ ] Rotasi: jadwalkan penggantian key di akhir pilot (atau sesuai kebijakan pemilik).

## E. Insiden dan akhir pilot
- [ ] Key bocor/dugaan penyalahgunaan: **revoke key dulu** di Indodax, baru `halt`
      (runbook, bagian 6, level R4). Revoke membuat bot gagal cek akun dan menolak start.
- [ ] Pilot selesai/abort: revoke key live atau turunkan ke View saja; hapus secret dari host.
- [ ] Pergantian key: ganti environment, restart bot (start-up check dijalankan ulang).

## Sign-off
| Item | Pemilik | Tanggal |
|---|---|---|
| Izin key dikonfirmasi View + Trade, tanpa Withdraw | | |
| Status IP whitelist dicatat (ada/tidak didukung) | | |
| Saldo akun dibatasi ke alokasi pilot | | |
| Secret hanya di environment; repo dipindai | | |
