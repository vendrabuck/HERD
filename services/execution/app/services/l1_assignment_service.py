"""L1 cross-connect applied-state projection (ADR 0007 Decision 4, issue #345).

Phase 1 (P3b): the consumer writes an ACTIVE l1_connection_assignments row when
a connect_ports driver call succeeds and flips the row to RELEASED when a
disconnect_ports call succeeds. Nothing consumes the rows yet; this is a new
projection alongside the unchanged execution_runs audit log. Also holds the
frozen-flag setter for reservation_wiring_state (Decision 7) and the migration
backfill reconstruction (a pure, unit-testable helper).
"""

import logging
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import case, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.services._uuid_utils import as_uuid as _as_uuid
from app.services.ledger_live_key import (
    LIVE_ROW_ROUNDS,
    LiveRowWriteRefused,
    insert_live_row,
    lose_round_on_unique_refusal,
)
from app.services.wiring_claim import (
    ParkHolds,
    WiringRowClaims,
    claim_budget,
    claim_write_clauses,
    direction_guarded_values,
    park_hold_stamp,
    unclaimed,
)
from app.services.wiring_due import frozen_build_failure_values, tick_would_drive

logger = logging.getLogger(__name__)

# The last_error written when a successful build lands AFTER the reservation's wiring
# freeze (issue #461): the hardware is now wired for a dead reservation, so the row is
# parked FAILED intended RELEASED and the release-direction retry channels (which run
# while frozen, ADR 0009 phase 3) drive the disconnect. Deliberately outside the
# non-retryable prefixes in wiring_retry_service so the auto channel sweeps it.
FROZEN_BUILD_PENDING_RELEASE = "connect landed after wiring freeze; pending release"

# Reason the terminal teardown parks a FAILED intended-ACTIVE L1 row under (issue
# #1501), the route_service.TEARDOWN_PENDING_REMOVAL mirror: a connect that did not
# confirm may still have landed (a timed-out driver call), so at teardown the row flips
# to intended RELEASED and is disconnected, and, should that fail, the release-direction
# retry channels (which run while frozen) finish it. Outside the non-retryable prefixes.
TEARDOWN_PENDING_DISCONNECT = "reservation ended; pending disconnect"

# Issue #2009, the route_service.KEY_PIN_ORDER shape for L1: the one order the live rows
# of an L1 key (reservation, switch, canonical port pair) are ranked in wherever a reader
# or a key-based writer takes one of them. Before issue #2029 one key could hold an
# ACTIVE and a FAILED row, or two FAILED rows (the active-pair index covers ACTIVE rows
# only); since then `uq_l1_live_per_res_switch_pair` holds a key to one live row and
# migration 0030 settled the keys that held more, so every pick meets at most one row.
# The order is kept as it was, and decides which one is meant should a key ever hold
# more than one: the ACTIVE row, then a FAILED row, then a row in any other status, by
# an explicit rank rather than the string order of the status names; rows of one rank
# oldest first by `created_at`, then by `id`, which is unique, so the same row is taken
# on every run.
ROW_STATUS_RANK = case({"ACTIVE": 0, "FAILED": 1}, value=L1ConnectionAssignment.status, else_=2)
KEY_ROW_ORDER = (
    ROW_STATUS_RANK,
    L1ConnectionAssignment.created_at.asc(),
    L1ConnectionAssignment.id.asc(),
)


def _key_rows(res_uuid: uuid.UUID, switch_uuid: uuid.UUID, port_a: str, port_b: str):
    """The WHERE clauses of one L1 key's live (non-RELEASED) rows; ports canonical."""
    return (
        L1ConnectionAssignment.reservation_id == res_uuid,
        L1ConnectionAssignment.switch_device_id == switch_uuid,
        L1ConnectionAssignment.port_a == port_a,
        L1ConnectionAssignment.port_b == port_b,
        L1ConnectionAssignment.status != "RELEASED",
    )


def _key_row_for_write(res_uuid: uuid.UUID, switch_uuid: uuid.UUID, port_a: str, port_b: str):
    """The read of the one row an L1 key-based writer writes (issue #2008): the key's
    first live row in `KEY_ROW_ORDER`, taken `FOR UPDATE` (nothing on SQLite) and held to
    the writer's commit or rollback, so no other writer moves it between the read and the
    write decided on it, and a row released meanwhile is not loaded. LIMIT 1 locks only
    the row taken (route_service._key_pin_for_write)."""
    return (
        select(L1ConnectionAssignment)
        .where(*_key_rows(res_uuid, switch_uuid, port_a, port_b))
        .order_by(*KEY_ROW_ORDER)
        .limit(1)
        .with_for_update()
    )


def canonical_port_pair(port_a: str, port_b: str) -> tuple[str, str]:
    """Order a switch port pair deterministically.

    A cross-connect is undirected: (port_a, port_b) and (port_b, port_a) name the
    same physical pair. Sorting them before insert makes the active-unique index
    on (switch_device_id, port_a, port_b) meaningful, so a redelivery or a
    reversed-order resolve cannot create a second ACTIVE row for the same pair.
    """
    return (port_a, port_b) if port_a <= port_b else (port_b, port_a)


