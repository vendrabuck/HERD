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
that joins two components already holding the same number is not re-checked.

The release-side supersession guard (find_superseding_allocation, issue #1065) uses
the same reachability rule: a freed number's delete_vlan is skipped when another live
allocation holding it reaches the current component of a switch the number is
defined on.

An allocation is written twice in its life, both here: the INSERT of an ACTIVE row in
find_or_assign_allocation, and the ACTIVE to RELEASED compare-and-swap in
release_allocation_if_orphaned (issue #1357). Nothing else sets its status. The
reservation-wide check (issue #1497, ADR 0018 D11) selects its candidates with
reservation_orphaned_allocations and releases them through that same compare-and-swap,
with the guard held_by_a_failed_membership added to its WHERE.

A number stays assigned while a membership row owes a removal from it, on both sides of
the allocation. The release's WHERE carries named_by_a_failed_membership for both checks,
so an allocation is released only when no ACTIVE and no FAILED row names it. The picker
counts as in use the number of every allocation, RELEASED ones included, that a row of
another reservation still owes a removal on (_owed_removal_allocations), so a number an
earlier release freed under such a row is not assigned to another reservation in reach of
the allocation or of the row's switch.

The other side of that release (issue #1413) is here too: hold_active_allocation is
the share lock a join takes before it writes an ACTIVE membership, and
record_allocation_defined and trim_allocation_definitions are the only writes of
defined_switch_ids and created_switch_ids after the INSERT (which stores both empty),
each under the allocation's row lock. created_switch_ids (issue #1769) is the record
that HERD created the VLAN on a switch; the release deletes the VLAN only there.
"""

import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone

import httpx
from herd_common import advisory_lock
from herd_common.upstream_body import (
    WRONG_FIELD,
    UpstreamBodyUnusable,
    is_uuid_text,
    read_json_body,
)
from sqlalchemy import and_, not_, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.l2_port_assignment import L2PortAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services.wiring.upstream import PermanentEventError, TransientUpstreamError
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

    A PermanentEventError, so a reconcile's event is dead-lettered on its first
    delivery. A retry pass records `row_reason` on the pending joins that needed the
    number and goes on (WIRE-RETRY-8, issue #2190). The reason is fixed text, and it is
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


async def fetch_fabric_id(device_id: str) -> uuid.UUID:
    """Fetch a device's CURRENT fabric id (connected-component key) from cabling.

    Raises TransientUpstreamError on any non-200 answer, a transport error, or a body
    that is not a JSON object with a UUID `fabric_id` (issue #1003, fail closed; its
    text ends with `read_json_body`'s reason): there is no stand-in fabric, so an
    unanswerable lookup defers the allocation instead of guessing a scope.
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
        fabric_id = read_json_body(resp, expect=dict).get("fabric_id")
        if not is_uuid_text(fabric_id):
            raise UpstreamBodyUnusable(WRONG_FIELD)
    except UpstreamBodyUnusable as exc:
        raise TransientUpstreamError(f"{what}: unparseable answer ({exc.reason})") from None
    return uuid.UUID(fabric_id)


class FabricResolver:
    """Memoized CURRENT-fabric lookup for one allocation pass (issue #1003).

    Each switch is looked up at most once per pass. The default fetch is the
    module-level fetch_fabric_id, resolved at call time. A failed lookup raises
    TransientUpstreamError and is not cached.
    """

    def __init__(self, fetch: Callable[[str], Awaitable[uuid.UUID]] | None = None) -> None:
        self._fetch = fetch
        self._cache: dict[str, uuid.UUID] = {}

    async def fabric_of(self, switch_id: object) -> uuid.UUID:
        key = str(switch_id)
        if key not in self._cache:
            fetch = self._fetch if self._fetch is not None else fetch_fabric_id
            self._cache[key] = await fetch(key)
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


async def find_superseding_allocation(
    db: AsyncSession,
    row: VlanAssignment,
    switch_ids: list[str],
    resolver: FabricResolver,
) -> uuid.UUID | None:
    """The id of another ACTIVE allocation holding row's VLAN number in the CURRENT
    connected component of any of switch_ids, or None (issue #1065).

    The release-side supersession guard (WIRE-VLAN-11) judges by the same reachability
    rule as allocation: an allocation sits in a switch's component when allocation_reaches
    says so for that switch's current fabric id. row's own stored fabric id is never
    compared, because a cable change since row was allocated re-keys its component.
    With no other ACTIVE allocation holding the number nothing is looked up. A fabric
    lookup that cannot be answered raises TransientUpstreamError (fail closed).
    """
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


def held_by_a_failed_membership(now: datetime | None = None):
    """SQL, correlated with the `vlan_assignments` row of the enclosing statement: the
    reservation-wide check (issue #1497, ADR 0018 D11) keeps this allocation.

    True when any of three holds, the first two read for the allocation's own
    reservation:

    1. The reservation is not frozen and has a FAILED membership that is intended
       ACTIVE (a pending join) or owes the removal of a lost join's add
       (JOIN_UNDO_PENDING_REMOVAL, issue #1413, through #1413's own predicate
       l2_membership_service._owes_undo).
    2. A FAILED intended-ACTIVE membership of the reservation holds a live drive claim
       (`claimed_until` after `now`), frozen or not.
    3. A FAILED membership, intended ACTIVE or RELEASED, names this allocation.

    Clause 1. A failed join may carry a nil allocation until its retry resolves one
    (WIRE-RETRY-8), so the failed row cannot say which allocation it will use, and any
    such row keeps every allocation of a live reservation. It is deliberately coarse: a
    join at the attempts cap, or one with a pinned reason, keeps every allocation of a
    live reservation until the row is built, parked, or the reservation ends. A row that
    owes a lost join's undo counts too: it is a join that will be redone once its
    removal succeeds (settle_undone_join turns it into a pending join, and the build
    retry re-allocates it, reusing the reservation's ACTIVE allocation in reach). While
    it owes, the port may also sit in another allocation of the reservation that no row
    names any more (the #1413 windows in the wiring specification's section 13: a
    second add that landed, or an ACTIVE row the owed write by key moved off it), and
    releasing that allocation would free a number the port may still be in. A row
    parked by a frozen join (FROZEN_JOIN_PENDING_REMOVAL) needs no such term: it is
    written only once the reservation is frozen, which is never undone, so this clause
    never applies to its reservation. The clause sees only joins recorded FAILED. A
    join with no FAILED row at that moment is not seen: a first join in flight (an
    allocation resolved, its `add_to_vlan` not yet recorded), or a retry whose FAILED
    row a concurrent save released. Such a join loses to the
    release at the allocation's row lock (WIRE-VLAN-4, issue #1413): its add is undone,
    or its removal is left owed, by record_l2_membership_active, and on a frozen
    reservation it is parked for removal (WIRE-LEDGER-4).

    Clause 2. On a frozen reservation the reconcile and both retry channels start no
    new join, but a pass that read the reservation as not frozen before the freeze may
    still be inside one: a retry pass that claimed a build row (its `add_to_vlan` may
    still land, and the terminal teardown leaves that row alone, WIRE-TEARDOWN-6,
    #1501), or a reconcile's join, which has no row and is the case above. While the
    claim is live every allocation of the reservation is kept; an expired or cleared
    claim holds nothing.

    Clause 3 is named_by_a_failed_membership, the one predicate the per-pass check of
    WIRE-VLAN-4 applies too: a FAILED row's own allocation is kept by both checks,
    whatever the freeze. Its docstring says why, and which rows no pass drives, whose
    allocation is then kept until an operator acts.

    The frozen fact is `wiring_due.reservation_frozen`, the correlated EXISTS the
    #1501 failure writers and the claim read, so it is evaluated inside the statement
    that uses it. Every part is an EXISTS, two-valued for every row.
    """
    from app.services.l2_membership_service import _owes_undo
    from app.services.wiring_claim import unclaimed

    now = now or datetime.now(timezone.utc)

    def _failed_row(*extra):
        return (
            select(L2PortAssignment.id)
            .where(
                L2PortAssignment.reservation_id == VlanAssignment.reservation_id,
                L2PortAssignment.status == "FAILED",
                *extra,
            )
            .exists()
        )

    pending_join = L2PortAssignment.intended == "ACTIVE"
    return or_(
        and_(
            not_(reservation_frozen(VlanAssignment)),
            _failed_row(or_(pending_join, _owes_undo())),
        ),
        _failed_row(pending_join, not_(unclaimed(L2PortAssignment, now))),
        # Clause 3: the one predicate both checks apply.
        named_by_a_failed_membership(),
    )


def named_by_a_failed_membership():
    """SQL, correlated with the `vlan_assignments` row of the enclosing statement: a
    FAILED membership row names this allocation, so it is not released (WIRE-VLAN-4).

    True for a FAILED row in either direction, whatever its reason, its attempts, or its
    reservation's freeze. Both checks apply it, in the release's own UPDATE
    (release_allocation_if_orphaned), and it is clause 3 of held_by_a_failed_membership.

    - Intended RELEASED: the row owes the removal of its port from this allocation's
      number (`l2_membership_service._owes_removal`: a failed leave, a failed teardown
      removal, a parked stale or teardown build, a frozen join, a lost join's owed undo).
    - Intended ACTIVE, a pending join: its add may have landed on the number (a driver
      call that timed out), and it may be a row that owed a removal before. A port that
      joins again on the allocation its owed row names writes on that same row
      (record_l2_failed, one live row per key), so when the join fails, the pending join
      is the only record of the removal that was owed.

    What ends the hold is the row leaving FAILED: the removal succeeds or is settled
    (RELEASED), or a join of the port is recorded ACTIVE (the allocation then has a
    member). A pending join that the retry or a fork save finds no longer intended, that
    the terminal teardown meets, or whose port joins on another allocation of the
    reservation becomes a row owing a removal first (WIRE-STALE-2, WIRE-TEARDOWN-6,
    WIRE-LEDGER-3), and that removal then ends the hold. No writer moves a FAILED row off
    an ACTIVE allocation.

    The retry tick drives no row at the attempts cap or with a pinned reason, and no
    pending join of an ended reservation. The allocation is then kept until something
    else ends the hold, the fail-closed result: for a row at the cap a manual retry; for
    a pinned removal the admin re-drive of an ended reservation (#1199); for any of them
    on a live reservation, a fork save that keeps or puts back the port, which drives its
    join whatever the row's attempts or reason. A pending join left on an ended
    reservation, one with a pinned reason or one another pass was still driving while the
    teardown ran (WIRE-TEARDOWN-6), is driven by no channel of HERD, and neither is a
    removal owed on a switch inventory no longer has: the allocation stays ACTIVE until an
    admin settles the row by hand (wiring_settle, WIRE-RETRY-27).

    An EXISTS, two-valued for every row.
    """
    return (
        select(L2PortAssignment.id)
        .where(
            L2PortAssignment.vlan_assignment_id == VlanAssignment.id,
            L2PortAssignment.status == "FAILED",
        )
        .exists()
    )


def _has_active_member():
    """SQL, correlated with the enclosing `vlan_assignments` row: an ACTIVE membership
    references it."""
    return (
        select(L2PortAssignment.id)
        .where(
            L2PortAssignment.vlan_assignment_id == VlanAssignment.id,
            L2PortAssignment.status == "ACTIVE",
        )
        .exists()
    )


async def reservation_orphaned_allocations(
    db: AsyncSession, reservation_id: uuid.UUID | str
) -> list[uuid.UUID]:
    """The reservation-wide check's candidates (issue #1497, ADR 0018 D11): the ids of
    the reservation's ACTIVE allocations that no ACTIVE membership references and that
    `held_by_a_failed_membership` does not hold, oldest first.

    One read, the same predicate the guarded release then re-checks in its own UPDATE
    (release_allocation_if_orphaned with reservation_wide=True). Another reservation's
    rows are never returned. A failed read raises, so the caller releases nothing.
    """
    res_uuid = (
        reservation_id if isinstance(reservation_id, uuid.UUID) else uuid.UUID(str(reservation_id))
    )
    result = await db.execute(
        select(VlanAssignment.id)
        .where(
            VlanAssignment.reservation_id == res_uuid,
            VlanAssignment.status == "ACTIVE",
            not_(_has_active_member()),
            not_(held_by_a_failed_membership()),
        )
        .order_by(VlanAssignment.created_at, VlanAssignment.id)
    )
    return list(result.scalars().all())


async def release_allocation_if_orphaned(
    db: AsyncSession, allocation_id: uuid.UUID, *, reservation_wide: bool = False
) -> bool:
    """Release an orphaned allocation: the ONE ACTIVE to RELEASED write (issue #1357).

    A compare-and-swap, the discipline every ledger status write follows: one UPDATE
    whose WHERE names the state the release was decided on, the row still ACTIVE, no
    ACTIVE membership referencing it, and no FAILED membership naming it
    (named_by_a_failed_membership, either direction), setting status RELEASED and
    released_at. The row count decides: True when this call released the row (and
    committed), False when the row was already RELEASED, is absent, gained an ACTIVE
    membership since the caller's orphan check, or is named by a FAILED row (the session
    is rolled back and nothing was written). A caller that gets False drives nothing for
    the allocation: the writer that won (another release pass) owns its delete_vlan, a
    joined membership keeps it live, and a FAILED row keeps its number assigned until
    that row leaves FAILED or leaves the allocation.

    The membership predicates are part of the guarded UPDATE, not only of the caller's
    earlier reads, so a join, or a failure write, that COMMITS after those reads and
    before this statement takes its snapshot keeps the allocation ACTIVE. A row moves
    between ACTIVE and FAILED, and between the two directions of FAILED, in one write,
    so every snapshot sees a row that names the allocation in a state that holds it, and
    the release matches nothing until the row is RELEASED or names another allocation. A
    row first written on this allocation after the UPDATE's snapshot (a lost join's owed
    undo, a frozen join's park, a first join that failed) leaves the allocation RELEASED
    with that row naming it; from the write that makes it owe a removal, the picker keeps
    its number from other reservations in reach (find_or_assign_allocation).

    Issue #1413: before the UPDATE the row is locked FOR UPDATE in its own statement.
    A join holds the row FOR SHARE from its status check to its commit
    (hold_active_allocation), so the lock waits for a join in flight, and the UPDATE,
    a later statement, takes a snapshot that sees that join's membership and matches
    nothing. Without the separate lock the UPDATE would judge the membership predicate
    on a snapshot taken before the join committed, and a lock wait inside the UPDATE
    re-checks only the allocation row, never l2_port_assignments. A join that reaches
    its share lock after this release took the row waits for the release to commit
    and then finds the row RELEASED. Two concurrent releases of one row serialize on
    the same lock, and the second UPDATE sees the committed RELEASED row, so exactly
    one wins. On SQLite (the unit-test database) the lock clause renders nothing.

    `reservation_wide` (issue #1497, ADR 0018 D11) is passed only by the
    reservation-wide check. It adds `not held_by_a_failed_membership` to the same WHERE, read
    in the UPDATE's own snapshot, so a failed join committed after the caller's
    candidate read keeps the allocation ACTIVE and the call returns False like any lost
    race. The per-pass check of WIRE-VLAN-4 passes nothing and keeps the ACTIVE
    membership test and the FAILED membership test.

    Warning to callers: this function ends the caller's transaction either way. On a
    win it commits `db`, so anything the caller left pending in that session is
    committed with the release. On a loss it rolls `db` back, so anything the caller
    left pending is discarded and every object loaded in the session is expired. Call
    it on a session with nothing pending, and re-read any row needed afterwards.
    """
    await db.execute(
        select(VlanAssignment.id).where(VlanAssignment.id == allocation_id).with_for_update()
    )
    live_member = (
        select(L2PortAssignment.id)
        .where(
            L2PortAssignment.vlan_assignment_id == allocation_id,
            L2PortAssignment.status == "ACTIVE",
        )
        .exists()
    )
    guards = [
        VlanAssignment.id == allocation_id,
        VlanAssignment.status == "ACTIVE",
        ~live_member,
        not_(named_by_a_failed_membership()),
    ]
    if reservation_wide:
        guards.append(not_(held_by_a_failed_membership()))
    result = await db.execute(
        update(VlanAssignment)
        .where(*guards)
        .values(status="RELEASED", released_at=datetime.now(timezone.utc))
        .execution_options(synchronize_session=False)
    )
    if (result.rowcount or 0) != 1:
        await db.rollback()
        return False
    await db.commit()
    return True


async def hold_active_allocation(db: AsyncSession, allocation_id: uuid.UUID) -> bool:
    """Lock the allocation row FOR SHARE while it is ACTIVE; True when it is (issue #1413).

    The join side of the release compare-and-swap: record_l2_membership_active calls it
    before it writes an ACTIVE membership, in the same transaction, and the lock is held
    until that transaction ends. False when the row is RELEASED or absent; nothing is
    locked then. On Postgres a release that already took the row FOR UPDATE makes this
    statement wait and then re-check the status against the released row, so it returns
    False; a release that arrives later waits for this transaction's commit
    (release_allocation_if_orphaned). A share lock, not an exclusive one, so joins of
    one allocation do not wait for each other. On SQLite the lock clause renders nothing.
    """
    found = await db.execute(
        select(VlanAssignment.id)
        .where(VlanAssignment.id == allocation_id, VlanAssignment.status == "ACTIVE")
        .with_for_update(read=True)
    )
    return found.first() is not None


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
    records first. Only trim_allocation_definitions removes, after a release's delete.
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


async def trim_allocation_definitions(
    db: AsyncSession, allocation_id: uuid.UUID, deleted: list[str]
) -> None:
    """Remove the switches whose delete_vlan succeeded from defined_switch_ids and
    created_switch_ids (issues #1413, #1769).

    Read FOR UPDATE and rewritten in one critical section, removing only the switches
    named in `deleted` from the lists as they stand now, so a switch listed after the
    release winner's re-read is kept rather than overwritten away. Only the release
    winner calls it, on a row that is RELEASED and stays RELEASED, so it takes no status
    condition. An absent row is a no-op. Commits.
    """
    row = (
        await db.execute(
            select(VlanAssignment)
            .where(VlanAssignment.id == allocation_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if row is None:
        await db.rollback()
        return
    gone = set(deleted)
    row.defined_switch_ids = [s for s in (row.defined_switch_ids or []) if str(s) not in gone]
    row.created_switch_ids = [s for s in (row.created_switch_ids or []) if str(s) not in gone]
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
    reaches the component (allocation_reaches), and those of every allocation, whatever
    its status, that a row of another reservation still owes a removal on
    (_owed_removal_allocations) when the allocation reaches the component or the row's
    own switch is in it now, both judged on cabling's CURRENT fabric ids. Each number
    counts once. The ACTIVE read comes first: an allocation moves only from ACTIVE to
    RELEASED, so one released between the two reads was already counted by the first.
    """
    rows = (
        (
            await db.execute(
                select(VlanAssignment)
                .where(VlanAssignment.status == "ACTIVE")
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
        if row.reservation_id == reservation_uuid and await allocation_reaches(
            row, fabric_id, resolver
        ):
            return row, set()
    used: set[int] = set()
    for row in rows:
        if row.reservation_id == reservation_uuid or row.vlan_id in used:
            continue
        if await allocation_reaches(row, fabric_id, resolver):
            used.add(row.vlan_id)
    for row, owing_switch in await _owed_removal_allocations(db, reservation_uuid):
        if row.vlan_id in used:
            continue
        if (
            await allocation_reaches(row, fabric_id, resolver)
            or await resolver.fabric_of(owing_switch) == fabric_id
        ):
            used.add(row.vlan_id)
    return None, used


async def _owed_removal_allocations(
    db: AsyncSession, reservation_uuid: uuid.UUID
) -> list[tuple[VlanAssignment, uuid.UUID]]:
    """Each membership row of another reservation that still owes a removal
    (`l2_membership_service._owes_removal`: FAILED, intended RELEASED, whatever its
    reason), as (its allocation, its switch), oldest allocation first.

    The picker counts their numbers as in use within reach (WIRE-VLAN-2), so a number
    is not assigned to this reservation while a previous holder's row still owes the
    removal of its port from it. An ACTIVE allocation is usually in the picker's ACTIVE
    read already. A RELEASED one has such a row when it was released before the row was
    first written on it (a lost join's owed undo, a frozen join's park, a first join that
    failed and was parked later) or by a release from before the per-pass check kept it
    (WIRE-VLAN-4). This reservation's own owed rows are left out: its own re-allocation
    may take the number again.

    A pending join (FAILED intended ACTIVE) on a RELEASED allocation is not counted,
    though the release side holds for one. It records no owed removal: a lost join whose
    undo succeeded, or an owed undo whose removal did, is exactly such a row
    (JOIN_LOST_ALLOCATION_RELEASED). The build retry re-resolves its allocation
    (WIRE-RETRY-8), and a park (its intent gone, its reservation ended) makes it a row
    owing the removal, counted from then on.

    The row's switch comes with the allocation because the allocation's own anchors may
    no longer name it: a scope refresh rewrites switch_device_ids from the current
    wiring, which the leaving port is no longer part of, and a release that deleted the
    VLAN trims defined_switch_ids. The number is still owed on that switch.

    One read, one result row per owed row: the owed rows come from a partial index of the
    unsettled rows of l2_port_assignments, and the planner picks the join to their
    allocations, which can be a scan of vlan_assignments. The populate_existing refresh
    matches the ACTIVE read beside it, so the locked re-read sees a concurrent change too.
    """
    from app.services.l2_membership_service import _owes_removal

    result = await db.execute(
        select(VlanAssignment, L2PortAssignment.switch_device_id)
        .join(L2PortAssignment, L2PortAssignment.vlan_assignment_id == VlanAssignment.id)
        .where(
            L2PortAssignment.reservation_id != reservation_uuid,
            VlanAssignment.reservation_id != reservation_uuid,
            _owes_removal(),
        )
        .order_by(VlanAssignment.created_at, VlanAssignment.id, L2PortAssignment.id)
        .execution_options(populate_existing=True)
    )
    return [(row, switch_id) for row, switch_id in result.all()]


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
       the component, and of every allocation in reach, RELEASED ones included, that a
       row of another reservation still owes a removal on (_owed_removal_allocations),
       take the preferred number derived from the reservation id if free, else the
       lowest free one, and insert a new ACTIVE allocation. When all VLAN_MIN to
       VLAN_MAX are in use, NoFreeVlanNumber, a PermanentEventError (WIRE-VLAN-3).

    Concurrency: the read-choose-insert runs under one transaction-scoped advisory
    lock (_ALLOCATION_LOCK_KEY), which releases on commit or rollback. The fabric
    lookups are made once before the lock is taken (memoized in the resolver), so
    under the lock only the switches of an allocation inserted meanwhile, or of a row
    that came to owe a removal meanwhile, are looked up.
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
                # Pool exhausted: the in-use set is fixed for this component, so a
                # NATS redelivery would recompute the identical empty free set.
                # Raise a permanent error so the consumer DLQs on first delivery
                # instead of burning the full max_deliver backoff schedule.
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
