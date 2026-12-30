"""The writers of a build's record, a reservation to run them on, and two rows on one port.

Shared by test_wiring_record_under_state.py (in-memory SQLite) and
test_wiring_record_under_state_live_pg.py (Postgres, two sides at once): `WRITERS` names every
function that records a build, its success or its failure, with the row it finds;
`seed` makes that row and `write` calls the writer. `Stage` is one reservation on a ledger
other reservations use too, with the driver seams of
test_wiring_retry_claim_race_live_pg.py patched.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.l2_port_assignment import L2PortAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.models.route_assignment import RouteAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services import nats_consumer
from app.services.l1_assignment_service import (
    due_failed_rows,
    freeze_reservation_wiring,
    record_l1_connect,
    record_l1_failed,
)
from app.services.l2_membership_service import (
    due_failed_l2_rows,
    record_l2_failed,
    record_l2_membership_active,
)
from app.services.route_service import (
    record_route_active,
    record_route_failed,
    record_route_reconcile_failed,
    record_route_reconciled,
)
from app.services.wiring_claim import WiringRowClaims
from app.services.wiring_retry_service import (
    reattempt_reservation,
    redrive_pinned_releases,
    run_wiring_retry_tick,
)
from sqlalchemy import select

from tests._upstream_stub import always
from tests.test_wiring_retry_claim_race_live_pg import (
    _LEDGER as LEDGER,
)
from tests.test_wiring_retry_claim_race_live_pg import (
    _RELEASE_ACTION,
    HIDDEN_ATTEMPTS,
    SCOPED_SELECT_LIMIT,
    SUCCESS,
    SWITCH_ID,
    _cleanup,
    _foreign_ledger_snapshot,
    _patches,
    _reservation_rows,
    _seed_frozen_foreign,
    _session_ctx,
    _wires_for_pair,
)

PORTS = ("0/0/21", "0/0/22")
OLD = [{"destination": "192.0.2.0/24", "next_hop": "192.0.2.1"}]
NEW = [*OLD, {"destination": "198.51.100.0/24", "next_hop": "192.0.2.1"}]

# writer: (its layer, the status its row has before it, or None for no row). HELD is a FAILED
# row under the live claim of the retry pass that writes, which records by row id.
HELD = "HELD"
HELD_UNTIL = datetime(2100, 1, 1, tzinfo=timezone.utc)
SUCCESSES = {
    "l1 connect, new row": ("l1", None),
    "l1 connect, failed row": ("l1", "FAILED"),
    "l2 join, new row": ("l2", None),
    "l2 join, failed row": ("l2", "FAILED"),
    "l3 provision, new pin": ("l3", None),
    "l3 provision, failed pin": ("l3", "FAILED"),
    "l3 delta": ("l3", "ACTIVE"),
}
FAILURES = {
    "l1 failure, new row": ("l1", None),
    "l1 failure, failed row": ("l1", "FAILED"),
    "l1 failure, held row": ("l1", HELD),
    "l2 failure, new row": ("l2", None),
    "l2 failure, failed row": ("l2", "FAILED"),
    "l2 failure, held row": ("l2", HELD),
    "l3 failure, new pin": ("l3", None),
    "l3 failure, failed pin": ("l3", "FAILED"),
    "l3 delta failure": ("l3", "ACTIVE"),
}
WRITERS = {**SUCCESSES, **FAILURES}
STATE_ROW = {"with a state row": True, "with no state row": False}


def held_by_the_writer(reservation_id) -> dict:
    """`row_id` and `claims` of the pass that holds the reservation's seeded HELD row, whose
    id is the reservation's."""
    claims = WiringRowClaims()
    claims.held[reservation_id] = HELD_UNTIL
    return {"row_id": reservation_id, "claims": claims}


