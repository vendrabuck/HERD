"""Reachability-scoped VLAN assignment service.

Assigns VLAN IDs to reservations so that a number held by a live allocation is
never handed to another reservation anywhere in the connected cabling component
of the switches being allocated for, transit switches included (issue #1003).
Reservations whose switches sit in separate components (no cabled path between
them) may safely reuse a number.

The current cabling graph at allocation time is the authority. Cabling's internal
GET /fabric/internal answers a fabric id that is a deterministic hash of a device's
connected component on the current graph; connectivity is an equivalence relation,
so two switches reach each other through cabling if and only if cabling answers the
same id for both. The fabric id stored on an allocation row is therefore only a
cache of the walk at creation time, never the authority: every comparison re-asks
cabling for the CURRENT id of the switches the allocation is anchored at.

Fail closed: a fabric lookup that cannot be answered raises TransientUpstreamError,
so the consumer NAKs and retries (the posture of the intended-wires fetch); nothing
is allocated against a guessed fabric.

Limit by decision: the check runs when an allocation is made. A cable added later
that joins two components already holding the same number is not re-checked. Whether an
allocation still reaches a switch is asked before each join, a save's
(find_or_assign_allocation) and a retry's (wiring_retry_service), and of a port that is
joined, or on its way, never again.

The release-side supersession guard (find_superseding_allocation, issue #1065) uses
the same reachability rule: a freed number's delete_vlan is skipped when another live
allocation holding it reaches the current component of a switch the number is
defined on. It is skipped too when a membership row of such a switch on another allocation
of the number is ACTIVE or owes its port's removal, whatever that allocation's status and
the switches it lists.

The status of an allocation is written twice in its life, both here: the INSERT of an ACTIVE row in
find_or_assign_allocation, and the ACTIVE to RELEASED compare-and-swap in
release_allocation_if_orphaned (issue #1357). Nothing else sets its status. The
reservation-wide check (issue #1497, ADR 0018 D11) selects its candidates with
reservation_orphaned_allocations and releases them through that same compare-and-swap.

A number stays assigned while a membership row that is not RELEASED names its allocation:
the release's WHERE asks named_by_an_unreleased_membership, and nothing else is asked
anywhere. The picker counts a number as in use through the rows too: a row that is ACTIVE,
or that owes a removal, keeps its number counted on its own switch, whatever its allocation's
status and the switches that allocation lists (_numbers_kept_by_rows).

The other side of that release (issue #1413) is here too: hold_active_allocation is
the share lock a join's start and its record take before they write the row, and
record_allocation_defined, the start of a delete (hold_released_number, keep_number_held), and
settle_deletes are the only writes of defined_switch_ids and created_switch_ids after the
INSERT (which stores both empty), each under the allocation's row lock. created_switch_ids
(issue #1769) is the record that HERD created the VLAN on a switch; the release deletes the
VLAN only there. From the release until those deletes are settled the number still counts as in
use (number_held_until, NumberHold).
"""

import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx
from herd_common import advisory_lock
from herd_common.upstream_body import (
    WRONG_FIELD,
    UpstreamBodyUnusable,
    is_uuid_text,
    read_json_body,
)
from sqlalchemy import not_, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.config import settings
from app.models.l2_port_assignment import L2PortAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services.wiring.upstream import PermanentEventError, TransientUpstreamError
from app.services.wiring_claim import (
    claim_budget,
    claim_is_live,
    claim_left,
    claim_until,
    in_utc,
    one_call_margin,
    same_instant,
)
from app.services.wiring_due import reservation_frozen

logger = logging.getLogger(__name__)

VLAN_MIN = 2
VLAN_MAX = 4094

# Bound on retries when a concurrent insert trips the partial-unique index. Each
# retry recomputes the free VLAN against the updated in-use set, so a small cap
# is enough to absorb realistic contention; exhaustion signals a real anomaly.
_MAX_ASSIGN_RETRIES = 5

# One transaction-scoped Postgres advisory lock serializes every VLAN allocation
# (issue #1003). The partial-unique index on (fabric_id, vlan_id) cannot arbitrate
# reachability on its own, because two rows in one component can carry different
# stored fabric ids after a cable change. Allocation happens only on a component's
# first built membership per reservation, so one global lock is cheap. The string
# must stay byte-identical across builds so rolling replicas take the same lock.
_ALLOCATION_LOCK_KEY = advisory_lock.advisory_key_from_string("herd-execution-vlan-allocation")


class NoFreeVlanNumber(PermanentEventError):
    """Every number of the component is in use or held (WIRE-VLAN-3).

    Every pass, a save's and a retry's, records `row_reason` on the joins that needed the
    number and goes on (l2_join_numbers.record_refused_join), so none lets it out. It is a
    PermanentEventError for a caller that would: a redelivery finds the same numbers in use.
    The reason is fixed text, and it is
    retryable (outside nats_consumer.NON_RETRYABLE_REASON_PREFIXES): a number may be
    freed before a later tick.
    """

    row_reason = "no free VLAN number in the switch's cabling component"


