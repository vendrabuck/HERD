"""What a wiring ledger still holds of a reservation and owes nothing for, and the one place
that settles it (WIRE-RETRY-33).

A FAILED row usually owes a call to a switch: a connect or a join to be tried again, or the
removal of one that may have landed. Two kinds owe none, because no driver was ever asked for
them, and no retry channel drives either (WIRE-RETRY-4, WIRE-RETRY-14):

- a hop that could not be paired (`undriven_hop`): `record_unpaired_hops` keys it on the
  hop's own ends, not on a switch's port pair. It stands for a hop the wiring holds and
  cannot connect, so it is settled by the save after which that is no longer so
  (`settle_paired_hops`), or by the end of the reservation. Its key can be a port pair's too,
  so the run history is asked whether a call was ever sent for it;
- a pending join that names no VLAN allocation (`join_on_no_allocation`): a retry gives it a
  number and joins its port, until its reservation has ended.

Beside the rows, an ACTIVE allocation of an ended reservation that no unreleased membership
names keeps a number for nobody: the pass that would have released it was cut off first.

`settle_ended_reservations` is what the retry tick asks of the two kinds of row and of those
allocations. The terminal teardown asks the same of its own reservation's rows. A row under a
live claim is its holder's and is left for a later tick, and so is a row another transaction
has locked. No other FAILED row is ever settled here: whether a port left a VLAN, or a pair
was taken apart, is the switch's to say. An allocation is released by its one owner,
`vlan_service.release_allocation_if_orphaned`, which asks again in its own write.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone

from sqlalchemy import and_, func, literal, not_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.execution_run import ExecutionRun, RunInitiator
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.l2_port_assignment import L2PortAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services._uuid_utils import as_uuid
from app.services.l1_assignment_service import canonical_port_pair, record_l1_failed
from app.services.vlan_service import ended_orphaned_allocations
from app.services.wiring.upstream import ReleasePassReads, UpstreamReader, open_reader
from app.services.wiring_claim import unclaimed
from app.services.wiring_due import reservation_frozen

logger = logging.getLogger(__name__)

ROWS_SETTLED_ACTION = "wiring_rows_owing_nothing_settled"
CHECK_FAILED_ACTION = "wiring_ended_reservation_check_failed"
HOP_KEY_TAKEN_ACTION = "wiring_unpaired_hop_not_recorded"

PAIR_ACTIONS = ("connect_ports", "disconnect_ports")

# What a settled row's `last_error` starts with; the reason it had follows.
HOP_PAIRED = (
    "settled: no connect was driven for this hop, and the wiring no longer holds it unpaired"
)
HOP_ENDED = "settled: no connect was driven for this hop, and the reservation has ended"
JOIN_ENDED = "settled: this join was given no VLAN number, and the reservation has ended"


def _hop_reasons() -> tuple[str, ...]:
    from app.services.nats_consumer import (
        WIRING_NOT_SIMPLE_CHAIN_REASON,
        WIRING_UNRESOLVABLE_REASON,
    )

    return WIRING_UNRESOLVABLE_REASON, WIRING_NOT_SIMPLE_CHAIN_REASON


def unpaired_hop():
    """SQL for a row as `record_unpaired_hops` writes it: the bare reason, which only that writer
    stores (a switch that cannot be driven stores more after it), and no attempt counted."""
    model = L1ConnectionAssignment
    return and_(
        model.status == "FAILED",
        model.intended == "ACTIVE",
        model.attempts == 0,
        model.last_error.in_(_hop_reasons()),
    )


def undriven_hop():
    """SQL for an unpaired hop's row that no driver was asked for. The row alone does not say so:
    a save connects a port pair of the same key on this very row, and leaves only its claim there
    until the switch has answered (`hold_l1_build`). The run history says it: a run is committed
    before its driver call (`create_execution_run`) and none is ever deleted, so where no run may
    be a call for the row's key, none was sent."""
    return and_(unpaired_hop(), not_(_a_run_may_be_its_call()))


def _run_names(port_a, port_b):
    """SQL for a run whose two port columns are exactly these two ports, in either order. A hop
    can have one port name at both its ends; a run of that port and another is not its call."""
    return or_(
        and_(ExecutionRun.port_a == port_a, ExecutionRun.port_b == port_b),
        and_(ExecutionRun.port_a == port_b, ExecutionRun.port_b == port_a),
    )


def _a_run_may_be_its_call():
    """SQL: the reservation has a run on the row's switch that names both its ports, in either
    order, or a connect or disconnect there that a person started. Such a run can name its ports
    in its arguments, or spell them another way, so any of them counts; so does a run that was
    cut off before its call."""
    model = L1ConnectionAssignment
    by_hand = and_(
        ExecutionRun.initiator != RunInitiator.WIRING, ExecutionRun.action.in_(PAIR_ACTIONS)
    )
    return (
        select(ExecutionRun.id)
        .where(
            ExecutionRun.reservation_id == model.reservation_id,
            ExecutionRun.device_id == model.switch_device_id,
            or_(_run_names(model.port_a, model.port_b), by_hand),
        )
        .exists()
    )


