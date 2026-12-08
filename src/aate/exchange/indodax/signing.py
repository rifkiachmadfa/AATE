"""Request signing for Indodax Trade API v2 (HMAC-SHA256 over the exact query string).

Pure functions, no network and no clock. The query string that is signed MUST be byte-for-byte
the one that is sent, so values are restricted to a character set that URL encoding never alters.
"""

import hashlib
import hmac
import re
from collections.abc import Sequence
from urllib.parse import urlencode

from aate.domain.errors import DataValidationError

_SAFE_VALUE = re.compile(r"[A-Za-z0-9_.\-]{1,128}")


def build_query(
    params: Sequence[tuple[str, str]], *, timestamp_ms: int, recv_window_ms: int
) -> str:
    """Return ``k=v&...&timestamp=..&recvWindow=..`` with values validated as URL-safe."""
    if timestamp_ms <= 0 or recv_window_ms <= 0:
        raise DataValidationError("timestamp and recvWindow must be positive")
    pairs: list[tuple[str, str]] = []
    for key, value in params:
        if not _SAFE_VALUE.fullmatch(value):
            raise DataValidationError(f"parameter {key!r} contains characters that are not allowed")
        pairs.append((key, value))
    pairs.append(("timestamp", str(timestamp_ms)))
    pairs.append(("recvWindow", str(recv_window_ms)))
    query = urlencode(pairs, safe="")
    # Guard the invariant the signature depends on: encoding must not have altered anything.
    if query != "&".join(f"{k}={v}" for k, v in pairs):
        raise DataValidationError("query string changed under URL encoding; refusing to sign")
    return query


def sign(secret: str, query: str) -> str:
    """HMAC-SHA256 hex digest of ``query`` keyed with the API secret."""
    return hmac.new(secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256).hexdigest()
