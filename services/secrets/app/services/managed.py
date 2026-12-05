"""Secrets a service manages on a subscription's behalf (issue #1650).

A secret whose `managed_by` names a service was created by that service through
`POST /internal/secrets` (or marked by migration 0003, for a webhook signing key
stored before it). It is changed or removed only through the internal-token routes;
the admin routes that reveal, replace, or delete a secret by id refuse it with 409
and a fixed detail naming the managing service, and change nothing. The admin can
still see that it exists: the list and the metadata read return it with its
`managed_by`.

`ManagedBy` is the one list of services that may manage a secret. A value is never
taken from a caller as free text: the internal routes validate it against this list,
and a refusal's detail comes from `MANAGED_SECRET_DETAILS`, never from the row.

`MANAGED_SECRET_SHAPES` says, per manager, what a secret it creates looks like: the
prefix every name starts with, the type, and the exact keys of the data. The internal
create accepts only that shape, and the admin create refuses a name that starts with
any manager's prefix, so a name with the prefix is only ever a managed secret's. A
second manager adds a row to `MANAGED_SECRET_SHAPES`, a name to `ManagedBy`, and an
entry to `MANAGED_SECRET_DETAILS` (its refusal detail).
"""

from dataclasses import dataclass
from typing import Literal, get_args

from fastapi import HTTPException

from app.models import Secret

ManagedBy = Literal["integration"]
MANAGING_SERVICES: tuple[str, ...] = get_args(ManagedBy)


@dataclass(frozen=True)
class ManagedSecretShape:
    """What a secret its manager creates through `POST /internal/secrets` must be."""

    name_prefix: str
    type: str
    data_keys: frozenset[str]


MANAGED_SECRET_SHAPES: dict[str, ManagedSecretShape] = {
    # The webhook signing keys: `webhook-signing-key-<subscription id>`, of type
    # `token`, with the data `{"hmac_key": <key>}` (the integration service's
    # app/services/signing_keys.py; migration 0003 freezes the same prefix).
    "integration": ManagedSecretShape(
        name_prefix="webhook-signing-key-",
        type="token",
        data_keys=frozenset({"hmac_key"}),
    ),
}
# Every name prefix a manager owns; the admin create refuses a name that starts with one.
RESERVED_NAME_PREFIXES: tuple[str, ...] = tuple(
    shape.name_prefix for shape in MANAGED_SECRET_SHAPES.values()
)

# The fixed refusals of a shape mismatch (a 422 message; never the submitted value).
MANAGED_NAME_REFUSAL = "name does not start with the prefix of the managing service's secrets"
MANAGED_TYPE_REFUSAL = "type is not the type of the managing service's secrets"
MANAGED_DATA_REFUSAL = "data does not hold exactly the keys of the managing service's secrets"
RESERVED_NAME_REFUSAL = "name starts with a prefix reserved for service-managed secrets"


def shape_refusal(managed_by: str, name: str, type_: str, data_keys: set[str]) -> str | None:
    """The fixed refusal for a secret that does not have its manager's shape, or None."""
    shape = MANAGED_SECRET_SHAPES[managed_by]
    if not name.startswith(shape.name_prefix):
        return MANAGED_NAME_REFUSAL
    if type_ != shape.type:
        return MANAGED_TYPE_REFUSAL
    if data_keys != shape.data_keys:
        return MANAGED_DATA_REFUSAL
    return None


def is_reserved_name(name: str) -> bool:
    """Whether `name` starts with a prefix a manager owns."""
    return name.startswith(RESERVED_NAME_PREFIXES)


MANAGED_SECRET_DETAILS: dict[str, str] = {
    "integration": (
        "This secret is managed by the integration service; it can be changed or "
        "removed only through that service"
    ),
}
# A row whose `managed_by` is set but names no service in the list above (written by
# hand, or by a newer release after a downgrade) is refused all the same.
MANAGED_SECRET_FALLBACK_DETAIL = (
    "This secret is managed by a service; it can be changed or removed only through that service"
)
NOT_MANAGED_BY_CALLER_DETAIL = "This secret is not managed by the calling service"


def managed_secret_detail(managed_by: str) -> str:
    """The fixed 409 detail for a managed secret, chosen by its manager."""
    return MANAGED_SECRET_DETAILS.get(managed_by, MANAGED_SECRET_FALLBACK_DETAIL)


def refuse_if_managed(secret: Secret) -> None:
    """Raise 409 with the fixed detail when `secret` is managed by a service."""
    if secret.managed_by is not None:
        raise HTTPException(status_code=409, detail=managed_secret_detail(secret.managed_by))