async def may_have_been_driven(
    db: AsyncSession, reservation_id: uuid.UUID, switch: uuid.UUID, port_a: str, port_b: str
) -> bool:
    """Whether an earlier connect of the key may have landed with nothing to say that it was
    undone. The key has a live row that a driver may have been asked for: any but an undriven
    hop's. Or it has the run of a connect, and no row of the key was released since: a save that
    was cut off before its record left no row (issue #2619)."""
    model = L1ConnectionAssignment
    ports = canonical_port_pair(port_a, port_b)
    key = (
        model.reservation_id == reservation_id,
        model.switch_device_id == switch,
        model.port_a == ports[0],
        model.port_b == ports[1],
    )
    live = select(model.id).where(*key, model.status != "RELEASED", not_(undriven_hop()))
    released_since = select(model.id).where(*key, model.released_at >= ExecutionRun.created_at)
    connect = select(ExecutionRun.id).where(
        ExecutionRun.reservation_id == reservation_id,
        ExecutionRun.device_id == switch,
        ExecutionRun.action == "connect_ports",
        _run_names(*ports),
        not_(released_since.exists()),
    )
    return bool(await db.scalar(select(or_(live.exists(), connect.exists()))))


def join_on_no_allocation():
    """SQL for a pending join whose allocation column names no stored allocation (the nil id):
    a join names its allocation before a switch is asked for the port (WIRE-L2-9)."""
    model = L2PortAssignment
    stored = select(VlanAssignment.id).where(VlanAssignment.id == model.vlan_assignment_id)
    return and_(model.status == "FAILED", model.intended == "ACTIVE", not_(stored.exists()))


async def record_unpaired_hops(
    reservation_id: uuid.UUID, unresolvable: list[tuple[dict, str]], get_db_session
) -> None:
    """Park each hop that could not be paired FAILED with its pinned reason, keyed on the
    hop's own recorded endpoints (Decision 5): a recorded endpoint is gone, or the hop set is
    not a simple chain. A verbatim apply cannot proceed, and re-routing or guessing is
    forbidden.

    A live row of the same key that does not read as such a hop is a switch's port pair and may
    owe a call: it is left as it is, and the hop is logged and has no row."""
    model = L1ConnectionAssignment
    for wire, reason in unresolvable:
        switch, port_a, port_b = _hop_key(wire)
        async with get_db_session() as db:
            taken = await db.scalar(
                select(model.id).where(
                    model.reservation_id == reservation_id,
                    model.switch_device_id == switch,
                    model.port_a == port_a,
                    model.port_b == port_b,
                    model.status != "RELEASED",
                    not_(unpaired_hop()),
                )
            )
            if taken is not None:
                logger.warning(
                    "A hop of reservation %s could not be paired (%s) and is not recorded: row "
                    "%s has its key and is a port pair's",
                    reservation_id,
                    reason,
                    taken,
                    extra={"action": HOP_KEY_TAKEN_ACTION, "row_id": str(taken)},
                )
                continue
            await record_l1_failed(
                db,
                reservation_id,
                switch,
                port_a,
                port_b,
                attempts=0,
                last_error=reason,
                physical_connection_id=wire.get("physical_connection_id"),
                intended="ACTIVE",
            )


def _hop_key(wire: dict) -> tuple[uuid.UUID, str, str]:
    """What a hop's row is keyed on: its first end's device, and both ports in order."""
    ports = canonical_port_pair(str(wire.get("port_a")), str(wire.get("port_b")))
    return (as_uuid(str(wire.get("device_a_id"))), *ports)


