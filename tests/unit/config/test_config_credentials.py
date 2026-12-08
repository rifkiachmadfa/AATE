from pathlib import Path

import pytest

from aate.config import IndodaxCredentials, load_credentials
from aate.domain import ConfigError

KEY = "AATE_INDODAX_API_KEY"
SECRET = "AATE_INDODAX_API_SECRET"
KEY_VALUE = "key-value-ABC123"
SECRET_VALUE = "secret-value-XYZ789"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(KEY, raising=False)
    monkeypatch.delenv(SECRET, raising=False)


def test_no_credentials_means_public_only() -> None:
    creds = load_credentials(env_file=None)
    assert creds.configured is False
    assert creds.secret_values() == []


def test_credentials_load_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(KEY, KEY_VALUE)
    monkeypatch.setenv(SECRET, SECRET_VALUE)
    creds = load_credentials(env_file=None)
    assert creds.configured is True
    assert creds.secret_values() == [KEY_VALUE, SECRET_VALUE]


def test_empty_values_are_treated_as_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(KEY, "")
    monkeypatch.setenv(SECRET, "  ")
    assert load_credentials(env_file=None).configured is False


@pytest.mark.parametrize("only", [KEY, SECRET])
def test_only_one_of_key_or_secret_is_an_error(
    monkeypatch: pytest.MonkeyPatch, only: str
) -> None:
    monkeypatch.setenv(only, "something-long-enough")
    with pytest.raises(ConfigError, match="set together"):
        load_credentials(env_file=None)


def test_secrets_not_exposed_by_repr_or_str(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(KEY, KEY_VALUE)
    monkeypatch.setenv(SECRET, SECRET_VALUE)
    creds = load_credentials(env_file=None)
    for text in (repr(creds), str(creds), creds.model_dump_json()):
        assert KEY_VALUE not in text
        assert SECRET_VALUE not in text


def test_credentials_load_from_dotenv_file(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(f"{KEY}={KEY_VALUE}\n{SECRET}={SECRET_VALUE}\nOTHER=1\n", encoding="utf-8")
    creds = load_credentials(env_file=env_file)
    assert creds.secret_values() == [KEY_VALUE, SECRET_VALUE]


def test_error_message_does_not_echo_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(KEY, KEY_VALUE)
    with pytest.raises(ConfigError) as info:
        load_credentials(env_file=None)
    assert KEY_VALUE not in str(info.value)


def test_credentials_are_frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(KEY, KEY_VALUE)
    monkeypatch.setenv(SECRET, SECRET_VALUE)
    creds = IndodaxCredentials(_env_file=None)  # type: ignore[call-arg]
    with pytest.raises(ValueError):
        creds.api_key = None  # type: ignore[misc]
