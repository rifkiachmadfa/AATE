"""Strategy registry and validated regime mapping (M5a). Pure; never places orders.

Answers one question: which strategy, if any, may handle a regime. Only a strategy marked
``validated`` for that regime is ever returned. Everything else is a WAIT/blocked result with a
code, so the Selector (M5b) cannot pick an unvalidated strategy by accident.

``validated`` is an operator claim backed by ``evidence_ref``; this module does not verify the
evidence. No strategy is validated by default (Trend-Pullback is a candidate, ADR-020).
Hysteresis, cooldown and switching are NOT decided here (M5b).
"""

from collections.abc import Mapping
from enum import StrEnum

from aate.config import StrategyRegistryConfig
from aate.domain.base import DomainModel
from aate.domain.errors import AateError
from aate.regime import Regime
from aate.strategy.models import STRATEGY_ID, STRATEGY_VERSION


class StrategyRegistryError(AateError):
    """The registry configuration cannot be trusted; nothing is selectable."""


class StrategyStatus(StrEnum):
    CANDIDATE = "candidate"
    VALIDATED = "validated"


class LookupCode(StrEnum):
    SELECTED = "selected"
    BLOCKED_REGIME = "blocked_regime"  # ABNORMAL / UNKNOWN: no new entries
    DEFENSIVE_REGIME = "defensive_regime"  # TREND_DOWN: spot-only, no short, WAIT
    NO_VALIDATED_STRATEGY = "no_validated_strategy"  # known regime, nothing validated for it


# Regimes that can never be mapped to a strategy, whatever the config says.
_BLOCKED = frozenset({Regime.ABNORMAL, Regime.UNKNOWN})
_DEFENSIVE = frozenset({Regime.TREND_DOWN})

# Strategies this build can actually run, with the version the code implements. A validation
# claim is bound to a version: a different version in config is rejected, not trusted.
IMPLEMENTED: Mapping[str, str] = {STRATEGY_ID: STRATEGY_VERSION}


class StrategySpec(DomainModel):
    strategy_id: str
    version: str
    status: StrategyStatus
    regimes: tuple[Regime, ...]
    evidence_ref: str | None = None


class StrategyLookup(DomainModel):
    regime: Regime
    code: LookupCode
    strategy: StrategySpec | None = None
    detail: str

    @property
    def selected(self) -> bool:
        return self.code is LookupCode.SELECTED and self.strategy is not None


class StrategyRegistry:
    def __init__(self, specs: tuple[StrategySpec, ...] = ()) -> None:
        """An empty registry (no section configured) selects nothing."""
        self._specs = specs
        self._by_regime: dict[Regime, StrategySpec] = {}
        ids: set[str] = set()
        for spec in specs:
            if spec.strategy_id in ids:
                raise StrategyRegistryError(f"duplicate strategy id {spec.strategy_id}")
            ids.add(spec.strategy_id)
            if spec.strategy_id not in IMPLEMENTED:
                raise StrategyRegistryError(f"strategy {spec.strategy_id} is not implemented")
            if spec.version != IMPLEMENTED[spec.strategy_id]:
                raise StrategyRegistryError(
                    f"strategy {spec.strategy_id} version {spec.version} != implemented "
                    f"{IMPLEMENTED[spec.strategy_id]}; validation does not carry over"
                )
            bad = _BLOCKED | _DEFENSIVE
            if any(r in bad for r in spec.regimes):
                raise StrategyRegistryError(
                    f"strategy {spec.strategy_id} mapped to a regime that cannot be traded"
                )
            if spec.status is not StrategyStatus.VALIDATED:
                continue
            if not (spec.evidence_ref or "").strip():
                raise StrategyRegistryError(f"validated {spec.strategy_id} lacks evidence_ref")
            for regime in spec.regimes:
                if regime in self._by_regime:
                    raise StrategyRegistryError(f"two validated strategies for {regime.value}")
                self._by_regime[regime] = spec

    @classmethod
    def from_config(cls, config: StrategyRegistryConfig | None) -> "StrategyRegistry":
        if config is None:
            return cls()
        return cls(
            tuple(
                StrategySpec(
                    strategy_id=e.id,
                    version=e.version,
                    status=StrategyStatus(e.status),
                    regimes=tuple(Regime(r) for r in e.regimes),
                    evidence_ref=e.evidence_ref,
                )
                for e in config.strategies
            )
        )

    @property
    def specs(self) -> tuple[StrategySpec, ...]:
        return self._specs

    def lookup(self, regime: Regime) -> StrategyLookup:
        if regime in _BLOCKED:
            return StrategyLookup(
                regime=regime,
                code=LookupCode.BLOCKED_REGIME,
                detail=f"{regime.value}: new entries blocked",
            )
        if regime in _DEFENSIVE:
            return StrategyLookup(
                regime=regime,
                code=LookupCode.DEFENSIVE_REGIME,
                detail=f"{regime.value}: spot-only, WAIT and protect existing positions",
            )
        spec = self._by_regime.get(regime)
        if spec is None:
            return StrategyLookup(
                regime=regime,
                code=LookupCode.NO_VALIDATED_STRATEGY,
                detail=f"no validated strategy for {regime.value}",
            )
        return StrategyLookup(
            regime=regime,
            code=LookupCode.SELECTED,
            strategy=spec,
            detail=f"{spec.strategy_id} v{spec.version} validated for {regime.value}",
        )


__all__ = [
    "IMPLEMENTED",
    "LookupCode",
    "StrategyLookup",
    "StrategyRegistry",
    "StrategyRegistryError",
    "StrategySpec",
    "StrategyStatus",
]