async def seed(session_factory, reservation_id, layer, status, state_row) -> uuid.UUID | None:
    """The writer's row in `status` and, on L2, its allocation, whose id is answered."""
    held = {"id": reservation_id, "claimed_until": HELD_UNTIL} if status == HELD else {}
    status = "FAILED" if held else status
    values = {
        **held,
        "reservation_id": reservation_id,
        "status": status,
        "intended": "ACTIVE",
        "attempts": HIDDEN_ATTEMPTS,
        "last_error": "driver timeout" if status == "FAILED" else None,
    }
    async with session_factory() as db:
        if state_row:
            db.add(ReservationWiringState(reservation_id=reservation_id))
        allocation = None
        if layer == "l2":
            allocation = VlanAssignment(
                reservation_id=reservation_id,
                fabric_id=uuid.uuid4(),
                vlan_id=9,
                switch_device_ids=[str(SWITCH_ID)],
            )
            db.add(allocation)
            await db.flush()
        if status is not None:
            if layer == "l1":
                row = L1ConnectionAssignment(
                    switch_device_id=SWITCH_ID, port_a=PORTS[0], port_b=PORTS[1], **values
                )
            elif layer == "l2":
                row = L2PortAssignment(
                    vlan_assignment_id=allocation.id,
                    switch_device_id=SWITCH_ID,
                    port=PORTS[0],
                    **values,
                )
            else:
                row = RouteAssignment(device_id=SWITCH_ID, routes=OLD, **values)
            db.add(row)
        await db.commit()
        return allocation.id if allocation is not None else None


async def write(db, writer, reservation_id, allocation_id):
    layer, before = WRITERS[writer]
    failed = "failure" in writer
    held = held_by_the_writer(reservation_id) if before == HELD else {}
    if layer == "l1":
        if failed:
            return await record_l1_failed(
                db,
                reservation_id,
                SWITCH_ID,
                *PORTS,
                3,
                "driver timeout",
                intended="ACTIVE",
                **held,
            )
        return await record_l1_connect(db, reservation_id, SWITCH_ID, *PORTS)
    if layer == "l2":
        if failed:
            return await record_l2_failed(
                db,
                reservation_id,
                allocation_id,
                SWITCH_ID,
                PORTS[0],
                3,
                "driver timeout",
                intended="ACTIVE",
                **held,
            )
        return await record_l2_membership_active(
            db, reservation_id, allocation_id, SWITCH_ID, PORTS[0]
        )
    if before == "ACTIVE":
        if failed:
            return await record_route_reconcile_failed(
                db, reservation_id, SWITCH_ID, 3, "driver timeout", OLD, possibly_installed=NEW
            )
        return await record_route_reconciled(db, reservation_id, SWITCH_ID, NEW, OLD)
    if failed:
        return await record_route_failed(
            db, reservation_id, SWITCH_ID, NEW, 3, "driver timeout", intended="ACTIVE"
        )
    return await record_route_active(db, reservation_id, SWITCH_ID, NEW)


def _driver(calls):
    def execute_fn(driver_path, action, context, **kwargs):
        named = kwargs.get("method_kwargs") or {}
        if action in ("connect_ports", "disconnect_ports"):
            calls.append((action, named["port_a"], named["port_b"]))
        elif action in ("add_to_vlan", "remove_from_vlan"):
            calls.append((action, named["port"], named["vlan_id"]))
        elif action in ("configure_route", "remove_route"):
            calls.append((action, named["destination"]))
        return SUCCESS

    return execute_fn


def removal(writer) -> list[tuple]:
    """What takes the writer's build off the switch."""
    layer = WRITERS[writer][0]
    if layer == "l1":
        return [("disconnect_ports", *PORTS)]
    if layer == "l2":
        return [("remove_from_vlan", PORTS[0], 9)]
    return [("remove_route", route["destination"]) for route in NEW]


class Stage:
    """One reservation, and the one it meets if the test names it, on a used ledger with the
    driver seams patched. Every row of any other reservation is as it was at the end."""

    def __init__(self, session_factory, reservation_id=None, meets=None):
        self.sessions = session_factory
        self.res, self.meets = reservation_id or uuid.uuid4(), meets
        self.calls: list[tuple] = []
        self.tasks: list[asyncio.Task] = []
        self.patches, reader = _patches(_driver(self.calls), self.res)
        self.reader = reader.replace(protected_ports=always(frozenset()))
        self.patches.append(
            patch("app.services.driver_loader.get_driver_metadata", new=AsyncMock(return_value={}))
        )

    async def __aenter__(self):
        self.foreign = await _seed_frozen_foreign(self.sessions)
        self.before = await _foreign_ledger_snapshot(self.sessions, self.res)
        for p in self.patches:
            p.start()
        return self

    def start(self, work) -> asyncio.Task:
        """Run `work` beside the test; a test that fails leaves nothing of it running."""
        self.tasks.append(asyncio.create_task(work))
        return self.tasks[-1]

    async def __aexit__(self, *exc):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        for p in reversed(self.patches):
            p.stop()
        await _cleanup(self.sessions, self.res)
        if self.meets is not None:
            await _cleanup(self.sessions, self.meets)
        after = await _foreign_ledger_snapshot(self.sessions, self.res)
        await _cleanup(self.sessions, self.foreign)
        if exc[0] is None:
            assert after == self.before

    async def freeze(self):
        async with self.sessions() as db:
            await freeze_reservation_wiring(db, self.res)

    async def teardown(self):
        await nats_consumer._teardown_from_ledgers(
            str(self.res), self.reader, _session_ctx(self.sessions)
        )

    async def end(self):
        """What the terminal event does to the wiring."""
        await self.freeze()
        await self.teardown()

    async def tick(self):
        return await run_wiring_retry_tick(_session_ctx(self.sessions), reader=self.reader)

    async def rows(self, layer):
        return [r[1:3] for r in await _reservation_rows(self.sessions, LEDGER[layer], self.res)]


