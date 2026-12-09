"""M7i: readable console output for the paper runner. Pure formatting + hooks; no network."""

import io
import logging
from collections import Counter
from datetime import UTC, datetime, timedelta

import pytest

from aate.domain.market import Pair
from aate.logging import Redactor, configure_logging
from aate.orchestration import Outcome, PairJournal, TickRecord
from aate.paper.console import (
    Console,
    format_banner,
    format_tick,
    format_wait,
    next_due,
    wib,
)

BTC = Pair(base="btc", quote="idr")
AT = datetime(2026, 12, 9, 11, 30, tzinfo=UTC)  # 18:30 WIB


def _record(outcome=Outcome.WAIT, reasons=("regime bukan TREND_UP",), **kw):  # noqa: ANN001, ANN003, ANN202
    pj = PairJournal(pair=BTC, outcome=outcome, reasons=reasons, strategy_id="trend_pullback")
    return TickRecord(now=AT, reconciliation_clean=True, pairs=(pj,), **kw)


def test_tick_block_is_plain_without_color_and_shows_key_facts() -> None:
    text = format_tick(_record(), index=3, totals=Counter(wait=3, tick=3), idr="Rp 900.000")
    assert "\033[" not in text
    assert "Tick #3" in text and "18:30:00 WIB" in text
    assert "btc_idr" in text and "WAIT" in text and "regime bukan TREND_UP" in text
    assert "rekonsiliasi: OK" in text and "Rp 900.000" in text


def test_long_reason_lists_are_clipped_and_blocked_entries_are_visible() -> None:
    reasons = tuple(f"alasan {i} " + "x" * 200 for i in range(5))
    text = format_tick(
        _record(Outcome.REJECTED, reasons, entries_blocked="daily loss breaker"),
        index=1,
        totals=Counter(),
    )
    assert "(+3 alasan lain)" in text and "entry diblokir: daily loss breaker" in text
    assert max(len(line) for line in text.splitlines()) < 140


def test_color_only_when_requested() -> None:
    assert "\033[" in format_tick(_record(), index=1, totals=Counter(), color=True)


def test_countdown_and_clock_helpers() -> None:
    assert format_wait(751) == "12:31" and format_wait(-5) == "00:00"
    assert wib(AT) == "18:30:00"
    just_after = AT + timedelta(seconds=5)
    assert next_due(just_after, 20) == AT + timedelta(seconds=20)
    assert next_due(AT + timedelta(seconds=25), 20) == AT + timedelta(minutes=15, seconds=20)


def test_banner_names_mode_and_recovery_issues() -> None:
    kw = dict(
        pairs=["btc_idr"], state_dir="data/paper", margin_seconds=20.0,
        started_at=AT, first_tick=AT,
    )  # fmt: skip
    ok = format_banner(research=True, issues=[], **kw)
    assert "RISET" in ok and "btc_idr" in ok and "Ctrl+C" in ok
    bad = format_banner(research=False, issues=["order tak dikenal"], **kw)
    assert "validated" in bad and "order tak dikenal" in bad


def test_console_counts_ticks_and_never_raises_from_the_hook() -> None:
    out = io.StringIO()
    c = Console(
        out, color=False, interactive=False, wall_now=lambda: AT, margin_seconds=20,
        account_fn=lambda: ("Rp 1", ""),
    )  # fmt: skip
    c.on_record(_record())
    c.on_record(_record(Outcome.SUBMITTED))
    assert "Tick #2" in out.getvalue() and "submitted=1" in out.getvalue()

    def boom() -> tuple[str, str]:
        raise RuntimeError("no account")

    broken = Console(
        io.StringIO(), color=False, interactive=False, wall_now=lambda: AT,
        margin_seconds=20, account_fn=boom,
    )  # fmt: skip
    broken.on_record(_record())  # must not raise


def test_interactive_sleep_shows_countdown_and_stops_early() -> None:
    out = io.StringIO()
    c = Console(out, color=False, interactive=True, wall_now=lambda: AT, margin_seconds=20)
    calls = {"n": 0}

    def stop() -> bool:
        calls["n"] += 1
        return calls["n"] > 1

    c.sleep(60, stop)  # returns after one display step, not after 60 s
    assert "tick berikutnya" in out.getvalue() and "lagi" in out.getvalue()
    c.print("next block")
    assert "\r\033[2K" in out.getvalue()  # the countdown line is cleared before real output


def test_non_interactive_sleep_prints_nothing() -> None:
    out = io.StringIO()
    c = Console(out, color=False, interactive=False, wall_now=lambda: AT, margin_seconds=20)
    c.sleep(0.01, lambda: False)
    assert out.getvalue() == ""


@pytest.fixture
def _restore_logging():  # noqa: ANN202
    yield
    configure_logging()


def test_pretty_log_collapses_rejected_lists_and_still_redacts(_restore_logging) -> None:  # noqa: ANN001
    buf = io.StringIO()
    red = Redactor()
    red.register("S3CR3T")
    configure_logging(pretty=True, stream=buf, color=False, redactor=red)
    log = logging.getLogger("aate.exchange.indodax.public")
    rejected = [{"key": "k", "reason": f"pair p{i}_idr: bad symbol"} for i in range(27)]
    log.warning("pairs: 27 record(s) rejected", extra={"rejected": rejected})
    log.info(
        "reconciliation clean", extra={"discrepancies": {}, "open_orders": 0, "api_key": "S3CR3T"}
    )
    log.info("token S3CR3T in text")
    text = buf.getvalue()
    lines = text.strip().splitlines()
    assert len(lines) == 4 and "(+25 lagi)" in text and "WARN" in lines[0]
    assert "S3CR3T" not in text and "discrepancies" not in text  # empty fields dropped
    assert "{" not in lines[0]  # no raw JSON blob for the bulk list