async def _settle(
    db: AsyncSession, model, owes_nothing, because: str, *, limit: int | None = None, keep=None
) -> int:
    """Settle the `model` rows that match `owes_nothing`, oldest first, and answer how many.

    They are read under their locks, passing over a locked one, and the write asks everything
    again, which is the whole guard on SQLite. `keep(row)` leaves a row as it is."""
    where = (owes_nothing, unclaimed(model, datetime.now(timezone.utc)))
    found = await db.scalars(
        select(model)
        .where(*where)
        .order_by(model.created_at, model.id)
        .limit(limit)
        .with_for_update(skip_locked=True, of=model)
    )
    ids = [row.id for row in found if keep is None or not keep(row)]
    if not ids:
        return 0
    it_was = func.coalesce(literal("; it was: ") + model.last_error, "")
    result = await db.execute(
        update(model)
        .where(model.id.in_(ids), *where)
        .values(
            status="RELEASED",
            intended="RELEASED",
            last_error=literal(because) + it_was,
            released_at=datetime.now(timezone.utc),
            claimed_until=None,
        )
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    if result.rowcount:
        logger.info(
            "Settled %d row(s) of %s that owed nothing, with no driver call",
            result.rowcount,
            model.__tablename__,
            extra={"action": ROWS_SETTLED_ACTION, "rows": result.rowcount, "reason": because},
        )
    return result.rowcount


async def settle_paired_hops(
    reservation_id: uuid.UUID | str, unresolvable: list[tuple[dict, str]], get_db_session
) -> None:
    """After an apply of the reservation's wiring: settle every unpaired hop on record that is
    not one of `unresolvable`, the hops that wiring holds and cannot pair."""
    still = {_hop_key(wire) for wire, _reason in unresolvable}
    model = L1ConnectionAssignment
    async with get_db_session() as db:
        await _settle(
            db,
            model,
            and_(model.reservation_id == as_uuid(reservation_id), undriven_hop()),
            HOP_PAIRED,
            keep=lambda row: (row.switch_device_id, row.port_a, row.port_b) in still,
        )


def _kinds_of_row() -> tuple[tuple, ...]:
    """Each kind of row that can owe nothing: its ledger, its predicate, and what a row settled
    after the end says."""
    return (
        (L1ConnectionAssignment, undriven_hop(), HOP_ENDED),
        (L2PortAssignment, join_on_no_allocation(), JOIN_ENDED),
    )


async def _settle_kind_of_the_ended(
    get_db_session, kind: tuple, *, reservation_id: str | None = None, limit: int | None = None
) -> int:
    """Settle one kind of row of ended reservations, or of the one named; how many. The write
    asks whether the wiring is frozen, and a freeze is never undone (WIRE-FREEZE-1)."""
    model, owes_nothing, because = kind
    ended = and_(owes_nothing, reservation_frozen(model))
    if reservation_id is not None:
        ended = and_(model.reservation_id == as_uuid(reservation_id), ended)
    async with get_db_session() as db:
        return await _settle(db, model, ended, because, limit=limit)


async def settle_rows_of_the_ended(get_db_session, *, reservation_id: str) -> int:
    """The teardown's: settle every row owing nothing of its reservation, once it has ended; how
    many."""
    settled = 0
    for kind in _kinds_of_row():
        settled += await _settle_kind_of_the_ended(
            get_db_session, kind, reservation_id=reservation_id
        )
    return settled


def _log_failed(what: str, exc: Exception, **ids: str) -> None:
    logger.warning(
        "wiring retry tick: %s raised %s; what it left is found again by a later tick",
        what,
        type(exc).__name__,
        extra={"action": CHECK_FAILED_ACTION, "error_class": type(exc).__name__, **ids},
    )


async def _release_allocations_of_the_ended(
    get_db_session, limit: int, reader: UpstreamReader | None
) -> int:
    """Ask the release about at most `limit` allocations of ended reservations that no
    unreleased membership names, oldest first; how many were asked about. Each is asked about
    alone, so what one raises keeps no other from its release, and one view of the reads
    serves them all, so a switch inventory cannot answer for costs one read (issue #1358)."""
    from app.services.nats_consumer import _release_orphaned_allocations

    async with get_db_session() as db:
        found = await ended_orphaned_allocations(db, limit)
    if not found:
        return 0
    async with open_reader(reader) as ctx:
        reads = ReleasePassReads(ctx)
        for va_id in found:
            try:
                await _release_orphaned_allocations([va_id], get_db_session, reads)
            except Exception as exc:  # noqa: BLE001 - one allocation's, not the tick's
                _log_failed(
                    "releasing an allocation of an ended reservation",
                    exc,
                    vlan_assignment_id=str(va_id),
                )
    return len(found)


async def settle_ended_reservations(
    get_db_session, limit: int, reader: UpstreamReader | None = None
) -> dict[str, int | None]:
    """One tick's share of what ended reservations hold and owe nothing for: at most `limit`
    rows of a ledger and `limit` allocations. Each ledger and the allocations are asked alone, so
    what one raises keeps no other from its turn. It is logged by class name and never fails the
    tick; a count that would miss what raised is None."""
    stats: dict[str, int | None] = {"settled_owing_nothing": None, "ended_allocations": None}
    settled: list[int | None] = []
    for kind in _kinds_of_row():
        try:
            settled.append(await _settle_kind_of_the_ended(get_db_session, kind, limit=limit))
        except Exception as exc:  # noqa: BLE001 - the tick goes on to drive what is owed
            _log_failed(f"settling the rows of {kind[0].__tablename__} that owe nothing", exc)
            settled.append(None)
    stats["settled_owing_nothing"] = None if None in settled else sum(settled)
    try:
        stats["ended_allocations"] = await _release_allocations_of_the_ended(
            get_db_session, limit, reader
        )
    except Exception as exc:  # noqa: BLE001 - as above
        _log_failed("reading the allocations of ended reservations", exc)
    return stats
