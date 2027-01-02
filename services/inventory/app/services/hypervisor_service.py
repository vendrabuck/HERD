import logging
import uuid

import httpx
from fastapi import HTTPException
from herd_common.upstream_body import UpstreamBodyUnusable, read_json_body
from sqlalchemy import delete, func, select
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import StaleDataError

from app.config import settings
from app.models.device_group import DeviceGroup
from app.models.hypervisor import Hypervisor
from app.models.template import DeviceTemplate
from app.schemas.hypervisor import HypervisorCreate, HypervisorUpdate
from app.services.db_refusal import (
    FOREIGN_KEY_VIOLATION,
    UNIQUE_VIOLATION,
    read_committed,
    sqlstate_of,
)
from app.services.hypervisor_switch import validate_switch_device
from app.services.live_ledger import (
    ADMIN_LOCK_TIMEOUT_MS,
    HYPERVISOR_DELETE_LIVE_ROWS_DETAIL,
    HYPERVISOR_SWITCH_LIVE_ROWS_DETAIL,
    refuse_lock_timeout,
    refuse_while_live_rows,
    set_lock_timeout,
)

logger = logging.getLogger(__name__)

# The answer to a refusal at commit that is not a taken name (issue #1654).
HYPERVISOR_CONSTRAINT_DETAIL = "Hypervisor violates a database constraint"

# A secret whose reveal answers 409: its stored data is not valid UTF-8 text.
SECRET_UNREADABLE_DETAIL = (
    "Secret data cannot be read; an admin must replace it in the secrets service"
)
# A secret another service manages on a subscription's behalf (issue #1650): never
# a hypervisor credential.
SECRET_MANAGED_DETAIL = (
    "Secret is managed by a service and cannot be used as a hypervisor credential"
)
# The fields that decide where, and through which recipe, a hypervisor's credential
# is sent (issue #1650): an update that changes one of them, or `secret_id`, validates
# the resulting secret again, so a reference made before the secret was marked
# managed cannot be carried to another endpoint.
CREDENTIAL_DESTINATION_FIELDS = ("endpoint", "hypervisor_type")
# A 200 that does not say whether the secret is managed: the check cannot be made.
SECRETS_ANSWER_UNREADABLE_DETAIL = (
    "secrets service returned an unreadable answer while validating secret"
)


async def validate_secret_exists(secret_id: uuid.UUID) -> None:
    """Confirm the secret exists in the secrets service, over the internal API,
    and may be used as a hypervisor credential.

    A 404 means the referenced secret does not exist and the registration is
    rejected with 422. A 409 means it exists but its stored data cannot be read
    until an admin replaces it (OPS-SECRET-19), also a 422. A transport error or
    any other non-2xx (including 5xx) is an upstream-unreachable condition and
    standardizes to 503. On a 200 only the answer's `managed_by` is read (issue
    #1650): a secret a service manages is refused with 422, and an answer that is
    not a JSON object holding `managed_by` fails closed with 503, since it cannot
    say whether the secret is managed. The returned plaintext is never read,
    stored, or logged. The secret UUID is also kept out of log lines
    deliberately: nothing secret-named reaches a logger, so scanners cannot
    mistake the reference for credential material.
    """
    url = f"{settings.secrets_service_url}/internal/secrets/{secret_id}/value"
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                url,
                headers={"X-Internal-Token": settings.internal_api_token},
                timeout=10.0,
            )
    except httpx.HTTPError as exc:
        logger.error(
            "secrets service unreachable while validating a secret reference: %s",
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=503, detail="secrets service unreachable while validating secret"
        ) from exc

    if resp.status_code == 404:
        raise HTTPException(status_code=422, detail="Secret does not exist")
    if resp.status_code == 409:
        # The secret exists but its stored data cannot be read until an admin
        # replaces it (OPS-SECRET-19): a client error to fix, not an outage.
        raise HTTPException(status_code=422, detail=SECRET_UNREADABLE_DETAIL)
    if resp.status_code != 200:
        logger.error(
            "secrets service returned %s while validating a secret reference", resp.status_code
        )
        raise HTTPException(
            status_code=503,
            detail=f"secrets service returned {resp.status_code} while validating secret",
        )
    unreadable: str | None = None
    try:
        body = read_json_body(resp, expect=dict)
    except UpstreamBodyUnusable as exc:
        unreadable = exc.reason
    else:
        if "managed_by" not in body:
            unreadable = "no managed_by"
    if unreadable is not None:
        logger.error(
            "secrets service answered 200 without a readable managed_by while validating "
            "a reference (%s)",
            unreadable,
        )
        raise HTTPException(status_code=503, detail=SECRETS_ANSWER_UNREADABLE_DETAIL)
    if body["managed_by"] is not None:
        raise HTTPException(status_code=422, detail=SECRET_MANAGED_DETAIL)


async def validate_device_group_exists(db: AsyncSession, device_group_id: uuid.UUID) -> None:
    """Refuse a hypervisor's device_group_id that names no device group (issue #1053)."""
    if await db.get(DeviceGroup, device_group_id) is None:
        raise HTTPException(status_code=422, detail="Device group does not exist")


