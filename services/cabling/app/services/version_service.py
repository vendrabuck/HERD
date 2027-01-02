"""Concurrency-safe allocation of TopologyVersion.version_number.

Both the canvas-changing PUT /topologies/{id} and POST .../restore append a new
TopologyVersion whose version_number is max(version_number)+1 for the topology.
That read-then-insert is not atomic: two concurrent writers on the same topology
both read max=N and both try to insert N+1. The unique constraint
uq_topology_versions_topology_version on (topology_id, version_number) lets one
commit and fails the other with IntegrityError, which would otherwise surface as
a raw 500.

The database is the arbiter here, exactly like find_or_assign_vlan in the
execution service: we attempt the insert, and on a unique-constraint violation we
roll back, recompute max+1 against the now-updated rows, and retry under a small
bounded cap. A retry loop (rather than SELECT ... FOR UPDATE on the parent row)
matches the existing convention and avoids holding a row lock across the request.
"""

import inspect
import logging
import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Any

from sqlalchemy import Row, Text, cast, func, null, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from app.models.fork import ForkVersion, ReservationFork
from app.models.topology import Topology, TopologyVersion
from app.services.fork_write_order import commit_in_time

logger = logging.getLogger(__name__)

# Each retry recomputes max+1 against the committed rows, so a small cap absorbs
# realistic contention on a single scope (one topology, or one fork); exhaustion
# signals a real anomaly.
_MAX_ALLOCATE_RETRIES = 5


async def _commit_with_new_version(
    db: AsyncSession,
    *,
    version_column: InstrumentedAttribute,
    scope_column: InstrumentedAttribute,
    scope_id: uuid.UUID,
    snapshot: Any,
    reapply_pending: Callable[[], Any],
    scope_label: str,
    apply_by: datetime | None = None,
) -> None:
    """Allocate ``max+1`` under a unique constraint and commit, with bounded retry.

    The shared machinery behind both topology-version and fork-version allocation
    (issue #25 P3a, ADR 0006 Decision 3). ``version_column`` is the version_number
    column of the snapshot's model, ``scope_column``/``scope_id`` scope the ``max``
    query to one owner (topology_id or fork_id), and ``reapply_pending`` re-applies
    the owner-row field changes a rollback expires. It may be sync (the topology path)
    or async (the fork save path, which must also re-stage its release-before-build
    delta and re-run the port-claim query against the winner's committed rows);
    an awaitable return is awaited. Concurrent writers collide on the unique
    constraint; the loser rolls back, recomputes ``max+1`` against the now-committed
    rows, and retries up to ``_MAX_ALLOCATE_RETRIES``. Past the cap the IntegrityError
    propagates rather than corrupting the version sequence. ``apply_by`` is the moment the
    commit must start by (``commit_in_time``); past it nothing is committed.
    """
    for attempt in range(_MAX_ALLOCATE_RETRIES):
        max_number = (
            await db.execute(select(func.max(version_column)).where(scope_column == scope_id))
        ).scalar() or 0
        snapshot.version_number = max_number + 1
        db.add(snapshot)
        try:
            await commit_in_time(db, scope_id, apply_by)
            return
        except IntegrityError:
            await db.rollback()
            if attempt == _MAX_ALLOCATE_RETRIES - 1:
                logger.warning(
                    "Version allocation for %s %s exhausted %d retries",
                    scope_label,
                    scope_id,
                    _MAX_ALLOCATE_RETRIES,
                )
                raise
            # Rollback expired both the snapshot's number and the owner-row field
            # changes; re-apply the owner changes and loop to recompute max+1. The
            # fork path's reapply is a coroutine, so await an awaitable result.
            result = reapply_pending()
            if inspect.isawaitable(result):
                await result