async def record_l1_connect(
    db: AsyncSession,
    reservation_id: uuid.UUID | str,
    switch_device_id: uuid.UUID | str,
    port_a: str,
    port_b: str,
    physical_connection_id: uuid.UUID | str | None = None,
    *,
    _retry_lost_insert: bool = True,
) -> L1ConnectionAssignment | None:
    """Insert an ACTIVE assignment after a successful connect_ports.

    Idempotent under redelivery: this reservation's existing ACTIVE row for the same
    (switch, canonical pair) short-circuits, and a concurrent connect of this
    reservation that claims the pair first trips the active-unique index, whereupon we
    roll back and return the winner's row. Mirrors find_or_assign_vlan's
    insert-then-catch discipline. When the re-read finds ANOTHER reservation's row
    (issue #2026: its connect committed between this call's read and its commit), or
    finds no ACTIVE row for the pair at all (the winning row left ACTIVE before the
    re-read), the record runs once more from the read, so a row of another reservation
    is superseded as below and this reservation records its own row. Should that second
    insert lose too, whatever the re-read then finds is returned (another reservation's
    ACTIVE row, or None), one WARNING line is logged, and this reservation records no
    row.

    Two guards added by issue #461:

    - Another reservation's ACTIVE row on the same pair is superseded, not adopted:
      an L1 matrix port carries exactly one cross-connect, so THIS successful connect
      proves the old cross-connect no longer exists (the supersede_release_if_reclaimed
      physics, in the build direction). The stale row (typically stranded by a terminal
      teardown that never completed) flips RELEASED and this reservation records its
      own ACTIVE row. Adopting the stale row instead (the pre-#461 behavior) left this
      reservation with NO ledger row, so its own teardown released nothing. The flip
      is a compare-and-swap (issue #2026): one UPDATE matching the row's id while it is
      still ACTIVE, the state it was read in. A row its own reservation moved after the
      read (a failed disconnect to FAILED intended RELEASED, a successful one to
      RELEASED) is left as that reservation wrote it, which is logged, and this record
      goes on to the freeze check and its own row.
    - If the reservation's wiring is already frozen at record time (the terminal
      handler's freeze landed while our driver call was in flight), the build must NOT
      be recorded ACTIVE: the teardown pass has already snapshotted the ledger and will
      never see it. The row is parked FAILED intended RELEASED
      (FROZEN_BUILD_PENDING_RELEASE) so the release-direction retry channels, which run
      while frozen, tear the just-built cross-connect down. This is the record-time
      analogue of the issue #412 guard: the commit path re-checks the invariant the
      caller checked before the driver call. The frozen fact is read under the
      reservation's wiring state, held to this record's commit (`hold_wiring_state`), so
      it still stands when the record is committed.

    Issue #2029: an L1 key holds at most one live row (`uq_l1_live_per_res_switch_pair`,
    WIRE-LEDGER-3). The ACTIVE insert, the frozen park's insert, and the FAILED flip are
    refused (SQLSTATE 23505) when another writer committed a row of the pair after this
    call's reads: an ACTIVE row of another reservation (the active-pair index), or a
    live row of this reservation's key, ACTIVE or FAILED (the one-live-row index). Each
    is handled as the lost insert above: the session is rolled back and the record runs
    once more from the read, which returns this reservation's ACTIVE winner, flips its
    FAILED winner by the compare-and-swap, or on a frozen reservation parks it. Before
    #2029 an ACTIVE insert beside a concurrent failure write's FAILED row of the key was
    not refused and left the key with two live rows, and a refused frozen park or flip
    raised its IntegrityError to the caller.
    """
    res_uuid = _as_uuid(reservation_id)
    switch_uuid = _as_uuid(switch_device_id)
    ca, cb = canonical_port_pair(port_a, port_b)

    async def _lost_insert() -> L1ConnectionAssignment | None:
        """A write of this call lost to a unique index and the session was rolled back
        (this discards the supersede below too): read the winner's committed row."""
        winner = await _find_active(db, switch_uuid, ca, cb)
        if winner is not None and winner.reservation_id == res_uuid:
            # This reservation's own connect (a redelivered event).
            return winner
        if _retry_lost_insert:
            # Issue #2026: a connect of the pair committed its ACTIVE row after this
            # call's read. The re-read finds it still ACTIVE under another reservation,
            # or finds no ACTIVE row (that row was released or failed since, and whose
            # it was is no longer known). Both connects land the same cross-connect on
            # the pair, so run the record once more from the read: an ACTIVE row of
            # another reservation is superseded as any other, and with none left this
            # reservation's own row is inserted. Issue #2029: the same when the winner
            # is a live row of this reservation's key that is not ACTIVE (a failure
            # written by key, a frozen park): the next round flips or parks that row.
            return await record_l1_connect(
                db,
                res_uuid,
                switch_uuid,
                ca,
                cb,
                physical_connection_id,
                _retry_lost_insert=False,
            )
        logger.warning(
            "L1 connect of reservation %s on switch %s pair (%s, %s) recorded no row: "
            "its write lost to a unique index twice; the pair's ACTIVE row is %s",
            res_uuid,
            switch_uuid,
            ca,
            cb,
            "gone" if winner is None else f"reservation {winner.reservation_id}'s",
            extra={"action": "l1_connect_insert_lost_twice"},
        )
        return winner

    # Held to this record's commit, before any ledger read (WIRE-LEDGER-4).
    frozen = await hold_wiring_state(db, res_uuid)
    existing = await _find_active(db, switch_uuid, ca, cb)
    if existing is not None and existing.reservation_id == res_uuid:
        # Nothing is written: end the transaction so the wiring state is not held.
        await db.commit()
        return existing
    if existing is not None:
        # Cross-reservation stale ACTIVE row: superseded by this build (see docstring).
        # Issue #2026: a compare-and-swap on the status read, run in this transaction
        # now (so the ACTIVE insert below does not meet the active-unique index); the
        # commit below (park or insert path) persists both writes together, and an
        # IntegrityError rollback discards both consistently.
        superseded = await db.execute(
            update(L1ConnectionAssignment)
            .where(
                L1ConnectionAssignment.id == existing.id,
                L1ConnectionAssignment.status == "ACTIVE",
            )
            .values(
                status="RELEASED",
                intended="RELEASED",
                released_at=datetime.now(timezone.utc),
                # A settled row holds no drive claim (issue #817).
                claimed_until=None,
            )
            .execution_options(synchronize_session=False)
        )
        if superseded.rowcount == 1:
            logger.warning(
                "Superseding stale ACTIVE L1 row of reservation %s for switch %s pair "
                "(%s, %s): reservation %s proved the pair by a successful connect",
                existing.reservation_id,
                switch_uuid,
                ca,
                cb,
                res_uuid,
            )
        else:
            logger.info(
                "stale supersede skipped for switch %s pair (%s, %s): reservation %s's "
                "row %s is no longer ACTIVE; left as its reservation wrote it",
                switch_uuid,
                ca,
                cb,
                existing.reservation_id,
                existing.id,
                extra={"action": "l1_supersede_skipped_row_moved"},
            )

    # Record-time freeze check (issue #461, the #412 discipline): the selection-time
    # frozen checks (wiring_changed entry, retry-tick row skip) cannot cover a freeze
    # that lands while the driver call is off-loop; only the commit path can.
    if frozen:
        parked = await _park_frozen_build(db, res_uuid, switch_uuid, ca, cb)
        if parked is not None:
            return parked
        # Issue #2029: the park's insert lost to another writer's live row of the key,
        # committed since the park's read; the session is rolled back (the supersede
        # above with it) and the connect goes the lost insert's way below.
        return await _lost_insert()

    # Reuse this reservation's own prior FAILED row for the same pair (a build that
    # failed, then succeeded on a later apply or a retry): flip it ACTIVE in place
    # rather than inserting a parallel row that would leave a stale FAILED sibling
    # (ADR 0007 Decision 6, phase 4). Index-safe because no ACTIVE row exists (checked
    # above), and reservation-scoped so it never adopts another reservation's failure.
    reusable = await _find_reusable_failed(db, res_uuid, switch_uuid, ca, cb)
    if reusable is not None:
        values: dict = {
            "status": "ACTIVE",
            "intended": "ACTIVE",
            "last_error": None,
            "released_at": None,
            # The row is settled ACTIVE, so it holds no drive claim (issue #817).
            "claimed_until": None,
            # The time of this connect, which supersede_release_if_reclaimed orders by.
            "created_at": func.now(),
        }
        if physical_connection_id and reusable.physical_connection_id is None:
            values["physical_connection_id"] = _as_uuid(physical_connection_id)
        reusable_id = reusable.id
        try:
            result = await db.execute(
                update(L1ConnectionAssignment)
                .where(
                    L1ConnectionAssignment.id == reusable_id,
                    L1ConnectionAssignment.status == "FAILED",
                )
                .values(**values)
            )
        except IntegrityError as exc:
            # The flip makes the row ACTIVE, so another reservation's connect of the
            # pair that committed its ACTIVE row after this call's read refuses it on the
            # active-pair index: the lost insert's way below (issue #2029).
            await lose_round_on_unique_refusal(db, exc)
            return await _lost_insert()
        if result.rowcount == 0:
            # A concurrent writer (the consumer apply and either retry channel all
            # reach this function) flipped or released the row between our SELECT and
            # this UPDATE: never overwrite the winner, re-read and return its row
            # as-is. The same SQL compare-and-swap record_route_active uses, aligned
            # here by issue #817 so all three layers share one flip discipline.
            await db.rollback()
            winner = (
                await db.execute(
                    select(L1ConnectionAssignment).where(L1ConnectionAssignment.id == reusable_id)
                )
            ).scalar_one_or_none()
            logger.info(
                "stale reattempt writer skipped for switch %s pair (%s, %s), "
                "reservation %s: row already flipped by a concurrent writer",
                switch_uuid,
                ca,
                cb,
                res_uuid,
            )
            return winner
        await db.commit()
        await db.refresh(reusable)
        logger.info(
            "Reattempt flipped FAILED to ACTIVE for switch %s pair (%s, %s), reservation %s",
            switch_uuid,
            ca,
            cb,
            res_uuid,
        )
        return reusable

    assignment = L1ConnectionAssignment(
        reservation_id=res_uuid,
        switch_device_id=switch_uuid,
        port_a=ca,
        port_b=cb,
        physical_connection_id=_as_uuid(physical_connection_id) if physical_connection_id else None,
        status="ACTIVE",
        intended="ACTIVE",
    )
    # A concurrent connect claimed this pair first (the active-pair index), or another
    # writer of this reservation's key committed a live row of it since the reads above
    # (the one-live-row index, issue #2029): the session is rolled back (this discards
    # the supersede above too) and the winner's committed row is read.
    if not await insert_live_row(db, assignment, f"L1 connect row of switch {switch_uuid}"):
        return await _lost_insert()
    await db.refresh(assignment)
    logger.info(
        "Recorded ACTIVE L1 assignment for switch %s pair (%s, %s), reservation %s",
        switch_uuid,
        ca,
        cb,
        res_uuid,
    )
    return assignment


