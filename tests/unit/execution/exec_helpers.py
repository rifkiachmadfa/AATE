"""Fakes and builders for the Execution/Position Manager tests (mock data only, no network)."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from aate.config import ExecutionConfig
from aate.domain import (
    ExchangeTimeoutError,
    Fill,
    Order,
    OrderBook,
    OrderBookLevel,
    OrderRejectedError,
    OrderStatus,
    OrderType,
    Pair,
    PairRules,
    Side,
)
from aate.exchange import CancelAck, SubmitAck
from aate.execution import ExecutionManager, OrderLedger, SqliteExecutionStore
from aate.reconciliation.models import OrderResolution, OrderResolutionOutcome
from aate.risk import ApprovedEntry, compute_authorization_id
from aate.strategy import Setup, SqliteReentryStateStore

BTC = Pair.parse("btc_idr")
T0 = datetime(2026, 12, 8, 3, 0, tzinfo=UTC)
XID = "btcidr-limit-1"
RULES = PairRules(
    pair=BTC,
    price_precision=0,
    volume_precision=4,
    price_increment=D(1),
    min_order_base=D("0.0001"),
    min_order_quote=D(100),
)
CFG = ExecutionConfig(
    live_orders_enabled=True,
    state_db_path=":memory:",
    max_ask_drift_atr="0.5",
    max_book_age_seconds=5,
    order_timeout_seconds=120,
    exit_price_buffer_bps=100,
)


def approval() -> ApprovedEntry:
    kw = {
        "setup_id": "s1",
        "pair": BTC,
        "limit_price": D(1000),
        "quantity": D(10),
        "stop_price": D(980),
        "target_price": D(1050),
    }
    return ApprovedEntry(
        authorization_id=compute_authorization_id(**kw),
        pullback_id="p1",
        strategy_id="trend_pullback",
        strategy_version="1",
        approved_at=T0,
        expires_at=T0 + timedelta(minutes=30),
        risk_amount=D(200),
        expected_net_reward=D(400),
        net_reward_risk=D("2"),
        cash_required=D(10100),
        **kw,
    )


def setup() -> Setup:
    return Setup(
        setup_id="s1",
        pullback_id="p1",
        pair=BTC,
        created_at=T0 - timedelta(minutes=15),
        expires_at=T0 + timedelta(minutes=15),
        pullback_started_at=T0 - timedelta(hours=1),
        impulse_high=D(1020),
        pullback_low=D(980),
        confirmation_close=D(1000),
        invalidation_price=D(975),
        atr=D(10),
        pullback_depth_atr=D(2),
    )


def book(bid: str = "999", ask: str = "1001", at: datetime = T0) -> OrderBook:
    return OrderBook(
        pair=BTC,
        bids=(OrderBookLevel(price=D(bid), volume=D(5)),),
        asks=(OrderBookLevel(price=D(ask), volume=D(5)),),
        fetched_at=at,
    )


def fill(
    fid: str,
    qty: str,
    side: Side = Side.BUY,
    price: str = "1000",
    fee: str = "0.01",
    fee_currency: str = "btc",
    order_id: str = XID,
    at: datetime = T0,
) -> Fill:
    return Fill(
        fill_id=fid,
        order_id=order_id,
        pair=BTC,
        side=side,
        price=D(price),
        quantity=D(qty),
        fee=D(fee),
        fee_currency=fee_currency,
        timestamp=at,
    )


def found(
    order_id: str,
    side: Side,
    status: OrderStatus,
    price: str,
    qty: str,
    done: str,
    fills: tuple[Fill, ...] = (),
) -> OrderResolution:
    order = Order(
        order_id=order_id,
        pair=BTC,
        side=side,
        order_type=OrderType.LIMIT,
        status=status,
        price=D(price),
        quantity=D(qty),
        filled_quantity=D(done),
        created_at=T0,
    )
    return OrderResolution(outcome=OrderResolutionOutcome.FOUND, order=order, fills=fills)


class FakeGateway:
    def __init__(self, mode: str = "ok") -> None:
        self.mode = mode
        self.submits: list[dict[str, object]] = []
        self.cancels: list[str] = []
        self._n = 0

    def submit_limit(
        self, *, pair: Pair, side: Side, price: D, quantity: D, client_order_id: str
    ) -> SubmitAck:
        self.submits.append(
            {"side": side, "price": price, "quantity": quantity, "client_order_id": client_order_id}
        )
        if self.mode == "timeout":
            raise ExchangeTimeoutError("no answer")
        if self.mode == "reject":
            raise OrderRejectedError("invalid")
        self._n += 1
        return SubmitAck(
            exchange_order_id=f"btcidr-limit-{self._n}",
            client_order_id=client_order_id,
            pair=pair,
            side=side,
            order_type=OrderType.LIMIT,
            price=price,
            quantity=quantity,
            executed_quantity=D(0),
        )

    def cancel_order(self, *, pair: Pair, client_order_id: str) -> CancelAck:
        self.cancels.append(client_order_id)
        return CancelAck(
            exchange_order_id="x", client_order_id=client_order_id, executed_quantity=D(0)
        )


class FakeResolver:
    """Answers resolve_order from a dict keyed by exchange id or client id; default NOT_FOUND."""

    def __init__(self) -> None:
        self.answers: dict[str, OrderResolution] = {}

    def resolve_order(
        self, pair: Pair, *, order_id: str | None = None, client_order_id: str | None = None
    ) -> OrderResolution:
        key = order_id or client_order_id or ""
        return self.answers.get(
            key, OrderResolution(outcome=OrderResolutionOutcome.NOT_FOUND, detail="fake")
        )


class Rig:
    def __init__(
        self,
        mode: str = "ok",
        cfg: ExecutionConfig = CFG,
        store: SqliteExecutionStore | None = None,
        reentry: SqliteReentryStateStore | None = None,
    ) -> None:
        self.gateway = FakeGateway(mode)
        self.resolver = FakeResolver()
        self.ledger = OrderLedger()
        self.store = store or SqliteExecutionStore(":memory:")
        if reentry is None:
            reentry = SqliteReentryStateStore(":memory:")
            reentry.initialize(T0 - timedelta(hours=2))
        self.reentry = reentry
        self.manager = ExecutionManager(
            self.gateway, self.resolver, self.ledger, self.store, self.reentry, cfg
        )
