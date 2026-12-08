"""In-memory order ledger (M3b): duplicate prevention and a view of unresolved orders.

Persistence is NOT here (known gap, ADR-015): after a restart the ledger is empty and the
Reconciler (M0) must treat every exchange order as unexpected until acknowledged.
"""

from collections.abc import Iterable

from aate.domain.errors import AateError
from aate.domain.market import Pair
from aate.execution.orders import (
    ManagedOrder,
    OrderState,
    can_transition,
)


class DuplicateOrderError(AateError):
    """Registering this order would duplicate or overlap an existing one."""


class UnknownOrderError(AateError):
    """The ledger holds no order with this client order id."""


class OrderLedger:
    def __init__(self) -> None:
        self._orders: dict[str, ManagedOrder] = {}

    def register(self, order: ManagedOrder) -> None:
        if order.state is not OrderState.CREATED:
            raise DuplicateOrderError("only a CREATED order can be registered")
        if order.client_order_id in self._orders:
            raise DuplicateOrderError(f"client order id {order.client_order_id} already used")
        for other in self._orders.values():
            if other.authorization_id == order.authorization_id:
                raise DuplicateOrderError("this approval already produced an order")
            if other.pair == order.pair and other.side == order.side and not other.is_terminal:
                raise DuplicateOrderError(
                    f"{other.client_order_id} is still active for {order.pair} {order.side.value}"
                )
        self._orders[order.client_order_id] = order

    def restore(self, orders: Iterable[ManagedOrder]) -> None:
        """Reload persisted orders into an EMPTY ledger (restart recovery)."""
        if self._orders:
            raise DuplicateOrderError("restore is only allowed on an empty ledger")
        for order in orders:
            if order.client_order_id in self._orders:
                raise DuplicateOrderError(f"duplicate persisted order {order.client_order_id}")
            self._orders[order.client_order_id] = order

    def all(self) -> tuple[ManagedOrder, ...]:
        return tuple(self._orders.values())

    def update(self, order: ManagedOrder) -> None:
        """Store a new version of a registered order. Identity and terms cannot change."""
        old = self.get(order.client_order_id)
        same_terms = (
            old.authorization_id == order.authorization_id
            and old.pair == order.pair
            and old.side == order.side
            and old.price == order.price
            and old.quantity == order.quantity
        )
        if not same_terms:
            raise DuplicateOrderError("order terms cannot change after registration")
        if not can_transition(old.state, order.state):
            raise DuplicateOrderError(f"{old.state.value} -> {order.state.value} not allowed")
        if order.filled_quantity < old.filled_quantity:
            raise DuplicateOrderError("filled quantity cannot decrease")
        self._orders[order.client_order_id] = order

    def get(self, client_order_id: str) -> ManagedOrder:
        try:
            return self._orders[client_order_id]
        except KeyError:
            raise UnknownOrderError(client_order_id) from None

    def active(self, pair: Pair | None = None) -> tuple[ManagedOrder, ...]:
        return tuple(
            o for o in self._orders.values() if not o.is_terminal and (pair in (None, o.pair))
        )

    def unresolved(self) -> tuple[ManagedOrder, ...]:
        """Orders whose outcome is unclear (sent without a result, or UNKNOWN). The count feeds
        ``RiskContext.unknown_order_count``, which blocks new entries."""
        pending = (OrderState.UNKNOWN, OrderState.SUBMIT_SENT)
        return tuple(o for o in self._orders.values() if o.state in pending)