async def release_l1_connection(
    db: AsyncSession,
    reservation_id: uuid.UUID | str,
    switch_device_id: uuid.UUID | str,
    port_a: str,
    port_b: str,
) -> L1ConnectionAssignment | None:
    """Flip this reservation's ACTIVE (or retried-FAILED) row for a pair to RELEASED.

    Returns the released row, or None if no matching row (already released, or
    never recorded). Keyed on reservation plus the canonical pair so a teardown
    only releases what this reservation holds. Matches status ACTIVE or FAILED
    (excludes RELEASED): a FAILED row here is a prior disconnect attempt that did
    not confirm success (intended RELEASED), reattempted through the retry
    channel; a successful reattempt flips it RELEASED in place, the release-side
    mirror of record_l1_connect's reusable-FAILED flip for the build direction.

    Issue #2008: the row is read `FOR UPDATE` and the lock is held to the commit. The
    row released is the key's first live row in `KEY_ROW_ORDER` (issue #2009,
    `_key_row_for_write`), only that row locked. Since issue #2029 a key holds at most one
    live row (`uq_l1_live_per_res_switch_pair`), so the key's live row is the row the
    caller drove whenever that row is still live: the retry channel's successful
    disconnect and `supersede_release_if_reclaimed`, which release by key a row they hold,
    can no longer release another live row of the key instead. Should a key hold more
    than one (a ledger below the guard), the ACTIVE row is released and a FAILED twin is
    left as it is; of two FAILED rows the oldest.
    """
    res_uuid = _as_uuid(reservation_id)
    switch_uuid = _as_uuid(switch_device_id)
    ca, cb = canonical_port_pair(port_a, port_b)

    # Issue #2008: read under the row lock (nothing on SQLite), held to the commit below,
    # the release_l2_membership shape: a row released meanwhile is not loaded, and a
    # writer holding the row commits first.
    result = await db.execute(_key_row_for_write(res_uuid, switch_uuid, ca, cb))
    row = result.scalars().first()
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
        "Released L1 assignment for switch %s pair (%s, %s), reservation %s",
        switch_uuid,
        ca,
        cb,
        res_uuid,
    )
    return row


async def _find_active(
    db: AsyncSession, switch_uuid: uuid.UUID, port_a: str, port_b: str
) -> L1ConnectionAssignment | None:
    result = await db.execute(
        select(L1ConnectionAssignment).where(
            L1ConnectionAssignment.switch_device_id == switch_uuid,
            L1ConnectionAssignment.port_a == port_a,
            L1ConnectionAssignment.port_b == port_b,
            L1ConnectionAssignment.status == "ACTIVE",
        )
    )
    return result.scalar_one_or_none()


async def _find_reusable_failed(
    db: AsyncSession,
    reservation_id: uuid.UUID,
    switch_uuid: uuid.UUID,
    port_a: str,
    port_b: str,
) -> L1ConnectionAssignment | None:
    """This reservation's non-RELEASED (FAILED) row for a pair, if any.

    The candidate a successful (re)connect flips to ACTIVE in place. RELEASED rows
    are excluded so a torn-down cross-connect is never resurrected. Of two FAILED rows
    the first in `KEY_ROW_ORDER`, the oldest (issue #2009).
    """
    result = await db.execute(
        select(L1ConnectionAssignment)
        .where(
            L1ConnectionAssignment.reservation_id == reservation_id,
            L1ConnectionAssignment.switch_device_id == switch_uuid,
            L1ConnectionAssignment.port_a == port_a,
            L1ConnectionAssignment.port_b == port_b,
            L1ConnectionAssignment.status == "FAILED",
        )
        .order_by(*KEY_ROW_ORDER)
    )
    return result.scalars().first()


async def _park_frozen_build(
    db: AsyncSession,
    res_uuid: uuid.UUID,
    switch_uuid: uuid.UUID,
    port_a: str,
    port_b: str,
) -> L1ConnectionAssignment | None:
    """Park a post-freeze successful build as FAILED intended RELEASED (issue #461).

    The connect succeeded on hardware but the reservation's wiring froze while the
    driver call was in flight, so the terminal teardown never saw (and never will see)
    this pair. Recording it ACTIVE would strand live switch config forever; parking it
    FAILED intended RELEASED hands it to the release-direction retry channels, which
    are allowed to run on a frozen reservation (ADR 0009 phase 3) and drive the
    disconnect. attempts are NOT incremented: the release direction has not failed yet,
    and inflating the counter would push the pending disconnect toward the auto-retry
    cap for no reason. Ports arrive already canonical from record_l1_connect.

    The row parked is the key's first live row in `KEY_ROW_ORDER` (issue #2009), read
    `FOR UPDATE` and held to the commit (issue #2008, `_key_row_for_write`); a row
    released meanwhile is not loaded, and a fresh row records the park. Issue #2029:
    that fresh row is refused by the one-live-row index when another writer committed a
    live row of the key after the read; the session is then rolled back and None is
    answered, and `record_l1_connect` goes round against that row.
    """
    # Issue #2008: the row parked is the key's first live row in KEY_ROW_ORDER (#2009),
    # read under its row lock and held to the commit below.
    result = await db.execute(_key_row_for_write(res_uuid, switch_uuid, port_a, port_b))
    row = result.scalars().first()
    if row is None:
        row = L1ConnectionAssignment(
            reservation_id=res_uuid,
            switch_device_id=switch_uuid,
            port_a=port_a,
            port_b=port_b,
            status="FAILED",
            intended="RELEASED",
            attempts=0,
            last_error=FROZEN_BUILD_PENDING_RELEASE,
        )
        # Issue #2029: refused when another writer committed a live row of the key
        # since the read above; the caller goes round and parks that row.
        if not await insert_live_row(db, row, f"L1 frozen park row of switch {switch_uuid}"):
            return None
    else:
        row.status = "FAILED"
        row.intended = "RELEASED"
        row.last_error = FROZEN_BUILD_PENDING_RELEASE
        # The time of this connect, as on the flip in record_l1_connect.
        row.created_at = func.now()
        # This write finalizes the row for the release channel; drop the claim so the
        # pending disconnect is drivable at once (issue #817).
        row.claimed_until = None
        await db.commit()
    await db.refresh(row)
    logger.warning(
        "Build for frozen reservation %s landed on switch %s pair (%s, %s); "
        "parked FAILED intended RELEASED for the release retry channel",
        res_uuid,
        switch_uuid,
        port_a,
        port_b,
    )
    return row


async def freeze_reservation_wiring(
    db: AsyncSession,
    reservation_id: uuid.UUID | str,
) -> ReservationWiringState:
    """Set reservation_wiring_state.frozen = true, upserting the row if absent.

    Called by the terminal-event handlers (Decision 7). Phase 1 write is inert:
    nothing reads frozen yet, but the marker is durable for the phase 3
    wiring_changed no-op guard. Upsert is read-then-insert with an IntegrityError
    fallback so two terminal events for one reservation cannot both insert.

    The write of the state row waits for every record of a build that holds it
    (`hold_wiring_state`): a few statements each, never a driver call. It holds no other
    lock while it waits.

    `frozen_at` (issue #1501) is stamped with the current time only on the transition
    to frozen (an insert, or a row read as not frozen): a redelivered terminal event
    finds the row frozen and leaves the stamp as it was, and a row frozen before the
    column existed keeps NULL. Two freezes racing on one row that both read it as not
    frozen each stamp their own time, the later commit's standing.
    """
    res_uuid = _as_uuid(reservation_id)
    now = datetime.now(timezone.utc)
    result = await db.execute(
        select(ReservationWiringState).where(ReservationWiringState.reservation_id == res_uuid)
    )
    row = result.scalar_one_or_none()
    if row is not None:
        _set_frozen(row, now)
        await db.commit()
        return row

    row = ReservationWiringState(reservation_id=res_uuid, frozen=True, frozen_at=now)
    db.add(row)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        result = await db.execute(
            select(ReservationWiringState).where(ReservationWiringState.reservation_id == res_uuid)
        )
        row = result.scalar_one()
        _set_frozen(row, now)
        await db.commit()
    return row


def _set_frozen(row: ReservationWiringState, now: datetime) -> None:
    """Freeze a loaded wiring state row; stamp `frozen_at` only when it was not frozen."""
    if not row.frozen:
        row.frozen_at = now
    row.frozen = True


