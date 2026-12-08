"""Base class for immutable domain models."""

from pydantic import BaseModel, ConfigDict


class DomainModel(BaseModel):
    """Frozen model that forbids unknown fields."""

    model_config = ConfigDict(frozen=True, extra="forbid")
