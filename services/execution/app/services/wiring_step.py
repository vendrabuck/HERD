"""The write before every call that changes a switch (WIRE-STEP-1).

A wiring pass (a save, a retry, the terminal teardown) asks a switch for a change in a step
of three: it commits a row that says what may be on the switch from now on, it drives the
call, and it records the outcome on that row. This module owns the first. Each `start_*`
function commits it, or finds it committed, and answers a `StartedStep`;
`nats_consumer._run_driver_with_retry` starts no driver child for a change without one that
names the call. So whatever ends a pass between its call and its record, a row is left that
the next pass can act on.

The row of a started step is `FAILED`, intended in the direction of the call, under the
pass's claim. Its reason is one of `wiring_due.STARTED_REASONS`, or, for a removal that was
owed already, why it is (`_removal_reason`):

- while the claim stands the step is its holder's: no other pass drives, parks, or settles
  the row. The terminal teardown alone changes it, and only its direction
  (`owe_a_started_step`), so that what the call may have built is removed;
- once the claim has ended the row is work for the retry tick in its direction, at the
  attempts cap too (`wiring_due.due_again`), and for the next save.

A start counts no attempt and logs nothing: an ordinary save makes one for each change. Its
claim ends with the record of the outcome, or with a save or a teardown that raised
(`ParkHolds.driven`). A pass that was cancelled leaves it, since the call may still be running on
its worker thread, and so does a retry that raised.

An L3 step is every route call of one switch under one claim, which is as short as any row's. So
the pass asks `keep_l3_step` before each call, which renews the claim when little is left of it
and stops the pass when another one has taken the pin (WIRE-CLAIM-13).

An L2 join is started by `l2_join_start.start_l2_join`, which also picks the allocation, and
commits through `commit_start` here. A VLAN's definition has no row of its own: the
allocation says it, in `switch_device_ids` and, with the claim, in `define_records` before the
create, and in `created_switch_ids` before the delete (`start_vlan_create`,
`start_vlan_delete`).
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import timedelta
from functools import partial

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.l2_port_assignment import L2PortAssignment
from app.models.route_assignment import RouteAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services._uuid_utils import as_uuid
from app.services.l1_assignment_service import (
    TEARDOWN_PENDING_DISCONNECT,
    canonical_port_pair,
    hold_wiring_state,
    settle_release_if_port_held,
)
from app.services.l2_membership_service import (
    JOIN_LOST_ALLOCATION_RELEASED,
    LANDED_JOIN_PENDING_REMOVAL,
    TEARDOWN_PENDING_VLAN_REMOVAL,
    owes_a_landed_join,
    settle_removal_if_number_held,
)
from app.services.l2_port_drive import another_pass_drives, live_rows_of_port, membership_key
from app.services.ledger_live_key import (
    LIVE_ROW_ROUNDS,
    LiveRowWriteRefused,
    insert_live_row,
    lose_round_on_unique_refusal,
)
from app.services.protected_ports import PORT_ACTIONS, named_ports
from app.services.route_service import (
    TEARDOWN_PENDING_REMOVAL,
    _key_pin_for_write,
    routes_not_in,
    union_routes,
)
from app.services.vlan_define import DefineClaim, DefineRecord, active_for_write
from app.services.vlan_service import (
    NumberHold,
    keep_number_held,
    number_held,
)
from app.services.wiring_claim import (
    ParkHolds,
    WiringRowClaims,
    claim_is_live,
    claim_left,
    claim_until,
    held_by_another_pass,
    l3_call_margin,
    same_instant,
    write_guard,
)
from app.services.wiring_due import (
    CONNECT_STARTED,
    DISCONNECT_STARTED,
    PROVISION_STARTED,
    ROUTE_REMOVAL_STARTED,
    ROUTE_REPLACEMENT_STARTED,
    VLAN_REMOVAL_STARTED,
)

logger = logging.getLogger(__name__)

# The actions that open and close a switch session. They change nothing, so they need no step.
SESSION_ACTIONS = frozenset({"login", "logout"})

# Why a create_vlan or a delete_vlan was not started, when its allocation is not the reason.
CREATE_WAITS_FOR_A_DELETE = "the VLAN is being deleted from the switch; waiting for the delete"
CREATE_IS_ANOTHER_PASS_S = "another pass is creating the VLAN on the switch; waiting for it"
CREATE_AFTER_THE_END = "the reservation has ended"
DELETE_WITHOUT_A_HOLD = "its number is no longer held for the delete"

# What a step may ask of its switch, by the ledger its row is in and the row's direction. An
# L2 join may remove the port too: the undo of a join that lost its allocation (WIRE-VLAN-4).
_MAY_ASK: dict[tuple[type, str], frozenset[str]] = {
    (L1ConnectionAssignment, "ACTIVE"): frozenset({"connect_ports"}),
    (L1ConnectionAssignment, "RELEASED"): frozenset({"disconnect_ports"}),
    (L2PortAssignment, "ACTIVE"): frozenset({"add_to_vlan", "remove_from_vlan"}),
    (L2PortAssignment, "RELEASED"): frozenset({"remove_from_vlan"}),
    (RouteAssignment, "ACTIVE"): frozenset({"configure_route", "remove_route"}),
    (RouteAssignment, "RELEASED"): frozenset({"remove_route"}),
}

_OWED_AT_THE_END: dict[type, str] = {
    L1ConnectionAssignment: TEARDOWN_PENDING_DISCONNECT,
    L2PortAssignment: TEARDOWN_PENDING_VLAN_REMOVAL,
    RouteAssignment: TEARDOWN_PENDING_REMOVAL,
}


@dataclass(frozen=True)
class StartedStep:
    """A committed start, and the calls it covers: `actions` on the switch `device_id`, a port
    action only for exactly `ports`. `row_id` is the row the outcome is recorded on."""

    row_id: uuid.UUID
    device_id: uuid.UUID
    actions: frozenset[str]
    ports: frozenset[str] = frozenset()

    def admits(self, action: str, device_id, method_kwargs: dict | None) -> bool:
        if action not in self.actions or as_uuid(device_id) != self.device_id:
            return False
        named = named_ports(None, None, method_kwargs) if action in PORT_ACTIONS else ()
        return named is not None and frozenset(named) == self.ports


def is_being_driven(row) -> bool:
    """True for a `FAILED` row under a live claim: a pass is driving it, or is about to, so its
    change is not recorded yet and has not failed (WIRE-STATUS-1)."""
    return row.status == "FAILED" and claim_is_live(row.claimed_until)


async def commit_start(
    db: AsyncSession,
    row,
    new_row,
    values: dict,
    *,
    intended: str,
    budget: timedelta,
    claims: WiringRowClaims,
    holds: ParkHolds | None,
    device_id: uuid.UUID,
    ports: frozenset[str] = frozenset(),
) -> StartedStep | None:
    """THE write of a started step, in the caller's transaction, which it commits: on `row` as
    the caller read it under its lock, or as `new_row`. None when another writer's commit came
    first; the session is then rolled back, and the caller reads the key again.

    The claim lasts `budget` from now, or as long as the one this pass has on the row already,
    its park's hold or a retry's claim, when that is longer."""
    model = type(row if row is not None else new_row)
    until = claim_until(budget, row.claimed_until if row is not None else None)
    started = {"status": "FAILED", "intended": intended, "claimed_until": until, **values}
    if row is None:
        row_id = new_row.id = uuid.uuid4()
        for name, value in started.items():
            setattr(new_row, name, value)
        if not await insert_live_row(db, new_row, f"started step on switch {device_id}"):
            return None
    else:
        row_id = row.id
        try:
            # The revision is the whole compare on SQLite, which has no row lock.
            written = await db.execute(
                update(model)
                .where(model.id == row_id, model.revision == row.revision)
                .values(**started)
                .execution_options(synchronize_session=False)
            )
        except IntegrityError as exc:
            await lose_round_on_unique_refusal(db, exc)
            return None
        if written.rowcount != 1:
            await db.rollback()
            return None
        await db.commit()
    claims.hold(row_id, until, intended)
    if holds is not None:
        holds.record(model, row_id, until)
        holds.driven.add((model, row_id))
    return StartedStep(row_id, device_id, _MAY_ASK[(model, intended)], ports)


def _may_take(
    row,
    key: tuple,
    intended: str,
    row_id: uuid.UUID | None,
    claims: WiringRowClaims,
    holds: ParkHolds | None,
) -> bool:
    """Whether this pass may start a step in the direction `intended` on `row`, the key's live
    row as read under its lock (None: the key has none).

    When the pass has claimed `row_id`, a retry's row: only that row, still under that claim.
    Otherwise a build takes a key with no row, and a `FAILED` row in either direction; a removal
    takes an `ACTIVE` row, and a `FAILED` one that owes it; neither takes a row another pass holds.
    `holds` is told when that pass drives the key the other way, so the save is applied again
    (`ParkHolds.opposed`)."""
    if row_id in claims.held:
        return row is not None and same_instant(row.claimed_until, claims.held[row_id])
    if row is None:
        return intended == "ACTIVE"
    if row.status == "ACTIVE":
        return intended == "RELEASED"
    if held_by_another_pass(row, key, holds):
        if holds is not None and row.intended != intended:
            holds.opposed.add(key)
        return False
    return intended == "ACTIVE" or row.intended == "RELEASED"


async def _not_started(
    db: AsyncSession, model, row_id: uuid.UUID | None, claims: WiringRowClaims
) -> None:
    """Nothing may be driven: the transaction is ended with nothing written, and a retry gives
    the claim on its row back, so a later pass drives what the row says then."""
    await db.commit()
    if row_id in claims.held:
        await claims.give_back(db, model, row_id)


async def _is_settled_under_the_claim(
    db: AsyncSession, model, row_id: uuid.UUID | None, claims: WiringRowClaims, settle
) -> bool:
    """A retried removal is checked at its own call, under the claim the pass just took, since
    a batch is driven row by row (WIRE-LEDGER-16): True when `settle`, the layer's rule at the
    call, released the row with no driver call, which joins `claims.superseded`. False when the
    pass holds the row no more, and the start itself then refuses it (`_may_take`). False with
    nothing asked when no retry drives the row: a save and a teardown make this check at the
    row's own step."""
    if row_id is None:
        return False
    async with write_guard(db, model, row_id, claims) as writable:
        settled = writable and await settle()
    if settled:
        claims.superseded.add(row_id)
    return settled


