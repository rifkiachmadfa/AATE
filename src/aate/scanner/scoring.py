"""Transparent rule-based pair scoring (M9b). Pure functions: no I/O, no clock, no state.

Score 0-100 = weighted components (momentum, relative strength, trend structure, volume
expansion, cost efficiency) minus overextension penalties, with hard blockers (cost versus ATR,
pump-and-dump, 4h downtrend in spot-only mode, missing features). All thresholds come from
``ScannerConfig`` (hypotheses). The scanner ranks; it never sends orders and does not replace
the regime detector or Risk Engine gates at entry time (ADR-031).
"""

from dataclasses import dataclass
from decimal import Decimal

from aate.config.models import RegimeConfig, ScannerConfig
from aate.domain.market import Pair
from aate.features.models import FeatureName, FeatureSnapshot
from aate.scanner.models import (
    Adjustment,
    Blocker,
    PairScore,
    RejectCode,
    ScoreComponent,
)

_ZERO = Decimal(0)
_ONE = Decimal(1)
_HALF = Decimal("0.5")
_Q = Decimal("0.0001")

_REQUIRED_FEATURES = (
    FeatureName.EMA_FAST,
    FeatureName.EMA_SLOW,
    FeatureName.ATR,
    FeatureName.ADX,
    FeatureName.VOLUME_RATIO,
    FeatureName.EMA_FAST_DISTANCE,
)


@dataclass(frozen=True)
class MarketInputs:
    """Cheap per-pair data from /api/summaries (+ ticker)."""

    pair: Pair
    last: Decimal
    spread_bps: Decimal
    volume_quote_24h: Decimal
    ret_24h_pct: Decimal
    ret_7d_pct: Decimal | None


@dataclass(frozen=True)
class ReferenceInputs:
    btc_ret_24h_pct: Decimal
    median_ret_24h_pct: Decimal
    median_spread_bps: Decimal


@dataclass(frozen=True)
class CandleInputs:
    f1h: FeatureSnapshot
    f4h: FeatureSnapshot
    ret_1h_pct: Decimal
    ret_4h_pct: Decimal
    round_trip_cost_bps: Decimal


def _clamp(x: Decimal, lo: Decimal = _ZERO, hi: Decimal = _ONE) -> Decimal:
    return max(lo, min(hi, x))


def _ramp(x: Decimal, start: Decimal, full: Decimal) -> Decimal:
    return _clamp((x - start) / (full - start))


def _signed_unit(ret: Decimal, cap: Decimal) -> Decimal:
    """Map a signed value to 0..1 (0 at -cap, 0.5 at 0, 1 at +cap)."""
    return (_clamp(ret / cap, -_ONE, _ONE) + _ONE) / 2


def _q(x: Decimal) -> Decimal:
    return x.quantize(_Q)


def _component(
    name: str, raw: Decimal | None, score: Decimal, weight: Decimal, detail: str
) -> ScoreComponent:
    return ScoreComponent(
        name=name,
        raw=None if raw is None else _q(raw),
        score=_q(score),
        weight=_q(weight),
        points=_q(score * weight * 100),
        detail=detail,
    )


def _momentum(horizons: dict[str, Decimal], cap: Decimal, weight: Decimal) -> ScoreComponent:
    units = [_signed_unit(r, cap) for r in horizons.values()]
    mean_unit = sum(units, _ZERO) / len(units)
    mean_ret = sum(horizons.values(), _ZERO) / len(horizons)
    text = ", ".join(f"{k}={_q(v)}%" for k, v in horizons.items())
    return _component("momentum", mean_ret, mean_unit, weight, f"{text}; cap +/-{cap}%")


def _relative_strength(
    m: MarketInputs, ref: ReferenceInputs, cap: Decimal, weight: Decimal
) -> ScoreComponent:
    vs_btc = m.ret_24h_pct - ref.btc_ret_24h_pct
    vs_median = m.ret_24h_pct - ref.median_ret_24h_pct
    excess = (vs_btc + vs_median) / 2
    detail = f"24h vs BTC {_q(vs_btc)}%, vs median {_q(vs_median)}%; cap +/-{cap}%"
    return _component("relative_strength", excess, _signed_unit(excess, cap), weight, detail)