async def get_wiring_state(
    db: AsyncSession,
    reservation_id: uuid.UUID | str,
) -> ReservationWiringState | None:
    """Read a reservation's wiring-state row, or None when it does not exist.

    A missing row is the pre-P3b / phase-1-deferred case: phase 1 only ever
    creates the row via freeze_reservation_wiring on a terminal event, so an
    absent row means no terminal event fired and no version was applied. The
    phase 3 consumer treats a missing row as a gap (ADR 0007 Decision 4).
    """
    res_uuid = _as_uuid(reservation_id)
    result = await db.execute(
        select(ReservationWiringState).where(ReservationWiringState.reservation_id == res_uuid)
    )
    return result.scalar_one_or_none()


async def hold_wiring_state(db: AsyncSession, reservation_id: uuid.UUID | str) -> bool:
    """Take the reservation's wiring state for a record; True when the wiring is frozen.

    Every record of a build (its success, a failure written by key, or an L1 or L2 failure
    written by row id on a row the pass holds) calls this before it reads or writes a ledger
    row, in the transaction that commits the record. The state row
    is read `FOR SHARE` and the lock is held to that transaction's commit or rollback, and
    `freeze_reservation_wiring` updates the same row, so of a record and a freeze one comes
    first: the freeze waits for a record that read the wiring as not frozen, and the
    terminal teardown, which reads the ledger after the freeze committed, reads that
    record's row; or the record waits for the freeze and answers True here.

    A reservation may have no state row yet. One is then inserted, not frozen and with no
    version, which reads as a missing row does, and committed by itself before the read that
    takes the lock. A freeze that finds it updates
    it; a freeze that inserts first is the row that read finds.

    A share lock, so records of one reservation do not wait for each other on it. Taken before any
    other lock of the transaction, so a transaction that waits here holds nothing another
    one waits for, and the commit of the insert ends nothing of the caller's. The caller ends
    the transaction on every path before it returns or makes a driver call. SQLite has no row
    lock and renders the read without it.
    """
    res_uuid = _as_uuid(reservation_id)
    held = (
        select(ReservationWiringState.frozen)
        .where(ReservationWiringState.reservation_id == res_uuid)
        .with_for_update(read=True)
    )
    frozen = (await db.execute(held)).scalar_one_or_none()
    if frozen is None:
        insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
        await db.execute(
            insert(ReservationWiringState)
            .values(reservation_id=res_uuid)
            .on_conflict_do_nothing(index_elements=[ReservationWiringState.reservation_id])
        )
        await db.commit()
        frozen = (await db.execute(held)).scalar_one()
    return frozen


async def stamp_last_applied(
    db: AsyncSession,
    reservation_id: uuid.UUID | str,
    fork_version: int,
) -> ReservationWiringState:
    """Advance reservation_wiring_state.last_applied_fork_version, upserting the row.

    The monotonic ordering marker (ADR 0007 Decision 4). Called after a version is
    processed, even when the pass left FAILED rows: the version was processed, so a
    replay of the same version is a no-op skip. One statement, a compare-and-swap that
    only raises the marker (issue #2107): `INSERT ... ON CONFLICT (reservation_id) DO
    UPDATE ... WHERE last_applied_fork_version IS NULL OR last_applied_fork_version <
    fork_version`, then a commit. The database decides against the committed row (on
    Postgres a writer that conflicts with an uncommitted one waits for it and then
    re-checks the condition), so two writers in any order leave the higher version and
    a lower stamp never lowers the marker. Never touches frozen or frozen_at. Returns
    the row as it stands after the commit.
    """
    res_uuid = _as_uuid(reservation_id)
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    stmt = insert(ReservationWiringState).values(
        reservation_id=res_uuid, last_applied_fork_version=fork_version
    )
    marker = ReservationWiringState.last_applied_fork_version
    stmt = stmt.on_conflict_do_update(
        index_elements=[ReservationWiringState.reservation_id],
        set_={"last_applied_fork_version": stmt.excluded.last_applied_fork_version},
        where=or_(marker.is_(None), marker < stmt.excluded.last_applied_fork_version),
    )
    await db.execute(stmt)
    await db.commit()
    result = await db.execute(
        select(ReservationWiringState)
        .where(ReservationWiringState.reservation_id == res_uuid)
        .execution_options(populate_existing=True)
    )
    return result.scalar_one()


async def active_assignments_for_reservation(
    db: AsyncSession,
    reservation_id: uuid.UUID | str,
) -> list[L1ConnectionAssignment]:
    """Return this reservation's ACTIVE cross-connect rows (the applied L1 set)."""
    res_uuid = _as_uuid(reservation_id)
    result = await db.execute(
        select(L1ConnectionAssignment).where(
            L1ConnectionAssignment.reservation_id == res_uuid,
            L1ConnectionAssignment.status == "ACTIVE",
        )
    )
    return list(result.scalars().all())


async def all_assignments_for_reservation(
    db: AsyncSession,
    reservation_id: uuid.UUID | str,
) -> list[L1ConnectionAssignment]:
    """Return every assignment row for a reservation (all statuses), oldest first.

    Backs the phase-4 wiring-status surface: the caller wants the full per-connection
    picture (ACTIVE cross-connects, RELEASED history, and FAILED rows needing retry),
    so no status filter is applied. Ordered by created_at for a stable read.
    """
    res_uuid = _as_uuid(reservation_id)
    result = await db.execute(
        select(L1ConnectionAssignment)
        .where(L1ConnectionAssignment.reservation_id == res_uuid)
        .order_by(L1ConnectionAssignment.created_at.asc())
    )
    return list(result.scalars().all())


async def failed_assignments_for_reservation(
    db: AsyncSession,
    reservation_id: uuid.UUID | str,
) -> list[L1ConnectionAssignment]:
    """Return this reservation's FAILED rows, oldest first (the retry candidates)."""
    res_uuid = _as_uuid(reservation_id)
    result = await db.execute(
        select(L1ConnectionAssignment)
        .where(
            L1ConnectionAssignment.reservation_id == res_uuid,
            L1ConnectionAssignment.status == "FAILED",
        )
        .order_by(L1ConnectionAssignment.created_at.asc())
    )
    return list(result.scalars().all())


async def due_failed_rows(
    db: AsyncSession,
    limit: int,
    max_attempts: int,
    now: datetime | None = None,
) -> list[L1ConnectionAssignment]:
    """FAILED rows still under the total-attempts cap, oldest first, batch-capped.

    The background auto-retry channel's per-tick candidate set (ADR 0007 Decision 6
    item 2): FAILED rows whose accumulated `attempts` is below `max_attempts`, so a
    row parked past the cap is never re-swept (manual retry only). The LIMIT bounds
    one tick exactly as the health scheduler's batch cap does.

    The select also carries the tick's two skip rules, wiring_due.tick_would_drive
    (issue #1190): a row with a pinned non-retryable reason, and a build-direction
    row of a frozen reservation, are not candidates, so the LIMIT counts none of them.
    Before, both tests ran in the caller after the LIMIT, and a batch of such rows
    (which the caller's skip leaves as they are) hid every newer retryable row from
    every later tick. A release-direction row of a frozen reservation is still a
    candidate (issue #369). The caller keeps both checks for a reservation frozen
    between this select and its drive. A candidate is not always driven: a row an
    upstream read fails for (a build row's intent; a switch, template, or fabric read
    inside its reservation's apply, which passes over only that reservation, issue
    #1204) is left unchanged with no attempt counted, a known limit described in
    wiring_due's module docstring.

    RETRY-ONLY, so it also filters on the issue #817 drive claim: a row another
    channel is currently driving is not a candidate, and the select takes FOR UPDATE
    SKIP LOCKED (the health scheduler's `_due_rows` idiom). The real race guard is
    the per-row compare-and-swap in wiring_claim.WiringRowClaims.claim, taken
    immediately before the driver call; this predicate only avoids loading rows that
    would be skipped there anyway. FOR UPDATE names the ledger table (`of=`), so
    the frozen test's subquery over reservation_wiring_state locks nothing there.
    `of=` is given the Table, not the mapped class: the class resolves through the
    mapper's memoized copy of the table, and where that copy and the live Table
    differ (as they did while live-Postgres suites reassigned `__table__.schema` in
    a process whose SQLite tests had already built it, which tests no longer may,
    issue #1743) the clause renders as an alias Postgres rejects.
    The reconcile's stale-build widening reader
    (failed_assignments_for_reservation) deliberately has none of these predicates,
    see wiring_claim's and wiring_due's module docstrings.
    """
    now = now or datetime.now(timezone.utc)
    result = await db.execute(
        select(L1ConnectionAssignment)
        .where(
            L1ConnectionAssignment.status == "FAILED",
            L1ConnectionAssignment.attempts < max_attempts,
            unclaimed(L1ConnectionAssignment, now),
            tick_would_drive(L1ConnectionAssignment),
        )
        .order_by(L1ConnectionAssignment.created_at.asc())
        .limit(limit)
        .with_for_update(skip_locked=True, of=L1ConnectionAssignment.__table__)
    )
    return list(result.scalars().all())


