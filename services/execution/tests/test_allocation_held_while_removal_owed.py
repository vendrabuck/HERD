"""A VLAN number stays assigned while a membership row still owes a removal from it
(WIRE-VLAN-2, WIRE-VLAN-4).

Two sides, so the rule holds for new state and for state an earlier release left:

- Release side. Both checks release an allocation through one compare-and-swap whose
  WHERE carries `vlan_service.held_by_an_owed_removal`: an allocation is not released
  while a row that is FAILED and intended RELEASED names it. A pending join (FAILED
  intended ACTIVE) does not hold it at the per-pass check, and an allocation with no
  such row is released as before.
- Pick side. `find_or_assign_allocation` counts as in use the number of an allocation,
  RELEASED or not, that a row of ANOTHER reservation still owes a removal on, when the
  allocation or the row's own switch is in reach, so that number is not assigned while
  the row owes; the reservation's own owed rows do not block its own re-allocation.

What frees a held number, each pinned below: the retry's removal succeeding (tick and
manual), a supersession settle, the admin re-drive, and the reservation's end (the
teardown, then the frozen reservation's tick). What does not: a row at the attempts cap
(until a manual retry) and a row with a pinned reason (it stays counted by the
frozen-wiring warning).
"""

import uuid
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from app.config import settings
from app.database import Base
from app.models.l2_port_assignment import L2PortAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.models.vlan_assignment import VlanAssignment
from app.services import vlan_service
from app.services.l2_membership_service import (
    FROZEN_JOIN_PENDING_REMOVAL,
    JOIN_UNDO_PENDING_REMOVAL,
    TEARDOWN_PENDING_VLAN_REMOVAL,
)
from app.services.nats_consumer import (
    WIRING_PACKAGE_UNLOADABLE_PREFIX,
    WIRING_STALE_BUILD_REASON,
    WIRING_UNRESOLVABLE_REASON,
)
from app.services.vlan_service import (
    VLAN_MAX,
    VLAN_MIN,
    FabricResolver,
    _derive_vlan_id,
    find_or_assign_allocation,
)
from app.services.wiring.upstream import PermanentEventError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._driver_audit import no_retry_backoff
from tests._upstream_stub import StubUpstreamReader, always

