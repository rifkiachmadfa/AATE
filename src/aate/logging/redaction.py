"""Credential redaction for logs.

Two layers: (1) values under sensitive KEYS are replaced; (2) any registered secret VALUE is
scrubbed from free text, so a secret cannot leak through a message, argument or traceback.
"""

from collections.abc import Mapping
from typing import Any

from pydantic import SecretBytes, SecretStr

REDACTED = "***REDACTED***"

_EXACT_KEYS = frozenset({"key", "sign", "secret", "token", "password", "passwd", "authorization"})
_SUBSTRING_KEYS = (
    "secret",
    "password",
    "passwd",
    "token",
    "signature",
    "api_key",
    "apikey",
    "authorization",
    "private_key",
)


def is_sensitive_key(name: str) -> bool:
    normalized = name.strip().lower().replace("-", "_").replace(" ", "_")
    return normalized in _EXACT_KEYS or any(part in normalized for part in _SUBSTRING_KEYS)


class Redactor:
    """Holds registered secret values and redacts arbitrary data structures."""

    def __init__(self) -> None:
        self._secrets: set[str] = set()

    def register(self, secret: str | SecretStr) -> None:
        value = secret.get_secret_value() if isinstance(secret, SecretStr) else secret
        if value:
            self._secrets.add(value)

    def scrub_text(self, text: str) -> str:
        # Longest first so a secret that contains another secret is fully replaced.
        for secret in sorted(self._secrets, key=len, reverse=True):
            text = text.replace(secret, REDACTED)
        return text

    def redact(self, value: Any) -> Any:
        """Return a JSON-friendly copy of value with sensitive data removed."""
        if isinstance(value, SecretStr | SecretBytes):
            return REDACTED
        if isinstance(value, Mapping):
            return {
                str(k): REDACTED if is_sensitive_key(str(k)) else self.redact(v)
                for k, v in value.items()
            }
        if isinstance(value, list | tuple | set | frozenset):
            return [self.redact(item) for item in value]
        if isinstance(value, str):
            return self.scrub_text(value)
        if value is None or isinstance(value, bool | int | float):
            return value
        return self.scrub_text(str(value))