async def is_pair_active(
    db: AsyncSession,
    reservation_id: uuid.UUID | str,
    switch_device_id: uuid.UUID | str,
    port_a: str,
    port_b: str,
) -> bool:
    """True when this reservation already holds an ACTIVE row for the pair.

    The idempotency gate for a build (ADR 0007 Decision 4/5): a build whose pair is
    already ACTIVE for this reservation is a convergent no-op, not a driver call.
    """
    res_uuid = _as_uuid(reservation_id)
    switch_uuid = _as_uuid(switch_device_id)
    ca, cb = canonical_port_pair(port_a, port_b)
    result = await db.execute(
        select(L1ConnectionAssignment.id).where(
            L1ConnectionAssignment.reservation_id == res_uuid,
            L1ConnectionAssignment.switch_device_id == switch_uuid,
            L1ConnectionAssignment.port_a == ca,
            L1ConnectionAssignment.port_b == cb,
            L1ConnectionAssignment.status == "ACTIVE",
        )
    )
    return result.first() is not None


async def pair_needs_release(
    db: AsyncSession,
    reservation_id: uuid.UUID | str,
    switch_device_id: uuid.UUID | str,
    port_a: str,
    port_b: str,
) -> bool:
    """True when this pair is believed to still be live and a disconnect belongs.

    The idempotency gate for a release (issue #369): unlike is_pair_active (build's
    ACTIVE-only convergence check), this is also true for a FAILED row whose
    intended is RELEASED. Such a row IS a disconnect attempt that never confirmed
    success, so the pair may still be physically connected; treating it as "nothing
    to release" (is_pair_active would say False, since status != ACTIVE) would make
    a release-direction retry a silent no-op, never reaching the driver. A FAILED
    row whose intended is ACTIVE (a build that never connected) is correctly
    excluded: there is nothing live to release.

    The row judged is the key's first live row in `KEY_ROW_ORDER` (issue #2009), so a
    key holding an ACTIVE row answers true whatever FAILED row it also holds.
    """
    res_uuid = _as_uuid(reservation_id)
    switch_uuid = _as_uuid(switch_device_id)
    ca, cb = canonical_port_pair(port_a, port_b)
    result = await db.execute(
        select(L1ConnectionAssignment.status, L1ConnectionAssignment.intended)
        .where(*_key_rows(res_uuid, switch_uuid, ca, cb))
        .order_by(*KEY_ROW_ORDER)
    )
    row = result.first()
    if row is None:
        return False
    status, intended = row
    return status == "ACTIVE" or (status == "FAILED" and intended == "RELEASED")


async def supersede_release_if_reclaimed(
    db: AsyncSession,
    row: L1ConnectionAssignment,
) -> bool:
    """Settle a release-direction FAILED row as RELEASED, no driver call, when a newer
    build already reclaimed its port on the same switch (ADR 0009 phase 3, issue #369).

    A release-direction FAILED row (intended RELEASED) is a disconnect that never
    confirmed success, so this reservation's own ledger still believes the pair may be
    live. But an L1 matrix port carries exactly one cross-connect: if ANOTHER
    reservation now holds an ACTIVE row on the same switch claiming either canonical
    port of this pair, that newer build could only have succeeded by first destroying
    the old cross-connect. The disconnect this row wants is therefore already done in
    hardware; re-firing disconnect_ports would at best no-op and at worst tear down the
    newer reservation's live cross-connect. So we flip the row RELEASED in place and
    skip the driver.

    pair_needs_release cannot see this: it is reservation-scoped (it inspects only THIS
    reservation's row for the pair) and correctly reports the pair as still needing a
    release, since from this reservation's ledger the disconnect never confirmed. The
    superseding evidence lives in a DIFFERENT reservation's ACTIVE row, which only a
    cross-reservation, port-level query reaches. Returns True when the row was
    superseded (and now RELEASED), False when a driver disconnect is still warranted.

    Only a row recorded no earlier than this one (`created_at`, which `record_l1_connect`
    renews when it connects a FAILED row) is newer (issue #2283).
    An older row on the port is the one whose cross-connect is gone: this pair was made
    over it, so this pair is the one on the switch, and its disconnect is driven.
    """
    ca, cb = canonical_port_pair(row.port_a, row.port_b)
    result = await db.execute(
        select(L1ConnectionAssignment.created_at).where(
            L1ConnectionAssignment.switch_device_id == row.switch_device_id,
            L1ConnectionAssignment.reservation_id != row.reservation_id,
            L1ConnectionAssignment.status == "ACTIVE",
            or_(
                L1ConnectionAssignment.port_a.in_((ca, cb)),
                L1ConnectionAssignment.port_b.in_((ca, cb)),
            ),
        )
    )
    if all(_strictly_after(row.created_at, created_at) for created_at in result.scalars()):
        return False
    await release_l1_connection(
        db, row.reservation_id, row.switch_device_id, row.port_a, row.port_b
    )
    return True


async def settle_release_if_port_held(
    db: AsyncSession,
    reservation_id: uuid.UUID | str,
    switch_device_id: uuid.UUID | str,
    port_a: str,
    port_b: str,
) -> bool:
    """`supersede_release_if_reclaimed` for a pass that names its removal by key, not by a
    row it loaded: the terminal teardown and the wiring_changed reconcile (issue #2283).

    Called right after `pair_needs_release` admitted the pair, on the row that gate judged
    (the key's first live row in `KEY_ROW_ORDER`), which here is mostly an ACTIVE one. True
    when a newer row of another reservation holds a port of the pair: the row is then
    RELEASED and the caller drives nothing for it.
    """
    row = (
        await db.execute(
            select(L1ConnectionAssignment)
            .where(
                *_key_rows(
                    _as_uuid(reservation_id),
                    _as_uuid(switch_device_id),
                    *canonical_port_pair(port_a, port_b),
                )
            )
            .order_by(*KEY_ROW_ORDER)
            .limit(1)
        )
    ).scalar_one_or_none()
    return row is not None and await supersede_release_if_reclaimed(db, row)


async def hold_l1_build(
    db: AsyncSession,
    reservation_id: uuid.UUID | str,
    switch_device_id: uuid.UUID | str,
    port_a: str,
    port_b: str,
    holds: ParkHolds,
) -> bool:
    """Take a pair's FAILED row for the wiring_changed reconcile's own connect; True when
    the reconcile may drive it (issue #2283).

    The reconcile builds every intended pair that is not ACTIVE, so it meets rows a retry
    channel may be driving at that moment. The row is read under its lock:

      - no FAILED row: nothing a retry could hold, so True with nothing written;
      - a FAILED row nobody holds: `claimed_until` is set to now plus one row's
        `claim_budget()` and recorded in `holds`, so neither the retry tick's due select
        nor a claim takes it while the reconcile connects it. Its direction, attempts, and
        reason stay as they are: the connect's record writes them, and clears the stamp;
      - a FAILED row under a live claim: False, nothing written. The holder drives it. When
        it drives the pair's disconnect, the pair's key joins `holds.opposed`: the holder
        undoes what the pass wants, so the pass may not count as done.
    """
    row = (
        (
            await db.execute(
                _key_row_for_write(
                    _as_uuid(reservation_id),
                    _as_uuid(switch_device_id),
                    *canonical_port_pair(port_a, port_b),
                )
            )
        )
        .scalars()
        .first()
    )
    if row is None or row.status != "FAILED":
        await db.commit()
        return True
    key = (str(row.switch_device_id), row.port_a, row.port_b)
    stamp = park_hold_stamp(row.claimed_until, claim_budget())
    if stamp is None:
        if row.intended != "ACTIVE":
            holds.opposed.add(key)
        await db.commit()
        return False
    row.claimed_until = stamp
    await db.commit()
    holds.record(L1ConnectionAssignment, row.id, stamp, key)
    return True