async def commit_with_new_version(
    db: AsyncSession,
    topology: Topology,
    snapshot: TopologyVersion,
) -> None:
    """Commit a topology mutation together with a freshly numbered version snapshot.

    The caller has already applied its field changes to `topology` and built
    `snapshot` with every field set except version_number. This function assigns
    version_number = max+1, adds the snapshot, and commits. On a unique-constraint
    collision with a concurrent writer it rolls back, re-applies the pending
    topology changes (rollback expires them), recomputes max+1, and retries up to
    a bounded cap.

    Raises IntegrityError if contention persists past the retry cap, so a genuine
    anomaly still surfaces rather than silently corrupting the version sequence.
    """
    # Snapshot the caller's intended topology field values so we can re-apply them
    # after a rollback expires the pending state.
    pending_changes = {
        "name": topology.name,
        "canvas_data": topology.canvas_data,
        "modified_by": topology.modified_by,
    }

    def _reapply() -> None:
        topology.name = pending_changes["name"]
        topology.canvas_data = pending_changes["canvas_data"]
        topology.modified_by = pending_changes["modified_by"]

    await _commit_with_new_version(
        db,
        version_column=TopologyVersion.version_number,
        scope_column=TopologyVersion.topology_id,
        scope_id=topology.id,
        snapshot=snapshot,
        reapply_pending=_reapply,
        scope_label="topology",
    )


async def read_topology_version(
    db: AsyncSession, topology_id: uuid.UUID, version_id: uuid.UUID
) -> Row | None:
    """One version of a topology in the shape of `read_stored_topology`, or None when the
    topology has no such version. Its ``revision`` is None: it counts the topology's writes,
    and a version does not keep the count it was made at."""
    return (
        await db.execute(
            select(
                TopologyVersion.name,
                TopologyVersion.canvas_data,
                null().label("revision"),
                TopologyVersion.id.label("version_id"),
            ).where(TopologyVersion.id == version_id, TopologyVersion.topology_id == topology_id)
        )
    ).one_or_none()


async def read_stored_topology(db: AsyncSession, topology_id: uuid.UUID) -> Row | None:
    """One stored state of a topology, or None: its ``name``, ``canvas_data``,
    ``revision``, and the ``version_id`` of its newest version (None when it has none).

    ONE statement, so the four are of one moment whatever is saved meanwhile: a save
    writes the canvas, the revision, and the version in one transaction, and a statement
    sees all of it or none.
    """
    newest_version = (
        select(TopologyVersion.id)
        .where(TopologyVersion.topology_id == Topology.id)
        .order_by(TopologyVersion.version_number.desc())
        .limit(1)
        .scalar_subquery()
    )
    return (
        await db.execute(
            select(
                Topology.name,
                Topology.canvas_data,
                Topology.revision,
                newest_version.label("version_id"),
            ).where(Topology.id == topology_id)
        )
    ).one_or_none()


async def hold_topology_for_delete(db: AsyncSession, topology_id: uuid.UUID) -> bool:
    """Lock the topology's row against every other writer until the caller's transaction
    ends (TOPO-DEL-4). False when it is no longer stored: another request deleted it while
    this one waited for the lock."""
    row = select(Topology.id).where(Topology.id == topology_id).with_for_update()
    return (await db.execute(row)).scalar_one_or_none() is not None


async def topology_stays_stored(db: AsyncSession, topology_id: uuid.UUID) -> bool:
    """Whether the topology is stored once no delete of it is under way (TOPO-DEL-5).

    Waits for one that holds the row (`hold_topology_for_delete`), until it has deleted or
    given up. ``FOR KEY SHARE`` is the one row lock that waits for a delete and not for a
    save, which changes no key. SQLite, the unit tests' database, takes no lock.
    """
    row = (
        select(Topology.id)
        .where(Topology.id == topology_id)
        .with_for_update(read=True, key_share=True)
    )
    return (await db.execute(row)).scalar_one_or_none() is not None


class TopologySaveRefused(Exception):
    """A topology save's compare-and-swap matched no row (issue #1813, TOPO-EDIT-7).

    The stored row no longer holds the precondition the save named (its revision, or
    no canvas when the save named none), or the row is gone. Raised before anything
    is committed; the caller rolls back and reads the row once to say which.
    """


def no_stored_canvas():
    """The SQL condition "this topology has no stored canvas".

    `canvas_data` is a JSON column without `none_as_null`, so a topology created with
    no canvas holds the JSON value `null`, not SQL NULL; both read as "no canvas"
    here, as the ORM reads both as None.
    """
    return func.coalesce(cast(Topology.canvas_data, Text), "null") == "null"


