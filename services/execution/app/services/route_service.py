"""L3 route assignment service.

Pins the route set applied to each L3 switch when a reservation is
provisioned, so deprovisioning removes exactly the set that was applied.
Routes come from the switch's latest inventory config version at provision
time (issue #20); the pinned copy in route_assignments is the source of truth
from that moment on. Deprovision NEVER re-derives from the config: a config
edited mid-reservation would otherwise remove the wrong routes or leak the
old ones.
"""

import logging
import uuid
from datetime import datetime, timedelta, timezone

from herd_common.db_refusal import UNIQUE_VIOLATION, sqlstate_of
from herd_common.l3_route_identity import route_identity_key
from sqlalchemy import case, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.route_assignment import RouteAssignment
from app.services._uuid_utils import as_uuid as _as_uuid
from app.services.l1_assignment_service import hold_wiring_state
from app.services.wiring_claim import (
    ParkHolds,
    WiringRowClaims,
    claim_write_clauses,
    direction_guarded_values,
    l3_pin_claim_budget,
    park_hold_stamp,
    unclaimed,
)
from app.services.wiring_due import frozen_build_failure_values, tick_would_drive

logger = logging.getLogger(__name__)

# The L3 analogue of l1_assignment_service.FROZEN_BUILD_PENDING_RELEASE (issue #461):
# a clean route provision whose reservation froze mid-flight is parked FAILED
# intended RELEASED under this reason so the release-direction retry channels drive
# the remove_route pass. Deliberately outside the non-retryable prefixes.
FROZEN_PROVISION_PENDING_REMOVAL = "routes landed after wiring freeze; pending removal"

# Reason a terminal teardown parks a FAILED intended-ACTIVE pin under (issue #1001):
# a provision or intent-delta reconcile that failed may still have left routes on the
# switch, so at teardown the row flips to intended RELEASED and the deprovision (and,
# should it fail, the release-direction retry channels, which run while frozen) removes
# its recorded routes. Deliberately outside the non-retryable prefixes.
TEARDOWN_PENDING_REMOVAL = "reservation ended; pending route removal"

# Issue #1987: the one order a key's (reservation, switch) pins are ranked in wherever a
# reader or a key-based writer takes one of them. Before issue #2007 one key could hold
# an ACTIVE and a FAILED pin at once (the one-pin index covered ACTIVE rows only); since
# then `uq_route_live_per_res_device` holds a key to one live pin and migration 0029
# settled the keys that held more, so every pick below meets at most one pin. The order
# is kept as it was, and decides which one is meant should a key ever hold more than
# one: the ACTIVE pin, then a FAILED pin, then a pin in any other status,
# by an explicit rank rather than the string order of the status names, so a status
# added or renamed later cannot reorder ACTIVE and FAILED. Pins of one rank go oldest
# first (`created_at`, the order every reservation listing here uses), then by `id`,
# which is unique, so the same pin is taken on every run, also for two pins created in
# one second (SQLite's clock) or in one transaction (Postgres's `now()`).
PIN_STATUS_RANK = case({"ACTIVE": 0, "FAILED": 1}, value=RouteAssignment.status, else_=2)
KEY_PIN_ORDER = (PIN_STATUS_RANK, RouteAssignment.created_at.asc(), RouteAssignment.id.asc())

# Issue #2007: how many rounds one call of an insert writer (`record_route_active`,
# `record_route_failed` by key) decides and writes in before it gives up. A key holds at
# most one live pin (`uq_route_live_per_res_device`, WIRE-LEDGER-3), so an insert is
# refused only when another writer committed a live pin of the key after this call
# read the key; the call then goes round once more, a lost round (`lost_race`), finds
# that pin and writes on it, so a second loss needs that pin released, or moved
# between the lost round's read and its compare-and-swap, by yet another writer. Each
# loss is a concurrent writer's commit; nothing here waits or sleeps.
LIVE_PIN_INSERT_ATTEMPTS = 3

# What one round of an insert writer answers when it lost to a concurrent writer
# (#2007): the one-live-pin index refused its insert, or, in a lost round, the
# compare-and-swap of its write on the winner's pin matched nothing. The session is
# rolled back and the writer goes round again.
_ROUND_LOST = object()


class LivePinInsertRefused(RuntimeError):
    """Every one of the `LIVE_PIN_INSERT_ATTEMPTS` rounds of a call lost to a concurrent
    writer (issue #2007): an insert refused by the one-live-pin index, or a lost round's
    compare-and-swap that matched nothing. The session is rolled back and nothing was
    written; the caller's pass fails as on any database error (the consumer's message
    is redelivered, a retry pass logs the batch failure)."""


async def _insert_live_pin(db: AsyncSession, row: RouteAssignment) -> bool:
    """Add `row` and commit (issue #2007). True when the row was committed. False when
    the one-live-pin index refused it (SQLSTATE 23505, `herd_common.db_refusal`): the
    session is rolled back, so the transaction PostgreSQL aborted is ended and the row
    is not written, and the caller reads the key again to find the winner. Any other
    refusal is rolled back and raised.

    The L1 and L2 ACTIVE inserts' pattern for their unique indexes (WIRE-LEDGER-3): the
    whole transaction is rolled back, not a savepoint, so no write of this call
    survives a refusal. Every caller here has written nothing before its insert."""
    dev_uuid, res_uuid = row.device_id, row.reservation_id
    db.add(row)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if sqlstate_of(exc) != UNIQUE_VIOLATION:
            raise
        logger.info(
            "L3 route pin insert for switch %s, reservation %s lost to a concurrent "
            "writer's live pin; writing on that pin instead",
            dev_uuid,
            res_uuid,
        )
        return False
    return True


def _key_pin_for_write(res_uuid: uuid.UUID, dev_uuid: uuid.UUID, row_id: uuid.UUID | None = None):
    """The read of the one pin a key-based writer writes (issue #2008): the key's first
    non-RELEASED pin in `KEY_PIN_ORDER` (or the pin `row_id` names), taken `FOR UPDATE`.

    The row lock is held to the writer's commit or rollback (nothing on SQLite), so no
    other writer moves the pin between this read and the write decided on it: a writer
    that holds it commits first and the read then sees the pin as committed, and a pin
    released meanwhile is not loaded. LIMIT 1 locks the one pin taken, not every live
    pin of the key, so two writers of one key never wait on each other in two orders.
    """
    stmt = select(RouteAssignment).where(
        RouteAssignment.reservation_id == res_uuid,
        RouteAssignment.device_id == dev_uuid,
        RouteAssignment.status != "RELEASED",
    )
    if row_id is not None:
        stmt = stmt.where(RouteAssignment.id == row_id)
    return stmt.order_by(*KEY_PIN_ORDER).limit(1).with_for_update()


def _route_key(route: dict) -> str:
    return route_identity_key(
        route.get("destination"),
        route.get("interface"),
        route.get("next_hop"),
        route.get("virtual_router"),
    )


def union_routes(*route_lists: list[dict] | None) -> list[dict]:
    """Ordered union of route lists by the shared route identity (issue #1001).

    The first occurrence of each identity wins and keeps its position, so the
    union of a pin with itself is the pin unchanged.
    """
    seen: set[str] = set()
    out: list[dict] = []
    for routes in route_lists:
        for route in routes or []:
            key = _route_key(route)
            if key not in seen:
                seen.add(key)
                out.append(route)
    return out


def routes_not_in(routes: list[dict] | None, keep: list[dict] | None) -> list[dict]:
    """The routes of `routes` whose identity is absent from `keep`, in order."""
    keep_keys = {_route_key(r) for r in keep or []}
    return [r for r in routes or [] if _route_key(r) not in keep_keys]


