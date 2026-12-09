"""M8b/M8c: pilot guard, shadow sink, halt file, arming. Fail-closed cases first."""

import json
from decimal import Decimal as D

import pytest
from live_helpers import BTC, _app, paper, pilot

from aate.config import PilotConfig
from aate.domain.enums import Side
from aate.domain.errors import ConfigError, OrderRejectedError
from aate.domain.market import Pair
from aate.live import GuardedGateway, HaltController, ShadowGateway, arming_phrase
from aate.live.cli import check_arming
from aate.live.runner import Mode

ETH = Pair.parse("eth_idr")


class Recorder:
    def __init__(self) -> None:
        self.sent: list[tuple] = []

    def submit_limit(self, **kw):  # noqa: ANN003, ANN201
        self.sent.append(("submit", kw["side"], kw["pair"].id))
        return "ack"

    def cancel_order(self, **kw):  # noqa: ANN003, ANN201
        self.sent.append(("cancel", kw["client_order_id"]))
        return "cancelled"


def _guard(tmp_path, exposure=D(0), entries=1, **over):  # noqa: ANN001, ANN201
    inner, halt = Recorder(), HaltController(tmp_path)
    g = GuardedGateway(inner, pilot(**over), halt)
    g.bind(lambda exclude: exposure, lambda: entries)
    return g, inner, halt


def _buy(g, pair=BTC, price=100_000, qty="1", cid="c1"):  # noqa: ANN001, ANN201
    return g.submit_limit(
        pair=pair, side=Side.BUY, price=D(price), quantity=D(qty), client_order_id=cid
    )


def test_buy_inside_limits_passes(tmp_path) -> None:
    g, inner, _ = _guard(tmp_path)
    assert _buy(g) == "ack"
    assert inner.sent == [("submit", Side.BUY, "btc_idr")]


@pytest.mark.parametrize(
    ("kwargs", "buy", "text"),
    [
        ({}, {"pair": ETH}, "whitelist"),
        ({}, {"qty": "4"}, "exceeds pilot max"),  # 400k > 300k
        ({"exposure": D(300_000)}, {"qty": "2.5"}, "allocation cap"),  # 300k + 250k > 500k
        ({"entries": 4}, {}, "entry cap"),  # 4 > 3/day
    ],
)
def test_buy_outside_limits_is_refused_and_never_reaches_the_exchange(
    tmp_path, kwargs, buy, text
) -> None:
    g, inner, _ = _guard(tmp_path, **kwargs)
    with pytest.raises(OrderRejectedError, match=text):
        _buy(g, **buy)
    assert inner.sent == []


def test_unbound_guard_and_unreadable_exposure_fail_closed(tmp_path) -> None:
    inner = Recorder()
    g = GuardedGateway(inner, pilot(), HaltController(tmp_path))
    with pytest.raises(OrderRejectedError, match="not bound"):
        _buy(g)
    g.bind(lambda e: (_ for _ in ()).throw(KeyError("x")), lambda: 1)
    with pytest.raises(OrderRejectedError, match="cannot determine"):
        _buy(g)
    assert inner.sent == []


def test_halt_blocks_buys_but_never_sells_or_cancels(tmp_path) -> None:
    g, inner, halt = _guard(tmp_path)
    halt.halt("operator", "manual")
    with pytest.raises(OrderRejectedError, match="halted"):
        _buy(g)
    g.submit_limit(
        pair=ETH, side=Side.SELL, price=D(1), quantity=D(1), client_order_id="x1"
    )  # protection works even for a pair outside the whitelist
    g.cancel_order(pair=BTC, client_order_id="c1")
    assert [s[0] for s in inner.sent] == ["submit", "cancel"]


def test_halt_file_is_persistent_first_reason_wins_and_resume_clears(tmp_path) -> None:
    h = HaltController(tmp_path)
    assert h.gate() is None
    h.halt("first", "manual")
    h.halt("second", "auto:x")
    assert HaltController(tmp_path).status().reason == "first"  # a fresh object = a restart
    assert "halted" in (HaltController(tmp_path).gate() or "")
    h.resume()
    assert h.gate() is None


def test_corrupt_halt_file_means_halted(tmp_path) -> None:
    (tmp_path / "halt.json").write_text("{not json")
    assert HaltController(tmp_path).status().halted is True
    (tmp_path / "halt.json").write_text(json.dumps({"halted": False}))
    assert HaltController(tmp_path).status().halted is True  # only a missing file is "not halted"


def test_shadow_gateway_logs_and_rejects_so_nothing_is_unknown(tmp_path) -> None:
    sh = ShadowGateway(tmp_path / "shadow.jsonl")
    g = GuardedGateway(sh, pilot(), HaltController(tmp_path))
    g.bind(lambda e: D(0), lambda: 1)
    with pytest.raises(OrderRejectedError, match="shadow"):
        _buy(g)
    line = json.loads((tmp_path / "shadow.jsonl").read_text().splitlines()[0])
    assert (line["pair"], line["side"], line["price"]) == ("btc_idr", "buy", "100000")


def test_pilot_config_has_no_defaults_and_checks_relations() -> None:
    with pytest.raises(ValueError):
        PilotConfig.model_validate({"pairs": ["btc_idr"]})  # every value is required
    with pytest.raises(ValueError, match="IDR"):
        pilot(pairs=("btc_usdt",))
    with pytest.raises(ValueError, match="exceeds pilot.allocation_cap"):
        pilot(max_order_notional_quote="600000")
    with pytest.raises(ValueError, match="hard_cap"):
        app = _app(pilot=pilot(max_entries_per_day=9), paper=paper())
        type(app).model_validate(app.model_dump())


def test_arming_phrase_binds_to_the_config(tmp_path) -> None:
    app = _app(pilot=pilot(), paper=paper())
    assert arming_phrase(app) == arming_phrase(app)
    edited = app.model_copy(update={"pilot": pilot(allocation_cap_quote="900000")})
    assert arming_phrase(edited) != arming_phrase(app)


def test_live_needs_switch_and_exact_phrase(tmp_path) -> None:
    app = _app(pilot=pilot(), paper=paper())
    on = app.model_copy(
        update={"execution": app.execution.model_copy(update={"live_orders_enabled": True})}
    )
    assert check_arming(on, False, None) is Mode.SHADOW  # default is shadow
    with pytest.raises(ConfigError, match="--live"):
        check_arming(on, False, "ARM")
    off = app.model_copy(
        update={"execution": app.execution.model_copy(update={"live_orders_enabled": False})}
    )
    with pytest.raises(ConfigError, match="live_orders_enabled"):
        check_arming(off, True, arming_phrase(off))
    with pytest.raises(ConfigError, match="arming phrase"):
        check_arming(on, True, None)
    with pytest.raises(ConfigError, match="arming phrase"):
        check_arming(on, True, "ARM-LIVE-wrong")
    assert check_arming(on, True, arming_phrase(on)) is Mode.LIVE
