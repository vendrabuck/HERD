"""Service-to-service plaintext retrieval (issue #39, ADR 0003), and the writes a
service makes for the secrets it manages (issue #1650).

The X-Internal-Token surface that automated provisioning (#32) will consume:
no acting user, 403 on a missing or wrong token, matching the repo-wide
internal-endpoint convention. Lookup is by id or by name; recipes are expected
to reference secrets by stable name. Both reveals answer `managed_by` with the
value, so a caller offered a secret id as a credential can refuse a managed one.

The two writes, `POST /internal/secrets` and `DELETE /internal/secrets/{id}`, are
how a service creates and removes a secret it manages (app/services/managed.py).
The token is checked by a dependency, so a missing or wrong token is 403 before
the body or the query is read. The caller names itself in `managed_by`, one of
the fixed names in `ManagedBy`; the shared token is what admits it, so the name is
a guard against one service removing another's rows by mistake, not an identity:

- create: a taken name is 409, as on the admin route, and nothing is overwritten
  or adopted;
- delete: an unknown id is 404; a row that is unmanaged, or managed by another
  service, is 409 `NOT_MANAGED_BY_CALLER_DETAIL` and is kept (a service removes
  only what it manages); otherwise the hypervisor reference check of the admin
  delete runs (OPS-SECRET-13, OPS-SECRET-14), since a hypervisor may have been
  pointed at the secret before it was marked managed.
"""

import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, status
from herd_common.internal_auth import internal_token_matches
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.models import Secret
from app.routers.secrets import _encrypt_into
from app.schemas.secret import InternalSecretCreate, InternalSecretValueResponse, SecretResponse
from app.services import crypto
from app.services.inventory_guard import (
    find_hypervisors_referencing_secret,
    secret_in_use_http,
)
from app.services.keyring import (
    KeyVersionUnavailableError,
    SecretDataUnreadableError,
    deserialize_data,
    key_unavailable_http,
    secret_data_unreadable_http,
)
from app.services.managed import NOT_MANAGED_BY_CALLER_DETAIL, ManagedBy

router = APIRouter(prefix="/internal/secrets", tags=["secrets-internal"])


def _check_internal_token(token: str) -> None:
    if not internal_token_matches(token, settings.internal_api_token):
        raise HTTPException(status_code=403, detail="Invalid internal token")


def require_internal_token(x_internal_token: str = Header(default="")) -> None:
    """The token check as a dependency: FastAPI runs it before it validates the
    body and the query, so a missing or wrong token is 403, never a 422."""
    _check_internal_token(x_internal_token)


async def _reveal(
    secret: Secret, request: Request, db: AsyncSession
) -> InternalSecretValueResponse:
    keyring = request.app.state.keyring
    try:
        # A version another replica's rotation created is loaded on first use
        # (issue #1085); it used to be a KeyError and an unhandled 500.
        dek = await keyring.load_dek(db, secret.key_version)
    except KeyVersionUnavailableError as exc:
        raise key_unavailable_http(exc) from None
    plaintext = crypto.decrypt_value(
        dek,
        secret.nonce,
        secret.ciphertext,
        secret_id=secret.id,
        key_version=secret.key_version,
    )
    try:
        data = deserialize_data(plaintext)
    except SecretDataUnreadableError:
        raise secret_data_unreadable_http(secret.id) from None
    return InternalSecretValueResponse(
        id=secret.id, name=secret.name, data=data, managed_by=secret.managed_by
    )


@router.post(
    "",
    response_model=SecretResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_internal_token)],
)
async def internal_create_managed(
    body: InternalSecretCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Create a secret the service named in `managed_by` manages (issue #1650)."""
    secret = Secret(
        id=uuid.uuid4(),
        name=body.name,
        type=body.type,
        description=body.description,
        managed_by=body.managed_by,
    )
    await _encrypt_into(secret, body.data, request, db)
    db.add(secret)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="A secret with this name already exists")
    await db.refresh(secret)
    return SecretResponse.model_validate(secret)


@router.delete(
    "/{secret_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_internal_token)],
)
async def internal_delete_managed(
    secret_id: uuid.UUID,
    managed_by: ManagedBy = Query(),
    db: AsyncSession = Depends(get_db),
):
    """Remove a secret the service named in `managed_by` manages (issue #1650)."""
    secret = await db.get(Secret, secret_id)
    if secret is None:
        raise HTTPException(status_code=404, detail="Secret not found")
    if secret.managed_by != managed_by:
        raise HTTPException(status_code=409, detail=NOT_MANAGED_BY_CALLER_DETAIL)
    referencing = await find_hypervisors_referencing_secret(secret_id)
    if referencing:
        raise secret_in_use_http(referencing)
    await db.delete(secret)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{secret_id}/value", response_model=InternalSecretValueResponse)
async def internal_reveal_by_id(
    secret_id: uuid.UUID,
    request: Request,
    x_internal_token: str = Header(default=""),
    db: AsyncSession = Depends(get_db),
):
    _check_internal_token(x_internal_token)
    secret = await db.get(Secret, secret_id)
    if secret is None:
        raise HTTPException(status_code=404, detail="Secret not found")
    return await _reveal(secret, request, db)


@router.get("/by-name/{name}/value", response_model=InternalSecretValueResponse)
async def internal_reveal_by_name(
    name: str,
    request: Request,
    x_internal_token: str = Header(default=""),
    db: AsyncSession = Depends(get_db),
):
    _check_internal_token(x_internal_token)
    secret = (await db.execute(select(Secret).where(Secret.name == name))).scalar_one_or_none()
    if secret is None:
        raise HTTPException(status_code=404, detail="Secret not found")
    return await _reveal(secret, request, db)
