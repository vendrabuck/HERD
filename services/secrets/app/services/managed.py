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
"""

from typing import Literal, get_args

from fastapi import HTTPException

from app.models import Secret

ManagedBy = Literal["integration"]
MANAGING_SERVICES: tuple[str, ...] = get_args(ManagedBy)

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
