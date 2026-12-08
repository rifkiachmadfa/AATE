"""Opt-in LIVE check of order submission (M3e): places ONE tiny real limit BUY far below the
market, looks it up, then cancels it. It is built so that it cannot realistically fill.

Run (needs a TAPI v2 key with View + Spot Trading, never withdrawal, and some free IDR):

    AATE_CONFIG=config/aate.toml AATE_INDODAX_API_KEY=... AATE_INDODAX_API_SECRET=... \\
    AATE_LIVE_ORDER_TEST=I_UNDERSTAND_THIS_PLACES_A_REAL_ORDER \\
        pytest -m integration tests/integration/test_exchange_indodax_trade_live.py -v -s

Optional: AATE_LIVE_ORDER_PAIR (default btc_idr), AATE_LIVE_ORDER_MAX_IDR (default 50000, the
largest cash value the test may reserve). The order is priced at half the best bid and is always
cancelled in a ``finally`` block. It confirms what the docs leave open (ADR-018): POST body and
DELETE query signing, ``fullOrderId`` == ``Order.order_id``, lookup by client id, the answer to a
duplicate client order id, and that cancel ends in CANCELLED.
"""

import os
import time
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from typing import Any

import pytest

from aate.config import load_config, load_credentials
from aate.domain import (
    ExchangeProtocolError,
    OrderNotFoundError,
    OrderStatus,
    Pair,
    Side,
)
from aate.exchange.indodax import IndodaxPrivateReadClient, IndodaxPublicClient
from aate.exchange.indodax.trade import IndodaxTradeClient
from aate.exchange.private_source import assert_no_withdraw_permission

pytestmark = pytest.mark.integration

CONFIRM = "I_UNDERSTAND_THIS_PLACES_A_REAL_ORDER"


def _poll(call: Any, attempts: int = 8) -> Any:
    """Newly created orders may not be visible immediately (documented): retry reads only."""
    for _ in range(attempts):
        try:
            return call()
        except OrderNotFoundError:
            time.sleep(1)
    return call()


def test_place_look_up_and_cancel_one_far_from_market_order() -> None:
    if os.environ.get("AATE_LIVE_ORDER_TEST") != CONFIRM:
        pytest.skip("set AATE_LIVE_ORDER_TEST to the confirmation phrase to place a real order")
    path = os.environ.get("AATE_CONFIG")
    credentials = load_credentials()
    if not path or not credentials.configured:
        pytest.skip("needs AATE_CONFIG and AATE_INDODAX_API_KEY/SECRET")
    config = load_config(path)
    assert config.private_exchange is not None, "needs a [private_exchange] section"
    pair = Pair.parse(os.environ.get("AATE_LIVE_ORDER_PAIR", "btc_idr"))
    max_cash = Decimal(os.environ.get("AATE_LIVE_ORDER_MAX_IDR", "50000"))

    with IndodaxPublicClient(config.exchange) as public:
        info = next(p for p in public.get_pairs().pairs if p.pair == pair)
        assert info.trading_enabled, "pair is not tradable right now"
        rules = info.rules
        bid = public.get_order_book(pair).best_bid
    assert bid is not None
    price = rules.quantize_price(bid.price / 2, ROUND_DOWN)  # far below the market
    assert price > 0
    needed = max(rules.min_order_base, rules.min_order_quote * Decimal("1.05") / price)
    quantity = needed.quantize(Decimal(1).scaleb(-rules.volume_precision), rounding=ROUND_UP)
    assert rules.meets_minimums(price, quantity)
    cash = price * quantity
    assert cash <= max_cash, f"order would reserve {cash} IDR, above AATE_LIVE_ORDER_MAX_IDR"

    client_id = f"aatelive{int(time.time())}"  # alphanumeric, well under 36 characters
    print(f"\nplacing BUY {quantity} {pair} @ {price} (reserves {cash} IDR), id {client_id}")

    with (
        IndodaxPrivateReadClient(config.private_exchange, credentials) as reader,
        IndodaxTradeClient(
            config.private_exchange, credentials, live_orders_enabled=True
        ) as trader,
    ):
        account = reader.get_account()
        assert_no_withdraw_permission(account)
        assert account.can_trade, "the key has no Spot Trading permission"
        idr = account.balance_of("idr")
        assert idr is not None and idr.available >= cash, "not enough free IDR"

        placed = False
        try:
            ack = trader.submit_limit(
                pair=pair, side=Side.BUY, price=price, quantity=quantity, client_order_id=client_id
            )
            placed = True
            print("ack:", ack.exchange_order_id, "executed:", ack.executed_quantity)
            assert ack.executed_quantity == 0, "a far-from-market order should not execute"

            order = _poll(lambda: reader.get_order(pair, client_order_id=client_id))
            print("lookup by client id:", order.order_id, order.status.value)
            assert order.order_id == ack.exchange_order_id, "fullOrderId != Order.order_id"
            assert order.status is OrderStatus.OPEN
            assert any(
                o.order_id == ack.exchange_order_id for o in reader.get_open_orders(pair).orders
            )

            try:  # what does a duplicate client order id look like? (ADR-018 open question)
                trader.submit_limit(
                    pair=pair,
                    side=Side.BUY,
                    price=price,
                    quantity=quantity,
                    client_order_id=client_id,
                )
            except ExchangeProtocolError as exc:
                print("duplicate client id ->", exc)
            else:
                pytest.fail("a duplicate client order id was accepted")
        finally:
            if placed:
                cancel = trader.cancel_order(pair=pair, client_order_id=client_id)
                print(
                    "cancel ack:", cancel.exchange_order_id, "executed:", cancel.executed_quantity
                )

        final = _poll(lambda: reader.get_order(pair, client_order_id=client_id))
        for _ in range(8):
            if final.status is OrderStatus.CANCELLED:
                break
            time.sleep(1)
            final = reader.get_order(pair, client_order_id=client_id)
        print("final status:", final.status.value)
        assert final.status is OrderStatus.CANCELLED
        assert all(o.order_id != final.order_id for o in reader.get_open_orders(pair).orders)