async def _widen_pin(
    db: AsyncSession,
    row: RouteAssignment,
    routes: list[dict] | None,
    res_uuid: uuid.UUID,
    dev_uuid: uuid.UUID,
) -> RouteAssignment | object:
    """Record on the winner's pin `row` the routes of a writer that lost the race for
    its key (issue #2007, a lost round), changing nothing else on the pin.

    `row` was read `FOR UPDATE` in this transaction (nothing on SQLite). The pin's routes
    become `union_routes(row.routes, routes)`: the pin's own first, in their order, then
    the writer's routes the pin does not already record. The write is one `UPDATE`
    matching the pin's id and the status and intent it was read in; when that matches
    nothing (on SQLite only, where no row lock is taken) the session is rolled back and
    `_ROUND_LOST` is answered, so the writer goes round again. When the pin already
    records every one of `routes`, nothing is written and the transaction is ended, so
    the row lock is not held past the call.
    """
    if not routes_not_in(routes, row.routes):
        await db.commit()
        return row
    row_id, status_read, intended_read = row.id, row.status, row.intended
    result = await db.execute(
        update(RouteAssignment)
        .where(
            RouteAssignment.id == row_id,
            RouteAssignment.status == status_read,
            RouteAssignment.intended == intended_read,
        )
        .values(routes=union_routes(row.routes, routes))
        .execution_options(synchronize_session=False)
    )
    if (result.rowcount or 0) != 1:
        await db.rollback()
        return _ROUND_LOST
    await db.commit()
    await db.refresh(row)
    logger.info(
        "L3 route pin of switch %s, reservation %s widened by the routes of a writer "
        "that lost the race for its key",
        dev_uuid,
        res_uuid,
    )
    return row


async def get_route_assignments(
    db: AsyncSession,
    reservation_id: str,
) -> list[RouteAssignment]:
    """Look up active route assignments for a reservation without mutating them.

    The deprovision path reads first and releases only AFTER driver execution:
    unlike VLANs there is no re-derive fallback, so flipping status before the
    driver ran would strand routes if a transient upstream error NAKed the
    event mid-way (the redelivery would find nothing ACTIVE and no-op). A pin the session
    loaded before is read anew: a retry's provision may have recorded other routes since.
    """
    result = await db.execute(
        select(RouteAssignment)
        .where(
            RouteAssignment.reservation_id == uuid.UUID(reservation_id),
            RouteAssignment.status == "ACTIVE",
        )
        .execution_options(populate_existing=True)
    )
    return list(result.scalars().all())


# --- ADR 0009 phase 5: L3 layered reconcile ledger (issue #416) --------------
#
# The route_assignments row is the per-(reservation, L3 switch) pinned route set.
# Phase 5 makes provision/deprovision fork-adjacency-driven and result-gated: the
# pin CONTENT stays exactly what issue #20 pinned (the switch's latest config
# version at provision time, captured once and reused verbatim forever, never
# re-derived), while the row STATUS now reflects the driver outcome. A failed
# provision lands FAILED intended ACTIVE; a failed removal lands FAILED intended
# RELEASED; both retry channels reattempt each FAILED row in its own direction
# (issue #369). These helpers are the per-switch analogue of l2_membership_service.


async def record_route_active(
    db: AsyncSession,
    reservation_id: uuid.UUID | str,
    device_id: uuid.UUID | str,
    routes: list[dict],
) -> RouteAssignment | None:
    """Pin an L3 switch ACTIVE after a clean provision (all pinned routes configured).

    Idempotent under redelivery, mirroring record_l2_membership_active: an existing
    ACTIVE row for (reservation, device) short-circuits and returns it, and a concurrent
    provision that pinned the switch first trips the one-live-pin index, whereupon we
    roll back and go round again (see issue #2007 below), which returns the winner's
    row. A prior non-RELEASED FAILED row for this
    reservation's switch is flipped ACTIVE in place, and its `routes` are SET to the
    `routes` argument (ADR 0014 phase 3, issue #34): for a config-derived switch this
    is a no-op, since the only caller of a reattempt for one of those always re-passes
    `get_effective_pinned_routes`' own return value (the row's existing pin, issue #20's
    "never re-derive" invariant enforced by the CALLER, not this function); for an
    intent-driven switch, the caller may legitimately pass the fork's CURRENT intent
    (which can differ from what the failed attempt tried), and the pin must actually
    advance to it on success or the retry would silently keep driving stale content
    forever. Prior to this ADR every caller passed back exactly the row's own pin, so
    this changed nothing for any switch until phase 3 introduced a caller that does not.

    The FAILED-to-ACTIVE flip is a compare-and-swap on `status` (review fix P3, issue
    #34 phase 3 review): a plain `SELECT` then attribute-set then `commit()` would let
    two concurrent callers for the same (reservation, switch) -- the ordinary consumer
    path's `add_switches` provision and the wiring-retry sweep's build-direction
    reattempt both call this function, as independent asyncio tasks in the SAME
    process (`WIRING_RETRY_ENABLED` defaults true) -- both read the same FAILED row and
    both write, with whichever commits last winning regardless of which one is working
    from the more current fork intent. The flip is instead one `UPDATE ...
    WHERE id = :id AND status = 'FAILED'`; a `rowcount` of zero means a concurrent
    writer already flipped (or released) this row between our SELECT and this UPDATE,
    so we roll back, re-read, and return the WINNER's row untouched rather than
    overwriting it. This is a real SQL-level atomic CAS (unlike the reconcile
    functions' Python-level equality check below): `status` is a plain string column,
    not JSON, so a `WHERE` clause on it is portable and cheap.

    Mirrors record_l1_connect's record-time freeze check (issue #461, the #412
    discipline): a provision whose reservation froze while the driver call was in
    flight must not be recorded ACTIVE (the terminal teardown has already snapshotted
    the ledger), so it is parked FAILED intended RELEASED
    (FROZEN_PROVISION_PENDING_REMOVAL) for the release-direction retry channels, which
    run while frozen and drive the route removal with the pinned set. The frozen fact is
    read under the reservation's wiring state, held to the record's commit
    (`hold_wiring_state`).

    Issue #1987: with more than one FAILED pin for the key (or, frozen, more than one
    non-RELEASED one), the pin flipped or parked is the first in `KEY_PIN_ORDER`, the
    oldest; the others are left as they are.

    Issue #2008: the frozen park reads its pin `FOR UPDATE` (`_key_pin_for_write`) and
    holds the lock to its commit, so a pin released meanwhile is not loaded (a fresh row
    records the park) and a writer holding the pin commits first.

    Issue #2007: both inserts, the ACTIVE pin and the frozen park's fresh row, are
    refused by the one-live-pin index (`uq_route_live_per_res_device`, WIRE-LEDGER-3)
    when another writer committed a live pin of the key, ACTIVE or FAILED, after this
    call read the key. The session is rolled back and the decision runs again, a lost
    round, against that pin. The winner's writer never saw this provision's routes and
    this provision never saw the winner's, so the pin keeps both (`union_routes`, the
    pin's routes first): an ACTIVE pin is widened by `_widen_pin`, a FAILED pin is
    flipped ACTIVE by the compare-and-swap below with the union, and on a frozen
    reservation the pin, an ACTIVE one without every route of this provision included, is
    parked with this provision's routes added, as the park always does. A lost round reads
    the pin it writes `FOR UPDATE`, and a compare-and-swap of a lost round that matches
    nothing goes round again instead of answering the pin as it stands. At most
    `LIVE_PIN_INSERT_ATTEMPTS` rounds; then `LivePinInsertRefused`
    is raised, nothing written. The first round is the serial order's, unchanged: an
    ACTIVE pin found there is returned unchanged and a FAILED one flipped with `routes`
    alone. Before #2007 the index covered ACTIVE pins only, so an ACTIVE insert beside a
    concurrent writer's FAILED pin was not refused and left the key with two live pins,
    and a refused ACTIVE insert answered None when the winner was FAILED.
    """
    res_uuid = _as_uuid(reservation_id)
    dev_uuid = _as_uuid(device_id)
    for attempt in range(LIVE_PIN_INSERT_ATTEMPTS):
        row = await _record_route_active_once(db, res_uuid, dev_uuid, routes, lost_race=attempt > 0)
        if row is not _ROUND_LOST:
            return row
    raise LivePinInsertRefused("route pin write lost to a concurrent writer on every round")


