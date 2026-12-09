"""CLI: replay stored candles under the exit variants and print a Markdown report (M6c).

    python -m aate.exits.compare --config config/aate.toml --pair btc_idr \\
        --start 2026-09-01 --end 2026-12-01 --spread-bps 15 --entry-slippage-bps 5 \\
        --exit-slippage-bps 5 --horizon-candles 16 --fixed-target-r 2 --window-candles 120

Reads ``[market_data].history_db_path`` read-only. Needs [features], [regime], [trend_pullback],
[reentry], [exits] and [risk] in the config. All cost/horizon values are explicit assumptions.
"""

import argparse
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from aate.config import load_config
from aate.domain import Pair, Timeframe
from aate.exits.replay import ReplayAssumptions, make_regime_fn, run_replay
from aate.exits.report import render_markdown
from aate.marketdata.store import SqliteCandleStore


def _date(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=UTC)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--config", type=Path, required=True)
    ap.add_argument("--pair", required=True)
    ap.add_argument("--start", type=_date, required=True)
    ap.add_argument("--end", type=_date, required=True)
    for name in ("spread-bps", "entry-slippage-bps", "exit-slippage-bps", "fixed-target-r"):
        ap.add_argument(f"--{name}", type=Decimal, required=True)
    ap.add_argument("--horizon-candles", type=int, required=True)
    ap.add_argument("--window-candles", type=int, required=True)
    ap.add_argument("--tick-size", type=Decimal, default=None)
    ap.add_argument("--segments", type=int, default=3)
    ap.add_argument("--min-net-rr", type=Decimal, default=None, help="default: [risk] value")
    ap.add_argument("--out", type=Path, default=None)
    a = ap.parse_args(argv)

    cfg = load_config(a.config)
    missing = [
        n
        for n in ("market_data", "features", "regime", "trend_pullback", "reentry", "exits", "risk")
        if getattr(cfg, n) is None
    ]
    if missing:
        ap.error(f"config sections missing: {', '.join(missing)}")
    assert cfg.market_data and cfg.features and cfg.regime and cfg.trend_pullback  # for mypy
    assert cfg.reentry and cfg.exits and cfg.risk
    pair = Pair.parse(a.pair)
    assumptions = ReplayAssumptions(
        spread_bps=a.spread_bps, entry_slippage_bps=a.entry_slippage_bps,
        exit_slippage_bps=a.exit_slippage_bps, horizon_candles=a.horizon_candles,
        fixed_target_r=a.fixed_target_r, window_candles=a.window_candles, tick_size=a.tick_size,
    )  # fmt: skip
    candles = {}
    with SqliteCandleStore(cfg.market_data.history_db_path) as store:
        for tf in (Timeframe.M15, Timeframe.H1, Timeframe.H4):
            candles[tf] = store.load(
                pair,
                tf,
                start=a.start - tf.duration * a.window_candles,
                end=a.end + Timeframe.M15.duration * (a.horizon_candles + 2),
            )
    if not candles[Timeframe.M15]:
        ap.error("no 15m candles in the store for that pair and period")
    min_rr = a.min_net_rr if a.min_net_rr is not None else cfg.risk.min_net_reward_risk
    regime_fn = make_regime_fn(cfg.regime, cfg.features, assumptions, pair)
    try:
        result = run_replay(
            candles, pair=pair, tp_config=cfg.trend_pullback, reentry_config=cfg.reentry,
            features_config=cfg.features, exit_config=cfg.exits,
            taker_fee_percent=cfg.fees.taker_fee_percent, min_net_reward_risk=min_rr,
            assumptions=assumptions, regime_fn=regime_fn,
            start=a.start, end=a.end,
    )  # fmt: skip
    except ValueError as exc:  # e.g. window too small for the configured lookbacks
        ap.error(str(exc))
    text = render_markdown(
        result, start=a.start, end=a.end, segments=a.segments,
        assumptions=(
            f"{pair.id}; taker fee {cfg.fees.taker_fee_percent}%; spread {a.spread_bps} bps; "
            f"slippage in/out {a.entry_slippage_bps}/{a.exit_slippage_bps} bps; horizon "
            f"{a.horizon_candles} x 15m; fixed target {a.fixed_target_r}R; net R:R floor {min_rr}"
        ),
    )  # fmt: skip
    if a.out:
        a.out.write_text(text)
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