async def _record_l1_failed_for_row(
    db: AsyncSession,
    row_id: uuid.UUID,
    expected_status: str,
    *,
    switch_uuid: uuid.UUID,
    ca: str,
    cb: str,
    res_uuid: uuid.UUID,
    attempts: int,
    last_error: str,
    physical_connection_id: uuid.UUID | str | None,
    intended: str,
    claims: WiringRowClaims | None,
) -> L1ConnectionAssignment | None:
    """The row-identity compare-and-swap behind record_l1_failed's `row_id` path.

    See record_l1_failed's docstring for why the retry channels write by row id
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
    re-allocation failure, or an L3 drive-gate refusal), so the row may have been
    parked since the pass planned it. The value CASE (`direction_guarded_values`) and
    `RETURNING intended` tell an admitted write from a refused one; a refused write is
    rolled back, which is what leaves every value as it was, returns None, and adds the
    row to `claims.wrong_direction`. A row this pass holds takes no compare: its claim
    compared the direction already. Its build failure is recorded as the key-based path
    records one (WIRE-LEDGER-17): on a frozen reservation as a pending release, read under
    the wiring state (`hold_wiring_state`). Known gap: with `claims` None a refused write is
    recorded nowhere and logs nothing (no retry caller passes `row_id` without
    `claims` today).
    """
    from app.services.wiring_retry_service import is_retryable_failure

    values: dict = {
        "status": "FAILED",
        "intended": intended,
        "attempts": func.coalesce(L1ConnectionAssignment.attempts, 0) + attempts,
        "last_error": last_error,
        # The drive this failure records is over, so release the claim (issue #817).
        "claimed_until": None,
    }
    held = claims is not None and row_id in claims.held
    if not held:
        values = direction_guarded_values(L1ConnectionAssignment, values, intended)
    elif intended == "ACTIVE" and is_retryable_failure(last_error):
        # Held to this write's commit, so the frozen fact its statement reads stands.
        await hold_wiring_state(db, res_uuid)
        values |= frozen_build_failure_values(L1ConnectionAssignment, values["attempts"])
    result = await db.execute(
        update(L1ConnectionAssignment)
        .where(
            L1ConnectionAssignment.id == row_id,
            L1ConnectionAssignment.status == expected_status,
            *claim_write_clauses(L1ConnectionAssignment, row_id, claims),
        )
        .values(**values)
        .returning(L1ConnectionAssignment.intended)
    )
    found = result.first()
    if not held and found is not None and found[0] != intended:
        # The direction is not admitted (issue #1496): every value was written back
        # as it was.
        await db.rollback()
        if claims is not None:
            claims.refuse_wrong_direction(L1ConnectionAssignment, row_id, intended)
        return None
    if found is None:
        await db.rollback()
        if claims is not None:
            claims.lost.add(row_id)
        logger.warning(
            "Ignoring stale L1 %s failure for switch %s pair (%s, %s), reservation %s: "
            "row %s is no longer %s or another pass holds its drive claim "
            "(a concurrent writer won)",
            "build" if intended == "ACTIVE" else "release",
            switch_uuid,
            ca,
            cb,
            res_uuid,
            row_id,
            expected_status,
        )
        return None
    if physical_connection_id:
        await db.execute(
            update(L1ConnectionAssignment)
            .where(
                L1ConnectionAssignment.id == row_id,
                L1ConnectionAssignment.physical_connection_id.is_(None),
            )
            .values(physical_connection_id=_as_uuid(physical_connection_id))
        )
    await db.commit()
    return (
        await db.execute(select(L1ConnectionAssignment).where(L1ConnectionAssignment.id == row_id))
    ).scalar_one_or_none()