test_engine = create_async_engine(
    "sqlite+aiosqlite:///:memory:",
    echo=False,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestSessionLocal = async_sessionmaker(test_engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def setup_db():
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


def _db_session_factory():
    class _Ctx:
        async def __aenter__(self):
            self._session = TestSessionLocal()
            return self._session

        async def __aexit__(self, *args):
            await self._session.close()

    return lambda: _Ctx()


SW = str(uuid.uuid4())
FAR_SW = str(uuid.uuid4())
DUT = str(uuid.uuid4())
DRIVER_ID = str(uuid.uuid4())
RES_ID = str(uuid.uuid4())
OTHER_RES = str(uuid.uuid4())
FABRIC = uuid.uuid5(uuid.NAMESPACE_DNS, "held-fabric")
FAR_FABRIC = uuid.uuid5(uuid.NAMESPACE_DNS, "held-far-fabric")
PORT = "0/0/1"
PORT_2 = "0/0/2"

OWN_VLAN = _derive_vlan_id(RES_ID)
OTHER_VLAN = OWN_VLAN + 1 if OWN_VLAN < VLAN_MAX else OWN_VLAN - 1

SWITCH_DATA = {
    "id": SW,
    "name": "L2",
    "template_id": "tmpl-1",
    "driver_id": DRIVER_ID,
    "driver_sha256": "sha",
    "driver_filename": "driver.zip",
    "connection_type": "Layer 2 Switch",
    "field_data": {"ip": "10.0.0.1"},
}
TEMPLATE_DATA = {"id": "tmpl-1", "name": "L2 Template", "sections": []}
SUCCESS = {"success": True, "output": {"result": True}, "error": None, "duration_ms": 5}
FAILURE = {"success": False, "output": None, "error": "boom", "duration_ms": 1}
WIRE = {
    "device_a_id": DUT,
    "port_a": "eth0",
    "device_b_id": SW,
    "port_b": PORT,
    "layer": "L1",
    "physical_connection_id": None,
    "edge_key": None,
}

# The reasons a row owing a removal carries (`_owes_removal` takes every one of them).
OWED_REASONS = {
    "plain_leave": "remove_from_vlan failed: boom",
    "stale_build": WIRING_STALE_BUILD_REASON,
    "teardown": TEARDOWN_PENDING_VLAN_REMOVAL,
    "frozen_join": FROZEN_JOIN_PENDING_REMOVAL,
    "owed_undo": JOIN_UNDO_PENDING_REMOVAL,
}
CAP = settings.wiring_retry_max_attempts
SWITCH_GONE = f"{WIRING_UNRESOLVABLE_REASON}: L2 switch {SW} not found"


def _recorder(fail=lambda action, vlan: False):
    calls = []

    def execute_fn(driver_path, action, context, **kwargs):
        mk = kwargs.get("method_kwargs") or {}
        calls.append((action, mk.get("port"), mk.get("vlan_id")))
        return FAILURE if fail(action, mk.get("vlan_id")) else SUCCESS

    return execute_fn, calls


def _ops(calls, actions=("add_to_vlan", "remove_from_vlan", "delete_vlan")):
    """The driver calls of `actions`, an in-line retry's repeats collapsed into one."""
    out = []
    for c in calls:
        if c[0] in actions and (not out or out[-1] != c):
            out.append(c)
    return out


def _deletes(calls):
    return [vlan for action, _port, vlan in _ops(calls, ("delete_vlan",))]


def _patches(execute_fn, fork_wires=None):
    async def _device(device_id, client=None):
        if str(device_id) == SW:
            return SWITCH_DATA
        return {"id": str(device_id), "name": "dut", "connection_type": "Server", "field_data": {}}

    stack = ExitStack()
    stack.enter_context(
        patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/d"))
    )
    stack.enter_context(
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute_fn)
    )
    stack.enter_context(
        patch("app.services.vlan_service.fetch_fabric_id", new=AsyncMock(return_value=FABRIC))
    )
    stack.enter_context(no_retry_backoff())
    stack.reader = StubUpstreamReader(
        devices=_device,
        templates=always(TEMPLATE_DATA),
        fork_intents=always([WIRE] if fork_wires is None else fork_wires),
    )
    return stack


async def _alloc(vlan_id, *, status="ACTIVE", reservation_id=RES_ID, fabric=FABRIC, sw=SW):
    """An allocation anchored at switch `sw`, or at none when `sw` is None."""
    anchors = [] if sw is None else [sw]
    async with TestSessionLocal() as s:
        va = VlanAssignment(
            reservation_id=uuid.UUID(reservation_id),
            fabric_id=fabric,
            vlan_id=vlan_id,
            switch_device_ids=anchors,
            defined_switch_ids=anchors,
            created_switch_ids=anchors,
            status=status,
        )
        s.add(va)
        await s.commit()
        return va.id


async def _row(
    va_id,
    *,
    status="FAILED",
    intended="RELEASED",
    attempts=1,
    err=None,
    res=RES_ID,
    port=PORT,
    sw=SW,
):
    async with TestSessionLocal() as s:
        row = L2PortAssignment(
            reservation_id=uuid.UUID(res),
            vlan_assignment_id=va_id,
            switch_device_id=uuid.UUID(sw),
            port=port,
            status=status,
            intended=intended,
            attempts=attempts,
            last_error=err,
        )
        s.add(row)
        await s.commit()
        return row.id


async def _state(frozen, *, frozen_at=None, res=RES_ID):
    async with TestSessionLocal() as s:
        s.add(
            ReservationWiringState(
                reservation_id=uuid.UUID(res), frozen=frozen, frozen_at=frozen_at
            )
        )
        await s.commit()


async def _alloc_status(va_id):
    async with TestSessionLocal() as s:
        return (await s.get(VlanAssignment, va_id)).status


async def _get(row_id):
    async with TestSessionLocal() as s:
        return await s.get(L2PortAssignment, row_id)


async def _foreign():
    """Another reservation's rows on another switch, in another fabric: an ACTIVE
    allocation with an ACTIVE member, and a row owing a removal on a second allocation,
    at the attempts cap so the tick leaves it to a manual retry of its own reservation.
    Every test asserts them untouched."""
    held = await _alloc(3000, reservation_id=OTHER_RES, fabric=FAR_FABRIC, sw=FAR_SW)
    member = await _alloc(3001, reservation_id=OTHER_RES, fabric=FAR_FABRIC, sw=FAR_SW)
    async with TestSessionLocal() as s:
        for va_id, status, intended in ((held, "FAILED", "RELEASED"), (member, "ACTIVE", "ACTIVE")):
            s.add(
                L2PortAssignment(
                    reservation_id=uuid.UUID(OTHER_RES),
                    vlan_assignment_id=va_id,
                    switch_device_id=uuid.UUID(FAR_SW),
                    port="9/9/9",
                    status=status,
                    intended=intended,
                    attempts=CAP,
                )
            )
        await s.commit()
    return held, member


async def _foreign_unchanged(held, member):
    assert (await _alloc_status(held), await _alloc_status(member)) == ("ACTIVE", "ACTIVE")
    async with TestSessionLocal() as s:
        rows = (
            (
                await s.execute(
                    select(L2PortAssignment).where(
                        L2PortAssignment.reservation_id == uuid.UUID(OTHER_RES)
                    )
                )
            )
            .scalars()
            .all()
        )
    assert sorted((r.status, r.intended, r.attempts) for r in rows) == [
        ("ACTIVE", "ACTIVE", CAP),
        ("FAILED", "RELEASED", CAP),
    ]


# --- the release side: the per-pass check and the guarded release ---


@pytest.mark.parametrize("reason", list(OWED_REASONS))
async def test_the_per_pass_check_keeps_an_allocation_while_a_row_owes_a_removal(reason, caplog):
    """The per-pass check (`_release_orphaned_allocations` with no reservation_wide)
    keeps an allocation with no ACTIVE member while a row owing a removal names it,
    whatever the row's reason: no release, no delete_vlan, one INFO line with the
    action `vlan_release_held_for_owed_removal` and no lost-race line."""
    from app.services.nats_consumer import _release_orphaned_allocations

    foreign = await _foreign()
    n1 = await _alloc(OWN_VLAN)
    rid = await _row(n1, err=OWED_REASONS[reason])
    execute_fn, calls = _recorder()
    with _patches(execute_fn) as up, caplog.at_level("INFO"):
        await _release_orphaned_allocations({n1}, _db_session_factory(), up.reader)
    assert await _alloc_status(n1) == "ACTIVE"
    assert _deletes(calls) == []
    assert (await _get(rid)).status == "FAILED"
    actions = [getattr(r, "action", None) for r in caplog.records]
    assert actions.count("vlan_release_held_for_owed_removal") == 1
    assert "vlan_release_lost_race" not in actions
    await _foreign_unchanged(*foreign)


@pytest.mark.parametrize(
    ("status", "intended"),
    [(None, None), ("RELEASED", "RELEASED"), ("FAILED", "ACTIVE")],
    ids=["no_row", "settled_row", "pending_join"],
)
async def test_the_per_pass_check_still_releases_an_allocation_nothing_owes_a_removal_on(
    status, intended
):
    """An orphan with no row, with a settled row, or with a pending join (FAILED
    intended ACTIVE) naming it is released and its VLAN deleted, as before."""
    from app.services.nats_consumer import _release_orphaned_allocations

    foreign = await _foreign()
    n1 = await _alloc(OWN_VLAN)
    if status is not None:
        await _row(n1, status=status, intended=intended)
    execute_fn, calls = _recorder()
    with _patches(execute_fn) as up:
        await _release_orphaned_allocations({n1}, _db_session_factory(), up.reader)
    assert await _alloc_status(n1) == "RELEASED"
    assert _deletes(calls) == [OWN_VLAN]
    await _foreign_unchanged(*foreign)


@pytest.mark.parametrize("reservation_wide", [False, True])
async def test_the_guarded_release_itself_refuses_while_a_row_owes_a_removal(reservation_wide):
    """The compare-and-swap's own WHERE carries the owed-removal guard for both checks,
    so a caller that skipped every earlier read still releases nothing."""
    n1 = await _alloc(OWN_VLAN)
    rid = await _row(n1)
    async with TestSessionLocal() as s:
        assert (
            await vlan_service.release_allocation_if_orphaned(
                s, n1, reservation_wide=reservation_wide
            )
            is False
        )
    assert await _alloc_status(n1) == "ACTIVE"
    async with TestSessionLocal() as s:
        (await s.get(L2PortAssignment, rid)).status = "RELEASED"
        await s.commit()
    async with TestSessionLocal() as s:
        assert (
            await vlan_service.release_allocation_if_orphaned(
                s, n1, reservation_wide=reservation_wide
            )
            is True
        )


async def test_a_failed_leave_keeps_its_allocation_through_the_apply_s_tail(caplog):
    """A save drops both ports of the reservation; port 1's removal fails and port 2's
    succeeds. The apply's tail and the reconcile's reservation-wide check both keep N1:
    no delete_vlan, N1 ACTIVE, port 1's row FAILED intended RELEASED on it."""
    from app.services.nats_consumer import _reconcile_l2_memberships

    foreign = await _foreign()
    n1 = await _alloc(OWN_VLAN)
    p1 = await _row(n1, status="ACTIVE", intended="ACTIVE", attempts=0)
    p2 = await _row(n1, status="ACTIVE", intended="ACTIVE", attempts=0, port=PORT_2)
    removes: list[str] = []

    def fail(action, vlan):
        if action != "remove_from_vlan":
            return False
        removes.append(action)
        return len(removes) <= 3  # the first removal's three in-line attempts fail

    execute_fn, calls = _recorder(fail)
    with _patches(execute_fn, fork_wires=[]) as up, caplog.at_level("INFO"):
        await _reconcile_l2_memberships(RES_ID, [], up.reader.fresh(), _db_session_factory())
    rows = {r: await _get(r) for r in (p1, p2)}
    owed = [r for r in rows.values() if r.status == "FAILED"]
    assert len(owed) == 1 and (owed[0].intended, owed[0].vlan_assignment_id) == ("RELEASED", n1)
    assert sorted(r.status for r in rows.values()) == ["FAILED", "RELEASED"]
    assert await _alloc_status(n1) == "ACTIVE"
    assert _deletes(calls) == []
    assert any(
        getattr(r, "action", None) == "vlan_release_held_for_owed_removal" for r in caplog.records
    )
    await _foreign_unchanged(*foreign)


async def test_a_failed_teardown_removal_keeps_its_allocation_and_the_tick_then_frees_it():
    """The reservation ends and the teardown's removal of the port fails: the row owes
    the removal and N1 stays ACTIVE (the teardown's per-pass check and its
    reservation-wide check). The frozen reservation's tick, the switch healthy again,
    removes the port, releases the row, and the apply's tail releases N1 and deletes
    its VLAN."""
    from app.services.nats_consumer import _teardown_from_ledgers
    from app.services.wiring_retry_service import run_wiring_retry_tick

    foreign = await _foreign()
    n1 = await _alloc(OWN_VLAN)
    rid = await _row(n1, status="ACTIVE", intended="ACTIVE", attempts=0)
    await _state(frozen=True)
    execute_fn, calls = _recorder(lambda action, vlan: action == "remove_from_vlan")
    with _patches(execute_fn) as up:
        await _teardown_from_ledgers(RES_ID, up.reader.fresh(), _db_session_factory())
    row = await _get(rid)
    assert (row.status, row.intended, row.vlan_assignment_id) == ("FAILED", "RELEASED", n1)
    assert await _alloc_status(n1) == "ACTIVE"
    assert _deletes(calls) == []

    execute_fn, calls = _recorder()
    with _patches(execute_fn) as up:
        await run_wiring_retry_tick(_db_session_factory(), reader=up.reader)
    assert _ops(calls) == [("remove_from_vlan", PORT, OWN_VLAN), ("delete_vlan", None, OWN_VLAN)]
    assert (await _get(rid)).status == "RELEASED"
    assert await _alloc_status(n1) == "RELEASED"
    await _foreign_unchanged(*foreign)


# --- what frees a held number ---


@pytest.mark.parametrize("frozen", [False, True])
@pytest.mark.parametrize("channel", ["tick", "manual"])
async def test_the_retry_s_successful_removal_frees_the_number(channel, frozen):
    """The retry removes the port from N1's number and releases the row; the apply's
    tail then releases N1 and deletes its VLAN, on a live or an ended reservation."""
    from app.services.wiring_retry_service import reattempt_reservation, run_wiring_retry_tick

    foreign = await _foreign()
    n1 = await _alloc(OWN_VLAN)
    rid = await _row(n1, err=OWED_REASONS["plain_leave"])
    await _state(frozen=frozen)
    execute_fn, calls = _recorder()
    with _patches(execute_fn, fork_wires=[]) as up:
        if channel == "tick":
            await run_wiring_retry_tick(_db_session_factory(), reader=up.reader)
        else:
            await reattempt_reservation(RES_ID, _db_session_factory(), reader=up.reader)
    assert _ops(calls) == [("remove_from_vlan", PORT, OWN_VLAN), ("delete_vlan", None, OWN_VLAN)]
    assert (await _get(rid)).status == "RELEASED"
    assert await _alloc_status(n1) == "RELEASED"
    await _foreign_unchanged(*foreign)


async def test_a_failed_retry_keeps_the_number_held():
    """The retry's removal fails again: the row still owes it and N1 stays ACTIVE."""
    from app.services.wiring_retry_service import run_wiring_retry_tick

    n1 = await _alloc(OWN_VLAN)
    rid = await _row(n1, err=OWED_REASONS["plain_leave"])
    execute_fn, calls = _recorder(lambda action, vlan: action == "remove_from_vlan")
    with _patches(execute_fn, fork_wires=[]) as up:
        await run_wiring_retry_tick(_db_session_factory(), reader=up.reader)
    row = await _get(rid)
    assert (row.status, row.intended, row.vlan_assignment_id) == ("FAILED", "RELEASED", n1)
    assert row.attempts > 1
    assert await _alloc_status(n1) == "ACTIVE"
    assert _deletes(calls) == []


async def test_a_supersession_settle_frees_the_number():
    """Another reservation holds the port ACTIVE in another number: the retry settles
    the row with no driver call (WIRE-LEDGER-16) and releases N1, the superseded rows'
    allocation release."""
    from app.services.wiring_retry_service import run_wiring_retry_tick

    n1 = await _alloc(OWN_VLAN)
    rid = await _row(n1, err=OWED_REASONS["plain_leave"])
    holder_alloc = await _alloc(OTHER_VLAN, reservation_id=OTHER_RES)
    holder = await _row(holder_alloc, status="ACTIVE", intended="ACTIVE", res=OTHER_RES)
    execute_fn, calls = _recorder()
    with _patches(execute_fn, fork_wires=[]) as up:
        await run_wiring_retry_tick(_db_session_factory(), reader=up.reader)
    assert _ops(calls, ("add_to_vlan", "remove_from_vlan")) == []
    assert (await _get(rid)).status == "RELEASED"
    assert await _alloc_status(n1) == "RELEASED"
    assert ((await _get(holder)).status, await _alloc_status(holder_alloc)) == ("ACTIVE", "ACTIVE")


async def test_the_admin_redrive_frees_a_number_held_by_a_pinned_package_failure():
    """A removal pinned by a broken driver package on an ended reservation: the tick
    does not drive it, so N1 stays ACTIVE; the admin re-drive removes the port and the
    apply's tail releases N1."""
    from app.services.wiring_retry_service import redrive_pinned_releases, run_wiring_retry_tick

    n1 = await _alloc(OWN_VLAN)
    rid = await _row(n1, err=f"{WIRING_PACKAGE_UNLOADABLE_PREFIX}DriverPackageError")
    await _state(frozen=True)
    execute_fn, calls = _recorder()
    with _patches(execute_fn) as up:
        await run_wiring_retry_tick(_db_session_factory(), reader=up.reader)
    assert _ops(calls) == [] and await _alloc_status(n1) == "ACTIVE"
    with _patches(execute_fn) as up:
        await redrive_pinned_releases(RES_ID, _db_session_factory(), reader=up.reader)
    assert _ops(calls) == [("remove_from_vlan", PORT, OWN_VLAN), ("delete_vlan", None, OWN_VLAN)]
    assert (await _get(rid)).status == "RELEASED"
    assert await _alloc_status(n1) == "RELEASED"


async def test_the_manual_retry_route_frees_a_held_number(monkeypatch):
    """Functional, through POST /internal/reservations/{id}/wiring/retry (WIRE-RETRY-1):
    the row is reported released and its allocation is released with it."""
    import functools

    from app.main import app
    from app.routers import executions as ex_router
    from app.services.wiring_retry_service import reattempt_reservation
    from httpx import ASGITransport, AsyncClient

    n1 = await _alloc(OWN_VLAN)
    rid = await _row(n1, err=OWED_REASONS["plain_leave"])
    execute_fn, calls = _recorder()
    with _patches(execute_fn, fork_wires=[]) as up:
        monkeypatch.setattr(ex_router, "make_session_ctx_factory", _db_session_factory)
        monkeypatch.setattr(
            ex_router,
            "reattempt_reservation",
            functools.partial(reattempt_reservation, reader=up.reader),
        )
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            resp = await c.post(
                f"/internal/reservations/{RES_ID}/wiring/retry",
                headers={"X-Internal-Token": "test-token"},
            )
    assert resp.status_code == 200
    (outcome,) = resp.json()["results"]
    assert (outcome["id"], outcome["outcome"]) == (str(rid), "released")
    assert await _alloc_status(n1) == "RELEASED"


# --- what does not free it ---


async def test_a_row_at_the_attempts_cap_holds_the_number_until_a_manual_retry():
    """The tick does not select a row at the attempts cap (WIRE-RETRY-13), so N1 stays
    ACTIVE through any number of ticks; a manual retry drives it and frees N1."""
    from app.services.wiring_retry_service import reattempt_reservation, run_wiring_retry_tick

    n1 = await _alloc(OWN_VLAN)
    rid = await _row(
        n1, attempts=settings.wiring_retry_max_attempts, err=OWED_REASONS["plain_leave"]
    )
    execute_fn, calls = _recorder()
    with _patches(execute_fn, fork_wires=[]) as up:
        for _ in range(2):
            await run_wiring_retry_tick(_db_session_factory(), reader=up.reader)
    assert _ops(calls) == [] and await _alloc_status(n1) == "ACTIVE"
    with _patches(execute_fn, fork_wires=[]) as up:
        await reattempt_reservation(RES_ID, _db_session_factory(), reader=up.reader)
    assert (await _get(rid)).status == "RELEASED"
    assert await _alloc_status(n1) == "RELEASED"


async def test_a_row_whose_switch_is_gone_holds_the_number_and_the_warning_counts_it():
    """A pinned reason (the switch no longer exists, #2177): no channel drives the row,
    so N1 stays ACTIVE on the ended reservation, and the frozen-wiring warning counts
    the row and the allocation (`wiring_frozen_unsettled`)."""
    from app.services.frozen_wiring import find_frozen_unsettled
    from app.services.wiring_retry_service import reattempt_reservation, run_wiring_retry_tick

    n1 = await _alloc(OWN_VLAN)
    await _row(n1, attempts=0, err=SWITCH_GONE)
    now = datetime.now(timezone.utc)
    await _state(frozen=True, frozen_at=now - timedelta(hours=2))
    execute_fn, calls = _recorder()
    with _patches(execute_fn) as up:
        await run_wiring_retry_tick(_db_session_factory(), reader=up.reader)
        await reattempt_reservation(RES_ID, _db_session_factory(), reader=up.reader)
    assert _ops(calls) == [] and await _alloc_status(n1) == "ACTIVE"
    async with TestSessionLocal() as s:
        found = await find_frozen_unsettled(s, now)
    assert found.reservation_ids == [RES_ID]
    assert (found.rows["l2"], found.rows["l2_allocation"]) == (1, 1)


# --- the pick side ---


def _resolver(extra: dict[str, uuid.UUID] | None = None) -> FabricResolver:
    answers = {SW: FABRIC, FAR_SW: FAR_FABRIC}
    answers.update(extra or {})

    async def fetch(switch_id: str) -> uuid.UUID:
        return answers[switch_id]

    return FabricResolver(fetch=fetch)


def _reservation_preferring(vlan_id=None, avoid=()) -> str:
    """A reservation id whose preferred number is `vlan_id`, or is none of `avoid`."""
    while True:
        rid = str(uuid.uuid4())
        preferred = _derive_vlan_id(rid)
        if (vlan_id is None and preferred not in avoid) or preferred == vlan_id:
            return rid


async def _released_owing(vlan_id, *, owner=OTHER_RES, fabric=FABRIC, sw=SW, row_sw=None, **row):
    """`owner`'s RELEASED allocation with a row on it (owing a removal unless `row` says
    otherwise), on the allocation's switch unless `row_sw` names another."""
    va = await _alloc(vlan_id, status="RELEASED", reservation_id=owner, fabric=fabric, sw=sw)
    await _row(va, res=owner, sw=row_sw or sw, **row)
    return va


async def _pick(rid, resolver=None):
    async with TestSessionLocal() as s:
        return await find_or_assign_allocation(s, rid, FABRIC, [SW], resolver or _resolver())


@pytest.mark.parametrize("reason", list(OWED_REASONS))
async def test_a_number_another_reservation_owes_a_removal_on_is_not_the_preferred_pick(reason):
    """Reservation A's allocation of number X was RELEASED while A's row still owes the
    removal of its port from X. Reservation B, whose preferred number is X, gets
    another number in that component."""
    x = 1234
    await _released_owing(x, err=OWED_REASONS[reason])
    b = _reservation_preferring(x)
    _va, vlan = await _pick(b)
    assert vlan != x


async def test_a_held_number_is_not_the_lowest_free_pick_either():
    """B's preferred number is taken by an ACTIVE allocation; the lowest number is held
    by an owed removal on a RELEASED allocation, so B gets the next one."""
    b = _reservation_preferring(avoid=(VLAN_MIN, VLAN_MIN + 1))
    await _alloc(_derive_vlan_id(b), reservation_id=str(uuid.uuid4()))
    await _released_owing(VLAN_MIN)
    _va, vlan = await _pick(b)
    assert vlan == VLAN_MIN + 1


@pytest.mark.parametrize(
    ("status", "intended"),
    [("RELEASED", "RELEASED"), ("FAILED", "ACTIVE")],
    ids=["settled", "pending_join"],
)
async def test_a_settled_row_or_a_pending_join_on_a_released_allocation_holds_nothing(
    status, intended
):
    """Only a row that owes a removal holds a RELEASED allocation's number: once the
    removal is settled, or for a pending join, B may take the number."""
    x = 1234
    await _released_owing(x, status=status, intended=intended)
    b = _reservation_preferring(x)
    _va, vlan = await _pick(b)
    assert vlan == x


async def test_the_reservation_s_own_owed_row_does_not_block_its_own_number():
    """A row of B's own owing a removal on B's RELEASED allocation of its preferred
    number: B's re-allocation takes that number again (a new ACTIVE allocation)."""
    b = _reservation_preferring(avoid=())
    preferred = _derive_vlan_id(b)
    old = await _released_owing(preferred, owner=b)
    va, vlan = await _pick(b)
    assert (vlan, va != old) == (preferred, True)


async def test_a_held_number_out_of_reach_does_not_block():
    """The RELEASED allocation and its owed row sit in another component: B may take
    the number in its own."""
    x = 1234
    await _released_owing(x, fabric=FAR_FABRIC, sw=FAR_SW)
    b = _reservation_preferring(x)
    _va, vlan = await _pick(b)
    assert vlan == x


async def test_reach_of_a_held_number_is_judged_on_the_current_graph():
    """The held allocation's stored fabric id is stale (a cable change re-keyed the
    component) but its anchor switch is in B's component now: the number is held,
    the same reachability test as for an ACTIVE allocation (allocation_reaches)."""
    x = 1234
    moved = str(uuid.uuid4())
    await _released_owing(x, fabric=FAR_FABRIC, sw=moved, row_sw=FAR_SW)
    b = _reservation_preferring(x)
    _va, vlan = await _pick(b, _resolver({moved: FABRIC}))
    assert vlan != x


@pytest.mark.parametrize("status", ["RELEASED", "ACTIVE"])
async def test_a_number_owed_on_a_switch_the_allocation_no_longer_lists_is_held(status):
    """The allocation's stored fabric id is stale and no anchor names the owing row's
    switch any more (a scope refresh and a release's trim emptied both lists), but that
    switch is in B's component now: the number is still owed there, so B gets another."""
    x = 1234
    va = await _alloc(x, status=status, reservation_id=OTHER_RES, fabric=FAR_FABRIC, sw=None)
    await _row(va, res=OTHER_RES)
    b = _reservation_preferring(x)
    _va, vlan = await _pick(b)
    assert vlan != x


async def _fill_pool_except(free: set[int]):
    """ACTIVE allocations of other reservations on every number of the pool but `free`."""
    owner = uuid.uuid4()
    async with TestSessionLocal() as s:
        s.add_all(
            VlanAssignment(
                reservation_id=owner,
                fabric_id=FABRIC,
                vlan_id=n,
                switch_device_ids=[SW],
                defined_switch_ids=[],
                created_switch_ids=[],
                status="ACTIVE",
            )
            for n in range(VLAN_MIN, VLAN_MAX + 1)
            if n not in free
        )
        await s.commit()


async def test_a_nearly_full_pool_still_assigns_its_last_free_number():
    """One number of the pool is free; a held number that is also in use elsewhere is
    counted once and takes no second slot, so B gets the free number."""
    last = 4000
    await _fill_pool_except({last})
    await _released_owing(1234)
    b = _reservation_preferring(avoid=(last,))
    _va, vlan = await _pick(b)
    assert vlan == last


async def test_a_pool_whose_last_free_number_is_held_refuses_with_a_permanent_error():
    """The only number not ACTIVE in reach is held by an owed removal: allocation
    raises PermanentEventError (WIRE-VLAN-3) and inserts nothing."""
    last = 4000
    await _fill_pool_except({last})
    await _released_owing(last)
    b = _reservation_preferring(avoid=(last,))
    with pytest.raises(PermanentEventError, match="No free VLAN IDs"):
        await _pick(b)
    async with TestSessionLocal() as s:
        mine = (
            await s.execute(
                select(VlanAssignment).where(VlanAssignment.reservation_id == uuid.UUID(b))
            )
        ).all()
    assert mine == []


async def test_a_held_number_is_free_again_once_its_row_is_settled():
    """B is kept off X while A's row owes; once that row is RELEASED, a later
    reservation preferring X gets it."""
    x = 1234
    va = await _released_owing(x)
    b = _reservation_preferring(x)
    assert (await _pick(b))[1] != x
    async with TestSessionLocal() as s:
        row = (
            await s.execute(
                select(L2PortAssignment).where(L2PortAssignment.vlan_assignment_id == va)
            )
        ).scalar_one()
        row.status = "RELEASED"
        await s.commit()
    c = _reservation_preferring(x)
    assert (await _pick(c))[1] == x
