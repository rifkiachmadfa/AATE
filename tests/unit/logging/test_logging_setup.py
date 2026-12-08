import asyncio
import io
import json
import logging
from collections.abc import Iterator

import pytest

from aate.logging import (
    REDACTED,
    JsonFormatter,
    Redactor,
    TextFormatter,
    configure_logging,
    correlation_scope,
    get_correlation_id,
    get_logger,
)

SECRET = "super-secret-token-value-42"


@pytest.fixture
def stream() -> Iterator[io.StringIO]:
    buf = io.StringIO()
    yield buf
    # leave a harmless handler behind so other tests never write to a closed stream
    configure_logging(stream=io.StringIO())


def _lines(buf: io.StringIO) -> list[dict[str, object]]:
    return [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]


def test_json_line_has_core_fields(stream: io.StringIO) -> None:
    configure_logging(level="INFO", json_output=True, stream=stream)
    get_logger("unit").info("hello %s", "world", extra={"pair": "btc_idr"})
    (line,) = _lines(stream)
    assert line["message"] == "hello world"
    assert line["level"] == "INFO"
    assert line["logger"] == "aate.unit"
    assert line["fields"] == {"pair": "btc_idr"}
    assert str(line["ts"]).endswith("+00:00")
    assert line["correlation_id"] is None


def test_level_filters_messages(stream: io.StringIO) -> None:
    configure_logging(level="WARNING", stream=stream)
    log = get_logger("unit")
    log.info("hidden")
    log.warning("shown")
    assert [line["message"] for line in _lines(stream)] == ["shown"]


def test_correlation_id_in_scope_and_restored(stream: io.StringIO) -> None:
    configure_logging(stream=stream)
    log = get_logger("unit")
    with correlation_scope() as outer:
        log.info("one")
        with correlation_scope("inner-id") as inner:
            log.info("two")
            assert inner == "inner-id"
        assert get_correlation_id() == outer
        log.info("three")
    log.info("four")
    ids = [line["correlation_id"] for line in _lines(stream)]
    assert ids == [outer, "inner-id", outer, None]
    assert outer and len(str(outer)) == 32


def test_correlation_id_isolated_between_async_tasks() -> None:
    seen: dict[str, str | None] = {}

    async def worker(name: str) -> None:
        with correlation_scope(name):
            await asyncio.sleep(0)
            seen[name] = get_correlation_id()

    async def main() -> None:
        await asyncio.gather(worker("a"), worker("b"))

    asyncio.run(main())
    assert seen == {"a": "a", "b": "b"}
    assert get_correlation_id() is None


def test_secret_never_appears_in_any_part_of_json_output(stream: io.StringIO) -> None:
    red = configure_logging(stream=stream)
    red.register(SECRET)
    log = get_logger("unit")
    log.info("msg contains %s", SECRET)
    log.info("fixed", extra={"detail": f"x {SECRET} y", "Sign": "abcdef", "api_key": SECRET})
    try:
        raise RuntimeError(f"request failed with {SECRET}")
    except RuntimeError:
        log.exception("boom")
    out = stream.getvalue()
    assert SECRET not in out
    assert "abcdef" not in out
    assert REDACTED in out
    assert "exception" in _lines(stream)[-1]


def test_text_format_is_also_redacted(stream: io.StringIO) -> None:
    red = configure_logging(json_output=False, stream=stream)
    red.register(SECRET)
    with correlation_scope("cid-1"):
        get_logger("unit").error("bad %s", SECRET, extra={"secret": SECRET})
    out = stream.getvalue()
    assert SECRET not in out
    assert "[cid-1]" in out
    assert "ERROR aate.unit" in out


def test_configure_is_idempotent(stream: io.StringIO) -> None:
    configure_logging(stream=stream)
    configure_logging(stream=stream)
    get_logger("unit").info("once")
    assert len(_lines(stream)) == 1


def test_shared_redactor_can_be_passed_in(stream: io.StringIO) -> None:
    red = Redactor()
    red.register(SECRET)
    returned = configure_logging(redactor=red, stream=stream)
    assert returned is red
    get_logger("unit").info(SECRET)
    assert SECRET not in stream.getvalue()


@pytest.mark.parametrize("formatter_cls", [JsonFormatter, TextFormatter])
def test_bad_format_args_do_not_crash_formatters(formatter_cls: type[logging.Formatter]) -> None:
    # Formatter is exercised directly: pytest's own capture handler deliberately re-raises
    # logging errors, which would mask what this test is about.
    record = logging.LogRecord(
        "aate.unit", logging.INFO, __file__, 1, "needs two %s %s", ("only-one",), None
    )
    out = formatter_cls(Redactor()).format(record)  # type: ignore[call-arg]
    assert "needs two %s %s" in out


def test_get_logger_namespaces() -> None:
    assert get_logger("x").name == "aate.x"
    assert get_logger("aate.y").name == "aate.y"
    assert get_logger("aate").name == "aate"