async def record_l1_failed(
    db: AsyncSession,
    reservation_id: uuid.UUID | str,
    switch_device_id: uuid.UUID | str,
    port_a: str,
    port_b: str,
    attempts: int,
    last_error: str,
    physical_connection_id: uuid.UUID | str | None = None,
    *,
    intended: str,
    row_id: uuid.UUID | None = None,
    expected_status: str = "FAILED",
    claims: WiringRowClaims | None = None,
) -> L1ConnectionAssignment | None:
    """Write (or update) a FAILED row for a cross-connect that could not be applied.

    `intended` (ADR 0009 Decision 2, issue #369) is the direction THIS write was
    attempting: "ACTIVE" for a failed connect/build, "RELEASED" for a failed
    disconnect/release. Every caller must pass it explicitly (no default) so a
    build failure and a release failure are never conflated: the retry channels
    (wiring_retry_service) split FAILED rows on this field to reattempt each one
    in its own direction, instead of defaulting every FAILED row to a reconnect
    (the bug issue #369 describes).

    A FAILED status is exempt from the ACTIVE-only partial-unique index, so a FAILED
    row never blocks a later ACTIVE claim on the same pair and cannot collide with the
    live cross-connect. Upserts on (reservation, switch, canonical pair) for any
    non-RELEASED row so a redelivery before the version is stamped, or a phase-4
    reattempt, updates the existing row rather than duplicating. `attempts` ACCUMULATES
    onto the existing row (the driver attempts made in THIS pass are added to the
    running total), so the phase-4 total-attempts cap counts every driver call ever
    spent on the connection, across the in-line apply and every reattempt. Feeds the
    Decision 6 per-connection retry/manual channel (phase 4).

    `row_id` (issue #814) switches the write from the key-based upsert above to a
    ROW-IDENTITY compare-and-swap, and is what both retry channels pass: a retry
    records its outcome against the very row it loaded, never against whatever row
    the key resolves to now. The write is one `UPDATE ... WHERE id = :id AND status
    = :expected_status`; a `rowcount` of zero means the row was flipped (ACTIVE by a
    racing reattempt, RELEASED by a save-driven teardown) or deleted while the driver
    call was in flight, so nothing is written, nothing is INSERTED, and None comes
    back with the same "a concurrent writer won" warning the #412 guard logs. Without
    it a stale retry failure whose row had moved on to RELEASED fell through to the
    insert branch and resurrected the connection as a fresh FAILED row (the L2 shape
    of the bug; this path shares the upsert, so it shares the fix). The fresh-build
    path passes no `row_id` and keeps the upsert: a build after a release is a
    legitimate re-add.

    `claims` (issue #1479) is the calling retry pass's claim ledger, and it only
    matters on the `row_id` path. The compare-and-swap also requires that the row be
    one this pass still holds (its `claimed_until` equals the stamp in `claims.held`)
    or one nobody holds (wiring_claim.claim_write_clauses), so neither a pass that
    loaded the row before another pass claimed it nor a holder whose claim expired and
    was taken over can rewrite the row under the current holder's drive. A refused
    write changes nothing on the row, returns None, and adds the row to `claims.lost`.
    The key-based upsert ignores `claims`.

    Issue #1501, the key-based path: a BUILD failure (`intended` ACTIVE) with a
    hardware-retryable reason that lands on a reservation whose wiring is frozen is
    recorded intended RELEASED with attempts 0, the state the terminal teardown parks
    a FAILED intended-ACTIVE row in (`TEARDOWN_PENDING_DISCONNECT`), so the
    release-direction retry channels disconnect whatever the build may have landed (a
    disconnect of a pair that was never connected is the idempotent no-op the #491
    stale settlement already relies on). The frozen fact is read inside the UPDATE or
    INSERT itself (`wiring_due.frozen_build_failure_values`), under the reservation's
    wiring state (`hold_wiring_state`), so a write that reads it as not frozen commits
    before the freeze and the teardown's read. No pass drives a row intended ACTIVE on a
    frozen reservation. `last_error` keeps the failure's own reason. A pinned-reason
    failure, a release failure, and every write on a reservation that is not frozen
    are unchanged. The row-id path records the same on a row the calling pass holds (it
    drove the connect); on a row it does not hold nothing was driven, and the write is
    unchanged.

    Issue #2008, the key-based path, the record_route_failed rule: the key's first live
    row in `KEY_ROW_ORDER` (#2009) is read `FOR UPDATE` and the lock is held to this
    call's commit or rollback, so a writer that flips the row ACTIVE or releases it
    either commits before the read (an ACTIVE row then meets the guard above; a released
    row is not loaded and the failure is inserted on a fresh row) or waits for this
    commit. The write is one `UPDATE` matching the row's id and the status it was read in,
    with the attempts added and an unset physical connection filled in the statement:
    where no row lock is taken (SQLite) a row that moved since the read is not written,
    the stale writer is logged, and the row is answered as it stands.

    Issue #2029, the key-based path: the insert is refused by the one-live-row index
    (`uq_l1_live_per_res_switch_pair`, WIRE-LEDGER-3) when another writer committed a
    live row of the key after the read, a connect's insert or another failure write
    (two failure writes that waited on a row released meanwhile both read no row). The
    session is rolled back and the write runs again from the read, a lost round, which
    writes the failure on the winner by the update branch above (or leaves an ACTIVE
    winner as it is for a build failure). At most `LIVE_ROW_ROUNDS` rounds; then
    `LiveRowWriteRefused` is raised, nothing written. Before #2029 both inserts landed
    and the key held two live rows.
    """
    res_uuid = _as_uuid(reservation_id)
    switch_uuid = _as_uuid(switch_device_id)
    ca, cb = canonical_port_pair(port_a, port_b)

    if row_id is not None:
        return await _record_l1_failed_for_row(
            db,
            row_id,
            expected_status,
            switch_uuid=switch_uuid,
            ca=ca,
            cb=cb,
            res_uuid=res_uuid,
            attempts=attempts,
            last_error=last_error,
            physical_connection_id=physical_connection_id,
            intended=intended,
            claims=claims,
        )

    from app.services.wiring_retry_service import is_retryable_failure

    # Issue #1501: a build failure written on a frozen reservation is recorded as the
    # terminal teardown parks such a row (intended RELEASED, attempts 0), for exactly
    # the rows the teardown parks: a hardware-retryable reason. A pinned-reason row (an
    # unresolvable hop keyed on raw hop endpoints, or a switch whose driver package
    # cannot load, #1199) cannot be driven, and stays as before.
    frozen_parks = intended == "ACTIVE" and is_retryable_failure(last_error)

    # Issue #2029: at most LIVE_ROW_ROUNDS rounds; a round whose insert is refused by
    # the one-live-row index reads the key again and writes on the winner.
    for _round in range(LIVE_ROW_ROUNDS):
        if intended == "ACTIVE":
            # Held to this write's commit, so the frozen fact its statement reads stands.
            await hold_wiring_state(db, res_uuid)
        # Issue #2008: the row is read under its row lock and written by a compare-and-swap
        # on the status it was read in (see the docstring).
        result = await db.execute(_key_row_for_write(res_uuid, switch_uuid, ca, cb))
        row = result.scalars().first()
        if row is not None:
            if row.status == "ACTIVE" and intended == "ACTIVE":
                # The issue #412 guard, scoped to the direction it actually protects:
                # a racing writer (manual retry, phase-4 reattempt, or a concurrent
                # apply) proved this pair connects AFTER our failed BUILD attempt
                # began, so this failure is stale information: never downgrade the
                # winner (the #276/#318 CAS discipline). attempts and intended stay
                # untouched by the refused write: an ACTIVE row is immutable to a
                # stale connect-direction failure writer, and inflating attempts
                # would push a healthy pair toward the retry cap for no reason.
                #
                # This does NOT extend to a RELEASE-direction failure (intended
                # RELEASED): an ACTIVE row there is not a race, it is the normal,
                # expected starting state of a disconnect that failed (the pair is
                # still genuinely connected), and recording that as a retryable
                # FAILED row is the entire point of issue #369. See
                # pair_needs_release for the matching release-side idempotency gate.
                logger.warning(
                    "Ignoring stale L1 build failure for switch %s pair (%s, %s), "
                    "reservation %s: row is ACTIVE (a concurrent writer won)",
                    switch_uuid,
                    ca,
                    cb,
                    res_uuid,
                )
                # Nothing is written: end the transaction so the row lock is not held.
                await db.commit()
                return row
            values: dict = {
                "status": "FAILED",
                "intended": intended,
                "attempts": func.coalesce(L1ConnectionAssignment.attempts, 0) + attempts,
                "last_error": last_error,
                # The drive this failure records is over, so release the claim (issue #817).
                "claimed_until": None,
            }
            if frozen_parks:
                # Issue #1501: decided in this UPDATE's own statement.
                values |= frozen_build_failure_values(L1ConnectionAssignment, values["attempts"])
            if physical_connection_id:
                # Filled only while the row records none.
                values["physical_connection_id"] = func.coalesce(
                    L1ConnectionAssignment.physical_connection_id, _as_uuid(physical_connection_id)
                )
            row_id, status_read = row.id, row.status
            result = await db.execute(
                update(L1ConnectionAssignment)
                .where(
                    L1ConnectionAssignment.id == row_id,
                    L1ConnectionAssignment.status == status_read,
                )
                .values(**values)
                .execution_options(synchronize_session=False)
            )
            if (result.rowcount or 0) != 1:
                # Issue #2008: the row moved since the read (only where no row lock is
                # taken): nothing is written, and the row is answered as it stands.
                await db.rollback()
                logger.warning(
                    "Ignoring stale L1 %s failure for switch %s pair (%s, %s), reservation %s: "
                    "row %s is no longer %s (a concurrent writer won)",
                    "build" if intended == "ACTIVE" else "release",
                    switch_uuid,
                    ca,
                    cb,
                    res_uuid,
                    row_id,
                    status_read,
                )
                return (
                    await db.execute(
                        select(L1ConnectionAssignment).where(L1ConnectionAssignment.id == row_id)
                    )
                ).scalar_one_or_none()
            await db.commit()
            await db.refresh(row)
            return row

        row = L1ConnectionAssignment(
            reservation_id=res_uuid,
            switch_device_id=switch_uuid,
            port_a=ca,
            port_b=cb,
            physical_connection_id=(
                _as_uuid(physical_connection_id) if physical_connection_id else None
            ),
            status="FAILED",
            intended=intended,
            attempts=attempts,
            last_error=last_error,
        )
        if frozen_parks:
            # Issue #1501: decided in this INSERT's own statement.
            frozen_values = frozen_build_failure_values(
                L1ConnectionAssignment, attempts, reservation_id=res_uuid
            )
            row.intended = frozen_values["intended"]
            row.attempts = frozen_values["attempts"]
        # Issue #2029: refused when another writer committed a live row of the key since
        # the read above (two failure writes that waited on a row released meanwhile, or a
        # connect's insert racing this one); the next round writes on that row.
        if await insert_live_row(db, row, f"L1 failure row of switch {switch_uuid}"):
            await db.refresh(row)
            return row
    raise LiveRowWriteRefused("L1 failure write lost to a concurrent writer on every round")