def _penalties(
    cfg: ScannerConfig, m: MarketInputs, f1h: FeatureSnapshot | None
) -> tuple[Adjustment, ...]:
    cap = cfg.overextension_max_penalty
    items: list[Adjustment] = []
    if f1h is not None and f1h.ema_fast_distance_atr is not None:
        dists = [f1h.ema_fast_distance_atr]
        if f1h.vwap_distance_atr is not None:
            dists.append(f1h.vwap_distance_atr)
        ext = max(dists)
        ramp = _ramp(ext, cfg.overext_start_atr, cfg.overext_full_atr)
        if ramp > 0:
            items.append(
                Adjustment(
                    name="overextension_atr",
                    points=_q(ramp * cap),
                    detail=f"1h close {_q(ext)} ATR above EMA/VWAP",
                )
            )
    ramp = _ramp(m.ret_24h_pct, cfg.pump_24h_start_pct, cfg.pump_24h_full_pct)
    if ramp > 0:
        items.append(
            Adjustment(
                name="pump_24h", points=_q(ramp * cap), detail=f"24h return {_q(m.ret_24h_pct)}%"
            )
        )
    if m.ret_7d_pct is not None:
        ramp = _ramp(m.ret_7d_pct, cfg.pump_7d_start_pct, cfg.pump_7d_full_pct)
        if ramp > 0:
            items.append(
                Adjustment(
                    name="pump_7d",
                    points=_q(ramp * cap),
                    detail=f"7d return {_q(m.ret_7d_pct)}%",
                )
            )
    # Total is capped so overextension alone cannot exceed the configured maximum.
    total = sum((i.points for i in items), _ZERO)
    if total > cap:
        scale = cap / total
        items = [i.model_copy(update={"points": _q(i.points * scale)}) for i in items]
    return tuple(items)


def _finish(
    m: MarketInputs,
    stage: str,
    components: list[ScoreComponent],
    penalties: tuple[Adjustment, ...],
    blockers: list[Blocker],
) -> PairScore:
    gross = sum((c.points for c in components), _ZERO)
    net = _clamp(gross - sum((p.points for p in penalties), _ZERO), _ZERO, Decimal(100))
    return PairScore(
        pair=m.pair,
        stage="full" if stage == "full" else "prescore",
        total=_q(net),
        components=tuple(components),
        penalties=penalties,
        blockers=tuple(blockers),
        last=m.last,
        spread_bps=_q(m.spread_bps),
        volume_quote_24h=m.volume_quote_24h,
        ret_24h_pct=_q(m.ret_24h_pct),
        ret_7d_pct=None if m.ret_7d_pct is None else _q(m.ret_7d_pct),
    )


def prescore(m: MarketInputs, ref: ReferenceInputs, cfg: ScannerConfig) -> PairScore:
    """Cheap score from summaries only: momentum 24h, relative strength, spread as cost proxy.

    Weights are the configured momentum/relative/cost weights, renormalized among themselves.
    """
    total_w = cfg.weight_momentum + cfg.weight_relative_strength + cfg.weight_cost_efficiency
    w_mom = cfg.weight_momentum / total_w
    w_rs = cfg.weight_relative_strength / total_w
    w_cost = cfg.weight_cost_efficiency / total_w
    cost_score = _ONE - _clamp(m.spread_bps / cfg.prescore_spread_cap_bps)
    components = [
        _momentum({"24h": m.ret_24h_pct}, cfg.momentum_cap_pct, w_mom),
        _relative_strength(m, ref, cfg.relative_strength_cap_pct, w_rs),
        _component(
            "spread_cost",
            m.spread_bps,
            cost_score,
            w_cost,
            f"spread {_q(m.spread_bps)} bp; zero score at {cfg.prescore_spread_cap_bps} bp",
        ),
    ]
    return _finish(m, "prescore", components, _penalties(cfg, m, None), [])


def _trend(snap: FeatureSnapshot, adx_min: Decimal) -> tuple[Decimal, bool]:
    """(score 0..1, is_downtrend) from EMA stack and ADX/DI. Caller checked availability."""
    assert snap.ema_fast and snap.ema_slow and snap.adx is not None  # noqa: S101
    assert snap.plus_di is not None and snap.minus_di is not None  # noqa: S101
    score = _ZERO
    if snap.close > snap.ema_fast:
        score += Decimal("0.25")
    if snap.ema_fast > snap.ema_slow:
        score += Decimal("0.25")
    if snap.plus_di > snap.minus_di:
        score += _HALF * _clamp(snap.adx / adx_min)
    down = (
        snap.close < snap.ema_slow
        and snap.ema_fast < snap.ema_slow
        and snap.adx >= adx_min
        and snap.minus_di > snap.plus_di
    )
    return score, down