class VlanAllocationContended(RuntimeError):
    """The insert lost to another writer's on every one of _MAX_ASSIGN_RETRIES attempts
    (WIRE-VLAN-2). A plain RuntimeError, so a reconcile's event is redelivered; a retry
    pass records `row_reason` on the pending joins, as for NoFreeVlanNumber."""

    row_reason = "VLAN allocation lost to concurrent writers"


# What find_or_assign_allocation raises when it assigns no number for ONE reservation in
# one component. An unanswered fabric lookup (TransientUpstreamError) and a database
# error are neither.
ALLOCATION_REFUSALS = (NoFreeVlanNumber, VlanAllocationContended)


def _derive_vlan_id(reservation_id: str) -> int:
    """Derive a preferred VLAN ID (2-4094) from a reservation UUID."""
    return (uuid.UUID(reservation_id).int % (VLAN_MAX - VLAN_MIN + 1)) + VLAN_MIN


@dataclass(frozen=True)
class Fabric:
    """One answer of cabling: the id of a connected component, and its member devices."""

    id: uuid.UUID
    members: frozenset[str] = frozenset()


async def fetch_fabric_id(device_id: str) -> Fabric:
    """Fetch a device's CURRENT fabric id (connected-component key) from cabling, with the
    component's members as the same read found them (none from a cabling that does not say them).

    Raises TransientUpstreamError on any non-200 answer, a transport error, or a body
    that is not a JSON object with a UUID `fabric_id`, and UUIDs in `device_ids` when it has
    that (issue #1003, fail closed; its text ends with `read_json_body`'s reason): there is
    no stand-in fabric, so an unanswerable lookup defers the allocation instead of guessing
    a scope.
    """
    url = f"{settings.cabling_service_url}/fabric/internal"
    what = f"cabling fabric lookup for device {device_id}"
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                url,
                params={"device_id": device_id},
                headers={"X-Internal-Token": settings.internal_api_token},
                timeout=10.0,
            )
    except httpx.HTTPError as exc:
        raise TransientUpstreamError(f"{what}: transport error {type(exc).__name__}") from exc
    if resp.status_code != 200:
        raise TransientUpstreamError(f"{what}: upstream {resp.status_code}")
    try:
        answer = read_json_body(resp, expect=dict)
        fabric_id, members = answer.get("fabric_id"), answer.get("device_ids", [])
        if not isinstance(members, list) or not all(map(is_uuid_text, [fabric_id, *members])):
            raise UpstreamBodyUnusable(WRONG_FIELD)
    except UpstreamBodyUnusable as exc:
        raise TransientUpstreamError(f"{what}: unparseable answer ({exc.reason})") from None
    return Fabric(uuid.UUID(fabric_id), frozenset(members))


class FabricResolver:
    """Memoized CURRENT-fabric lookup for one allocation pass (issue #1003).

    Each component is looked up at most once per pass: an answer stands for every member it
    names. An id is derived from the whole member set, so a cable made or removed anywhere in
    the component between two lookups would give two switches that stay joined two ids.

    The default fetch is the module-level fetch_fabric_id, resolved at call time; a fetch that
    answers an id alone stands for its one switch. A failed lookup raises TransientUpstreamError
    and is not cached.
    """

    def __init__(self, fetch: Callable[[str], Awaitable[Fabric | uuid.UUID]] | None = None) -> None:
        self._fetch = fetch
        self._cache: dict[str, uuid.UUID] = {}

    async def fabric_of(self, switch_id: object) -> uuid.UUID:
        key = str(switch_id)
        if key not in self._cache:
            fetch = self._fetch if self._fetch is not None else fetch_fabric_id
            answer = await fetch(key)
            fabric = answer if isinstance(answer, Fabric) else Fabric(answer)
            self._cache[key] = fabric.id
            for member in fabric.members:
                self._cache.setdefault(member, fabric.id)
        return self._cache[key]


def allocation_anchor_switches(row: VlanAssignment) -> list[str]:
    """The switches an allocation's number is positioned at: its definition scope
    (switch_device_ids) plus the switches create_vlan provably defined it on
    (defined_switch_ids), in a stable order without duplicates."""
    seen: dict[str, None] = {}
    for sid in list(row.switch_device_ids or []) + list(row.defined_switch_ids or []):
        seen.setdefault(str(sid), None)
    return list(seen)


async def allocation_reaches(
    row: VlanAssignment, fabric_id: uuid.UUID, resolver: FabricResolver
) -> bool:
    """True when the allocation sits in the connected component whose CURRENT
    fabric id is fabric_id: its stored fabric id equals it (the same member set),
    or any anchor switch's current fabric id does."""
    if row.fabric_id == fabric_id:
        return True
    for sid in allocation_anchor_switches(row):
        if await resolver.fabric_of(sid) == fabric_id:
            return True
    return False