# --- Two rows on one port ---

# layer, and on L2 the number of the build beside a release from VLAN 8
TWO_ROWS = {"l1": ("l1", 8), "l2, the same number": ("l2", 8), "l2, another number": ("l2", 9)}

SHARED, FAR, NEAR = "0/0/42", "0/0/44", "0/0/41"
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


async def _seed_two_rows(
    session_factory, layer, holder, leaver, build_first=True, number=8
) -> None:
    """The holder's failed build and the leaver's failed release, on a port they share. On L2
    the release is from VLAN 8, and the build is on VLAN `number`."""
    common = {"status": "FAILED", "attempts": HIDDEN_ATTEMPTS, "last_error": "driver timeout"}
    async with session_factory() as db:
        for res, intended, far, at in (
            (holder, "ACTIVE", FAR, T0 if build_first else T0 + timedelta(hours=1)),
            (leaver, "RELEASED", NEAR, T0 + timedelta(hours=1) if build_first else T0),
        ):
            row = {"reservation_id": res, "intended": intended, "created_at": at, **common}
            if layer == "l1":
                pair = sorted((SHARED, far))
                db.add(
                    L1ConnectionAssignment(
                        switch_device_id=SWITCH_ID, port_a=pair[0], port_b=pair[1], **row
                    )
                )
                continue
            allocation = VlanAssignment(
                reservation_id=res,
                fabric_id=uuid.uuid4(),
                vlan_id=number if res is holder else 8,
                switch_device_ids=[str(SWITCH_ID)],
            )
            db.add(allocation)
            await db.flush()
            db.add(
                L2PortAssignment(
                    vlan_assignment_id=allocation.id, switch_device_id=SWITCH_ID, port=SHARED, **row
                )
            )
        await db.commit()


def _batch_patches(*reservations):
    """The tick's due selects, real, narrowed to these reservations, and cabling's answer for
    the switch: one component, which each allocation that lists the switch reaches."""

    def _narrow(real):
        async def _scoped(db, limit, max_attempts, now=None):
            rows = await real(db, max(limit, SCOPED_SELECT_LIMIT), max_attempts, now)
            return [row for row in rows if row.reservation_id in reservations]

        return _scoped

    return [
        patch("app.services.wiring_retry_service.due_failed_rows", new=_narrow(due_failed_rows)),
        patch(
            "app.services.wiring_retry_service.due_failed_l2_rows", new=_narrow(due_failed_l2_rows)
        ),
        patch(
            "app.services.vlan_service.fetch_fabric_id", new=AsyncMock(return_value=uuid.uuid4())
        ),
    ]


def _batch_reader(reader, layer):
    async def _device(device_id):
        if str(device_id) != str(SWITCH_ID):
            return {
                "id": str(device_id),
                "name": "dut",
                "connection_type": "Server",
                "field_data": {},
            }
        found = await reader.get_device(str(SWITCH_ID))
        return {**found, "connection_type": f"Layer {layer[1]} Switch"}

    wires = _wires_for_pair(SHARED, FAR)[: 2 if layer == "l1" else 1]
    return reader.replace(devices=_device, fork_intents=always(wires))