async def _record_route_active_once(
    db: AsyncSession,
    res_uuid: uuid.UUID,
    dev_uuid: uuid.UUID,
    routes: list[dict],
    *,
    lost_race: bool,
) -> RouteAssignment | None | object:
    """One round of `record_route_active` (see its docstring): the row it answers, or
    `_ROUND_LOST` when it lost to a concurrent writer and the session was rolled back.
    `lost_race`: an earlier round of this call lost, so the key's pin was written by a
    writer that never saw `routes`."""
    # Held to this round's commit or rollback, before any ledger read (WIRE-LEDGER-4).
    frozen = await hold_wiring_state(db, res_uuid)
    active = select(RouteAssignment).where(
        RouteAssignment.reservation_id == res_uuid,
        RouteAssignment.device_id == dev_uuid,
        RouteAssignment.status == "ACTIVE",
    )
    if lost_race:
        active = active.with_for_update()
    existing = (await db.execute(active)).scalar_one_or_none()
    if existing is not None and not lost_race:
        # Nothing is written: end the transaction so the wiring state is not held.
        await db.commit()
        return existing
    # On a frozen reservation the winner's pin is not widened as ACTIVE: one without every
    # route of this provision is parked with them below.
    if existing is not None and not (frozen and routes_not_in(routes, existing.routes)):
        return await _widen_pin(db, existing, routes, res_uuid, dev_uuid)

    if frozen:
        # Issue #2008: the pin parked is read under its row lock, held to the commit
        # below (nothing on SQLite), so the park is written on the pin as read.
        row = (await db.execute(_key_pin_for_write(res_uuid, dev_uuid))).scalars().first()
        if row is None:
            row = RouteAssignment(
                reservation_id=res_uuid,
                device_id=dev_uuid,
                routes=routes,
                status="FAILED",
                intended="RELEASED",
                attempts=0,
                last_error=FROZEN_PROVISION_PENDING_REMOVAL,
            )
            # Issue #2007: refused when another writer committed a live pin of the
            # key since the read; the next round parks that pin.
            if not await _insert_live_pin(db, row):
                return _ROUND_LOST
        else:
            # Keep the row's existing pinned routes on a flip, widened by the routes
            # this provision just configured (issue #1001): the release channel must
            # remove everything that may now be on the switch, and for an intent-driven
            # switch `routes` can differ from the old pin. For a config-derived switch
            # the two are the same set, so the union is the pin unchanged.
            row.routes = union_routes(row.routes, routes)
            row.status = "FAILED"
            row.intended = "RELEASED"
            row.last_error = FROZEN_PROVISION_PENDING_REMOVAL
            # This write finalizes the row for the release channel (issue #817).
            row.claimed_until = None
            await db.commit()
        await db.refresh(row)
        logger.warning(
            "Route provision for frozen reservation %s landed on switch %s; "
            "parked FAILED intended RELEASED for the release retry channel",
            res_uuid,
            dev_uuid,
        )
        return row

    failed = (
        select(RouteAssignment)
        .where(
            RouteAssignment.reservation_id == res_uuid,
            RouteAssignment.device_id == dev_uuid,
            RouteAssignment.status == "FAILED",
        )
        .order_by(*KEY_PIN_ORDER)
    )
    if lost_race:
        # Issue #2007: read under its row lock, so the union below is of the routes
        # the pin holds when the flip writes.
        failed = failed.limit(1).with_for_update()
    reusable = (await db.execute(failed)).scalars().first()
    if reusable is not None:
        reusable_id = reusable.id
        result = await db.execute(
            update(RouteAssignment)
            .where(
                RouteAssignment.id == reusable_id,
                RouteAssignment.status == "FAILED",
            )
            .values(
                status="ACTIVE",
                intended="ACTIVE",
                # Issue #2007: in a lost round the pin keeps the routes its writer
                # recorded, with this provision's added.
                routes=union_routes(reusable.routes, routes) if lost_race else routes,
                last_error=None,
                released_at=None,
                # The row is settled ACTIVE, so it holds no drive claim (issue #817).
                claimed_until=None,
            )
        )
        if result.rowcount == 0:
            if lost_race:
                await db.rollback()
                return _ROUND_LOST
            # A concurrent writer (the ordinary consumer path and the wiring-retry
            # sweep can both reach this function for the same row) already flipped
            # or released it between our SELECT and this UPDATE: never overwrite
            # the winner, re-read and return its row as-is.
            await db.rollback()
            winner = (
                await db.execute(select(RouteAssignment).where(RouteAssignment.id == reusable_id))
            ).scalar_one_or_none()
            logger.info(
                "stale reattempt writer skipped for L3 switch %s, reservation %s: "
                "row already flipped by a concurrent writer",
                dev_uuid,
                res_uuid,
            )
            return winner
        await db.commit()
        await db.refresh(reusable)
        logger.info(
            "Reattempt pinned L3 switch %s ACTIVE for reservation %s",
            dev_uuid,
            res_uuid,
        )
        return reusable

    row = RouteAssignment(
        reservation_id=res_uuid,
        device_id=dev_uuid,
        routes=routes,
        status="ACTIVE",
        intended="ACTIVE",
    )
    # Issue #2007: refused when another writer committed a live pin of the key, ACTIVE
    # or FAILED, since the reads above; the next round widens an ACTIVE winner and
    # flips a FAILED one by the compare-and-swap, keeping the winner's routes.
    if not await _insert_live_pin(db, row):
        return _ROUND_LOST
    await db.refresh(row)
    logger.info(
        "Pinned %d route(s) ACTIVE for L3 switch %s in reservation %s",
        len(routes),
        dev_uuid,
        res_uuid,
    )
    return row


async def _record_added_routes_when_frozen(
    db: AsyncSession, res_uuid: uuid.UUID, dev_uuid: uuid.UUID, added: list[dict], frozen: bool
) -> RouteAssignment | None:
    """What an intent delta records when its pin is no longer ACTIVE: on a frozen reservation
    a pending release of the routes the delta added, as `record_route_active` records a
    provision there (its frozen branch); otherwise nothing, and None."""
    if frozen and added:
        return await record_route_active(db, res_uuid, dev_uuid, added)
    # Nothing is written: end the transaction so the wiring state is not held.
    await db.commit()
    return None