async def park_stale_l1_build(
    db: AsyncSession,
    assignment_id: uuid.UUID,
    reason: str,
    *,
    hold: ParkHolds | None = None,
    hold_budget: timedelta | None = None,
) -> L1ConnectionAssignment | None:
    """Flip a FAILED intended-ACTIVE row to intended RELEASED: its build intent is gone.

    Issue #491: the pair this build was trying to establish is no longer in cabling's
    intended set (a fork re-save removed the connection), so the build must never be
    reattempted. The row stays FAILED but flips to intended RELEASED so the
    release-direction channels (which pair_needs_release now admits) drive the idempotent
    disconnect that settles whatever the failed build may have half-applied. attempts
    RESET to 0 (the #479 rationale, mirrored from _park_frozen_build: the release
    direction has not failed yet, and a carried-over build count would push the pending
    disconnect toward the auto-retry cap for no reason). A row no longer FAILED is left
    untouched: ACTIVE means a concurrent writer proved the pair connects (the #412
    discipline; the widened reconcile release settles it on a later pass), RELEASED means
    it is already settled.

    `hold` (a `wiring_claim.ParkHolds`) is passed by the two passes that drive the
    row's disconnect themselves right after this park, with no claim: the terminal
    teardown (issue #1814) and the wiring_changed reconcile (issue #1823). The row is
    then read under its lock (nothing on SQLite) and:

      - a row still intended ACTIVE that no pass holds is parked and left held
        (`claimed_until` now plus `hold_budget`, or one row's `claim_budget()` when
        none is given, `wiring_claim.park_hold_stamp`), so neither the retry tick's due
        select nor a claim takes it while the pass drives it; a row still intended
        ACTIVE under a live claim (a retry pass's build claim) is left as it is, its key
        joins `hold.opposed`, and None is answered: the holder is connecting what the pass
        wants gone, so the pass drives nothing for it and is applied again (issue #2283;
        before, the claim was cleared and both drove the pair);
      - a FAILED row another writer moved into the release direction since the pass
        read it keeps its direction, attempts, and reason, and is held the same way
        when no pass holds it; under another pass's live claim it is left as it is and
        None is answered, since that pass is driving the same removal;
      - a row no longer FAILED is answered as it is after a commit that releases its
        lock: the reconcile removes an ACTIVE one (a retry built it since the pass
        read it) through its ordinary release gate, unheld, as before #1823, since no
        retry channel selects or claims an ACTIVE row.

    Each stamp is recorded in `hold` after the commit, with the row's key (switch id
    and canonical pair), which the teardown's renewals use (`ParkHolds.renew`). The
    pass's release or failure write clears the stamp, and so does `ParkHolds.clear`
    when the pass ends before either. Every other caller (the retry channels' stale
    park) passes no `hold`, re-parks any FAILED row, and drops the claim (issue #817).
    """
    stmt = select(L1ConnectionAssignment).where(L1ConnectionAssignment.id == assignment_id)
    if hold is not None:
        # Locked, so a claim cannot land between the stamp's read and this write: the
        # claim waits, then finds the row held.
        stmt = stmt.with_for_update()
    result = await db.execute(stmt)
    row = result.scalar_one_or_none()
    if row is None or row.status != "FAILED":
        if hold is not None:
            # Release the row lock now (a commit keeps the returned row loaded; a
            # rollback would expire it): the caller may drive an ACTIVE row's removal
            # next, for minutes, in this session.
            await db.commit()
        return row
    budget = hold_budget if hold_budget is not None else claim_budget()
    stamp = park_hold_stamp(row.claimed_until, budget) if hold is not None else None
    key = (str(row.switch_device_id), *canonical_port_pair(row.port_a, row.port_b))
    if hold is not None and stamp is None:
        if row.intended == "ACTIVE":
            hold.opposed.add(key)
        await db.rollback()
        return None
    if hold is not None and row.intended != "ACTIVE":
        row.claimed_until = stamp
        await db.commit()
        hold.record(L1ConnectionAssignment, row.id, stamp, key)
        return row
    row.intended = "RELEASED"
    row.attempts = 0
    row.last_error = reason
    row.claimed_until = stamp
    await db.commit()
    if hold is not None:
        hold.record(L1ConnectionAssignment, row.id, stamp, key)
    logger.warning(
        "Build intent gone for L1 assignment %s (switch %s pair (%s, %s), reservation %s); "
        "parked FAILED intended RELEASED for the release-direction channels",
        row.id,
        row.switch_device_id,
        row.port_a,
        row.port_b,
        row.reservation_id,
    )
    return row


def _row_get(row, name: str):
    if isinstance(row, dict):
        return row.get(name)
    return getattr(row, name, None)


def _strictly_after(a, b) -> bool:
    """True if timestamp a is strictly after b, treating None as oldest.

    A None created_at (should not occur, created_at is server-defaulted) is
    ordered before any real timestamp so a real event always wins; two Nones do
    not order, so the incumbent is kept and a co-None disconnect is treated as a
    teardown (conservative: a pair we cannot prove is live is left out).
    """
    if a is None:
        return False
    if b is None:
        return True
    return a > b


def compute_backfill_assignments(runs) -> list[dict]:
    """Reconstruct currently-live L1 cross-connects from execution_run rows.

    `runs` is any iterable of rows exposing reservation_id, device_id (the
    switch), action, status, port_a, port_b, created_at (dicts or attribute
    objects both work). This mirrors the execution_runs inference the retired
    action_succeeded_for_reservation helper used (a SUCCESS connect_ports means the
    pair was cross-connected), refined to a projection of CURRENT state: a pair is live
    only when its latest SUCCESS connect_ports is not followed by a SUCCESS
    disconnect_ports. Keying on (switch_device_id, canonical pair) yields at most
    one ACTIVE row per pair, so the backfill can never violate the active-unique
    index; the owning reservation is the one holding the latest live connect.

    Returns a list of dicts with reservation_id, switch_device_id, port_a, port_b
    (canonical order). physical_connection_id is never reconstructable from
    execution_runs, so the caller inserts it as null.
    """
    latest_connect: dict[tuple, tuple] = {}
    latest_disconnect: dict[tuple, object] = {}

    for r in runs:
        if _row_get(r, "status") != "SUCCESS":
            continue
        action = _row_get(r, "action")
        if action not in ("connect_ports", "disconnect_ports"):
            continue
        switch_id = _row_get(r, "device_id")
        port_a = _row_get(r, "port_a")
        port_b = _row_get(r, "port_b")
        if switch_id is None or port_a is None or port_b is None:
            continue
        ca, cb = canonical_port_pair(str(port_a), str(port_b))
        key = (switch_id, ca, cb)
        created = _row_get(r, "created_at")
        if action == "connect_ports":
            prev = latest_connect.get(key)
            if prev is None or _strictly_after(created, prev[0]):
                latest_connect[key] = (created, _row_get(r, "reservation_id"))
        else:
            prev = latest_disconnect.get(key)
            if prev is None or _strictly_after(created, prev):
                latest_disconnect[key] = created

    result: list[dict] = []
    for key, (c_created, reservation_id) in latest_connect.items():
        if reservation_id is None:
            # No reservation to scope the row to; nothing counts as applied.
            continue
        d_created = latest_disconnect.get(key)
        if d_created is not None and not _strictly_after(c_created, d_created):
            # A disconnect at or after the latest connect: the pair is torn down.
            continue
        switch_id, ca, cb = key
        result.append(
            {
                "reservation_id": reservation_id,
                "switch_device_id": switch_id,
                "port_a": ca,
                "port_b": cb,
            }
        )
    return result


def compute_backfill_intended(failed_rows, runs) -> dict:
    """Reconstruct intended for existing FAILED l1_connection_assignments rows.

    Migration 0016's data step (issue #369, ADR 0009 Decision 2): a FAILED row
    that predates the `intended` column is reconstructed from the most recent
    connect_ports/disconnect_ports execution_run for the same (reservation,
    switch device, canonical port pair), REGARDLESS of that run's own status
    (unlike compute_backfill_assignments, which only considers SUCCESS runs to
    infer current live state; here we want the last ATTEMPTED direction, and the
    row is FAILED precisely because that attempt did not succeed).
    connect_ports means intended ACTIVE, disconnect_ports means intended
    RELEASED. A FAILED row with no matching run defaults to ACTIVE, matching the
    column's server_default.

    `failed_rows` exposes id, reservation_id, switch_device_id, port_a, port_b
    (already canonical). `runs` exposes reservation_id, device_id (the switch),
    action, port_a, port_b, created_at. Dicts or attribute objects both work for
    either iterable. Returns {row_id: "ACTIVE" | "RELEASED"}.

    Kept in sync with the frozen copy embedded in migration 0016: migrations must
    not import live application code (a later refactor of this module would break
    `alembic upgrade` for deployments still below that revision), so the two
    copies are intentionally duplicated, not shared.
    """
    latest: dict[tuple, tuple] = {}
    for r in runs:
        action = _row_get(r, "action")
        if action not in ("connect_ports", "disconnect_ports"):
            continue
        reservation_id = _row_get(r, "reservation_id")
        switch_id = _row_get(r, "device_id")
        port_a = _row_get(r, "port_a")
        port_b = _row_get(r, "port_b")
        if reservation_id is None or switch_id is None or port_a is None or port_b is None:
            continue
        ca, cb = canonical_port_pair(str(port_a), str(port_b))
        key = (reservation_id, switch_id, ca, cb)
        created = _row_get(r, "created_at")
        prev = latest.get(key)
        if prev is None or _strictly_after(created, prev[0]):
            latest[key] = (created, action)

    result: dict = {}
    for row in failed_rows:
        row_id = _row_get(row, "id")
        key = (
            _row_get(row, "reservation_id"),
            _row_get(row, "switch_device_id"),
            _row_get(row, "port_a"),
            _row_get(row, "port_b"),
        )
        match = latest.get(key)
        if match is None:
            result[row_id] = "ACTIVE"
        else:
            result[row_id] = "ACTIVE" if match[1] == "connect_ports" else "RELEASED"
    return result