def _keeps_its_number_in_use():
    """SQL over a membership row: the row keeps its allocation's number in use on the row's
    own switch. It is ACTIVE (the port is joined), it owes its port's removal
    (`l2_membership_service._owes_removal`), or it is a pending join on an ACTIVE allocation,
    which was started and may have landed.

    Whether the allocation reaches the switch is not asked (`allocation_reaches`): a port that
    is joined stays on its allocation when a cable is removed, so an ACTIVE allocation can have
    a joined port on a switch it does not reach. A pending join on a RELEASED allocation keeps
    nothing (WIRE-VLAN-2). The row stops counting in the write that makes it RELEASED."""
    from app.services.l2_membership_service import _names_an_active_allocation, _owes_removal

    pending = (L2PortAssignment.status == "FAILED") & (L2PortAssignment.intended == "ACTIVE")
    return or_(
        _owes_removal(),
        L2PortAssignment.status == "ACTIVE",
        pending & _names_an_active_allocation(),
    )


def number_held(model=VlanAssignment):
    """SQL: a RELEASED allocation whose number still counts as in use, because its VLAN is being
    deleted from a switch (WIRE-VLAN-14). An ACTIVE one never has the time."""
    return model.number_held_until > datetime.now(timezone.utc)


def delete_targets(row: VlanAssignment) -> list[str]:
    """The switches a release deletes the VLAN from: where it is defined and HERD created it."""
    created = {str(s) for s in (row.created_switch_ids or [])}
    return [str(s) for s in (row.defined_switch_ids or []) if str(s) in created]


async def find_superseding_allocation(
    db: AsyncSession,
    row: VlanAssignment,
    switch_ids: list[str],
    resolver: FabricResolver,
) -> uuid.UUID | None:
    """The id of another allocation that has row's VLAN number in use on switch_ids, or None
    (issue #1065): one that a membership row on one of them is ACTIVE on or owes its port's
    removal from (`_keeps_its_number_in_use`), whatever that allocation's status; else an
    ACTIVE one in the CURRENT connected component of any of them.

    The release-side supersession guard (WIRE-VLAN-11) judges by the same reachability
    rule as allocation: an allocation sits in a switch's component when allocation_reaches
    says so for that switch's current fabric id. row's own stored fabric id is never
    compared, because a cable change since row was allocated re-keys its component.
    With such a row, or no other ACTIVE allocation holding the number, nothing is looked up. A
    fabric lookup that cannot be answered raises TransientUpstreamError (fail closed).
    """
    in_use = await db.scalar(
        select(VlanAssignment.id)
        .join(L2PortAssignment, L2PortAssignment.vlan_assignment_id == VlanAssignment.id)
        .where(
            VlanAssignment.vlan_id == row.vlan_id,
            VlanAssignment.id != row.id,
            L2PortAssignment.switch_device_id.in_([uuid.UUID(sid) for sid in switch_ids]),
            _keeps_its_number_in_use(),
        )
        .order_by(VlanAssignment.created_at, VlanAssignment.id)
        .limit(1)
    )
    if in_use is not None:
        return in_use
    rivals = (
        (
            await db.execute(
                select(VlanAssignment)
                .where(
                    VlanAssignment.vlan_id == row.vlan_id,
                    VlanAssignment.status == "ACTIVE",
                    VlanAssignment.id != row.id,
                )
                .order_by(VlanAssignment.created_at, VlanAssignment.id)
            )
        )
        .scalars()
        .all()
    )
    if not rivals:
        return None
    fabrics: list[uuid.UUID] = []
    for sid in switch_ids:
        fid = await resolver.fabric_of(sid)
        if fid not in fabrics:
            fabrics.append(fid)
    for rival in rivals:
        for fid in fabrics:
            if await allocation_reaches(rival, fid, resolver):
                return rival.id
    return None


def named_by_an_unreleased_membership():
    """SQL, correlated with the `vlan_assignments` row of the enclosing statement: THE
    judgment that keeps an allocation, and so its number, assigned (WIRE-VLAN-4). True while
    any membership row that is not RELEASED names it.

    One question is enough because every add_to_vlan is driven only after such a row is
    committed (`l2_join_start.start_l2_join`, WIRE-L2-9), and the row leaves that state only
    when the port's removal succeeded or was settled:

    - ACTIVE: the port is a member;
    - FAILED intended RELEASED: its removal is owed (`l2_membership_service._owes_removal`);
    - FAILED intended ACTIVE: a join was started, or failed and may have landed (a driver
      call that timed out); or the row owed a removal before the port was asked for again.

    A pending join whose port leaves the fork, whose reservation ends, or whose port joins on
    another allocation becomes a row owing a removal first (WIRE-STALE-2, WIRE-TEARDOWN-6,
    WIRE-LEDGER-3). A FAILED row leaves an ACTIVE allocation in one way, a retry's join that
    the allocation no longer reaches (`l2_join_numbers.move_pending_join`), which puts a row
    owing the removal in its place in the same commit.

    The retry tick drives no row at the attempts cap (but for a started join whose claim has
    ended) or with a pinned reason, so such a row keeps its allocation until something else
    ends the hold: a manual retry for one at the cap; the admin re-drive for a pinned removal
    of an ended reservation (#1199); a fork save that keeps or puts back the port. Neither a
    pending join with a pinned reason on an ended reservation nor a removal owed on a switch
    inventory no longer has is driven by any channel of HERD: an admin settles the row by hand
    (wiring_settle, WIRE-RETRY-27).

    An EXISTS, two-valued for every row.
    """
    return (
        select(L2PortAssignment.id)
        .where(
            L2PortAssignment.vlan_assignment_id == VlanAssignment.id,
            L2PortAssignment.status != "RELEASED",
        )
        .exists()
    )


