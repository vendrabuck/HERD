"""Dynamic-instance ledger transitions (ADR 0004, issue #32).

Thin state helpers over the dynamic_instances table, the applied-state ledger
the create and teardown flows drive from. Every mutation re-reads the row by
its unique request_id inside the caller's session, so a helper can be called
across separate sessions (the consumer opens a fresh session per side effect,
the same idiom as vlan_service and route_service).

Status lifecycle: CREATING to ACTIVE (create_instance succeeded, device
materialized) to DESTROYED (destroy_instance plus device delete done). A row
stuck in CREATING is retried idempotently; the unique request_id makes a
concurrent insert lose to IntegrityError and re-read the winner. The lifecycle
only moves forward: set_instance_ref and mark_active are compare-and-swap
updates that never touch a DESTROYED row (issue #896). A row becomes DESTROYED
only after the recipe's destroy_instance reported success, by instance_ref or,
for a row with none, keyed by HERD_request_id (issue #937); a row whose create
outcome is unknown is never retired as "nothing to destroy".
"""

import logging
import uuid
from datetime import datetime, timezone

from herd_common.outbox import enqueue_event
from herd_common.provision_progress import (
    PROVISION_PROGRESS_SUBJECT,
    ProvisionStage,
    build_provision_progress,
)
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.dynamic_instance import LIVE_PREDICATE, DynamicInstance
from app.models.outbox import OutboxEvent
from app.services._uuid_utils import as_uuid as _as_uuid

logger = logging.getLogger(__name__)

# Statuses from which a row may still move forward. DESTROYED is terminal.
LIVE_STATUSES = ("CREATING", "ACTIVE")


async def get_by_request_id(
    db: AsyncSession, request_id, *, reservation_id=None
) -> DynamicInstance | None:
    """Return the ledger row for a request_id, or None if none exists yet.

    With ``reservation_id`` the row must also belong to that reservation (issue
    #1028): the create path passes the event's reservation so it never trusts a
    row another reservation's request wrote under the same id.
    """
    stmt = select(DynamicInstance).where(DynamicInstance.request_id == _as_uuid(request_id))
    if reservation_id is not None:
        stmt = stmt.where(DynamicInstance.reservation_id == _as_uuid(reservation_id))
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def insert_or_get_creating(
    db: AsyncSession,
    request_id,
    reservation_id,
    template_id,
    hypervisor_id,
) -> DynamicInstance:
    """Insert a CREATING row for a request, or return the existing row.

    Idempotent under NATS redelivery: an existing row (any status) is returned
    as-is. The unique request_id makes the database the arbiter; a racing
    concurrent insert trips IntegrityError, so we roll back and re-read the
    winner's row. Both reads are scoped to ``reservation_id``, so a row another
    reservation holds under the same request id is never returned: the insert
    then trips IntegrityError, the scoped re-read finds nothing, and the error
    is re-raised (issue #1028).
    """
    existing = await get_by_request_id(db, request_id, reservation_id=reservation_id)
    if existing is not None:
        return existing

    row = DynamicInstance(
        request_id=_as_uuid(request_id),
        reservation_id=_as_uuid(reservation_id),
        template_id=_as_uuid(template_id),
        hypervisor_id=_as_uuid(hypervisor_id),
        status="CREATING",
    )
    db.add(row)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        existing = await get_by_request_id(db, request_id, reservation_id=reservation_id)
        if existing is None:
            # The unique violation implies a row exists; a None here is a real
            # anomaly worth surfacing rather than silently retrying forever.
            raise
        return existing
    await db.refresh(row)
    return row


async def set_instance_ref(db: AsyncSession, request_id, instance_ref: str | None) -> bool:
    """Record the hypervisor-side instance_ref while the row is still live.

    Persisted before the inventory device-create so teardown can still destroy
    the hypervisor-side instance if the device-create call fails and NAKs.

    A compare-and-swap (issue #896): the UPDATE applies only while the row is
    CREATING or ACTIVE, so a row a concurrent teardown already retired to
    DESTROYED is never touched. Returns True when this call won the row; False
    means the row is DESTROYED or absent and the caller owns a hypervisor
    instance no ledger row tracks (it must destroy it).
    """
    result = await db.execute(
        update(DynamicInstance)
        .where(
            DynamicInstance.request_id == _as_uuid(request_id),
            DynamicInstance.status.in_(LIVE_STATUSES),
        )
        .values(instance_ref=instance_ref)
    )
    await db.commit()
    return result.rowcount == 1


async def mark_active(db: AsyncSession, request_id, device_id, instance_ref: str | None) -> bool:
    """Flip a row to ACTIVE once the instance is materialized as a device.

    Same compare-and-swap as set_instance_ref (issue #896): a DESTROYED row
    never comes back to life. Returns True when this call won the row, False
    when teardown retired it first (the caller must undo what it created).

    A won row's transaction also stages the sign that one more instance of its
    reservation is made (issue #2584, DYN-SIGN-2), so the two commit together.
    """
    result = await db.execute(
        update(DynamicInstance)
        .where(
            DynamicInstance.request_id == _as_uuid(request_id),
            DynamicInstance.status.in_(LIVE_STATUSES),
        )
        .values(
            device_id=_as_uuid(device_id),
            instance_ref=instance_ref,
            status="ACTIVE",
            error=None,
        )
    )
    won = result.rowcount == 1
    if won:
        reservation_id = await db.scalar(
            select(DynamicInstance.reservation_id).where(
                DynamicInstance.request_id == _as_uuid(request_id)
            )
        )
        await stage_progress(db, reservation_id, ProvisionStage.MAKING)
    await db.commit()
    return won


