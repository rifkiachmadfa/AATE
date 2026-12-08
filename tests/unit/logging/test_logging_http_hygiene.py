import logging
from collections.abc import Iterator

import httpx
import pytest
import respx

from aate.logging import configure_logging


@pytest.fixture(autouse=True)
def _restore_levels() -> Iterator[None]:
    names = ("httpx", "httpcore")
    saved = {n: logging.getLogger(n).level for n in names}
    yield
    for n, level in saved.items():
        logging.getLogger(n).setLevel(level)


def test_configure_logging_caps_http_libraries_at_warning() -> None:
    logging.getLogger("httpx").setLevel(logging.DEBUG)
    logging.getLogger("httpcore").setLevel(logging.NOTSET)
    configure_logging(level="DEBUG")
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING


def test_stricter_existing_level_is_kept() -> None:
    logging.getLogger("httpx").setLevel(logging.ERROR)
    configure_logging()
    assert logging.getLogger("httpx").level == logging.ERROR


def test_request_urls_do_not_reach_any_handler() -> None:
    configure_logging(level="DEBUG")
    records: list[logging.LogRecord] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    root = logging.getLogger()
    handler = Capture(level=logging.DEBUG)
    old_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        with respx.mock(base_url="https://exchange.test") as router:
            router.get("/secret-path").mock(return_value=httpx.Response(200, json={}))
            httpx.get("https://exchange.test/secret-path?token=abc123")
    finally:
        root.removeHandler(handler)
        root.setLevel(old_level)
    rendered = " ".join(r.getMessage() for r in records)
    assert "secret-path" not in rendered and "abc123" not in rendered