async def reservation_orphaned_allocations(
    db: AsyncSession, reservation_id: uuid.UUID | str
) -> list[uuid.UUID]:
    """The reservation-wide check's candidates (issue #1497, ADR 0018 D11): the ids of
    the reservation's ACTIVE allocations that no unreleased membership names
    (`named_by_an_unreleased_membership`), oldest first.

    One read; the release asks the same question again in its own UPDATE
    (release_allocation_if_orphaned). Another reservation's rows are never returned. A failed
    read raises, so the caller releases nothing.
    """
    res_uuid = (
        reservation_id if isinstance(reservation_id, uuid.UUID) else uuid.UUID(str(reservation_id))
    )
    result = await db.execute(_orphaned().where(VlanAssignment.reservation_id == res_uuid))
    return list(result.scalars().all())


def _orphaned():
    """The ids of the ACTIVE allocations that no unreleased membership names, oldest first."""
    return (
        select(VlanAssignment.id)
        .where(VlanAssignment.status == "ACTIVE", not_(named_by_an_unreleased_membership()))
        .order_by(VlanAssignment.created_at, VlanAssignment.id)
    )


async def ended_orphaned_allocations(db: AsyncSession, limit: int) -> list[uuid.UUID]:
    """The retry tick's candidates (WIRE-RETRY-33): the ids of at most `limit` ACTIVE
    allocations, oldest first, that no unreleased membership names and whose reservation has
    ended. Of a live reservation none is returned: a pass may have assigned a number whose
    join it is about to start, and the reservation's next save, or its end, asks again. A
    freeze is never undone (WIRE-FREEZE-1), and an ended reservation starts no join
    (WIRE-L2-9), so what is returned stays without a member until it is released."""
    ended = _orphaned().where(reservation_frozen(VlanAssignment)).limit(limit)
    return list((await db.execute(ended)).scalars().all())


