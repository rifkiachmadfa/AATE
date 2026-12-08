"""Exchange credentials.

Secrets are read from the environment (or a git-ignored .env), never from files in the repo.
"""

from pathlib import Path
from typing import Any, Self

from pydantic import SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from aate.config.loader import format_validation_error
from aate.domain.errors import ConfigError


class IndodaxCredentials(BaseSettings):
    """API key and secret. Both unset means public-data-only mode; setting only one is an error."""

    model_config = SettingsConfigDict(
        env_prefix="AATE_INDODAX_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
    )

    api_key: SecretStr | None = None
    api_secret: SecretStr | None = None

    @field_validator("api_key", "api_secret", mode="before")
    @classmethod
    def _empty_is_unset(cls, value: Any) -> Any:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @model_validator(mode="after")
    def _both_or_neither(self) -> Self:
        if (self.api_key is None) != (self.api_secret is None):
            raise ValueError("api_key and api_secret must be set together")
        return self

    @property
    def configured(self) -> bool:
        return self.api_key is not None and self.api_secret is not None

    def secret_values(self) -> list[str]:
        """Raw secret strings, intended only for registering with the log redactor."""
        values = []
        if self.api_key is not None:
            values.append(self.api_key.get_secret_value())
        if self.api_secret is not None:
            values.append(self.api_secret.get_secret_value())
        return values


def load_credentials(env_file: str | Path | None = ".env") -> IndodaxCredentials:
    """Load credentials from the environment (and optional dotenv file)."""
    try:
        return IndodaxCredentials(_env_file=env_file)
    except ValidationError as exc:
        raise ConfigError(f"invalid credentials: {format_validation_error(exc)}") from exc
