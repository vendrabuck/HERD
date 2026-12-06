import unicodedata
import uuid
from datetime import datetime
from typing import Literal

from herd_common.column_text import ColumnText
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.services.managed import (
    RESERVED_NAME_REFUSAL,
    ManagedBy,
    is_reserved_name,
    shape_refusal,
)

SecretType = Literal["api_key", "ssh_key", "password", "token", "generic"]

# The longest name a create accepts: the width of the `secrets.name` column,
# String(255), counted in characters as PostgreSQL counts them.
NAME_MAX_LENGTH = 255

# What a secret name may not hold (issue #1703): every control character, Unicode
# category Cc (U+0000 to U+001F, U+007F, U+0080 to U+009F), and the line and
# paragraph separators U+2028 and U+2029 (categories Zl and Zp, one character each),
# which break a line in text as LF does. Format characters (Cf) are allowed.
REFUSED_NAME_CATEGORIES = frozenset({"Cc", "Zl", "Zp"})
# The fixed refusal of such a name (a 422 message; never the submitted value).
NAME_CONTROL_CHARACTER_REFUSAL = "name must not contain a control character"


def name_problem(name: str) -> str | None:
    """THE character rule for a secret name: the fixed refusal when `name` holds a
    character in `REFUSED_NAME_CATEGORIES`, else None. Both creates apply it through
    `_SecretFields`, and `could_be_stored` applies it for the by-name read."""
    if any(unicodedata.category(character) in REFUSED_NAME_CATEGORIES for character in name):
        return NAME_CONTROL_CHARACTER_REFUSAL
    return None


def could_be_stored(name: str) -> bool:
    """Whether a create could have stored `name` (issue #1703): 1 to
    `NAME_MAX_LENGTH` characters (the name field's bounds), no lone surrogate (the
    shared body check refuses one in any JSON body before a field is read, and the
    database driver cannot encode one), and nothing `name_problem` refuses. The
    internal read by name answers its ordinary 404 for any other name without a
    query, since no row can hold it (a NUL, sent to PostgreSQL, is a database error).
    A row stored before issue #1703 may hold a character `name_problem` now refuses
    (never a NUL); such a row is found by id only."""
    if not 1 <= len(name) <= NAME_MAX_LENGTH:
        return False
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return name_problem(name) is None


class _SecretFields(BaseModel):
    name: str = Field(min_length=1, max_length=NAME_MAX_LENGTH)
    type: SecretType = "generic"
    description: ColumnText | None = Field(default=None, max_length=1024)
    data: dict[str, str] = Field(min_length=1)

    @field_validator("name")
    @classmethod
    def _refuse_a_control_character_in_the_name(cls, name: str) -> str:
        """Both creates, after the field's length bounds and before the reserved-prefix
        check and the managed shape: a name `name_problem` refuses is a 422 with its
        fixed message. The response shapes
        below carry no such check, so a row stored before issue #1703 still lists
        and reads."""
        refusal = name_problem(name)
        if refusal is not None:
            raise ValueError(refusal)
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
    description: ColumnText | None = Field(default=None, max_length=1024)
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