async def record_route_reconciled(
    db: AsyncSession,
    reservation_id: uuid.UUID | str,
    device_id: uuid.UUID | str,
    routes: list[dict],
    previous_routes: list[dict],
) -> RouteAssignment | None:
    """Advance an already-ACTIVE L3 pin to a new route set after a clean intent
    delta (ADR 0014 Decision 3, issue #34 phase 3).

    Unlike record_route_active (whose existing-ACTIVE short-circuit exists so a
    plain REDELIVERY of an already-applied provision never touches the pin), this
    WRITES the new route list onto an EXISTING ACTIVE row: intent-driven switches
    are the deliberate exception to the #20 "pinned, never re-derived" rule (ADR
    0014 Decision 3), so a save that changes intent must actually advance what is
    pinned, or the reconcile is theater. Only called by
    _apply_l3_adjacency's "reconcile" item kind, after a clean drive of that
    switch's remove/add delta; `routes` is the new FULL set to pin (not just the
    added routes), computed by the caller from the delta actually driven (the
    caller passes the previous set instead of the full target when the reservation
    was frozen before the delta and only removals ran; see ADR 0014 addendum X3).

    Compare-and-swap (review fix P2, issue #34 phase 3 review; extends the #412
    "an ACTIVE row is immutable to a stale writer" invariant to this new writer):
    `previous_routes` is the pinned set THIS delta was actually computed against
    (the caller reads it in the same pass that computed `remove_routes`/
    `add_routes`). Before writing anything, this function re-checks that the
    row's CURRENT `.routes` still equals `previous_routes`; a mismatch means a
    FASTER concurrent writer already advanced (or failed) this row since this
    delta was computed -- reachable only when more than one process pulls the
    durable wiring_changed consumer (EXECUTION_POLLER_ONLY, docs/ENV_VARS.md;
    within one replica the consumer processes one message at a time, so this
    never fires) -- and this call is a logged, silent no-op: writing our
    now-stale delta on top would downgrade or corrupt whatever the faster writer
    just established. The comparison is a plain Python list/dict equality
    within this function's own SELECT-then-write session (the same discipline
    record_route_failed's #412 check already uses below), not a database-level
    atomic `UPDATE ... WHERE routes = ...`: `route_assignments.routes` is a
    plain `JSON` column (not `JSONB`) on Postgres, which has no `=` operator for
    direct SQL comparison, and widening the column is a schema change out of
    scope for this fix. The row is loaded `with_for_update()` (the same idiom
    cabling's `_load_fork(..., for_update=True)` uses) and the lock is held
    through this function's own commit, so the compare-and-swap happens under
    the lock: a second concurrent writer's SELECT for the SAME row blocks until
    this transaction commits or rolls back, then sees the (possibly just-moved)
    pin and correctly no-ops instead of racing this one between an unlocked
    compare and write.

    Mirrors record_route_active's frozen check, read under the reservation's wiring
    state held to this record's commit (`hold_wiring_state`): on a frozen reservation the
    pin is not advanced but parked FAILED intended RELEASED
    (FROZEN_PROVISION_PENDING_REMOVAL), exactly like record_route_active's frozen
    branch, with the routes it had and `routes` (`union_routes`), so the
    release-direction retry channel removes both. The frozen fact is judged AFTER the
    compare-and-swap: a stale writer must never touch the row at all, frozen or not.

    Returns None when no ACTIVE row exists for this (reservation, device) (the
    caller guarantees one; a concurrent writer released it between the caller's
    read and this call) or when the compare-and-swap found a stale writer. With no ACTIVE
    row on a frozen reservation, the routes the delta added are recorded as a pending
    release (`_record_added_routes_when_frozen`), whose row is answered.
    """
    res_uuid = _as_uuid(reservation_id)
    dev_uuid = _as_uuid(device_id)

    # Held to this record's commit or rollback, before any ledger read (WIRE-LEDGER-14).
    frozen = await hold_wiring_state(db, res_uuid)
    row = (
        (
            await db.execute(
                select(RouteAssignment)
                .where(
                    RouteAssignment.reservation_id == res_uuid,
                    RouteAssignment.device_id == dev_uuid,
                    RouteAssignment.status == "ACTIVE",
                )
                .with_for_update()
            )
        )
        .scalars()
        .first()
    )
    if row is None:
        return await _record_added_routes_when_frozen(
            db, res_uuid, dev_uuid, routes_not_in(routes, previous_routes), frozen
        )

    if row.routes != previous_routes:
        logger.info(
            "stale reconcile writer skipped for L3 switch %s, reservation %s: "
            "pinned routes moved since this delta was computed",
            dev_uuid,
            res_uuid,
        )
        await db.commit()
        return None

    if frozen:
        # The delta configured its added routes before it was recorded, so the pin keeps
        # its own routes and gains them (union_routes), as record_route_active's park does.
        row.routes = union_routes(row.routes, routes)
        row.status = "FAILED"
        row.intended = "RELEASED"
        row.last_error = FROZEN_PROVISION_PENDING_REMOVAL
        await db.commit()
        await db.refresh(row)
        logger.warning(
            "L3 intent-delta reconcile for frozen reservation %s landed on switch %s; "
            "parked FAILED intended RELEASED for the release retry channel",
            res_uuid,
            dev_uuid,
        )
        return row

    row.routes = routes
    await db.commit()
    await db.refresh(row)
    logger.info(
        "Advanced pinned route set for L3 switch %s in reservation %s (%d route(s))",
        dev_uuid,
        res_uuid,
        len(routes),
    )
    return row


async def record_route_reconcile_failed(
    db: AsyncSession,
    reservation_id: uuid.UUID | str,
    device_id: uuid.UUID | str,
    attempts: int,
    last_error: str | None,
    previous_routes: list[dict],
    *,
    possibly_installed: list[dict] | None = None,
) -> RouteAssignment | None:
    """Record a failed intent-delta reconcile against an already-ACTIVE L3 pin
    (ADR 0014 Decision 3, issue #34 phase 3).

    Unlike record_route_failed's build-direction call (whose #412 stale-writer
    guard exists for a FRESH provision race, where an existing ACTIVE row means
    "a concurrent writer already won"), a reconcile failure targets a row that is
    ALREADY ACTIVE for this reservation's own PRIOR pin: this writer IS the one
    that owns that row's history for this pass IF its delta is still current, so
    the #412 ambiguity there does not apply verbatim; it is instead covered by
    the compare-and-swap below. `intended` stays "ACTIVE" (a build-direction
    failure, issue #369, so the build-direction retry channel picks it up) and
    `attempts` accumulate.

    `routes` records what MAY be installed on the switch after the failed pass
    (issue #1001). With `possibly_installed` None (nothing was driven: a gate
    refusal, a driver load failure, a login failure) the previous pin is kept
    verbatim, since nothing on the switch changed. After a partial drive the
    caller passes `possibly_installed`: the previous routes whose removal did not
    confirm plus every added route the pass drove (a superset, which is safe
    because removing an absent route is idempotent by driver contract). The row
    stays FAILED intended ACTIVE; a terminal teardown parks it intended RELEASED
    and removes exactly these routes, and a later provision over it (a save or a
    retry) removes the ones its new intent no longer names before configuring
    the intent (removes before adds). Keeping only the previous pin, as before
    #1001, left both the added routes and, after a successful rebuild, the
    unremoved previous routes on the switch with no record of them.

    Compare-and-swap (review fix P2, issue #34 phase 3 review): `previous_routes`
    is the pinned set this delta was computed against; if the row's CURRENT
    `.routes` no longer equals it, a faster concurrent writer already moved this
    row (reachable only with more than one process pulling the durable
    wiring_changed consumer), and this call is a logged, silent no-op rather than
    flipping a row a faster writer already advanced to FAILED out from under it.
    See record_route_reconciled's docstring for why this is a Python-level
    equality check (not a SQL-level atomic UPDATE) protected by loading the row
    `with_for_update()` and holding the lock through this function's own commit,
    so the compare happens under the lock rather than racing an unlocked write.

    Returns None when the row is no longer ACTIVE by the time this runs (a
    concurrent writer released or already failed it first) or when the
    compare-and-swap found a stale writer: whichever writer got there first (or
    is still working from current data) owns the row's fate. With no ACTIVE row on a frozen
    reservation, the routes the delta tried to add are recorded as `record_route_reconciled`
    records them there.

    Issue #1501, the record_route_failed rule: on a reservation whose wiring is
    frozen (read inside this UPDATE, `wiring_due.frozen_build_failure_values`, under the
    reservation's wiring state, `hold_wiring_state`) the
    failure is recorded intended RELEASED with attempts 0 and the reason
    `TEARDOWN_PENDING_REMOVAL` (what the teardown's park records), keeping the routes
    above, so the release-direction retry channels remove everything the failed delta may
    have left (the record_route_reconciled frozen branch's direction for the failure
    case). Otherwise, as before, intended ACTIVE with the attempts added.
    """
    res_uuid = _as_uuid(reservation_id)
    dev_uuid = _as_uuid(device_id)
    # Held to this write's commit or rollback, so the frozen fact its UPDATE reads stands.
    frozen = await hold_wiring_state(db, res_uuid)
    row = (
        (
            await db.execute(
                select(RouteAssignment)
                .where(
                    RouteAssignment.reservation_id == res_uuid,
                    RouteAssignment.device_id == dev_uuid,
                    RouteAssignment.status == "ACTIVE",
                )
                .with_for_update()
            )
        )
        .scalars()
        .first()
    )
    if row is None:
        return await _record_added_routes_when_frozen(
            db, res_uuid, dev_uuid, routes_not_in(possibly_installed, previous_routes), frozen
        )
    if row.routes != previous_routes:
        logger.info(
            "stale reconcile writer skipped for L3 switch %s, reservation %s: "
            "pinned routes moved since this delta was computed",
            dev_uuid,
            res_uuid,
        )
        await db.commit()
        return None
    row.status = "FAILED"
    # Issue #1501: on a frozen reservation, the teardown park's state (intended RELEASED,
    # attempts 0, TEARDOWN_PENDING_REMOVAL), decided in this UPDATE's own statement.
    frozen_values = frozen_build_failure_values(
        RouteAssignment,
        func.coalesce(RouteAssignment.attempts, 0) + attempts,
        last_error=last_error,
        frozen_last_error=TEARDOWN_PENDING_REMOVAL,
    )
    row.intended = frozen_values["intended"]
    row.attempts = frozen_values["attempts"]
    row.last_error = frozen_values["last_error"]
    if possibly_installed is not None:
        row.routes = possibly_installed
    # The drive this failure records is over, so release the claim (issue #817).
    row.claimed_until = None
    await db.commit()
    await db.refresh(row)
    logger.warning(
        "L3 intent-delta reconcile failed for switch %s, reservation %s: %s",
        dev_uuid,
        res_uuid,
        last_error,
    )
    return row


