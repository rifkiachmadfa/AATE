"""Build ``RiskContext`` from the PnL tracker and ``PositionManager.risk_inputs()`` (M7a)."""

from aate.accounting.tracker import SnapshotResult
from aate.domain.base import DomainModel
from aate.execution.positions import RiskInputs
from aate.risk.models import RiskContext


class RiskContextResult(DomainModel):
    """``context`` is None whenever any input is unknown: the caller must allow NO new entry."""

    context: RiskContext | None = None
    blocked_reason: str | None = None


def build_risk_context(
    snapshot: SnapshotResult, inputs: RiskInputs, *, reconciliation_clean: bool
) -> RiskContextResult:
    snap = snapshot.snapshot
    if snap is None:
        return RiskContextResult(blocked_reason=snapshot.blocked_reason)
    return RiskContextResult(
        context=RiskContext(
            now=snap.now,
            trading_day=snap.trading_day,
            equity=snap.equity,
            start_of_day_equity=snap.start_of_day_equity,
            realized_net_pnl_today=snap.realized_net_pnl_today,
            unrealized_net_pnl_today=snap.unrealized_net_pnl_today,
            available_quote=snap.available_quote,
            open_positions=inputs.open_positions,
            entries_today=inputs.entries_today,
            reconciliation_clean=reconciliation_clean,
            unknown_order_count=inputs.unknown_order_count,
        )
    )