async def list_hypervisors(
    db: AsyncSession, skip: int = 0, limit: int = 50
) -> tuple[list[Hypervisor], int]:
    # Newest first, then id ascending (issue #1589), so offset pages are disjoint.
    query = select(Hypervisor).order_by(Hypervisor.created_at.desc(), Hypervisor.id)
    count_query = select(func.count()).select_from(query.subquery())
    total = (await db.execute(count_query)).scalar() or 0
    query = query.offset(skip).limit(limit)
    result = await db.execute(query)
    return list(result.scalars().all()), total


async def list_hypervisors_by_secret(db: AsyncSession, secret_id: uuid.UUID) -> list[Hypervisor]:
    """Hypervisors whose secret_id references the given secret (issue #456).

    Backs the secrets service's delete guard; the full row set is small
    (hypervisors are registered by hand), so no pagination.
    """
    result = await db.execute(
        select(Hypervisor).where(Hypervisor.secret_id == secret_id).order_by(Hypervisor.name)
    )
    return list(result.scalars().all())


async def get_hypervisor(db: AsyncSession, hypervisor_id: uuid.UUID) -> Hypervisor | None:
    result = await db.execute(select(Hypervisor).where(Hypervisor.id == hypervisor_id))
    return result.scalar_one_or_none()


def _hypervisor_write_refused(exc: IntegrityError, name: str) -> HTTPException:
    """The answer to an integrity error on a hypervisor create or update, classified
    by its SQLSTATE alone (``db_refusal.sqlstate_of``), never its text.

    A unique violation is a taken name: the id is generated, and a switch device another
    hypervisor names is refused before the write (`validate_switch_device`, which holds the
    device's row until the commit). Any other refusal (a device group deleted
    after the check, a NOT NULL, a CHECK) answers the fixed generic detail, naming
    no constraint and no statement; the log line names the SQLSTATE only.
    """
    sqlstate = sqlstate_of(exc)
    if sqlstate == UNIQUE_VIOLATION:
        return HTTPException(
            status_code=409, detail=f"Hypervisor with name '{name}' already exists"
        )
    logger.warning("hypervisor write refused by the database: sqlstate=%s", sqlstate or "none")
    return HTTPException(status_code=409, detail=HYPERVISOR_CONSTRAINT_DETAIL)


async def create_hypervisor(
    db: AsyncSession, data: HypervisorCreate, modified_by: uuid.UUID | None = None
) -> Hypervisor:
    await validate_secret_exists(data.secret_id)
    if data.device_group_id is not None:
        await validate_device_group_exists(db, data.device_group_id)
    if data.switch_device_id is not None:
        await validate_switch_device(db, data.switch_device_id)
    hypervisor = Hypervisor(
        name=data.name,
        description=data.description,
        endpoint=data.endpoint,
        hypervisor_type=data.hypervisor_type,
        secret_id=data.secret_id,
        enabled=data.enabled,
        device_group_id=data.device_group_id,
        switch_device_id=data.switch_device_id,
        modified_by=modified_by,
    )
    db.add(hypervisor)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise _hypervisor_write_refused(exc, data.name) from exc
    # Read back: another request may have deleted the hypervisor since the commit
    # (issue #1829); the answer is then the unknown hypervisor's.
    stored = await read_committed(db, Hypervisor, hypervisor.id)
    if stored is None:
        raise HTTPException(status_code=404, detail="Hypervisor not found")
    return stored


async def _hold_for_switch_change(
    db: AsyncSession, hypervisor_id: uuid.UUID, switch_device_id: uuid.UUID | None
) -> Hypervisor | None:
    """The hypervisor, its row held until the update commits, once its switch device may
    become `switch_device_id`; None when the hypervisor is gone (INV-HYP-19).

    A device that is named is given up, for another or for none, only while execution
    counts no live ledger row on the hypervisor: the network cards of an instance stay
    cabled to the device they were cabled to. Naming one where none was named asks
    nothing, since no card is cabled yet. The row is held across the ask, as by a
    hypervisor delete, so a create the ask did not count reads the changed row."""
    hypervisor = await _lock_hypervisor_row(db, hypervisor_id)
    if hypervisor is None or hypervisor.switch_device_id == switch_device_id:
        return hypervisor
    if hypervisor.switch_device_id is not None:
        await refuse_while_live_rows(
            HYPERVISOR_SWITCH_LIVE_ROWS_DETAIL, hypervisor_id=hypervisor_id
        )
    if switch_device_id is not None:
        try:
            await validate_switch_device(db, switch_device_id)
        except DBAPIError as exc:
            await refuse_lock_timeout(db, exc)
            raise
    return hypervisor