async def commit_topology_save(
    db: AsyncSession,
    topology_id: uuid.UUID,
    values: dict[str, Any],
    *,
    expected_revision: int | None,
    snapshot: TopologyVersion | None,
) -> None:
    """Write a topology save as ONE compare-and-swap UPDATE, then commit (issue #1813).

    The UPDATE sets ``values`` and ``revision = revision + 1`` WHERE the row's id
    matches AND its precondition holds: ``revision = expected_revision`` when the
    caller named one; when it named none and ``values`` carries a canvas, the row
    has no stored canvas (``no_stored_canvas``); a save naming none and sending no
    canvas (a rename) has no precondition. The comparison and the write are one
    statement, as the reservation status writes are (``_claim_status_transition``):
    under READ COMMITTED a concurrent second UPDATE waits on the first one's row
    lock and then re-evaluates its WHERE against the committed row, so of two saves
    naming the same revision exactly one matches. A rowcount other than 1 raises
    ``TopologySaveRefused`` with nothing committed.

    With a ``snapshot`` (the canvas changed, TOPO-TVER-1) the version is numbered and
    committed through ``_commit_with_new_version``; a version-number collision rolls
    back the UPDATE too, so the retry runs the compare-and-swap again before it
    renumbers, and refuses if a writer changed the row in between.
    """
    stmt = update(Topology).where(Topology.id == topology_id)
    if expected_revision is not None:
        stmt = stmt.where(Topology.revision == expected_revision)
    elif "canvas_data" in values:
        stmt = stmt.where(no_stored_canvas())
    stmt = stmt.values(**values, revision=Topology.revision + 1).execution_options(
        synchronize_session=False
    )

    async def _swap() -> None:
        result = await db.execute(stmt)
        if result.rowcount != 1:
            raise TopologySaveRefused()

    await _swap()
    if snapshot is None:
        await db.commit()
        return
    await _commit_with_new_version(
        db,
        version_column=TopologyVersion.version_number,
        scope_column=TopologyVersion.topology_id,
        scope_id=topology_id,
        snapshot=snapshot,
        reapply_pending=_swap,
        scope_label="topology",
    )


async def commit_fork_with_new_version(
    db: AsyncSession,
    fork: ReservationFork,
    snapshot: ForkVersion,
    reconcile: Callable[[], Any] | None = None,
    apply_by: datetime | None = None,
) -> None:
    """Commit a fork mutation together with a freshly numbered fork_versions snapshot.

    The fork analogue of ``commit_with_new_version`` (issue #25 P3a). The caller has
    already applied its canvas change to `fork` and built `snapshot` with every field
    set except version_number. Allocation scopes to ``fork_id`` under
    ``uq_fork_versions_fork_version`` and shares the same rollback-recompute-retry
    loop, so concurrent saves of one fork serialize on the database exactly as
    concurrent topology writers do.

    ``reconcile`` is the optional save-reconcile hook (ADR 0006 open risk 2). On a
    version-race retry the rollback expires not just the canvas change but the whole
    release-before-build delta, so the loser must re-read the old set, re-run the
    cross-reservation port-claim query against the winner's committed rows, and
    re-stage its deletes and inserts before the next version allocation. Passing it
    here threads that recompute into the same retry loop; it is awaited after the
    canvas reapply on each retry.

    Also captures and reapplies ``fork.draft_restored_from_id`` alongside
    ``canvas_data`` (issue #622): a save that consumes the restore-to-draft marker
    (by copying it onto ``snapshot.restored_from_id`` and clearing the fork row's
    copy before calling this) must not let a version-race rollback silently restore
    the pre-clear value. A caller that never touches the field (prune-devices) just
    reapplies its current, unchanged value, a harmless no-op.

    The rollback also gives up the fork's row lock, so a retry takes it again before
    anything else: ``reconcile`` raises the write's mark (``fork_write_order.take_turn``),
    which every writer does under that lock.
    """
    fork_id = fork.id
    pending_changes = {
        "canvas_data": fork.canvas_data,
        "draft_restored_from_id": fork.draft_restored_from_id,
    }

    async def _reapply() -> None:
        await db.execute(
            select(ReservationFork.id).where(ReservationFork.id == fork_id).with_for_update()
        )
        fork.canvas_data = pending_changes["canvas_data"]
        fork.draft_restored_from_id = pending_changes["draft_restored_from_id"]
        if reconcile is not None:
            await reconcile()

    await _commit_with_new_version(
        db,
        version_column=ForkVersion.version_number,
        scope_column=ForkVersion.fork_id,
        scope_id=fork_id,
        snapshot=snapshot,
        reapply_pending=_reapply,
        scope_label="fork",
        apply_by=apply_by,
    )
