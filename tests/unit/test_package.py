import importlib

import pytest

import aate

SUBPACKAGES = [
    "aate.config",
    "aate.logging",
    "aate.domain",
    "aate.exchange",
    "aate.exchange.indodax",
    "aate.reconciliation",
]


def test_version_is_defined() -> None:
    assert aate.__version__


@pytest.mark.parametrize("name", SUBPACKAGES)
def test_subpackage_imports(name: str) -> None:
    assert importlib.import_module(name) is not None