async def release_allocation_if_orphaned(db: AsyncSession, allocation_id: uuid.UUID) -> bool:
    """Release an orphaned allocation: the ONE ACTIVE to RELEASED write (issue #1357), and
    the one owner of the decision. Its callers choose only which allocations to ask about.

    A compare-and-swap, the discipline every ledger status write follows: one UPDATE whose
    WHERE names the state the release is decided on, the row still ACTIVE and named by no
    unreleased membership (named_by_an_unreleased_membership), setting status RELEASED and
    released_at. The row count decides: True when this call released the row (and
    committed), False when it is already RELEASED, is absent, or is named (the session is
    rolled back and nothing was written). With a VLAN to delete (delete_targets), the same write
    holds the number for the pass that deletes it (number_held_until, NumberHold). A caller
    that gets False drives nothing for the allocation: another release pass owns its delete_vlan,
    or a membership row keeps it.

    A membership row changes between ACTIVE and FAILED, and between the two directions of
    FAILED, in one write, so every snapshot sees a row that names the allocation in a state
    that holds it, until the row is RELEASED or names another allocation.

    Issue #1413: before the UPDATE the row is locked FOR UPDATE in its own statement. A
    join's start, and its record, hold the row FOR SHARE from their status check to their
    commit (hold_active_allocation), so the lock waits for one in flight, and the UPDATE, a
    later statement, takes a snapshot that sees its membership row and matches nothing.
    Without the separate lock the UPDATE would judge the memberships on a snapshot taken
    before the join committed, and a lock wait inside the UPDATE re-checks only the
    allocation row, never l2_port_assignments. A start that reaches its share lock after
    this release took the row waits for the release to commit and then finds the row
    RELEASED, so its add is not driven. Two concurrent releases of one row serialize on the
    same lock, and the second UPDATE sees the committed RELEASED row, so exactly one wins. On
    SQLite (the unit-test database) the lock clause renders nothing.

    Warning to callers: this function ends the caller's transaction either way. On a
    win it commits `db`, so anything the caller left pending in that session is
    committed with the release. On a loss it rolls `db` back, so anything the caller
    left pending is discarded and every object loaded in the session is expired. Call
    it on a session with nothing pending, and re-read any row needed afterwards.
    """
    row = await db.scalar(
        select(VlanAssignment)
        .where(VlanAssignment.id == allocation_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    now = datetime.now(timezone.utc)
    held = now + claim_budget() if row is not None and delete_targets(row) else None
    result = await db.execute(
        update(VlanAssignment)
        .where(
            VlanAssignment.id == allocation_id,
            VlanAssignment.status == "ACTIVE",
            not_(named_by_an_unreleased_membership()),
        )
        .values(status="RELEASED", released_at=now, number_held_until=held)
        .execution_options(synchronize_session=False)
    )
    if (result.rowcount or 0) != 1:
        await db.rollback()
        return False
    await db.commit()
    return True


async def hold_active_allocation(db: AsyncSession, allocation_id: uuid.UUID) -> bool:
    """Lock the allocation row FOR SHARE while it is ACTIVE; True when it is (issue #1413).

    The join side of the release compare-and-swap: start_l2_join calls it before it writes
    the started join, and record_l2_membership_active before it writes an ACTIVE membership,
    each in the same transaction, and the lock is held until that transaction ends. False
    when the row is RELEASED or absent; nothing is locked then. On Postgres a release that
    already took the row FOR UPDATE makes this statement wait and then re-check the status
    against the released row, so it returns False; a release that arrives later waits for
    this transaction's commit (release_allocation_if_orphaned). A share lock, not an
    exclusive one, so joins of one allocation do not wait for each other. On SQLite the lock
    clause renders nothing.
    """
    found = await db.execute(
        select(VlanAssignment.id)
        .where(VlanAssignment.id == allocation_id, VlanAssignment.status == "ACTIVE")
        .with_for_update(read=True)
    )
    return found.first() is not None


async def widen_definition_scope(
    db: AsyncSession, allocation_id: uuid.UUID, switch_ids: set[str]
) -> None:
    """Add switches to an ACTIVE allocation's definition scope (`switch_device_ids`). Under
    the row's lock, so a scope another pass committed meanwhile is added to and not lost."""
    row = (
        await db.execute(
            select(VlanAssignment)
            .where(VlanAssignment.id == allocation_id, VlanAssignment.status == "ACTIVE")
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if row is not None:
        row.switch_device_ids = sorted({str(s) for s in row.switch_device_ids or []} | switch_ids)
    await db.commit()


async def record_allocation_defined(
    db: AsyncSession, allocation_id: uuid.UUID, switch_id: str, *, created: bool
) -> bool:
    """Add switch_id to an ACTIVE allocation's defined_switch_ids after a gated
    create_vlan success, and to its created_switch_ids too when `created` is true (the
    driver reported that it created the VLAN, issue #1769); True when recorded (issue
    #1413).

    The row is read FOR UPDATE with its status ACTIVE, so on Postgres the read and the
    write are one critical section: two defines of one allocation cannot drop each
    other's switch, and a define cannot add a switch to a RELEASED allocation (the
    release takes the same lock). On SQLite (the unit-test database) the lock clause
    renders nothing. False when the row is RELEASED or absent: nothing is written and
    the session is rolled back. The caller then owns the definition create_vlan left on
    the switch. Both lists stay sorted and free of duplicates. Commits on success.

    Forward-only: this writer only adds. A record with `created` false never removes a
    switch from created_switch_ids, so of two defines of one switch, one that created
    the VLAN and one that then found it present, the switch stays created whichever
    records first. Only settle_deletes removes, after a delete.
    """
    row = (
        await db.execute(
            select(VlanAssignment)
            .where(VlanAssignment.id == allocation_id, VlanAssignment.status == "ACTIVE")
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if row is None:
        await db.rollback()
        return False
    defined = {str(d) for d in (row.defined_switch_ids or [])}
    if switch_id not in defined:
        defined.add(switch_id)
        row.defined_switch_ids = sorted(defined)
    if created:
        made = {str(c) for c in (row.created_switch_ids or [])}
        if switch_id not in made:
            made.add(switch_id)
            row.created_switch_ids = sorted(made)
    await db.commit()
    return True


@dataclass
class NumberHold:
    """What one pass knows of its hold on the number of the RELEASED allocation whose VLAN it
    deletes (WIRE-VLAN-14). While the allocation's `number_held_until` is ahead, the number
    counts as in use wherever the allocation reaches, for its own reservation too
    (`_reachable_active`), and no create_vlan of it starts on the switch
    (`wiring_step.create_refusal`).

    `until` is the stamp this pass wrote last. `shared`: the pass met the live hold of another
    one on the allocation. Neither of the two ends the hold then, since the other may still be
    deleting, and it ends with its time.

    The time is on this host's clock, as a row's claim is, and a replica on code from before the
    column neither sets a hold nor counts one."""

    until: datetime | None
    shared: bool = False

    @classmethod
    def of_the_release(cls, row: VlanAssignment) -> "NumberHold":
        """The hold the release of `row` wrote, by its own time and not by the one on the row:
        an undo of the allocation may have taken its hold since the release was committed."""
        return cls(in_utc(row.released_at) + claim_budget())

    def stamp(self, row: VlanAssignment) -> None:
        """Hold the number of `row`, read under its lock, for one delete from now."""
        theirs, until = row.number_held_until, claim_until(claim_budget())
        if claim_is_live(theirs) and not same_instant(theirs, self.until):
            self.shared = True
            # Later than the other pass's own, which then finds that it is not alone either.
            until = max(until, in_utc(theirs) + timedelta(microseconds=1))
        row.number_held_until = self.until = until

    def outlasts_one_call(self) -> bool:
        """Whether one driver call that starts now is over before the time this pass wrote last."""
        return self.until is not None and claim_left(self.until) > one_call_margin()

    def end(self, row: VlanAssignment) -> None:
        """This pass deletes nothing more: the number is free, unless the hold is shared."""
        if not self.shared and same_instant(row.number_held_until, self.until):
            row.number_held_until = None


async def _released_for_write(db: AsyncSession, allocation_id: uuid.UUID) -> VlanAssignment | None:
    """The RELEASED allocation as it stands, its row locked to the transaction's end."""
    return await db.scalar(
        select(VlanAssignment)
        .where(VlanAssignment.id == allocation_id, VlanAssignment.status == "RELEASED")
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def _list_for_delete(row: VlanAssignment, switch_id: str) -> None:
    for name in ("defined_switch_ids", "created_switch_ids"):
        listed = {str(s) for s in (getattr(row, name) or [])}
        if switch_id not in listed:
            setattr(row, name, sorted({*listed, switch_id}))


async def hold_released_number(
    db: AsyncSession, allocation_id: uuid.UUID, switch_id: str
) -> NumberHold | None:
    """Hold the number of an allocation that is RELEASED already, before a create_vlan that
    could not be recorded on it is undone (`nats_consumer._undo_unrecorded_definition`), and
    list the switch among those where HERD created the VLAN, so a pass cut off before its delete
    leaves the VLAN named. None, with nothing written, for an allocation that is ACTIVE or gone.

    The number may be free by now, so the hold is taken under the allocation lock: an
    assignment that read the number as free is committed before it, and whoever asks afterwards
    whether the number is in use finds that allocation; a later assignment counts the number as
    in use. Commits."""
    await advisory_lock.xact_lock(db, _ALLOCATION_LOCK_KEY)
    row = await _released_for_write(db, allocation_id)
    if row is None:
        await db.rollback()
        return None
    _list_for_delete(row, switch_id)
    hold = NumberHold(None)
    hold.stamp(row)
    await db.commit()
    return hold


async def keep_number_held(
    db: AsyncSession, allocation_id: uuid.UUID, switch_id: str, hold: NumberHold
) -> bool:
    """Right before a delete_vlan is driven on a switch: whether it may be. The allocation is
    RELEASED and lists the switch among those where HERD created the VLAN, and its number was
    held without a break until this renewal was committed, so it was not assigned since the pass
    asked whether it is in use. That is judged by the pass's own last stamp: a hold another pass
    took after this one's time was over says nothing of the time between. False for an allocation
    that is ACTIVE or gone, and after a pass that took longer than its hold: nothing may be driven
    then. Under the row's lock; commits."""
    row = await _released_for_write(db, allocation_id)
    before = hold.until if row is not None and claim_is_live(row.number_held_until) else None
    if not claim_is_live(before):
        await db.rollback()
        return False
    _list_for_delete(row, switch_id)
    hold.stamp(row)
    await db.commit()
    return claim_is_live(before)


async def settle_deletes(
    db: AsyncSession, allocation_id: uuid.UUID, deleted: list[str], hold: NumberHold
) -> None:
    """The end of a pass's deletes of one RELEASED allocation: the switches whose delete_vlan
    succeeded leave defined_switch_ids and created_switch_ids (issues #1413, #1769), and the
    pass's hold on the number ends (WIRE-VLAN-14), whatever became of the other switches.

    Read FOR UPDATE and rewritten in one critical section, removing only the switches
    named in `deleted` from the lists as they stand now, so a switch listed after the
    release winner's re-read is kept rather than overwritten away. An absent row is a no-op.
    Commits.
    """
    row = await _released_for_write(db, allocation_id)
    if row is None:
        await db.rollback()
        return
    gone = set(deleted)
    row.defined_switch_ids = [s for s in (row.defined_switch_ids or []) if str(s) not in gone]
    row.created_switch_ids = [s for s in (row.created_switch_ids or []) if str(s) not in gone]
    hold.end(row)
    await db.commit()


async def _reachable_active(
    db: AsyncSession,
    reservation_uuid: uuid.UUID,
    fabric_id: uuid.UUID,
    resolver: FabricResolver,
) -> tuple[VlanAssignment | None, set[int]]:
    """Return (this reservation's reachable ACTIVE allocation, numbers in use in reach).

    Own rows are checked first and short-circuit: an existing reachable allocation
    is the answer and the other reservations' rows are not walked. Among several
    reachable own rows (rows split by an earlier cable change) the oldest wins.

    The numbers in use are those of every other reservation's ACTIVE allocation that
    reaches the component (allocation_reaches), and those that a row of another reservation
    keeps in use (_numbers_kept_by_rows) when the row's own switch is in the component now,
    or when the row's allocation is RELEASED and reaches it; all judged on cabling's CURRENT
    fabric ids. An ACTIVE allocation is not asked a second time for its rows. Each number
    counts once. The ACTIVE read comes first: an allocation moves only from ACTIVE to
    RELEASED, so one released between the two reads was already counted by the first.
    """
    rows = (
        (
            await db.execute(
                select(VlanAssignment)
                .where(or_(VlanAssignment.status == "ACTIVE", number_held()))
                .order_by(VlanAssignment.created_at, VlanAssignment.id)
                # The pre-pass already loaded these rows into the session; refresh
                # them so the locked re-read sees a concurrent scope change too.
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    for row in rows:
        if (
            row.status == "ACTIVE"
            and row.reservation_id == reservation_uuid
            and await allocation_reaches(row, fabric_id, resolver)
        ):
            return row, set()
    used: set[int] = set()
    for row in rows:
        if row.vlan_id not in used and await allocation_reaches(row, fabric_id, resolver):
            used.add(row.vlan_id)
    for number, switch_id, released in await _numbers_kept_by_rows(db, reservation_uuid):
        if number in used:
            continue
        if (
            released is not None and await allocation_reaches(released, fabric_id, resolver)
        ) or await resolver.fabric_of(switch_id) == fabric_id:
            used.add(number)
    return None, used


async def _numbers_kept_by_rows(
    db: AsyncSession, reservation_uuid: uuid.UUID
) -> list[tuple[int, uuid.UUID, VlanAssignment | None]]:
    """The numbers that membership rows of other reservations keep in use, whatever their
    allocations' lists of switches say (`_keeps_its_number_in_use`): a row that is ACTIVE, or
    that still owes a removal (FAILED, intended RELEASED, whatever its reason). As (the number,
    the row's switch, the row's allocation when that is RELEASED, else None), once for each
    allocation and switch however many ports it has there, oldest allocation first.

    The picker counts them as in use within reach (WIRE-VLAN-2). This reservation's own rows
    are left out: its own re-allocation may take the number again.

    The row's switch is answered because the allocation's own anchors may not name it: a
    scope refresh rewrites switch_device_ids from the current wiring, which a leaving port is
    no longer part of; a release that deleted the VLAN trims defined_switch_ids; and a cable
    that joined the switch to the others may be gone. The port is in the number on that
    switch all the same.

    The allocation is answered only when it is RELEASED, because the caller has asked every
    ACTIVE one whether it reaches the component. A RELEASED one has such a row when it was
    released before the row was first written on it (a lost join's owed undo, a frozen join's
    park, a first join that failed and was parked later) or by a release from before the
    per-pass check kept it (WIRE-VLAN-4).

    A pending join (FAILED intended ACTIVE) is not counted through its row, though the release
    side holds for one: on an ACTIVE allocation the number is counted where that allocation
    reaches, and on a RELEASED one nowhere. It records no owed removal: a lost join whose
    undo succeeded, or an owed undo whose removal did, is exactly such a row
    (JOIN_LOST_ALLOCATION_RELEASED). The build retry re-resolves its allocation
    (WIRE-RETRY-8, WIRE-RETRY-32), and a park (its intent gone, its reservation ended) makes
    it a row owing the removal, counted from then on.

    One read, so a row that changes between the two counted states meanwhile is in its one
    snapshot in either. It looks at every ACTIVE and owed row, which come
    from a partial index of the rows of l2_port_assignments that are not RELEASED while they
    are the smaller part of the table, and the planner picks the joins to their allocations,
    which can be scans of vlan_assignments. Few rows owe a removal and few allocations with
    such a row are RELEASED, so an allocation is loaded for those alone. The populate_existing
    refresh matches the ACTIVE read beside it, so the locked re-read sees a concurrent change
    too.
    """
    kept = (
        select(L2PortAssignment.vlan_assignment_id, L2PortAssignment.switch_device_id)
        .where(L2PortAssignment.reservation_id != reservation_uuid, _keeps_its_number_in_use())
        .distinct()
        .subquery()
    )
    released = aliased(VlanAssignment)
    result = await db.execute(
        select(VlanAssignment.vlan_id, kept.c.switch_device_id, released)
        .join(kept, kept.c.vlan_assignment_id == VlanAssignment.id)
        .outerjoin(released, (released.id == VlanAssignment.id) & (released.status == "RELEASED"))
        .where(VlanAssignment.reservation_id != reservation_uuid)
        .order_by(VlanAssignment.created_at, VlanAssignment.id, kept.c.switch_device_id)
        .execution_options(populate_existing=True)
    )
    return [(number, switch_id, allocation) for number, switch_id, allocation in result.all()]


async def find_or_assign_allocation(
    db: AsyncSession,
    reservation_id: str,
    fabric_id: uuid.UUID,
    switch_device_ids: list[str],
    resolver: FabricResolver,
) -> tuple[uuid.UUID, int]:
    """Find or create the reservation's VLAN allocation for one connected component.

    fabric_id is the CURRENT fabric id of switch_device_ids, resolved through the
    same resolver. Returns (vlan_assignment id, vlan_id).

    1. If this reservation already holds an ACTIVE allocation that reaches the
       component, return it (idempotency, and no second number for one reservation
       inside one component after a cable change).
    2. Otherwise collect the numbers of every other ACTIVE allocation that reaches
       the component, and those that a row of another reservation keeps in use there
       because it is ACTIVE or owes a removal (_numbers_kept_by_rows), take the
       preferred number derived from the
       reservation id if free, else the lowest free one, and insert a new ACTIVE
       allocation. When all VLAN_MIN to VLAN_MAX are in use, NoFreeVlanNumber, a
       PermanentEventError (WIRE-VLAN-3).

    Concurrency: the read-choose-insert runs under one transaction-scoped advisory
    lock (_ALLOCATION_LOCK_KEY), which releases on commit or rollback. The fabric
    lookups are made once before the lock is taken (memoized in the resolver), so
    under the lock only the switches of an allocation inserted meanwhile, or of a row
    that was joined or came to owe a removal meanwhile, are looked up.
    The partial-unique index on (fabric_id, vlan_id) stays as a backstop: an insert
    that trips it rolls back and retries, at most _MAX_ASSIGN_RETRIES times, then raises
    VlanAllocationContended. Either refusal (ALLOCATION_REFUSALS) leaves the session
    rolled back and usable, with nothing inserted.
    """
    reservation_uuid = uuid.UUID(reservation_id)
    preferred = _derive_vlan_id(reservation_id)

    # Pre-pass outside the lock: warms the resolver and answers the common
    # idempotent case without serializing on the lock.
    own, _used = await _reachable_active(db, reservation_uuid, fabric_id, resolver)
    if own is not None:
        return own.id, own.vlan_id

    for _attempt in range(_MAX_ASSIGN_RETRIES):
        await advisory_lock.xact_lock(db, _ALLOCATION_LOCK_KEY)
        own, used_vlans = await _reachable_active(db, reservation_uuid, fabric_id, resolver)
        if own is not None:
            found = (own.id, own.vlan_id)
            await db.rollback()  # release the lock; nothing was written
            return found

        # Try preferred VLAN first, else the lowest free VLAN in range
        if preferred not in used_vlans:
            vlan_id = preferred
        else:
            vlan_id = None
            for candidate in range(VLAN_MIN, VLAN_MAX + 1):
                if candidate not in used_vlans:
                    vlan_id = candidate
                    break
            if vlan_id is None:
                await db.rollback()
                raise NoFreeVlanNumber(
                    f"No free VLAN IDs in fabric {fabric_id} (all {VLAN_MAX - VLAN_MIN + 1} in use)"
                )

        assignment = VlanAssignment(
            reservation_id=reservation_uuid,
            fabric_id=fabric_id,
            vlan_id=vlan_id,
            switch_device_ids=[str(sid) for sid in switch_device_ids],
            status="ACTIVE",
        )
        db.add(assignment)
        try:
            await db.commit()
        except IntegrityError:
            # The backstop index tripped (a writer outside the lock, or a pre-lock
            # build during a rolling deploy). Roll back and retry: the loop re-reads
            # the in-use set and either picks another number or finds our row.
            await db.rollback()
            continue
        await db.refresh(assignment)

        logger.info(
            "Assigned VLAN %d to reservation %s in fabric %s (preferred was %d)",
            vlan_id,
            reservation_id,
            fabric_id,
            preferred,
        )
        return assignment.id, vlan_id

    raise VlanAllocationContended(
        f"Could not assign a VLAN in fabric {fabric_id} after {_MAX_ASSIGN_RETRIES} "
        "attempts due to persistent contention"
    )


async def find_or_assign_vlan(
    db: AsyncSession,
    reservation_id: str,
    fabric_id: uuid.UUID,
    switch_device_ids: list[str],
    resolver: FabricResolver,
) -> int:
    """find_or_assign_allocation, returning only the VLAN number."""
    _va_id, vlan_id = await find_or_assign_allocation(
        db, reservation_id, fabric_id, switch_device_ids, resolver
    )
    return vlan_id