async def one_tick_drives_a_build_and_a_release(sessions, layer, first, number=8) -> None:
    """One tick loads a failed build and a failed release that name one port, the `first` of
    them the older row. Behind the build the release meets a row that settles it (on L1 the
    newer row of the two, on L2 a membership in the release's own number), so it makes no
    call, is reported as superseded, and on L2 its allocation is released. Ahead of the build,
    or on L2 beside a build in another `number`, it is driven."""
    holder, leaver = uuid.uuid4(), uuid.uuid4()
    async with Stage(sessions, holder, meets=leaver) as stage:
        await _seed_two_rows(
            sessions, layer, holder, leaver, build_first=first == "build", number=number
        )
        stage.reader = _batch_reader(stage.reader, layer)
        narrowed = _batch_patches(holder, leaver)
        try:
            for p in narrowed:
                p.start()
            stats = await stage.tick()
        finally:
            for p in reversed(narrowed):
                p.stop()
        both = (holder, leaver)
        async with sessions() as db:
            rows = await db.scalars(
                select(LEDGER[layer]).where(LEDGER[layer].reservation_id.in_(both))
            )
            found = {row.reservation_id: (row.status, row.claimed_until) for row in rows}
            rows = await db.scalars(
                select(VlanAssignment).where(VlanAssignment.reservation_id.in_(both))
            )
            kept = {row.reservation_id: row.status for row in rows}
        build = ("connect_ports", SHARED, FAR) if layer == "l1" else ("add_to_vlan", SHARED, number)
        release = (
            ("disconnect_ports", NEAR, SHARED) if layer == "l1" else ("remove_from_vlan", SHARED, 8)
        )
        settles = first == "build" and number == 8
        assert stage.calls == (
            [build] if settles else [build, release] if first == "build" else [release, build]
        )
        assert found == {holder: ("ACTIVE", None), leaver: ("RELEASED", None)}
        outcomes = [stats[name] for name in ("reconnected", "superseded", "released")]
        assert outcomes == ([1, 1, 0] if settles else [1, 0, 1])
        assert kept == ({} if layer == "l1" else {holder: "ACTIVE", leaver: "RELEASED"})


async def a_build_is_recorded_during_the_login(
    sessions, layer, recorded, channel, moved=False, number=8
) -> None:
    """A pass loads a failed release and logs in to the switch. During the login a build of
    another reservation is recorded on the port, or none is. With it the release is settled
    with no call, on L2 when the build is in the release's own number; otherwise the release
    is driven, once. An L2 row `moved` onto another allocation during the login is not the row
    the pass planned: its planned removal is driven, and the row keeps the allocation it names
    now. The admin re-drive takes a row with a pinned reason on an ended reservation."""
    leaver, holder = uuid.uuid4(), uuid.uuid4()
    async with Stage(sessions, leaver, meets=holder) as stage:
        await _seed_two_rows(sessions, layer, holder, leaver, number=number)
        if channel == "redrive":
            async with sessions() as db:
                row = await db.scalar(
                    select(LEDGER[layer]).where(LEDGER[layer].reservation_id == leaver)
                )
                row.last_error = nats_consumer.wiring_template_missing_reason(layer, str(SWITCH_ID))
                await db.commit()
            await stage.freeze()
        real = nats_consumer._run_driver_with_retry
        logins: list[str] = []

        async def _drive(driver_path, action, *args, **kwargs):
            if action == "login":
                logins.append(action)
                if recorded:
                    await _record_the_build()
                if moved:
                    async with sessions() as db:
                        row = await db.scalar(
                            select(L2PortAssignment).where(
                                L2PortAssignment.reservation_id == leaver
                            )
                        )
                        row.vlan_assignment_id = uuid.uuid4()
                        await db.commit()
            return await real(driver_path, action, *args, **kwargs)

        async def _record_the_build():
            async with sessions() as db:
                if layer == "l1":
                    await record_l1_connect(db, holder, SWITCH_ID, SHARED, FAR)
                    return
                allocation = await db.scalar(
                    select(VlanAssignment.id).where(VlanAssignment.reservation_id == holder)
                )
                await record_l2_membership_active(db, holder, allocation, SWITCH_ID, SHARED)

        with patch("app.services.nats_consumer._run_driver_with_retry", new=_drive):
            if channel == "tick":
                stats = await stage.tick()
                outcomes = [name for name in ("superseded", "released") if stats[name]]
            else:
                retry = redrive_pinned_releases if channel == "redrive" else reattempt_reservation
                done = await retry(leaver, _session_ctx(sessions), reader=stage.reader)
                outcomes = [result["outcome"] for result in done["results"]]
        assert logins == ["login"]
        if moved:
            assert outcomes == ["still_failed"]
            assert stage.calls == [("remove_from_vlan", SHARED, 8)]
            assert await stage.rows(layer) == [("FAILED", "RELEASED")]
            return
        settles = recorded and number == 8
        assert outcomes == (["superseded"] if settles else ["released"])
        assert [call[0] for call in stage.calls] == ([] if settles else [_RELEASE_ACTION[layer]])
        assert await stage.rows(layer) == [("RELEASED", "RELEASED")]
