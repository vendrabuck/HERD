import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.services.managed import (
    RESERVED_NAME_REFUSAL,
    ManagedBy,
    is_reserved_name,
    shape_refusal,
)

SecretType = Literal["api_key", "ssh_key", "password", "token", "generic"]

# The fixed refusal of a name holding a NUL character, which a PostgreSQL text
# column does not take (a 422 message; never the submitted value).
NAME_NUL_REFUSAL = "name must not contain a NUL character"


class _SecretFields(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    type: SecretType = "generic"
    description: str | None = Field(default=None, max_length=1024)
    data: dict[str, str] = Field(min_length=1)

    @field_validator("name")
    @classmethod
    def _refuse_a_nul_in_the_name(cls, name: str) -> str:
        """Both creates: a name is stored in a text column, so a NUL in it is a 422
        here rather than a database error at the insert."""
        if "\x00" in name:
            raise ValueError(NAME_NUL_REFUSAL)
        return name


class SecretCreate(_SecretFields):
    """The admin create. A name that starts with a prefix a managing service owns
    (`RESERVED_NAME_PREFIXES`, issue #1650) is refused, so such a name is only ever
    a managed secret's."""

    @field_validator("name")
    @classmethod
    def _refuse_a_reserved_name(cls, name: str) -> str:
        if is_reserved_name(name):
            raise ValueError(RESERVED_NAME_REFUSAL)
        return name


class InternalSecretCreate(_SecretFields):
    """`POST /internal/secrets` (issue #1650): a secret a service manages. The
    manager is one of the fixed names in `ManagedBy`, never free text, and the
    secret must have that manager's shape (`MANAGED_SECRET_SHAPES`: the name
    prefix, the type, and the exact data keys); a mismatch is a 422 whose message
    is fixed text."""

    managed_by: ManagedBy

    @model_validator(mode="after")
    def _has_the_managers_shape(self) -> "InternalSecretCreate":
        refusal = shape_refusal(self.managed_by, self.name, self.type, set(self.data))
        if refusal is not None:
            raise ValueError(refusal)
        return self


class SecretUpdate(BaseModel):
    type: SecretType | None = None
    description: str | None = Field(default=None, max_length=1024)
    # When present, the payload is re-encrypted wholesale; there is no partial
    # field merge (the plaintext is one blob, ADR 0003 decision point 2).
    data: dict[str, str] | None = Field(default=None, min_length=1)


class SecretResponse(BaseModel):
    """Metadata only; plaintext is never carried on this shape."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    type: str
    description: str | None
    # The managing service, or None for a credential an admin created (issue #1650).
    managed_by: str | None
    key_version: int
    created_by: uuid.UUID | None
    updated_by: uuid.UUID | None
    created_at: datetime
    updated_at: datetime


class SecretValueResponse(BaseModel):
    id: uuid.UUID
    name: str
    data: dict[str, str]


class InternalSecretValueResponse(SecretValueResponse):
    """The internal reveals' answer: the value plus the managing service, so a
    caller that is offered a secret id as a credential (inventory) can refuse a
    managed one (issue #1650)."""

    managed_by: str | None


class RotateResponse(BaseModel):
    new_version: int
    reencrypted: int
