"""Exchange-agnostic READ-ONLY private-data interface.

Reconciliation and (later) the Position Manager depend on this Protocol, never on an exchange
implementation. There is deliberately no order-submission or cancellation method here: those
belong to the Execution Manager (M3) behind its own interface.
"""

from datetime import datetime
from typing import Protocol

from aate.domain.account import AccountInfo
from aate.domain.errors import PermissionNotAllowedError
from aate.domain.market import Pair
from aate.domain.orders import FillsSnapshot, Order, OrdersSnapshot


class PrivateReadSource(Protocol):
    def get_account(self) -> AccountInfo: ...

    def get_open_orders(self, pair: Pair | None = None) -> OrdersSnapshot: ...

    def get_order(
        self, pair: Pair, *, order_id: str | None = None, client_order_id: str | None = None
    ) -> Order:
        """Raises ``OrderNotFoundError`` when the order is not found OR not yet available."""
        ...

    def get_order_history(
        self,
        pair: Pair,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int | None = None,
    ) -> OrdersSnapshot: ...

    def get_trades(
        self,
        pair: Pair,
        *,
        order_id: str | None = None,
        client_order_id: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int | None = None,
    ) -> FillsSnapshot: ...


def assert_no_withdraw_permission(account: AccountInfo) -> None:
    """Least-privilege gate (ADR-005): the API key must never be able to withdraw."""
    if account.can_withdraw or account.can_withdraw_fiat:
        raise PermissionNotAllowedError(
            "API key has a withdrawal permission enabled; AATE requires View + Spot Trading only. "
            "Revoke the key and create one without withdrawal."
        )
