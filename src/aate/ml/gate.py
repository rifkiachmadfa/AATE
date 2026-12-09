"""Translate advisory model output into a restrictive-only ``MlVerdict`` (M5c).

The verdict can veto or block a setup; it has no way to allow one, raise a score above the rule
result, or change risk. Unavailable, stale or invalid advice is neutral (rule-only); out-of-
distribution anomaly input blocks when ``block_on_ood`` is set (see ``anomaly_decision``).
"""

from datetime import datetime

from aate.config import MlGateConfig
from aate.domain.market import Pair
from aate.ml.contracts import Advice, AnomalyPolicy, anomaly_decision, apply_score_advice
from aate.strategy.adaptive import MlVerdict


def ml_verdict(
    pair: Pair,
    decision_time: datetime,
    entry_quality: Advice,
    anomaly: Advice,
    config: MlGateConfig,
) -> MlVerdict:
    policy = AnomalyPolicy(
        penalty_start=float(config.anomaly_penalty_start),
        block_at=float(config.anomaly_block_at),
        block_on_ood=config.block_on_ood,
    )
    anomalous = anomaly_decision(anomaly, policy)
    vetoed = apply_score_advice(1.0, entry_quality, float(config.entry_quality_veto_below)) == 0.0
    return MlVerdict(
        pair=pair,
        decision_time=decision_time,
        veto=vetoed,
        block=anomalous.blocked,
        detail=f"anomaly={anomalous.reason}; entry_quality={entry_quality.status.value}",
    )


__all__ = ["ml_verdict"]