async def stage_progress(
    db: AsyncSession, reservation_id: uuid.UUID | None, stage: ProvisionStage
) -> None:
    """Stage one sign of the consumer's work in `db`'s transaction (issue #2584,
    `herd_common.provision_progress`). Commits nothing. With a reservation it carries
    `stage` and how many of the reservation's rows are ACTIVE, read in the same
    transaction; with none it says only that the consumer is at work."""
    made = None
    if reservation_id is not None:
        made = await db.scalar(
            select(func.count())
            .select_from(DynamicInstance)
            .where(
                DynamicInstance.reservation_id == reservation_id,
                DynamicInstance.status == "ACTIVE",
            )
        )
    payload = build_provision_progress(
        reservation_id=reservation_id,
        stage=None if reservation_id is None else stage,
        made=made,
        occurred_at=datetime.now(timezone.utc),
    )
    await enqueue_event(db, OutboxEvent, PROVISION_PROGRESS_SUBJECT, payload)


async def mark_destroyed(
    db: AsyncSession, request_id, *, instance_ref: str | None, device_id
) -> bool:
    """Flip a row to DESTROYED, compare-and-swap on the snapshot teardown acted on.

    The caller must hold a successful destroy_instance result for this row (by
    instance_ref, or keyed by request id when the row has none): DESTROYED means
    the driver destroyed the instance or confirmed none exists (issue #937).

    Teardown drives the recipe for minutes between reading the row and calling
    this, and a create on another replica can land in that window (record an
    instance_ref, materialize a device, flip ACTIVE). So the UPDATE applies only
    while the row is still live AND its instance_ref and device_id still equal
    the values teardown read (`instance_ref`, `device_id`; None matches only
    NULL, the same on Postgres and SQLite). Returns True when this call retired
    the row; False means the row changed or is gone, and the caller must re-read
    it and tear down what it holds now, never retire it from the stale snapshot.
    """

    def _same(column, value):
        return column.is_(None) if value is None else column == value

    result = await db.execute(
        update(DynamicInstance)
        .where(
            DynamicInstance.request_id == _as_uuid(request_id),
            DynamicInstance.status.in_(LIVE_STATUSES),
            _same(DynamicInstance.instance_ref, instance_ref),
            _same(DynamicInstance.device_id, None if device_id is None else _as_uuid(device_id)),
        )
        .values(status="DESTROYED")
    )
    await db.commit()
    return result.rowcount == 1


async def retire_unstarted(db: AsyncSession, request_id) -> bool:
    """Flip a row to DESTROYED that no recipe step can have run for (issues #2004, #2005).

    Called by the create only when its hold read (`_hold_recipe`) found the row's
    template or the row's hypervisor gone: inventory deletes either only after asking
    execution for the live rows that name it, holding the template or the hypervisor
    row locked from before the ask until its delete commits, and every create reads
    both again under a shared lock after its row is committed and before any recipe
    step. So the delete's ask did not see this row, and no create of it passed that read
    before the delete: no recipe step ever ran for it, and no instance can exist.

    A compare-and-swap on the shape such a row has: `CREATING`, no `instance_ref`, no
    `device_id`. Any other row (a ref or a device recorded, by a delivery from before
    this rule, or ACTIVE) is left as it is. Returns True when this call retired the row.
    """
    result = await db.execute(
        update(DynamicInstance)
        .where(
            DynamicInstance.request_id == _as_uuid(request_id),
            DynamicInstance.status == "CREATING",
            DynamicInstance.instance_ref.is_(None),
            DynamicInstance.device_id.is_(None),
        )
        .values(status="DESTROYED")
    )
    await db.commit()
    return result.rowcount == 1


async def count_live_rows(db: AsyncSession, *, template_id=None, hypervisor_id=None) -> int:
    """How many live (`CREATING` or `ACTIVE`) rows name `template_id`, or `hypervisor_id`.

    Exactly one of the two is given (the route refuses anything else). The status
    filter is `LIVE_PREDICATE`, the text of the partial indexes
    `ix_dynamic_instances_live_template` and `ix_dynamic_instances_live_hypervisor`, with
    its statuses as literals, so the planner can read the count from the index and
    never visits a DESTROYED row (issues #2004, #2005).
    """
    if (template_id is None) == (hypervisor_id is None):
        raise ValueError("count_live_rows takes exactly one of template_id or hypervisor_id")
    if template_id is not None:
        column, key = DynamicInstance.template_id, template_id
    else:
        column, key = DynamicInstance.hypervisor_id, hypervisor_id
    result = await db.execute(
        select(func.count())
        .select_from(DynamicInstance)
        .where(column == _as_uuid(key), text(LIVE_PREDICATE))
    )
    return result.scalar_one()


async def list_teardown_candidates(db: AsyncSession, reservation_id) -> list[DynamicInstance]:
    """Return the reservation's rows still in CREATING or ACTIVE.

    DESTROYED rows are excluded, so a redelivered teardown is a no-op for
    instances already torn down. With expire_on_commit=False the returned rows
    keep their loaded attributes after the session closes, so the caller can
    read them outside this session.
    """
    result = await db.execute(
        select(DynamicInstance).where(
            DynamicInstance.reservation_id == _as_uuid(reservation_id),
            DynamicInstance.status.in_(("CREATING", "ACTIVE")),
        )
    )
    return list(result.scalars().all())
