"""Opt-in live checks of the READ-ONLY private adapter against the real Indodax Trade API v2.

Run with (needs a dedicated TAPI v2 key with View [+ Spot Trading]; never withdrawal):

    AATE_CONFIG=config/aate.toml AATE_INDODAX_API_KEY=... AATE_INDODAX_API_SECRET=... \
        pytest -m integration tests/integration/test_exchange_indodax_private_live.py -v

Only GET requests to read endpoints are issued; nothing is placed, cancelled or withdrawn.
They were NOT run in the development sandbox (no network access to indodax.com). They exist to
confirm points the official documentation leaves open or inconsistent:
  - get-order accepts exactly one of orderId / origClientOrderId (the docs list both as mandatory
    in the table but say "either" in the note);
  - an empty history/trades result is {"data": []} rather than {"data": null};
  - openOrders (no symbol) returns a bare array with `fullOrderId` on every record;
  - timestamps are milliseconds and the local clock is within recvWindow.
"""

import os
from collections.abc import Iterator

import pytest

from aate.config import load_config, load_credentials
from aate.domain import OrderNotFoundError, Pair
from aate.exchange.indodax import IndodaxPrivateReadClient
from aate.exchange.private_source import assert_no_withdraw_permission
from aate.reconciliation import ExpectedState, Reconciler, ReconciliationStatus

pytestmark = pytest.mark.integration

BTC = Pair.parse("btc_idr")


@pytest.fixture(scope="module")
def client() -> Iterator[IndodaxPrivateReadClient]:
    path = os.environ.get("AATE_CONFIG")
    if not path:
        pytest.skip("set AATE_CONFIG to a valid config file to run live tests")
    config = load_config(path)
    credentials = load_credentials()
    if config.private_exchange is None or not credentials.configured:
        pytest.skip("needs a [private_exchange] section and AATE_INDODAX_API_KEY/SECRET")
    with IndodaxPrivateReadClient(config.private_exchange, credentials) as c:
        yield c


def test_account_reports_permissions_and_no_withdraw(client: IndodaxPrivateReadClient) -> None:
    account = client.get_account()
    assert_no_withdraw_permission(account)  # a withdraw-capable key must fail here
    assert account.balance_of("idr") is not None


def test_open_orders_parse_without_rejections(client: IndodaxPrivateReadClient) -> None:
    snapshot = client.get_open_orders()
    assert snapshot.rejected == (), snapshot.rejected[:3]


def test_empty_or_real_history_and_trades_parse(client: IndodaxPrivateReadClient) -> None:
    history = client.get_order_history(BTC)
    trades = client.get_trades(BTC)
    assert history.rejected == () and trades.rejected == ()


def test_get_order_with_unknown_client_id_is_not_found(client: IndodaxPrivateReadClient) -> None:
    with pytest.raises(OrderNotFoundError):
        client.get_order(BTC, client_order_id="aate-live-test-does-not-exist")


def test_fresh_reconciliation_reports_a_verdict(client: IndodaxPrivateReadClient) -> None:
    report = Reconciler(client).reconcile(ExpectedState())
    # CLEAN only if the account has no open orders; otherwise MISMATCH. UNKNOWN means a defect.
    assert report.status in (ReconciliationStatus.CLEAN, ReconciliationStatus.MISMATCH), (
        report.discrepancies
    )