async def update_hypervisor(
    db: AsyncSession,
    hypervisor_id: uuid.UUID,
    data: HypervisorUpdate,
    modified_by: uuid.UUID | None = None,
) -> Hypervisor | None:
    hypervisor = await get_hypervisor(db, hypervisor_id)
    if not hypervisor:
        return None
    update_data = data.model_dump(exclude_unset=True)
    # Validate the resulting secret again only when the update changes it or a field
    # that decides where it is sent; a field sent with its stored value changes nothing.
    if any(
        field in update_data and update_data[field] != getattr(hypervisor, field)
        for field in ("secret_id", *CREDENTIAL_DESTINATION_FIELDS)
    ):
        await validate_secret_exists(update_data.get("secret_id", hypervisor.secret_id))
    if update_data.get("device_group_id") is not None:
        await validate_device_group_exists(db, update_data["device_group_id"])
    if "switch_device_id" in update_data:
        hypervisor = await _hold_for_switch_change(
            db, hypervisor_id, update_data["switch_device_id"]
        )
        if hypervisor is None:
            return None
    if modified_by is not None:
        hypervisor.modified_by = modified_by
    conflict_name = update_data.get("name", hypervisor.name)
    for field, value in update_data.items():
        setattr(hypervisor, field, value)
    # The hypervisor can be deleted by another request after the read above: the
    # UPDATE then changes no row, or the read-back finds none, and the answer is the
    # unknown hypervisor's (issue #1829).
    try:
        await db.commit()
    except StaleDataError:
        await db.rollback()
        return None
    except IntegrityError as exc:
        await db.rollback()
        raise _hypervisor_write_refused(exc, conflict_name) from exc
    except DBAPIError as exc:
        # A lock the UPDATE waited for past the timeout `_lock_hypervisor_row` set.
        await refuse_lock_timeout(db, exc)
        raise
    return await read_committed(db, Hypervisor, hypervisor_id)


# The 409 detail of a hypervisor delete while a template references it.
HYPERVISOR_IN_USE_DETAIL = "Cannot delete hypervisor: templates still reference it"


async def _lock_hypervisor_row(db: AsyncSession, hypervisor_id: uuid.UUID) -> Hypervisor | None:
    """Read the hypervisor row `FOR NO KEY UPDATE`; None when it is gone. Execution's
    hold read takes the row `FOR SHARE` (`live_ledger.hold_recipe`), which waits for
    this lock; a template insert or update naming the hypervisor takes only the key
    share of its foreign key check, which this lock does not block, so such a write
    commits and the DELETE below is then refused by the foreign key (the 409 above).
    Every lock wait of the transaction from here on is bounded by
    ADMIN_LOCK_TIMEOUT_MS, and a wait past it answers 409 `ROW_BUSY_DETAIL` (issue
    #2004). SQLite ignores the clause."""
    await set_lock_timeout(db, ADMIN_LOCK_TIMEOUT_MS)
    try:
        result = await db.execute(
            select(Hypervisor)
            .where(Hypervisor.id == hypervisor_id)
            .with_for_update(key_share=True, of=Hypervisor)
            .execution_options(populate_existing=True)
        )
    except DBAPIError as exc:
        await refuse_lock_timeout(db, exc)
        raise
    return result.scalar_one_or_none()


async def delete_hypervisor(db: AsyncSession, hypervisor_id: uuid.UUID) -> bool:
    hypervisor = await get_hypervisor(db, hypervisor_id)
    if not hypervisor:
        return False
    # Hold the row from before the count until the DELETE commits (INV-HYP-7, issue
    # #2004): a create whose ledger row the ask below did not count reads the row
    # again FOR SHARE after its row is committed, so it waits for this delete and
    # finds the hypervisor gone before any recipe step (DYN-HOLD-3).
    hypervisor = await _lock_hypervisor_row(db, hypervisor_id)
    if hypervisor is None:
        return False
    # Block deletion while any template still references this hypervisor, mirroring
    # the template-delete-block on referencing devices/ports.
    count_result = await db.execute(
        select(func.count())
        .select_from(DeviceTemplate)
        .where(DeviceTemplate.hypervisor_id == hypervisor_id)
    )
    template_count = count_result.scalar()
    if template_count and template_count > 0:
        raise HTTPException(status_code=409, detail=HYPERVISOR_IN_USE_DETAIL)
    # Then the live ledger rows that name it: a row keeps the hypervisor it was
    # created on whatever its template names now (DYN-LEDGER-9).
    await refuse_while_live_rows(HYPERVISOR_DELETE_LIVE_ROWS_DETAIL, hypervisor_id=hypervisor_id)
    # One DELETE statement, then the commit (issue #1829). A template committed by
    # another request after the count above makes the foreign key refuse the delete,
    # at the statement or at the commit, and the answer is the count check's. Only a
    # foreign-key refusal (SQLSTATE 23503) is "still referenced"; any other refusal
    # propagates.
    try:
        gone = await db.execute(
            delete(Hypervisor)
            .where(Hypervisor.id == hypervisor_id)
            .execution_options(synchronize_session=False)
        )
        if not gone.rowcount:
            # Another delete committed after the read above.
            await db.rollback()
            return False
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if sqlstate_of(exc) != FOREIGN_KEY_VIOLATION:
            raise
        raise HTTPException(status_code=409, detail=HYPERVISOR_IN_USE_DETAIL) from exc
    except DBAPIError as exc:
        # A foreign key check of the DELETE that waited past the lock timeout.
        await refuse_lock_timeout(db, exc)
        raise
    return True