async def _record_route_failed_for_row(
    db: AsyncSession,
    row_id: uuid.UUID,
    expected_status: str,
    *,
    res_uuid: uuid.UUID,
    dev_uuid: uuid.UUID,
    routes: list[dict] | None,
    attempts: int,
    last_error: str | None,
    intended: str,
    claims: WiringRowClaims | None,
    holder_or_unclaimed: bool,
) -> RouteAssignment | None:
    """The row-identity compare-and-swap behind record_route_failed's `row_id` path.

    See record_route_failed's docstring for why the retry channels write by row id
    (issue #814). One atomic `UPDATE ... WHERE id AND status`, plus the claim clause
    of wiring_claim.claim_write_clauses (issue #1479), no insert branch:
    rowcount zero means a concurrent writer moved the row or another pass holds its
    drive claim, so this failure is not written and the row joins `claims.lost`.

    Issue #1496: on a row this pass does not hold (`claims` None, or the row not in
    `claims.held`), every value is written only where
    `wiring_claim.direction_admits(model, intended)` holds, in the same UPDATE: the
    row still intends the direction this failure records, or the failure is a release
    and the reservation is frozen. Such a write runs before any per-row claim (a
    switch read, template read, driver load, or login failure, an L2 create_vlan or
    re-allocation failure, or an L3 drive-gate or route-limit refusal), so the row may
    have been parked since the pass planned it. The value CASE (`direction_guarded_values`) and
    `RETURNING intended` tell an admitted write from a refused one; a refused write is
    rolled back, which is what leaves every value as it was, returns None, and adds the
    row to `claims.wrong_direction`. A row this pass holds takes no compare: its claim
    compared the direction already. Known gap: with `claims` None a refused write is
    recorded nowhere and logs nothing (no retry caller passes `row_id` without
    `claims` today).
    """
    values: dict = {
        "status": "FAILED",
        "intended": intended,
        "attempts": func.coalesce(RouteAssignment.attempts, 0) + attempts,
        "last_error": last_error,
        # The drive this failure records is over, so release the claim (issue #817).
        "claimed_until": None,
    }
    if routes is not None:
        values["routes"] = routes
    if claims is None or row_id not in claims.held:
        values = direction_guarded_values(RouteAssignment, values, intended)
    result = await db.execute(
        update(RouteAssignment)
        .where(
            RouteAssignment.id == row_id,
            RouteAssignment.status == expected_status,
            *claim_write_clauses(
                RouteAssignment, row_id, claims, holder_or_unclaimed=holder_or_unclaimed
            ),
        )
        .values(**values)
        .returning(RouteAssignment.intended)
    )
    found = result.first()
    if found is not None and found[0] != intended:
        # The direction is not admitted (issue #1496): every value was written back
        # as it was.
        await db.rollback()
        if claims is not None:
            claims.refuse_wrong_direction(RouteAssignment, row_id, intended)
        return None
    if found is None:
        await db.rollback()
        if claims is not None:
            claims.lost.add(row_id)
        logger.warning(
            "Ignoring stale L3 %s failure for switch %s, reservation %s: "
            "row %s is no longer %s or another pass holds its drive claim "
            "(a concurrent writer won)",
            "build" if intended == "ACTIVE" else "release",
            dev_uuid,
            res_uuid,
            row_id,
            expected_status,
        )
        if holder_or_unclaimed and intended == "ACTIVE" and routes:
            # The holder drove these routes: the end of the reservation may have removed and
            # released the pin meanwhile, and only this write names what is on the switch.
            frozen = await hold_wiring_state(db, res_uuid)
            await _record_added_routes_when_frozen(db, res_uuid, dev_uuid, routes, frozen)
        return None
    await db.commit()
    return (
        await db.execute(select(RouteAssignment).where(RouteAssignment.id == row_id))
    ).scalar_one_or_none()


