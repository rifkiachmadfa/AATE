from datetime import timedelta

import pytest
from exec_helpers import CFG, T0, Rig, approval, book, fill, found, setup

from aate.domain import OrderStatus, Side
from aate.execution import OrderState, SubmitStatus
from aate.strategy import SetupNotUsableError


def test_entry_is_sent_once_and_the_setup_is_consumed_first() -> None:
    rig = Rig()
    result = rig.manager.submit_entry(approval(), setup(), book(), T0)
    assert result.status is SubmitStatus.ACCEPTED and result.order is not None
    assert result.order.state is OrderState.OPEN
    assert len(result.order.client_order_id) <= 36
    assert rig.store.load_orders()[0].state is OrderState.OPEN  # persisted
    with pytest.raises(SetupNotUsableError):  # the pullback is already used
        rig.reentry.consume_setup(setup(), T0)
    again = rig.manager.submit_entry(approval(), setup(), book(), T0)
    assert again.status is SubmitStatus.BLOCKED and len(rig.gateway.submits) == 1


@pytest.mark.parametrize(
    "kwargs",
    [
        {"ask": "1100"},  # extension: ask far above the setup's confirmation close
        {"at": T0 - timedelta(seconds=30)},  # stale order book
    ],
)
def test_pre_submit_checks_block_without_consuming_the_setup(kwargs: dict[str, object]) -> None:
    rig = Rig()
    result = rig.manager.submit_entry(approval(), setup(), book(**kwargs), T0)  # type: ignore[arg-type]
    assert result.status is SubmitStatus.BLOCKED and not rig.gateway.submits
    rig.reentry.consume_setup(setup(), T0)  # still usable


def test_master_switch_blocks_everything() -> None:
    rig = Rig(cfg=CFG.model_copy(update={"live_orders_enabled": False}))
    assert rig.manager.submit_entry(approval(), setup(), book(), T0).status is SubmitStatus.BLOCKED
    assert not rig.gateway.submits


def test_timeout_is_unknown_blocks_new_entries_and_never_resends() -> None:
    rig = Rig(mode="timeout")
    result = rig.manager.submit_entry(approval(), setup(), book(), T0)
    assert result.status is SubmitStatus.UNKNOWN and result.order is not None
    assert result.order.state is OrderState.UNKNOWN  # resolver found nothing: stays unknown
    assert len(rig.ledger.unresolved()) == 1
    other = rig.manager.submit_entry(approval(), setup(), book(), T0)
    assert other.status is SubmitStatus.BLOCKED and len(rig.gateway.submits) == 1


def test_unknown_order_is_resolved_from_the_exchange_view_with_fills() -> None:
    rig = Rig(mode="timeout")
    order = rig.manager.submit_entry(approval(), setup(), book(), T0).order
    assert order is not None
    fills = (fill("f1", "10"),)
    rig.resolver.answers[order.client_order_id] = found(
        "btcidr-limit-1", Side.BUY, OrderStatus.FILLED, "1000", "10", "10", fills
    )
    done = rig.manager.refresh(order.client_order_id, T0 + timedelta(seconds=5))
    assert done.state is OrderState.FILLED and done.filled_quantity == 10
    assert not rig.ledger.unresolved()


def test_definitive_rejection_is_terminal() -> None:
    rig = Rig(mode="reject")
    result = rig.manager.submit_entry(approval(), setup(), book(), T0)
    assert result.status is SubmitStatus.REJECTED
    assert result.order is not None and result.order.state is OrderState.REJECTED


def test_resting_order_is_cancelled_after_the_timeout() -> None:
    rig = Rig()
    order = rig.manager.submit_entry(approval(), setup(), book(), T0).order
    assert order is not None
    assert rig.manager.cancel_timed_out(T0 + timedelta(seconds=60)) == ()
    rig.resolver.answers["btcidr-limit-1"] = found(
        "btcidr-limit-1", Side.BUY, OrderStatus.CANCELLED, "1000", "10", "0"
    )
    out = rig.manager.cancel_timed_out(T0 + timedelta(seconds=121))
    assert rig.gateway.cancels == [order.client_order_id]
    assert out[0].state is OrderState.CANCELLED
