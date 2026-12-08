# Workflow

1. Plan: maks 5 baris (scope, file, kriteria selesai). Tanya hanya jika konflik dengan keputusan terkunci.
2. Implement: perubahan terkecil yang koheren; jaga batas modul.
3. Test: tes terarah untuk kode baru (lihat "Anggaran tes" di `CLAUDE.md`); suite penuh sekali di akhir.
4. Patch: `git diff > aate_<milestone>.patch`; kirim file patch.
5. Report: maks 10 baris: perubahan, perintah+hasil tes, gap/TODO.

Review checklist (`REVIEW.md`) hanya sebelum sign-off milestone atau jika diminta, bukan di setiap tugas.
Jangan menandai milestone selesai jika tes belum dijalankan; jika tidak bisa dijalankan, katakan alasannya. Jangan ubah keputusan terkunci secara diam-diam.