def full_score(
    m: MarketInputs,
    ref: ReferenceInputs,
    c: CandleInputs,
    cfg: ScannerConfig,
    regime_cfg: RegimeConfig,
) -> PairScore:
    """Full score with 1h/4h features. Missing required features block the pair (fail-closed)."""
    problems = [
        f"{tf}: {', '.join(sorted(n.value for n in snap.missing_names))}"
        for tf, snap in (("1h", c.f1h), ("4h", c.f4h))
        if not snap.is_available(*_REQUIRED_FEATURES)
    ]
    if problems:
        blocker = Blocker(code=RejectCode.FEATURES_MISSING, detail="; ".join(problems))
        return _finish(m, "full", [], (), [blocker])

    tw = cfg.total_weight
    w = {
        "mom": cfg.weight_momentum / tw,
        "rs": cfg.weight_relative_strength / tw,
        "trend": cfg.weight_trend_structure / tw,
        "vol": cfg.weight_volume_expansion / tw,
        "cost": cfg.weight_cost_efficiency / tw,
    }
    blockers: list[Blocker] = []

    s1, _ = _trend(c.f1h, regime_cfg.trend_adx_min)
    s4, down4 = _trend(c.f4h, regime_cfg.trend_adx_min)
    trend_score = (s1 + s4) / 2
    if down4:
        blockers.append(Blocker(code=RejectCode.DOWNTREND, detail="4h downtrend (spot only)"))

    assert c.f1h.volume_ratio is not None and c.f1h.atr_pct is not None  # noqa: S101
    vol_score = _ramp(c.f1h.volume_ratio, _ONE, cfg.volume_ratio_full)

    atr_bps = c.f1h.atr_pct * Decimal(10_000)
    if atr_bps <= 0:
        cost_ratio = None
        cost_score = _ZERO
        blockers.append(Blocker(code=RejectCode.COST_TOO_HIGH, detail="1h ATR is zero"))
    else:
        cost_ratio = c.round_trip_cost_bps / atr_bps
        cost_score = _ONE - _clamp(cost_ratio / cfg.max_cost_atr_ratio)
        if cost_ratio >= cfg.max_cost_atr_ratio:
            blockers.append(
                Blocker(
                    code=RejectCode.COST_TOO_HIGH,
                    detail=f"cost/ATR {_q(cost_ratio)} >= {cfg.max_cost_atr_ratio}",
                )
            )

    if (
        c.f1h.volume_ratio >= cfg.pd_volume_ratio
        and c.ret_1h_pct >= cfg.pd_price_jump_pct
        and ref.median_spread_bps > 0
        and m.spread_bps >= cfg.pd_spread_multiple * ref.median_spread_bps
    ):
        blockers.append(
            Blocker(
                code=RejectCode.PUMP_AND_DUMP,
                detail=(
                    f"1h volume x{_q(c.f1h.volume_ratio)}, return {_q(c.ret_1h_pct)}%, "
                    f"spread {_q(m.spread_bps)} bp vs median {_q(ref.median_spread_bps)} bp"
                ),
            )
        )

    components = [
        _momentum(
            {"1h": c.ret_1h_pct, "4h": c.ret_4h_pct, "24h": m.ret_24h_pct},
            cfg.momentum_cap_pct,
            w["mom"],
        ),
        _relative_strength(m, ref, cfg.relative_strength_cap_pct, w["rs"]),
        _component(
            "trend_structure",
            trend_score,
            trend_score,
            w["trend"],
            f"1h {_q(s1)}, 4h {_q(s4)} (EMA stack + ADX/DI; adx_min {regime_cfg.trend_adx_min})",
        ),
        _component(
            "volume_expansion",
            c.f1h.volume_ratio,
            vol_score,
            w["vol"],
            f"1h volume ratio; full score at x{cfg.volume_ratio_full}",
        ),
        _component(
            "cost_efficiency",
            cost_ratio,
            cost_score,
            w["cost"],
            f"round-trip {_q(c.round_trip_cost_bps)} bp vs ATR {_q(atr_bps)} bp; "
            f"max ratio {cfg.max_cost_atr_ratio}",
        ),
    ]
    return _finish(m, "full", components, _penalties(cfg, m, c.f1h), blockers)
