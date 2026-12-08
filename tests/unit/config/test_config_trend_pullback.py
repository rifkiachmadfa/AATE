"""[trend_pullback] and [reentry]: required values, relations and history fit (M2c)."""

from pathlib import Path

import pytest

from aate.config import AppConfig, load_config
from aate.domain import ConfigError

EXAMPLE = Path(__file__).resolve().parents[3] / "config" / "aate.example.toml"
FULL = EXAMPLE.read_text(encoding="utf-8").replace("CHANGE_ME", "0.3")


def _keys(section: str) -> list[str]:
    body = FULL.split(f"\n[{section}]\n")[1].split("\n[")[0]
    return [line.split("=")[0].strip() for line in body.splitlines() if line[:1].isalpha()]


def _load(tmp_path: Path, text: str) -> AppConfig:
    path = tmp_path / "aate.toml"
    path.write_text(text, encoding="utf-8")
    return load_config(path)


def _without_section(name: str) -> str:
    head, tail = FULL.split(f"\n[{name}]\n")
    return head + "\n[" + tail.split("\n[", 1)[1]


def test_example_loads(tmp_path: Path) -> None:
    cfg = _load(tmp_path, FULL)
    assert cfg.trend_pullback is not None and cfg.reentry is not None
    assert len(_keys("trend_pullback")) == 9 and len(_keys("reentry")) == 3


@pytest.mark.parametrize(
    ("section", "key"),
    [(s, k) for s in ("trend_pullback", "reentry") for k in _keys(s)],
)
def test_every_value_is_required(tmp_path: Path, section: str, key: str) -> None:
    head, tail = FULL.split(f"\n[{section}]\n")
    body, rest = tail.split("\n[", 1)
    kept = "\n".join(x for x in body.splitlines() if x.split("=")[0].strip() != key)
    with pytest.raises(ConfigError, match=key):
        _load(tmp_path, f"{head}\n[{section}]\n{kept}\n[{rest}")


@pytest.mark.parametrize(
    ("old", "new", "match"),
    [
        ("min_pullback_depth_atr = 1.0", "min_pullback_depth_atr = 4.0", "min_pullback"),
        ("pullback_max_candles = 16", "pullback_max_candles = 48", "pullback_max"),
        ("setup_valid_candles = 2", "setup_valid_candles = 0", "setup_valid"),
        ("stop_out_cooldown_candles = 8", "stop_out_cooldown_candles = 0", "stop_out"),
        ("impulse_lookback_candles = 48", "impulse_lookback_candles = 499", "needs 501"),
        ("setup_valid_candles = 2", "setup_valid_candles = 352", "needs 501"),
        ('"data/strategy_state.sqlite"', '"data/./history.sqlite"', "must differ"),
    ],
)
def test_invalid_values_abort_startup(tmp_path: Path, old: str, new: str, match: str) -> None:
    assert old in FULL
    with pytest.raises(ConfigError, match=match):
        _load(tmp_path, FULL.replace(old, new))


@pytest.mark.parametrize("section", ["reentry", "regime"])
def test_required_sections(tmp_path: Path, section: str) -> None:
    with pytest.raises(ConfigError, match=section):
        _load(tmp_path, _without_section(section))
