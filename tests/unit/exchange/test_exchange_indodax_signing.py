import pytest

from aate.domain import DataValidationError
from aate.exchange.indodax.signing import build_query, sign

# Example from the official Trade API v2 docs (a published sample key pair, not a real account).
DOC_SECRET = "f60617a68fcce028f0a90bc9eb765d17379eb548cc935c01a7ee3186eecf870e9b68f27a31bcfe8d"
DOC_QUERY = "symbol=btcidr&limit=100&timestamp=1578304294000&recvWindow=5000"
DOC_SIGNATURE = "58b503019a8f2754af7097b4d981913a8dca9e5cb2b408061cbd48736a940558"


def test_query_matches_official_example() -> None:
    query = build_query(
        [("symbol", "btcidr"), ("limit", "100")], timestamp_ms=1578304294000, recv_window_ms=5000
    )
    assert query == DOC_QUERY


def test_signature_matches_official_example() -> None:
    assert sign(DOC_SECRET, DOC_QUERY) == DOC_SIGNATURE


def test_no_params_still_carries_timestamp_and_window() -> None:
    assert build_query([], timestamp_ms=10, recv_window_ms=5) == "timestamp=10&recvWindow=5"


@pytest.mark.parametrize("bad", ["a b", "a&b=c", "a=b", "a/b", "é", "", "a" * 129, "a%20b", "a+b"])
def test_unsafe_values_are_refused(bad: str) -> None:
    with pytest.raises(DataValidationError):
        build_query([("symbol", bad)], timestamp_ms=1, recv_window_ms=1)


@pytest.mark.parametrize("ts,win", [(0, 5000), (-1, 5000), (1, 0), (1, -5)])
def test_non_positive_timing_is_refused(ts: int, win: int) -> None:
    with pytest.raises(DataValidationError):
        build_query([], timestamp_ms=ts, recv_window_ms=win)


def test_signature_depends_on_secret_and_query() -> None:
    assert sign("other", DOC_QUERY) != DOC_SIGNATURE
    assert sign(DOC_SECRET, DOC_QUERY + "&x=1") != DOC_SIGNATURE
