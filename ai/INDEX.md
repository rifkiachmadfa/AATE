# AI Reference Index

Muat selektif:
- Selalu: `WORKFLOW.md`, `CODING.md` (pendek)
- Strategi/entry/exit: `STRATEGY.md`
- Komponen/alur data: `ARCHITECTURE.md`
- Model/fitur/training: `AI_ML.md`
- Order, key, risk, kegagalan: `TRADING_SAFETY.md`
- Gate backtest/paper/live: `TESTING.md` (tangga validasi tingkat milestone, bukan anggaran per tugas)
- Sebelum sign-off/rilis: `REVIEW.md`

Membaca ADR tertentu (jangan cat seluruh file):
`grep -n '^## ADR' docs/DECISIONS.md` lalu `awk '/^## ADR-016/{f=1;next} /^## ADR-/{f=0} f' docs/DECISIONS.md`