async def _write_key_pin_failure(
    db: AsyncSession,
    row: RouteAssignment,
    values: dict,
    intended: str,
    res_uuid: uuid.UUID,
    dev_uuid: uuid.UUID,
    *,
    lost_race: bool = False,
) -> RouteAssignment | None | object:
    """The write of record_route_failed's key path (issue #2008): one `UPDATE` matching
    the pin's id and the status it was read in.

    The pin was read under its row lock, so on PostgreSQL the status cannot have moved
    and the compare matches. Where no row lock is taken (SQLite) a pin another writer
    flipped (ACTIVE) or released since the read matches nothing: nothing is written,
    the session is rolled back, the stale writer is logged as on the row-id path, and
    the pin is answered as it stands; in a lost round (issue #2007) `_ROUND_LOST` is
    answered instead, so the writer goes round again.
    """
    row_id, status_read = row.id, row.status
    result = await db.execute(
        update(RouteAssignment)
        .where(RouteAssignment.id == row_id, RouteAssignment.status == status_read)
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    if (result.rowcount or 0) != 1:
        await db.rollback()
        if lost_race:
            return _ROUND_LOST
        logger.warning(
            "Ignoring stale L3 %s failure for switch %s, reservation %s: "
            "row %s is no longer %s (a concurrent writer won)",
            "build" if intended == "ACTIVE" else "release",
            dev_uuid,
            res_uuid,
            row_id,
            status_read,
        )
        return (
            await db.execute(select(RouteAssignment).where(RouteAssignment.id == row_id))
        ).scalar_one_or_none()
    await db.commit()
    await db.refresh(row)
    return row


async def record_route_failed(
    db: AsyncSession,
    reservation_id: uuid.UUID | str,
    device_id: uuid.UUID | str,
    routes: list[dict] | None,
    attempts: int,
    last_error: str | None,
    *,
    intended: str,
    row_id: uuid.UUID | None = None,
    expected_status: str = "FAILED",
    claims: WiringRowClaims | None = None,
    holder_or_unclaimed: bool = False,
) -> RouteAssignment | None:
    """Write (or update) a FAILED route pin for a switch whose provision/removal failed.

    `intended` (issue #369) is the direction THIS write was attempting: "ACTIVE" for a
    failed provision (routes could not be configured), "RELEASED" for a failed removal
    (routes could not be removed). The retry channels split FAILED rows on it. Upserts on
    (reservation, device) for any non-RELEASED row; `attempts` ACCUMULATES.

    The #412 invariant (ADR 0009 "What does not change") extends here: an ACTIVE row is
    immutable to a stale BUILD-direction failure writer. A racing writer that proved this
    switch's routes ACTIVE after our failed build began must never be downgraded. This
    does NOT extend to a RELEASE-direction failure: an ACTIVE row there is the normal
    starting state of a removal that failed (the routes are still genuinely installed),
    and recording it FAILED is the point of issue #369. `routes` is stored so the pinned
    set survives the failure and the retry re-drives it verbatim; None keeps the row's
    existing pin.

    `row_id` (issue #814) switches the write from the key-based upsert to a
    ROW-IDENTITY compare-and-swap, and is what both retry channels pass: a retry
    records its outcome against the very row it loaded, never against whatever row
    the key resolves to now. The write is one `UPDATE ... WHERE id = :id AND status
    = :expected_status`; a `rowcount` of zero means the row was flipped (ACTIVE by a
    racing reattempt, RELEASED by a save-driven teardown) or deleted while the driver
    call was in flight, so nothing is written, nothing is INSERTED, and None comes
    back with the same "a concurrent writer won" warning the #412 guard logs. Without
    it a stale retry failure whose row had moved on to RELEASED fell through to the
    insert branch and resurrected the pin as a fresh FAILED row (the L2 shape of the
    bug; this path shares the upsert, so it shares the fix). The fresh-build path
    passes no `row_id` and keeps the upsert: a provision after a release is a
    legitimate re-pin.

    `claims` (issue #1479) is the calling retry pass's claim ledger, the
    record_l1_failed shape: on the `row_id` path the compare-and-swap also requires a
    row this pass still holds (its stamp unchanged) or one nobody holds; a refused
    write changes nothing, returns None, and adds the row to `claims.lost`. The
    key-based upsert ignores `claims`. `holder_or_unclaimed` widens the condition for
    the L3 holder's partial-failure write (wiring_claim.claim_write_clauses).

    Issue #1501, the key-based path only, the record_l1_failed rule: a BUILD failure
    landing on a reservation whose wiring is frozen is recorded intended RELEASED with
    attempts 0 and the reason `TEARDOWN_PENDING_REMOVAL`, whatever its own reason, the
    state the terminal teardown parks every FAILED intended-ACTIVE pin in, so the
    release-direction retry channels select it and remove the routes it records
    (removing an absent route is idempotent by driver contract). A pinned reason is not
    kept: the teardown's park does not keep it either, and a removal that then fails
    for the same cause records it again, release-direction (#1199). The frozen fact is
    read inside the UPDATE or INSERT itself (`wiring_due.frozen_build_failure_values`),
    under the reservation's wiring state (`hold_wiring_state`), as on L1.
    The stored routes are written as before. A release failure and every write on a reservation
    that is not frozen are unchanged; the row-id path is unchanged.

    Issue #1987, the key-based path: the key resolves to its first non-RELEASED pin in
    `KEY_PIN_ORDER`, the pin `get_effective_pinned_routes` answers. When the key holds
    an ACTIVE and a FAILED pin, that is the ACTIVE one, exactly as if it were the only
    pin: a build failure changes nothing (the #412 rule above) and a release failure is
    written on the ACTIVE pin, whose routes are the ones installed. The FAILED pin is
    left as it is either way. Before #1987 the pin taken was whichever the database
    returned first.

    Issue #2008, the key-based path: the pin is read `FOR UPDATE` (`_key_pin_for_write`)
    and the lock is held to this call's commit or rollback, the record_l2_failed shape.
    A writer that flips the pin ACTIVE or releases it either commits before the read,
    which then sees the ACTIVE pin (a build failure changes nothing) or does not load the
    released one (the failure is inserted on a fresh row, as for a key with no live pin),
    or waits for this commit and then acts on the pin as written. The write itself is one
    `UPDATE` matching the pin's id and the status it was read in, with the attempts added
    in the statement (`_write_key_pin_failure`): where no row lock is taken (SQLite) a pin
    that moved since the read is not written, the stale writer is logged, and the pin is
    answered as it stands. Before #2008 the read took no lock and the write matched the
    id only, so a pin flipped ACTIVE or released between the read and the commit was
    written over with this failure's values.

    Issue #2007, the key-based path: the insert for a key with no live pin is refused by
    the one-live-pin index (`uq_route_live_per_res_device`, WIRE-LEDGER-3) when another
    writer committed a live pin of the key after the read: a provision's ACTIVE pin, a
    frozen park, or another failure's FAILED pin, including the one WIRE-LEDGER-19
    describes, where two failure writes waited on one pin that was then released and
    both read no pin. The session is rolled back and the read runs again, a lost round:
    the winner is taken under its lock, and since its writer never saw this failure's
    routes nor this failure the winner's, the pin keeps both (`union_routes`, the pin's
    first; `routes` None adds nothing). The failure is written on the winner as above
    with that union, with two exceptions for a build failure. On a winner that is a
    pending removal, FAILED intended RELEASED, it changes nothing but the routes, and
    the pin keeps its intent, attempts, and reason (a pending removal beats a pending
    build, the rule of migration 0029's settle step), through `_widen_pin`. On an
    ACTIVE winner that already records every one of `routes` it writes nothing, as the
    first round does; on an ACTIVE winner missing any of them it is written as on a
    FAILED pin: FAILED intended ACTIVE with the union, its attempts added and its
    reason, so the build is driven again (on a frozen reservation the park of
    WIRE-LEDGER-17), the settle step's rule for an ACTIVE pin beside a pending build.
    The failed build may not have installed those routes, and an ACTIVE pin naming
    them would make every later reconcile skip them. So in a lost round WIRE-LEDGER-7,
    the #412 rule above, is narrowed: it holds for an ACTIVE winner that records every
    route of the failure, not for one it would widen. A compare-and-swap of a lost
    round that matches nothing goes round again. At most `LIVE_PIN_INSERT_ATTEMPTS`
    rounds; then `LivePinInsertRefused` is raised, nothing written. The first round is
    the serial order's, unchanged. Before #2007 such an insert was not refused and the
    key was left with two live pins.
    """
    res_uuid = _as_uuid(reservation_id)
    dev_uuid = _as_uuid(device_id)

    if row_id is not None:
        return await _record_route_failed_for_row(
            db,
            row_id,
            expected_status,
            res_uuid=res_uuid,
            dev_uuid=dev_uuid,
            routes=routes,
            attempts=attempts,
            last_error=last_error,
            intended=intended,
            claims=claims,
            holder_or_unclaimed=holder_or_unclaimed,
        )

    for attempt in range(LIVE_PIN_INSERT_ATTEMPTS):
        row = await _record_route_failed_by_key_once(
            db,
            res_uuid,
            dev_uuid,
            routes,
            attempts,
            last_error,
            intended,
            lost_race=attempt > 0,
        )
        if row is not _ROUND_LOST:
            return row
    raise LivePinInsertRefused("route pin write lost to a concurrent writer on every round")


async def _record_route_failed_by_key_once(
    db: AsyncSession,
    res_uuid: uuid.UUID,
    dev_uuid: uuid.UUID,
    routes: list[dict] | None,
    attempts: int,
    last_error: str | None,
    intended: str,
    *,
    lost_race: bool,
) -> RouteAssignment | None | object:
    """One round of `record_route_failed`'s key path (see its docstring): the row it
    answers, or `_ROUND_LOST` when it lost to a concurrent writer and the session was
    rolled back. `lost_race`: an earlier round of this call lost, so the key's pin was
    written by a writer that never saw `routes`."""
    if intended == "ACTIVE":
        # Held to this round's commit or rollback, so the frozen fact its statement reads
        # stands.
        await hold_wiring_state(db, res_uuid)
    # Issue #2008: the pin is read under its row lock and written by a compare-and-swap
    # on the status it was read in (see the docstring).
    row = (await db.execute(_key_pin_for_write(res_uuid, dev_uuid))).scalars().first()
    if row is not None:
        if (
            lost_race
            and intended == "ACTIVE"
            and row.status != "ACTIVE"
            and row.intended == "RELEASED"
        ):
            # Issue #2007: a build failure that lost the race to a pending removal
            # records its routes on it, and it stays one (a pending removal beats a
            # pending build).
            return await _widen_pin(db, row, routes, res_uuid, dev_uuid)
        if (
            row.status == "ACTIVE"
            and intended == "ACTIVE"
            and not (lost_race and routes_not_in(routes, row.routes))
        ):
            # In a lost round only an ACTIVE winner that already records every one of
            # the failure's routes is left as it is (#2007); one missing a route the
            # failed build may not have installed falls through and is written FAILED
            # intended ACTIVE with the union, so the build is driven again.
            logger.warning(
                "Ignoring stale L3 build failure for switch %s, reservation %s: "
                "row is ACTIVE (a concurrent writer won)",
                dev_uuid,
                res_uuid,
            )
            # Nothing is written: end the transaction so the row lock is not held.
            await db.commit()
            return row
        values: dict = {
            "status": "FAILED",
            "intended": intended,
            "attempts": func.coalesce(RouteAssignment.attempts, 0) + attempts,
            "last_error": last_error,
            # The drive this failure records is over, so release the claim (issue #817).
            "claimed_until": None,
        }
        if intended == "ACTIVE":
            # Issue #1501: decided in this UPDATE's own statement.
            values |= frozen_build_failure_values(
                RouteAssignment,
                values["attempts"],
                last_error=last_error,
                frozen_last_error=TEARDOWN_PENDING_REMOVAL,
            )
        if routes is not None:
            # Issue #2007: in a lost round the pin keeps the routes its writer recorded.
            values["routes"] = union_routes(row.routes, routes) if lost_race else routes
        return await _write_key_pin_failure(
            db, row, values, intended, res_uuid, dev_uuid, lost_race=lost_race
        )

    row = RouteAssignment(
        reservation_id=res_uuid,
        device_id=dev_uuid,
        routes=routes if routes is not None else [],
        status="FAILED",
        intended=intended,
        attempts=attempts,
        last_error=last_error,
    )
    if intended == "ACTIVE":
        # Issue #1501: decided in this INSERT's own statement.
        frozen_values = frozen_build_failure_values(
            RouteAssignment,
            attempts,
            reservation_id=res_uuid,
            last_error=last_error,
            frozen_last_error=TEARDOWN_PENDING_REMOVAL,
        )
        row.intended = frozen_values["intended"]
        row.attempts = frozen_values["attempts"]
        row.last_error = frozen_values["last_error"]
    # Issue #2007: refused when another writer committed a live pin of the key since the
    # read; the next round reads that pin and writes this failure on it with the pin's
    # routes kept (for a build failure over a pending removal, only this failure's
    # routes added; over an ACTIVE pin that records all of them, nothing written).
    if not await _insert_live_pin(db, row):
        return _ROUND_LOST
    await db.refresh(row)
    return row


async def release_route_membership(
    db: AsyncSession,
    reservation_id: uuid.UUID | str,
    device_id: uuid.UUID | str,
    *,
    row_id: uuid.UUID | None = None,
) -> RouteAssignment | None:
    """Flip this reservation's non-RELEASED pin for a switch to RELEASED after clean removal.

    Matches status ACTIVE or FAILED (excludes RELEASED): a FAILED row here is a removal
    attempt that did not confirm success (intended RELEASED), reattempted through the
    retry channel; a successful reattempt flips it RELEASED in place. The release-side
    mirror of record_route_active's reusable-FAILED flip, and the adjacency-aware release
    the phase-5 reconcile drives when a switch leaves the intended set (mirror of
    release_l2_membership).

    Issue #1987: `row_id` narrows the match to the pin the caller drove the removal for
    (a retry's pin, or a pin the terminal teardown parked); without it the key resolves
    to its first non-RELEASED pin in `KEY_PIN_ORDER`, the ACTIVE one when the key holds
    an ACTIVE and a FAILED pin. Either way exactly one pin is released.

    Issue #2008: the pin is read `FOR UPDATE` (`_key_pin_for_write`, the
    release_l2_membership shape) and the lock is held to this call's commit, so a pin
    released meanwhile is not loaded (None, nothing written) and a writer holding the pin
    commits first.
    """
    res_uuid = _as_uuid(reservation_id)
    dev_uuid = _as_uuid(device_id)

    row = (await db.execute(_key_pin_for_write(res_uuid, dev_uuid, row_id))).scalars().first()
    if row is None:
        return None
    row.status = "RELEASED"
    row.intended = "RELEASED"
    row.last_error = None
    row.released_at = datetime.now(timezone.utc)
    # A settled row holds no drive claim (issue #817).
    row.claimed_until = None
    await db.commit()
    logger.info(
        "Released route pin for L3 switch %s in reservation %s (adjacency ended)",
        dev_uuid,
        res_uuid,
    )
    return row


async def park_stale_route_build(
    db: AsyncSession,
    assignment_id: uuid.UUID,
    reason: str,
    *,
    hold: ParkHolds | None = None,
    hold_budget: timedelta | None = None,
) -> RouteAssignment | None:
    """Flip a FAILED intended-ACTIVE route pin to intended RELEASED: its intent is gone.

    Issue #491, the park_stale_l1_build mirror for L3: the switch this provision was
    targeting is no longer in cabling's intended adjacency set, so the provision must
    never be reattempted. The row stays FAILED, flips to intended RELEASED (which
    route_needs_remove admits) and the release-direction channels drive remove_route for
    the PINNED set verbatim (issue #20), settling whatever the failed provision may have
    half-applied. attempts RESET to 0 (the #479 rationale: the release direction has not
    failed yet). A row no longer FAILED is left untouched (ACTIVE: a concurrent writer
    won, the #412 discipline; RELEASED: already settled).

    `hold` (a `wiring_claim.ParkHolds`) is passed by the two passes that deprovision
    the pin's routes themselves right after this park, with no claim: the terminal
    teardown (issue #1814) and the wiring_changed reconcile (issue #1823). The row is
    then read under its lock (nothing on SQLite), and the answer is the parked row or
    None:

      - a pin that is gone, RELEASED, or FAILED and no longer intended ACTIVE
        (another pass parked it first and may hold it, or another writer moved it
        into the release direction) is left as it is and None is answered, so this
        pass does not deprovision it: that is the other pass's work, or
        release-direction work for the retry channels;
      - an ACTIVE pin (a retry that read the intent before the reconcile's save built
        it since the pass read it, issue #1823) is answered as it is, after a commit
        that releases its lock, unparked and unheld: the reconcile deprovisions the
        routes it records, as before #1823 (no retry channel selects or claims an
        ACTIVE pin); the teardown never parks an ACTIVE pin;
      - a pin still intended ACTIVE that no pass holds is parked and left held for the
        deprovision's drive (`claimed_until` now plus `hold_budget`, or, when none is
        given, `wiring_claim.l3_pin_claim_budget` of its recorded routes, the budget a
        retry's claim of that deprovision takes, `wiring_claim.park_hold_stamp`), so
        neither the retry tick's due select nor a claim takes it while the pass drives
        it; the stamp is recorded in `hold` after the commit;
      - a pin still intended ACTIVE under a live claim is one a retry pass holds for a
        build (a hold of these passes is only ever on a pin parked intended RELEASED).
        It keeps main's handling: it is parked with that claim cleared and no hold
        written, so the holder's partial-failure write still lands (WIRE-CLAIM-8,
        WIRE-TEARDOWN-6).

    The pass's release or failure write clears the stamp, and so does `ParkHolds.clear`
    when the pass ends before either. Every other caller hands the row to the release
    channels and drops the claim (issue #817).
    """
    stmt = select(RouteAssignment).where(RouteAssignment.id == assignment_id)
    if hold is not None:
        # Locked, so a claim cannot land between the stamp's read and this write: the
        # claim waits, then finds the row held.
        stmt = stmt.with_for_update()
    result = await db.execute(stmt)
    row = result.scalar_one_or_none()
    if hold is not None and row is not None and row.status == "ACTIVE":
        # Release the row lock now (a commit keeps the returned row loaded; a rollback
        # would expire it): the caller removes the ACTIVE pin's routes next (#1823).
        await db.commit()
        return row
    if hold is not None and (row is None or row.status != "FAILED" or row.intended != "ACTIVE"):
        await db.rollback()
        return None
    if row is None or row.status != "FAILED":
        return row
    row.intended = "RELEASED"
    row.attempts = 0
    row.last_error = reason
    budget = hold_budget if hold_budget is not None else l3_pin_claim_budget(len(row.routes or []))
    stamp = park_hold_stamp(row.claimed_until, budget) if hold is not None else None
    row.claimed_until = stamp
    await db.commit()
    if hold is not None and stamp is not None:
        hold.record(RouteAssignment, row.id, stamp, (str(row.device_id), str(row.id)))
    logger.warning(
        "Build intent gone for L3 route pin %s (switch %s, reservation %s); "
        "parked FAILED intended RELEASED for the release-direction channels",
        row.id,
        row.device_id,
        row.reservation_id,
    )
    return row


async def route_needs_remove(
    db: AsyncSession,
    reservation_id: uuid.UUID | str,
    device_id: uuid.UUID | str,
) -> bool:
    """True when this switch's routes are believed still installed and a removal belongs.

    The idempotency gate for a deprovision (mirror of membership_needs_remove): true for an
    ACTIVE pin, and also for a FAILED row whose intended is RELEASED (a removal that never
    confirmed, so routes may still be installed). A FAILED row whose intended is ACTIVE is
    excluded here because it is still a build: its routes may well be partly installed
    (issue #1001), but the way they come off is direction-explicit, never this gate. A
    terminal teardown parks such a row intended RELEASED first (TEARDOWN_PENDING_REMOVAL),
    the reconcile's stale-build settlement parks it the same way, and a provision over it
    removes the routes its new intent drops (possibly_installed_routes).

    The pin judged is the key's first non-RELEASED pin in `KEY_PIN_ORDER` (issue #1987),
    so a key holding an ACTIVE pin answers true whatever FAILED pin it also holds.
    """
    res_uuid = _as_uuid(reservation_id)
    dev_uuid = _as_uuid(device_id)
    result = await db.execute(
        select(RouteAssignment.status, RouteAssignment.intended)
        .where(
            RouteAssignment.reservation_id == res_uuid,
            RouteAssignment.device_id == dev_uuid,
            RouteAssignment.status != "RELEASED",
        )
        .order_by(*KEY_PIN_ORDER)
    )
    row = result.first()
    if row is None:
        return False
    status, intended = row
    return status == "ACTIVE" or (status == "FAILED" and intended == "RELEASED")


async def possibly_installed_routes(
    db: AsyncSession,
    reservation_id: uuid.UUID | str,
    device_id: uuid.UUID | str,
) -> list[dict]:
    """The routes a FAILED pin for this switch records as possibly installed (issue #1001).

    A FAILED row of either direction keeps the routes an earlier provision, intent-delta
    reconcile, or removal may have left on the switch. A provision drives remove_route for
    the ones its own route set does not name before it configures that set, so a rebuild
    never forgets them. Empty when there is no FAILED row (a fresh provision, or an
    ACTIVE pin, which a provision never targets). With more than one FAILED pin for the
    key, the first in `KEY_PIN_ORDER`, the oldest (issue #1987).
    """
    res_uuid = _as_uuid(reservation_id)
    dev_uuid = _as_uuid(device_id)
    row = (
        (
            await db.execute(
                select(RouteAssignment)
                .where(
                    RouteAssignment.reservation_id == res_uuid,
                    RouteAssignment.device_id == dev_uuid,
                    RouteAssignment.status == "FAILED",
                )
                .order_by(*KEY_PIN_ORDER)
            )
        )
        .scalars()
        .first()
    )
    return [] if row is None else list(row.routes or [])


async def get_effective_pinned_routes(
    db: AsyncSession,
    reservation_id: uuid.UUID | str,
    device_id: uuid.UUID | str,
) -> list[dict] | None:
    """Return the pinned route set of this reservation's non-RELEASED pin, ACTIVE or FAILED.

    The provision path calls this FIRST so a redelivery or a retry re-provisions the
    ORIGINAL pinned set, never a re-derived one (issue #20), even when the prior attempt
    left the row FAILED rather than ACTIVE. Returns None when no non-RELEASED row exists
    (a genuinely fresh provision), whereupon the caller reads the switch's latest config
    version to establish the pin.

    Also None when the row records no routes (issue #1004). A provision never pins an
    empty set (a switch whose route source yields nothing is not provisioned), so an
    empty `routes` list is only ever a drive-gate or route-limit refusal (issue #1493)
    recorded before anything was applied: it records that nothing is installed, not an
    applied empty set, and the caller falls back to the configured routes exactly as
    for a fresh provision (ADR 0014 Decision 2). Addendum X4's "keeps its applied set"
    needs an applied set.

    The pin read is the key's first non-RELEASED pin in `KEY_PIN_ORDER` (issue #1987):
    when the key holds an ACTIVE and a FAILED pin, the ACTIVE pin's routes, so the
    terminal teardown removes what that pin installed; among FAILED pins, the oldest.
    Before #1987 the order was the string `status` descending, which put FAILED first.
    """
    res_uuid = _as_uuid(reservation_id)
    dev_uuid = _as_uuid(device_id)
    row = (
        (
            await db.execute(
                select(RouteAssignment)
                .where(
                    RouteAssignment.reservation_id == res_uuid,
                    RouteAssignment.device_id == dev_uuid,
                    RouteAssignment.status != "RELEASED",
                )
                .order_by(*KEY_PIN_ORDER)  # ACTIVE before FAILED, then oldest
            )
        )
        .scalars()
        .first()
    )
    if row is None or not row.routes:
        return None
    return row.routes


async def release_unapplied_route_pin(
    db: AsyncSession,
    reservation_id: uuid.UUID | str,
    device_id: uuid.UUID | str,
    *,
    row_id: uuid.UUID | None = None,
) -> RouteAssignment | None:
    """Settle a FAILED pin that records no routes as RELEASED, with no driver call.

    Issue #1004: a drive-gate refusal on a newly adjacent switch records a FAILED row
    with no routes. When the switch's routing intent is then removed and its latest
    config version has no routes either, nothing is installed and nothing is due, so
    the row would otherwise stay FAILED with a stale refusal reason and the retry tick
    would select it forever. Releasing it matches WIRE-L3-4 (a switch with no routes
    from any source holds no pin).

    The row is loaded `with_for_update()` and released only while it is still FAILED
    and its `routes` are still empty, judged on the locked row: a concurrent writer
    that recorded routes on it (a provision that drove something) or flipped it ACTIVE
    wins, and None comes back. A row a retry channel holds a live drive claim on (issue
    #817) is left alone the same way. `row_id` (the retry channel's row identity, issue #814)
    narrows the match to the very row the caller loaded; without it the match is this
    reservation's non-RELEASED row for the switch, the first unclaimed FAILED one in
    `KEY_PIN_ORDER`, the oldest (issue #1987).
    """
    res_uuid = _as_uuid(reservation_id)
    dev_uuid = _as_uuid(device_id)
    stmt = select(RouteAssignment).where(
        RouteAssignment.reservation_id == res_uuid,
        RouteAssignment.device_id == dev_uuid,
        RouteAssignment.status == "FAILED",
        unclaimed(RouteAssignment, datetime.now(timezone.utc)),
    )
    if row_id is not None:
        stmt = stmt.where(RouteAssignment.id == row_id)
    row = (await db.execute(stmt.order_by(*KEY_PIN_ORDER).with_for_update())).scalars().first()
    if row is None or row.routes:
        await db.rollback()
        return None
    row.status = "RELEASED"
    row.intended = "RELEASED"
    row.last_error = None
    row.released_at = datetime.now(timezone.utc)
    row.claimed_until = None
    await db.commit()
    logger.info(
        "Released unapplied route pin for L3 switch %s in reservation %s: no routing "
        "intent and no configured routes, nothing installed",
        dev_uuid,
        res_uuid,
    )
    return row


async def all_route_assignments_for_reservation(
    db: AsyncSession,
    reservation_id: uuid.UUID | str,
) -> list[RouteAssignment]:
    """Return every route pin for a reservation (all statuses), oldest first."""
    res_uuid = _as_uuid(reservation_id)
    result = await db.execute(
        select(RouteAssignment)
        .where(RouteAssignment.reservation_id == res_uuid)
        .order_by(RouteAssignment.created_at.asc())
    )
    return list(result.scalars().all())


async def failed_route_assignments_for_reservation(
    db: AsyncSession,
    reservation_id: uuid.UUID | str,
) -> list[RouteAssignment]:
    """Return this reservation's FAILED route pins, oldest first (retry candidates)."""
    res_uuid = _as_uuid(reservation_id)
    result = await db.execute(
        select(RouteAssignment)
        .where(
            RouteAssignment.reservation_id == res_uuid,
            RouteAssignment.status == "FAILED",
        )
        .order_by(RouteAssignment.created_at.asc())
    )
    return list(result.scalars().all())


async def due_failed_route_rows(
    db: AsyncSession,
    limit: int,
    max_attempts: int,
    now: datetime | None = None,
) -> list[RouteAssignment]:
    """FAILED route pins still under the attempts cap, oldest first, batch-capped.

    The background auto-retry channel's per-tick L3 candidate set, the due_failed_rows
    analogue. It carries the same drive rule, wiring_due.tick_would_drive (issue
    #1190): a pin with a pinned non-retryable reason and a build-direction pin of a
    frozen reservation are not candidates, so they cannot fill the batch; the caller
    keeps both checks for a reservation frozen after this select. The rule reads only
    the reason, the direction, and the freeze, never `routes`, so a FAILED pin that
    records no routes (issue #1004) or possibly-installed routes (issue #1001) is a
    candidate exactly when the tick drove it before.

    RETRY-ONLY, so it also filters on the issue #817 drive claim and takes FOR UPDATE
    SKIP LOCKED on the ledger table, exactly like due_failed_rows: a row another
    channel is currently driving is not a candidate. The per-row compare-and-swap in
    wiring_claim.WiringRowClaims.claim is the real guard; the reconcile's stale-build
    widening reader deliberately carries none of these predicates (see wiring_claim's
    and wiring_due's module docstrings).
    """
    now = now or datetime.now(timezone.utc)
    result = await db.execute(
        select(RouteAssignment)
        .where(
            RouteAssignment.status == "FAILED",
            RouteAssignment.attempts < max_attempts,
            unclaimed(RouteAssignment, now),
            tick_would_drive(RouteAssignment),
        )
        .order_by(RouteAssignment.created_at.asc())
        .limit(limit)
        .with_for_update(skip_locked=True, of=RouteAssignment.__table__)
    )
    return list(result.scalars().all())