def _removal_reason(row, started: str) -> str | None:
    """The reason of a removal that is started. A row that owes it already says why, and other
    rules read that (WIRE-VLAN-4, WIRE-L2-8), so it is kept unless no retry would drive the row
    for it; `started` replaces any other."""
    from app.services.wiring_retry_service import is_retryable_failure

    if row is None or row.status != "FAILED" or row.intended != "RELEASED" or not row.last_error:
        return started
    if owes_a_landed_join(row.last_error):
        return LANDED_JOIN_PENDING_REMOVAL
    return row.last_error if is_retryable_failure(row.last_error) else started


def _l1_key(port_a: str, port_b: str, switch: uuid.UUID) -> tuple[str, str, str]:
    """A Layer 1 row as a pass's `ParkHolds` keys it."""
    return str(switch), port_a, port_b


async def _l1_rows_on_ports(
    db: AsyncSession, res: uuid.UUID, switch: uuid.UUID, ports: tuple[str, str]
) -> list[L1ConnectionAssignment]:
    """The reservation's rows that are not RELEASED and name one of `ports` on the switch, as
    they stand, locked in id order to the transaction's end (nothing on SQLite), the ACTIVE
    ones first."""
    model = L1ConnectionAssignment
    found = await db.scalars(
        select(model)
        .where(
            model.reservation_id == res,
            model.switch_device_id == switch,
            model.status != "RELEASED",
            or_(model.port_a.in_(ports), model.port_b.in_(ports)),
        )
        .order_by(model.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return sorted(found, key=lambda row: row.status != "ACTIVE")


def _a_port_is_being_driven(others: list, claims: WiringRowClaims, holds: ParkHolds | None) -> bool:
    """Whether another pass drives one of `others`, rows that share a port with the pair to be
    connected. A port carries one cross-connect, so that call would end this one, or this one
    its, whichever the switch acts on last. The save is told, and is applied again."""
    driven = [
        r
        for r in others
        if r.id not in claims.held
        and held_by_another_pass(r, _l1_key(r.port_a, r.port_b, r.switch_device_id), holds)
    ]
    if holds is not None:
        holds.opposed.update(_l1_key(r.port_a, r.port_b, r.switch_device_id) for r in driven)
    return bool(driven)


async def start_l1_step(
    db: AsyncSession,
    reservation_id,
    switch_device_id,
    ports: tuple[str, str],
    intended: str,
    *,
    claims: WiringRowClaims,
    row_id: uuid.UUID | None = None,
    holds: ParkHolds | None = None,
    physical_connection_id: str | None = None,
) -> StartedStep | None:
    """Start the connect (`intended` ACTIVE) or the disconnect (RELEASED) of a port pair, on
    the key's live row or, for a connect with none, on a new one. `row_id` is a retry's row,
    which is claimed first (`WiringRowClaims.claim`: another pass may hold it, and it must
    still intend this direction). None when nothing may be driven: `_may_take` says no, or the
    reservation has ended, and then nothing is connected, joined, or pinned for it any more (a
    teardown that freezes it afterwards reads the row this start commits). A database error is
    raised, and nothing may be driven then either."""
    model = L1ConnectionAssignment
    res, switch = as_uuid(reservation_id), as_uuid(switch_device_id)
    port_a, port_b = canonical_port_pair(*ports)
    phys = as_uuid(physical_connection_id) if physical_connection_id else None
    if not await claims.claim(db, model, row_id, intended=intended):
        return None
    settle = partial(settle_release_if_port_held, db, res, switch, port_a, port_b)
    if intended == "RELEASED" and await _is_settled_under_the_claim(
        db, model, row_id, claims, settle
    ):
        return None
    for _round in range(LIVE_ROW_ROUNDS):
        if intended == "ACTIVE" and await hold_wiring_state(db, res):
            return await _not_started(db, model, row_id, claims)
        rows = await _l1_rows_on_ports(db, res, switch, (port_a, port_b))
        row = next(
            (
                r
                for r in rows
                if (r.port_a, r.port_b) == (port_a, port_b) and row_id in (None, r.id)
            ),
            None,
        )
        may = _may_take(row, _l1_key(port_a, port_b, switch), intended, row_id, claims, holds)
        if may and intended == "ACTIVE":
            may = not _a_port_is_being_driven([r for r in rows if r is not row], claims, holds)
        if not may:
            return await _not_started(db, model, row_id, claims)
        reason = (
            CONNECT_STARTED if intended == "ACTIVE" else _removal_reason(row, DISCONNECT_STARTED)
        )
        values = {"last_error": reason}
        if phys is not None and row is not None:
            values["physical_connection_id"] = func.coalesce(model.physical_connection_id, phys)
        step = await commit_start(
            db,
            row,
            model(
                reservation_id=res,
                switch_device_id=switch,
                port_a=port_a,
                port_b=port_b,
                physical_connection_id=phys,
                attempts=0,
            ),
            values,
            intended=intended,
            budget=claims.budget,
            claims=claims,
            holds=holds,
            device_id=switch,
            ports=frozenset(ports),
        )
        if step is not None:
            return step
    raise LiveRowWriteRefused("L1 step start lost to a concurrent writer on every round")


async def start_l2_removal(
    db: AsyncSession,
    reservation_id,
    switch_device_id,
    port: str,
    allocation: tuple[uuid.UUID, int],
    *,
    claims: WiringRowClaims,
    row_id: uuid.UUID | None = None,
    holds: ParkHolds | None = None,
) -> StartedStep | None:
    """Start the removal of a port from the number of one `allocation`, (its id, the number), on
    the port's row on it. None when nothing may be driven (`_may_take`), and when the port has
    no such row: nothing then says that it may be in the number.

    A retry's row (`row_id`) is claimed first, and two rules are asked under the claim: the
    own-number rule (`settle_removal_if_number_held`), and that no other pass is joining the
    port in the same number (WIRE-L2-10; the claim is given back). A save asks both at the row's
    park, and a teardown the first, since a join that lands after its removal is owed as one
    more."""
    model = L2PortAssignment
    res, switch = as_uuid(reservation_id), as_uuid(switch_device_id)
    va, number = as_uuid(allocation[0]), allocation[1]
    if not await claims.claim(db, model, row_id, intended="RELEASED"):
        return None

    async def _settle() -> bool:
        row = await db.get(model, row_id, populate_existing=True)
        return row.vlan_assignment_id == va and await settle_removal_if_number_held(
            db, row, number, own_claim=claims.held.get(row_id)
        )

    if await _is_settled_under_the_claim(db, model, row_id, claims, _settle):
        return None
    for _round in range(LIVE_ROW_ROUNDS):
        rows = await live_rows_of_port(db, res, switch, port)
        beside = [r for r in rows if r.id != row_id]
        if row_id is not None and await another_pass_drives(
            db, beside, toward="RELEASED", allocation_id=va
        ):
            return await _not_started(db, model, row_id, claims)
        row = next((r for r in rows if r.vlan_assignment_id == va and row_id in (None, r.id)), None)
        key = membership_key(row) if row is not None else ()
        if not _may_take(row, key, "RELEASED", row_id, claims, holds):
            return await _not_started(db, model, row_id, claims)
        step = await commit_start(
            db,
            row,
            None,
            {"last_error": _removal_reason(row, VLAN_REMOVAL_STARTED)},
            intended="RELEASED",
            budget=claims.budget,
            claims=claims,
            holds=holds,
            device_id=switch,
            ports=frozenset({port}),
        )
        if step is not None:
            return step
    raise LiveRowWriteRefused("L2 removal start lost to a concurrent writer on every round")


def _same_routes(one: list[dict] | None, other: list[dict] | None) -> bool:
    return not routes_not_in(one, other) and not routes_not_in(other, one)


def _may_take_pin(row, key, intended, row_id, claims, holds, *, configures, removes) -> bool:
    """`_may_take` for a whole switch's pin, whose routes are compared too. A drive that leaves
    a route of the pin out was planned before the pin gained it: it starts nothing, so a later
    pass reads the pin again. A save is told of that, and when another pass has built the switch
    with other routes than it asks for since the save read the pin, or is building it: unless
    that pass configures exactly these and removes none, it may record a pin nothing would look
    at again."""
    planned = union_routes(configures, removes)
    may = _may_take(row, key, intended, row_id, claims, holds)
    if row is None or (row.status == "ACTIVE" and intended == "RELEASED"):
        return may
    left_out = may and bool(routes_not_in(row.routes, planned))
    others = not may and intended == "ACTIVE" and not _same_routes(row.routes, configures)
    replaces = is_being_driven(row) and not may and row.last_error != PROVISION_STARTED
    if holds is not None and (left_out or others or (replaces and intended == "ACTIVE")):
        holds.opposed.add(key)
    return may and not left_out


def _is_as_planned(row, device: uuid.UUID, routes: list[dict], holds: ParkHolds | None) -> bool:
    """Whether the switch's pin is still the `ACTIVE` one with exactly `routes`, which a delta was
    computed from. A save is told when it is not."""
    planned = row is not None and (row.status, row.routes) == ("ACTIVE", routes)
    if holds is not None and not planned:
        holds.opposed.add((str(device),) if row is None else (str(device), str(row.id)))
    return planned


async def start_l3_step(
    db: AsyncSession,
    reservation_id,
    device_id,
    intended: str,
    drive: list[tuple[str, dict]],
    *,
    claims: WiringRowClaims,
    row_id: uuid.UUID | None = None,
    pin_id: uuid.UUID | None = None,
    holds: ParkHolds | None = None,
    previous_routes: list[dict] | None = None,
) -> StartedStep | None:
    """Start the route calls of one switch, before its login: `drive` is every one, the method
    and its route. For a provision or a delta (`intended` ACTIVE) the pin then records
    every route that may be installed until the outcome is known, its own and the new ones; a
    deprovision (RELEASED) leaves them as they are. The claim is one row's, whatever the number
    of routes, so the pass asks `keep_l3_step` before each call. A retry's pin (`row_id`) is
    claimed first, as on L1; `pin_id` is the pin a removal is for when the caller names one
    (issue #1987).

    `previous_routes` is given for a delta, which changes an `ACTIVE` pin: the routes it was
    computed from. A pin that is not `ACTIVE` with exactly those was written since: nothing is
    driven, and a save is told, so that it is applied again. For every other drive see
    `_may_take_pin`."""
    model = RouteAssignment
    res, device = as_uuid(reservation_id), as_uuid(device_id)
    configures = [route for method, route in drive if method == "configure_route"]
    removes = [route for method, route in drive if method != "configure_route"]
    if not await claims.claim(db, model, row_id, intended=intended):
        return None
    for _round in range(LIVE_ROW_ROUNDS):
        if intended == "ACTIVE" and await hold_wiring_state(db, res):
            return await _not_started(db, model, row_id, claims)
        read = _key_pin_for_write(res, device, row_id or pin_id)
        row = await db.scalar(read.execution_options(populate_existing=True))
        key = (str(device), str(row.id)) if row is not None else ()
        if previous_routes is not None:
            may = _is_as_planned(row, device, previous_routes, holds)
        else:
            may = _may_take_pin(
                row, key, intended, row_id, claims, holds, configures=configures, removes=removes
            )
        if not may:
            return await _not_started(db, model, row_id, claims)
        values = {"last_error": _removal_reason(row, ROUTE_REMOVAL_STARTED)}
        if intended == "ACTIVE":
            had = row.routes if row is not None else None
            reason = ROUTE_REPLACEMENT_STARTED if removes else PROVISION_STARTED
            values = {"last_error": reason, "routes": union_routes(had, configures)}
        step = await commit_start(
            db,
            row,
            model(reservation_id=res, device_id=device, attempts=0),
            values,
            intended=intended,
            budget=claims.budget,
            claims=claims,
            holds=holds,
            device_id=device,
        )
        if step is not None:
            return step
    raise LiveRowWriteRefused("L3 step start lost to a concurrent writer on every round")


async def keep_l3_step(
    db: AsyncSession, step: StartedStep, claims: WiringRowClaims, holds: ParkHolds | None
) -> bool:
    """Whether the pass may go on with the started route calls of a switch (WIRE-CLAIM-13). It
    asks before each driver call and before the record. While the claim has `l3_call_margin`
    left nothing is read or written. With less, the claim is renewed for `claims.budget` from
    now (`WiringRowClaims.renew`).

    False when the row has another stamp, or none: this pass has lost the pin, starts no
    further call, and does not record an outcome on it. A save is then applied again
    (`ParkHolds.opposed`), and a retry reports the row `in_progress`. A database error is
    raised, and nothing more may be driven then either."""
    if claim_left(claims.held[step.row_id]) >= l3_call_margin():
        return True
    if await claims.renew(db, RouteAssignment, step.row_id):
        if holds is not None:
            holds.record(RouteAssignment, step.row_id, claims.held[step.row_id])
        return True
    lose_l3_step(step, claims, holds)
    return False


def lose_l3_step(step: StartedStep, claims: WiringRowClaims, holds: ParkHolds | None) -> None:
    """Another pass has taken the pin of `step`, found by a renewal or by the record: the pass is
    told, and nothing of it is written on the pin any more."""
    claims.held.pop(step.row_id, None)
    claims.held_direction.pop(step.row_id, None)
    claims.lost.add(step.row_id)
    if holds is not None:
        holds.opposed.add((str(step.device_id), str(step.row_id)))
    logger.warning(
        "L3 route pin %s of switch %s is no longer held by this pass; its remaining calls are "
        "not started",
        step.row_id,
        step.device_id,
        extra={"action": "l3_pin_claim_lost", "device_id": str(step.device_id)},
    )


async def _create_refusal(
    db: AsyncSession, row: VlanAssignment | None, switch_id: str, claim: DefineClaim
) -> str | None:
    """Why no create_vlan may be started now on the allocation as read under its lock: it is not
    `ACTIVE` any more or does not name the switch, another pass is creating the VLAN there or has
    done so since a retry chose the create, or a delete_vlan of its number is under way there
    (WIRE-VLAN-14). A delete whose hold is not seen here is committed later than the scope, so the
    pass that drives it finds this allocation when it asks whether the number is in use."""
    if row is None or switch_id not in map(str, row.switch_device_ids or []):
        return JOIN_LOST_ALLOCATION_RELEASED
    if not claim.holds(DefineRecord.of(row, switch_id)):
        return CREATE_IS_ANOTHER_PASS_S
    deleting = await db.scalars(
        select(VlanAssignment.created_switch_ids).where(
            VlanAssignment.vlan_id == row.vlan_id, number_held()
        )
    )
    waits = any(switch_id in map(str, switches or []) for switches in deleting)
    return CREATE_WAITS_FOR_A_DELETE if waits else None


async def start_vlan_create(
    db: AsyncSession, allocation_id: uuid.UUID, switch_id: str, claim: DefineClaim
) -> StartedStep | None:
    """The start of a create_vlan: the allocation's definition scope, which was committed before,
    names the switch, and its record there is under `claim` from this commit (`vlan_define`). A
    pass that is cut off leaves both, so the VLAN is created once the claim has ended. None, with
    `claim.refusal` set and nothing written, when nothing may be driven: `_create_refusal` has a
    reason, or the reservation of a retry has ended."""
    if claim.ended_with is not None and await hold_wiring_state(db, claim.ended_with):
        claim.refusal = CREATE_AFTER_THE_END
    else:
        row = await active_for_write(db, allocation_id)
        claim.refusal = await _create_refusal(db, row, switch_id, claim)
    if claim.refusal is not None:
        await db.rollback()
        return None
    claim.start(row, switch_id)
    await db.commit()
    return StartedStep(allocation_id, as_uuid(switch_id), frozenset({"create_vlan"}))


async def start_vlan_delete(
    db: AsyncSession, allocation_id: uuid.UUID, switch_id: str, hold: NumberHold
) -> StartedStep | None:
    """The start of a delete_vlan: the `RELEASED` allocation lists the switch among those where
    HERD created the VLAN, and its number is held from before the pass asked whether it is in use
    until this delete is over (`keep_number_held`). None when it is not."""
    if not await keep_number_held(db, allocation_id, switch_id, hold):
        return None
    return StartedStep(allocation_id, as_uuid(switch_id), frozenset({"delete_vlan"}))


async def owe_a_started_step(db: AsyncSession, model, row_id: uuid.UUID) -> None:
    """The terminal teardown's word on a build another pass has started: the row owes the
    removal from now on, attempts 0, its claim kept. Its holder still records the outcome
    under that claim, and the retry removes what it built once the claim has ended."""
    await db.execute(
        update(model)
        .where(model.id == row_id, model.status == "FAILED", model.intended == "ACTIVE")
        .values(intended="RELEASED", attempts=0, last_error=_OWED_AT_THE_END[model])
        .execution_options(synchronize_session=False)
    )
    await db.commit()
