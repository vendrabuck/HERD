"""A frozen reservation's wiring settles on every layer (issue #1501, pieces 1 and 2).

Once a reservation ends, its wiring is frozen and torn down, and the retry tick drives
only release-direction rows. A row FAILED with intended ACTIVE is then driven by no
pass. Two changes close the two ways such a row was left behind on L1 and L2, and the
late-write way on L3:

  - the terminal teardown parks every FAILED intended-ACTIVE L1 and L2 row (the L3 pin
    park of #1001) intended RELEASED and removes it with the ACTIVE rows; on L2 a nil
    or dangling allocation is released with no driver call; pinned-reason rows, rows
    under another pass's live claim, and rows twinned by an ACTIVE row of the same key
    are left as they are;
  - a key-based BUILD failure written on a frozen reservation (the reconcile's, from a
    pass that passed its frozen gate before the freeze) records intended RELEASED and
    attempts 0 in its own UPDATE or INSERT, the state the teardown's park leaves (on L3
    with the park's reason too), so the next tick removes whatever the build may have
    left.

The invariant these tests enumerate: after the freeze, the teardown, and a tick, every
row of the reservation is RELEASED unless its reason is pinned (non-retryable by
decision, WIRE-RETRY-4) or a retry pass held it at the teardown (then it is left as
before #1501); nothing is configured under a RELEASED row that a pass planned; and
other reservations' rows are untouched. In-memory SQLite; the Postgres staging of the
late write and of the in-statement frozen read is in
tests/test_wiring_retry_claim_race_live_pg.py.
"""

import uuid
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.l2_port_assignment import L2PortAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.models.route_assignment import RouteAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services.l1_assignment_service import TEARDOWN_PENDING_DISCONNECT
from app.services.l2_membership_service import TEARDOWN_PENDING_VLAN_REMOVAL
from app.services.nats_consumer import (
    WIRING_UNRESOLVABLE_REASON,
    _teardown_from_ledgers,
    handle_reservation_event,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._ledger_live_key_index import drop_live_key_indexes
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


RES = uuid.uuid4()
# Another reservation, frozen, with rows of its own: a frozen read that is not scoped
# to the row's own reservation, or a teardown that is not, shows up against it.
FOREIGN = uuid.uuid4()
SWITCH = {"l1": uuid.uuid4(), "l2": uuid.uuid4(), "l3": uuid.uuid4()}
CONNECTION_TYPE = {"l1": "Layer 1 Switch", "l2": "Layer 2 Switch", "l3": "Layer 3 Switch"}
MODEL = {"l1": L1ConnectionAssignment, "l2": L2PortAssignment, "l3": RouteAssignment}
PORT_A, PORT_B = "0/0/1", "0/0/2"
L2_PORT = "0/0/9"
VLAN = 100
ROUTE = {"destination": "10.9.0.0/24", "next_hop": "10.9.0.1"}
NIL = uuid.UUID(int=0)
SUCCESS = {"success": True, "output": {}, "error": None, "duration_ms": 1}
FAILURE = {"success": False, "output": None, "error": "boom", "duration_ms": 1}
TEMPLATE = {"id": "t", "name": "t", "sections": []}
DRIVER_ID = str(uuid.uuid4())
RELEASE_ACTION = {"l1": "disconnect_ports", "l2": "remove_from_vlan", "l3": "remove_route"}
BUILD_ACTION = {"l1": "connect_ports", "l2": "add_to_vlan", "l3": "configure_route"}
TEARDOWN_REASON = {"l1": TEARDOWN_PENDING_DISCONNECT, "l2": TEARDOWN_PENDING_VLAN_REMOVAL}


async def _device(device_id, client=None):
    for layer, switch in SWITCH.items():
        if str(device_id) == str(switch):
            return {
                "id": str(switch),
                "name": layer,
                "template_id": "t",
                "driver_id": DRIVER_ID,
                "driver_sha256": "sha",
                "driver_filename": "d.zip",
                "connection_type": CONNECTION_TYPE[layer],
                "field_data": {},
            }
    return None


def _recorder(fail: set[str] | None = None, on_call=None):
    fail = fail or set()
    calls: list[str] = []

    def execute_fn(driver_path, action, context, **kwargs):
        calls.append(action)
        if on_call is not None:
            on_call(action)
        return FAILURE if action in fail else SUCCESS

    return execute_fn, calls


def _patches(execute_fn, stack: ExitStack) -> StubUpstreamReader:
    """Enter the driver and handler patches on `stack`; return the stub reader for the
    switch and template reads."""
    for p in (
        patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/d")),
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute_fn),
        patch("app.services.nats_consumer.apply_reservation_event_tiers", new=AsyncMock()),
        patch("app.services.nats_consumer._execute_dynamic_teardown", new=AsyncMock()),
    ):
        stack.enter_context(p)
    return StubUpstreamReader(devices=_device, templates=always(TEMPLATE))


async def _freeze(reservation=RES) -> None:
    from app.services.l1_assignment_service import freeze_reservation_wiring

    async with TestSessionLocal() as s:
        await freeze_reservation_wiring(s, reservation)


async def _allocation(reservation=RES, vlan=VLAN, *, defined: bool = False) -> uuid.UUID:
    """An ACTIVE allocation; `defined` records the VLAN as defined, and created by HERD
    (issue #1769), on the L2 switch, so releasing it drives a `delete_vlan` the tests
    can see."""
    async with TestSessionLocal() as s:
        va = VlanAssignment(
            reservation_id=reservation,
            fabric_id=uuid.uuid4(),
            vlan_id=vlan,
            switch_device_ids=[str(SWITCH["l2"])],
            defined_switch_ids=[str(SWITCH["l2"])] if defined else [],
            created_switch_ids=[str(SWITCH["l2"])] if defined else [],
            status="ACTIVE",
        )
        s.add(va)
        await s.commit()
        return va.id


async def _seed(
    layer: str,
    status: str,
    intended: str,
    *,
    reservation=RES,
    last_error: str | None = "driver timeout",
    attempts: int = 3,
    allocation: uuid.UUID | None = None,
    port: str | None = None,
    claimed_until=None,
) -> uuid.UUID:
    common = {
        "reservation_id": reservation,
        "status": status,
        "intended": intended,
        "attempts": attempts,
        "last_error": last_error,
        "claimed_until": claimed_until,
    }
    if layer == "l1":
        # Stored canonical (port_a sorts first), as every writer stores a pair.
        row = L1ConnectionAssignment(
            switch_device_id=SWITCH["l1"],
            port_a=port or PORT_A,
            port_b=f"{port}b" if port else PORT_B,
            **common,
        )
    elif layer == "l2":
        if allocation is None:
            allocation = await _allocation(reservation)
        row = L2PortAssignment(
            switch_device_id=SWITCH["l2"],
            port=port or L2_PORT,
            vlan_assignment_id=allocation,
            **common,
        )
    else:
        row = RouteAssignment(device_id=SWITCH["l3"], routes=[ROUTE], **common)
    async with TestSessionLocal() as s:
        s.add(row)
        await s.commit()
        return row.id


async def _row(layer: str, row_id) -> tuple:
    model = MODEL[layer]
    async with TestSessionLocal() as s:
        row = (await s.execute(select(model).where(model.id == row_id))).scalar_one()
        return (row.status, row.intended, row.attempts, row.last_error)


async def _rows(layer: str, reservation=RES) -> list:
    model = MODEL[layer]
    async with TestSessionLocal() as s:
        rows = (
            (
                await s.execute(
                    select(model)
                    .where(model.reservation_id == reservation)
                    .order_by(model.created_at.asc())
                )
            )
            .scalars()
            .all()
        )
        return [(r.id, r.status, r.intended, r.attempts, r.last_error) for r in rows]


async def _foreign_snapshot() -> list:
    out = []
    for layer in MODEL:
        out.extend(await _rows(layer, FOREIGN))
    async with TestSessionLocal() as s:
        out.extend(
            (v.id, v.status)
            for v in (
                await s.execute(
                    select(VlanAssignment).where(VlanAssignment.reservation_id == FOREIGN)
                )
            ).scalars()
        )
    return sorted(out, key=str)


async def _seed_foreign() -> None:
    """A used ledger: another frozen reservation's FAILED build rows on every layer."""
    await _freeze(FOREIGN)
    for layer in MODEL:
        await _seed(layer, "FAILED", "ACTIVE", reservation=FOREIGN, port="0/0/40")


async def _terminal_event(execute_fn) -> None:
    with ExitStack() as stack:
        reader = _patches(execute_fn, stack)
        await handle_reservation_event(
            {"event": "reservation.cancelled", "reservation_id": str(RES), "user_id": "u"},
            _db_session_factory(),
            reader=reader,
        )


async def _teardown(execute_fn) -> None:
    with ExitStack() as stack:
        reader = _patches(execute_fn, stack)
        await _teardown_from_ledgers(str(RES), reader, _db_session_factory())


async def _tick(execute_fn) -> dict:
    from app.services.wiring_retry_service import run_wiring_retry_tick

    with ExitStack() as stack:
        reader = _patches(execute_fn, stack)
        return await run_wiring_retry_tick(_db_session_factory(), reader=reader)


async def _key_based_build_failure(layer: str, *, error="driver timeout", allocation=None):
    """The reconcile's failure write for a build: by key, no row id, no ledger."""
    from app.services.l1_assignment_service import record_l1_failed
    from app.services.l2_membership_service import record_l2_failed
    from app.services.route_service import record_route_failed

    async with TestSessionLocal() as s:
        if layer == "l1":
            return await record_l1_failed(
                s, RES, SWITCH["l1"], PORT_A, PORT_B, 3, error, intended="ACTIVE"
            )
        if layer == "l2":
            return await record_l2_failed(
                s, RES, allocation, SWITCH["l2"], L2_PORT, 3, error, intended="ACTIVE"
            )
        return await record_route_failed(
            s, RES, str(SWITCH["l3"]), [ROUTE], 3, error, intended="ACTIVE"
        )


# --- Piece 1: the teardown releases a FAILED intended-ACTIVE L1 or L2 row -----------


@pytest.mark.parametrize("layer", ["l1", "l2"])
async def test_teardown_releases_a_failed_build_row(layer):
    """A row FAILED intended ACTIVE at the freeze (a connect or join that did not
    confirm, which may have landed) is removed by the terminal teardown and recorded
    RELEASED; on L2 its emptied allocation is released too. The other frozen
    reservation's FAILED build rows are untouched."""
    await _seed_foreign()
    foreign_before = await _foreign_snapshot()
    row_id = await _seed(layer, "FAILED", "ACTIVE")

    execute_fn, calls = _recorder()
    await _terminal_event(execute_fn)

    assert calls == ["login", RELEASE_ACTION[layer], "logout"]
    status, intended, _attempts, last_error = await _row(layer, row_id)
    assert (status, intended, last_error) == ("RELEASED", "RELEASED", None)
    if layer == "l2":
        async with TestSessionLocal() as s:
            alloc = (
                await s.execute(select(VlanAssignment).where(VlanAssignment.reservation_id == RES))
            ).scalar_one()
        assert alloc.status == "RELEASED"
    assert await _foreign_snapshot() == foreign_before


@pytest.mark.parametrize("layer", ["l1", "l2"])
async def test_a_failed_teardown_removal_counts_only_its_own_attempts(layer):
    """The park resets the build's attempts to 0 (the #479 rationale), so a removal
    that fails records only its own three: the row stays well under the tick's cap."""
    row_id = await _seed(layer, "FAILED", "ACTIVE", attempts=9)
    execute_fn, _calls = _recorder(fail={RELEASE_ACTION[layer]})
    await _teardown(execute_fn)
    assert (await _row(layer, row_id))[:3] == ("FAILED", "RELEASED", 3)


@pytest.mark.parametrize("layer", ["l1", "l2"])
async def test_teardown_park_survives_an_undrivable_switch(layer):
    """With the switch's driver load failing, the removal is recorded as a failed
    release on the parked row: FAILED intended RELEASED, never intended ACTIVE again."""
    row_id = await _seed(layer, "FAILED", "ACTIVE")
    execute_fn, calls = _recorder()
    with ExitStack() as stack:
        reader = _patches(execute_fn, stack)
        stack.enter_context(
            patch(
                "app.services.driver_loader.load_driver",
                new=AsyncMock(side_effect=RuntimeError("load")),
            )
        )
        await _teardown_from_ledgers(str(RES), reader, _db_session_factory())
    assert calls == []
    status, intended, _attempts, last_error = await _row(layer, row_id)
    assert (status, intended) == ("FAILED", "RELEASED")
    assert last_error is not None and "RuntimeError" in last_error


@pytest.mark.parametrize("layer", ["l1", "l2"])
async def test_teardown_park_before_the_driver_call_is_durable(layer):
    """Read from a second session inside the removal's driver call: the row is already
    parked (FAILED, intended RELEASED, attempts 0, the teardown reason)."""
    row_id = await _seed(layer, "FAILED", "ACTIVE")
    observed: dict = {}

    async def _driver(
        driver_path,
        action,
        context,
        password_keys,
        method_kwargs=None,
        *,
        device_id,
        clearance=None,
    ):
        if action == RELEASE_ACTION[layer]:
            observed["row"] = await _row(layer, row_id)
        return True, 1, None, SUCCESS

    execute_fn, _calls = _recorder()
    with ExitStack() as stack:
        reader = _patches(execute_fn, stack)
        stack.enter_context(
            patch("app.services.nats_consumer._run_driver_with_retry", side_effect=_driver)
        )
        await _teardown_from_ledgers(str(RES), reader, _db_session_factory())
    assert observed["row"] == ("FAILED", "RELEASED", 0, TEARDOWN_REASON[layer])
    assert (await _row(layer, row_id))[0] == "RELEASED"


@pytest.mark.parametrize("layer", ["l1", "l2"])
async def test_a_failed_teardown_removal_is_finished_by_the_tick(layer):
    """The removal fails: the row is FAILED intended RELEASED, which the tick selects on
    a frozen reservation and releases."""
    row_id = await _seed(layer, "FAILED", "ACTIVE")
    failing, _ = _recorder(fail={RELEASE_ACTION[layer]})
    await _terminal_event(failing)
    assert (await _row(layer, row_id))[:2] == ("FAILED", "RELEASED")

    execute_fn, calls = _recorder()
    stats = await _tick(execute_fn)
    assert calls == ["login", RELEASE_ACTION[layer], "logout"]
    assert stats["released"] == 1
    assert (await _row(layer, row_id))[:2] == ("RELEASED", "RELEASED")


@pytest.mark.parametrize("removal_fails", [False, True], ids=["settled", "removal_failed"])
@pytest.mark.parametrize("layer", ["l1", "l2"])
async def test_a_redelivered_teardown_is_a_no_op(layer, removal_fails):
    """A redelivered terminal event makes no driver call for a row the first teardown
    parked: a RELEASED row is not read, and a FAILED intended-RELEASED row is left to
    the retry channels; neither changes."""
    row_id = await _seed(layer, "FAILED", "ACTIVE")
    first, _ = _recorder(fail={RELEASE_ACTION[layer]} if removal_fails else None)
    await _terminal_event(first)
    before = await _row(layer, row_id)

    again, calls = _recorder()
    await _terminal_event(again)
    assert calls == []
    assert await _row(layer, row_id) == before


@pytest.mark.parametrize("layer", ["l1", "l2"])
async def test_teardown_leaves_a_pinned_reason_build_row_alone(layer):
    """A pinned-reason build row (WIRE-STALE-1, WIRE-RETRY-4) is not parked or driven:
    an unresolvable hop keyed on raw hop endpoints, or a switch whose driver package
    cannot load (#1199); neither can be driven."""
    reason = f"{WIRING_UNRESOLVABLE_REASON}: switch gone"
    row_id = await _seed(layer, "FAILED", "ACTIVE", last_error=reason)
    execute_fn, calls = _recorder()
    await _teardown(execute_fn)
    assert calls == []
    assert await _row(layer, row_id) == ("FAILED", "ACTIVE", 3, reason)


@pytest.mark.parametrize("allocation", ["nil", "dangling"])
async def test_teardown_releases_an_unresolvable_allocation_join_without_a_driver_call(
    allocation,
):
    """An L2 build row whose allocation is the nil placeholder or no longer exists has no
    VLAN number to remove and never reached add_to_vlan: released with no driver call,
    whatever its reason (WIRE-STALE-2's rule)."""
    from app.services.l1_assignment_service import freeze_reservation_wiring

    alloc = NIL if allocation == "nil" else uuid.uuid4()
    reason = f"{WIRING_UNRESOLVABLE_REASON}: no VLAN allocation for fabric"
    row_id = await _seed("l2", "FAILED", "ACTIVE", allocation=alloc, last_error=reason)
    async with TestSessionLocal() as s:
        await freeze_reservation_wiring(s, RES)
    execute_fn, calls = _recorder()
    await _teardown(execute_fn)
    assert calls == []
    assert (await _row("l2", row_id))[:2] == ("RELEASED", "RELEASED")


async def test_teardown_removes_a_failed_and_an_active_l1_row_in_one_login():
    """The parked row joins the ACTIVE rows' release set on its switch."""
    active_id = await _seed("l1", "ACTIVE", "ACTIVE", port="0/0/3", last_error=None)
    failed_id = await _seed("l1", "FAILED", "ACTIVE")
    execute_fn, calls = _recorder()
    await _teardown(execute_fn)
    assert calls == ["login", "disconnect_ports", "disconnect_ports", "logout"]
    assert (await _row("l1", active_id))[0] == "RELEASED"
    assert (await _row("l1", failed_id))[0] == "RELEASED"


# --- Piece 2: a key-based build failure after the freeze is a pending release -------


@pytest.mark.parametrize("branch", ["update", "insert"])
@pytest.mark.parametrize("layer", ["l1", "l2", "l3"])
async def test_a_key_based_build_failure_after_the_freeze_records_a_pending_release(layer, branch):
    """The write reads the freeze in its own statement and records the state the
    teardown's park leaves: FAILED intended RELEASED, attempts 0; on L1 and L2 its own
    reason, on L3 the park's TEARDOWN_PENDING_REMOVAL."""
    from app.services.route_service import TEARDOWN_PENDING_REMOVAL

    allocation = await _allocation() if layer == "l2" else None
    if branch == "update":
        await _seed(layer, "FAILED", "ACTIVE", allocation=allocation)
    await _freeze()

    written = await _key_based_build_failure(layer, allocation=allocation)

    reason = TEARDOWN_PENDING_REMOVAL if layer == "l3" else "driver timeout"
    assert (written.status, written.intended, written.attempts, written.last_error) == (
        "FAILED",
        "RELEASED",
        0,
        reason,
    )
    assert [r[1:] for r in await _rows(layer)] == [("FAILED", "RELEASED", 0, reason)]


@pytest.mark.parametrize("branch", ["update", "insert"])
@pytest.mark.parametrize("layer", ["l1", "l2", "l3"])
async def test_a_key_based_build_failure_on_a_reservation_not_frozen_is_unchanged(layer, branch):
    """Not frozen, while ANOTHER reservation is frozen: an ordinary build failure,
    intended ACTIVE with the attempts added (the frozen read is the row's own
    reservation's, never any frozen row)."""
    await _seed_foreign()
    foreign_before = await _foreign_snapshot()
    allocation = await _allocation() if layer == "l2" else None
    if branch == "update":
        await _seed(layer, "FAILED", "ACTIVE", allocation=allocation)

    written = await _key_based_build_failure(layer, allocation=allocation)

    expected_attempts = 6 if branch == "update" else 3
    assert (written.status, written.intended, written.attempts) == (
        "FAILED",
        "ACTIVE",
        expected_attempts,
    )
    assert await _foreign_snapshot() == foreign_before


@pytest.mark.parametrize("layer", ["l1", "l2", "l3"])
async def test_a_key_based_release_failure_after_the_freeze_is_unchanged(layer):
    """Only builds are recorded differently: a release failure adds its attempts."""
    from app.services.l1_assignment_service import record_l1_failed
    from app.services.l2_membership_service import record_l2_failed
    from app.services.route_service import record_route_failed

    row_id = await _seed(layer, "ACTIVE", "ACTIVE", attempts=0, last_error=None)
    await _freeze()
    async with TestSessionLocal() as s:
        if layer == "l1":
            await record_l1_failed(
                s, RES, SWITCH["l1"], PORT_A, PORT_B, 3, "boom", intended="RELEASED"
            )
        elif layer == "l2":
            await record_l2_failed(
                s, RES, None, SWITCH["l2"], L2_PORT, 3, "boom", intended="RELEASED"
            )
        else:
            await record_route_failed(
                s, RES, str(SWITCH["l3"]), None, 3, "boom", intended="RELEASED"
            )
    assert await _row(layer, row_id) == ("FAILED", "RELEASED", 3, "boom")


@pytest.mark.parametrize("layer", ["l1", "l2", "l3"])
async def test_the_412_guard_still_holds_after_the_freeze(layer):
    """A build failure never changes an ACTIVE row (WIRE-LEDGER-7), frozen or not."""
    row_id = await _seed(layer, "ACTIVE", "ACTIVE", attempts=0, last_error=None)
    await _freeze()
    await _key_based_build_failure(layer)
    assert await _row(layer, row_id) == ("ACTIVE", "ACTIVE", 0, None)


@pytest.mark.parametrize("layer", ["l1", "l2"])
async def test_a_pinned_reason_build_failure_after_the_freeze_is_unchanged(layer):
    """On L1 and L2 the rule covers exactly the rows the teardown parks: a pinned
    reason is recorded as before."""
    allocation = await _allocation() if layer == "l2" else None
    await _freeze()
    reason = f"{WIRING_UNRESOLVABLE_REASON}: switch gone"
    written = await _key_based_build_failure(layer, error=reason, allocation=allocation)
    assert (written.intended, written.attempts) == ("ACTIVE", 3)


async def test_an_l3_pinned_reason_build_failure_after_the_freeze_is_a_pending_release():
    """On L3 the teardown parks every FAILED intended-ACTIVE pin, whatever its reason,
    under the retryable TEARDOWN_PENDING_REMOVAL, so the write records the same: the
    tick selects the pin (a kept pinned reason would exclude it), removes its routes,
    and the pin ends RELEASED."""
    from app.services.route_service import TEARDOWN_PENDING_REMOVAL

    await _freeze()
    written = await _key_based_build_failure("l3", error=f"{WIRING_UNRESOLVABLE_REASON}: gone")
    assert (written.intended, written.attempts, written.last_error) == (
        "RELEASED",
        0,
        TEARDOWN_PENDING_REMOVAL,
    )

    execute_fn, calls = _recorder()
    stats = await _tick(execute_fn)
    assert calls == ["login", "remove_route", "logout"]
    assert stats["released"] == 1
    assert [r[1:3] for r in await _rows("l3")] == [("RELEASED", "RELEASED")]


@pytest.mark.parametrize("branch", ["update", "insert"])
async def test_an_l2_nil_allocation_build_failure_after_the_freeze_is_unchanged(branch):
    """A nil allocation has no VLAN a removal could drive; the teardown releases such a
    row directly, and the write leaves it a build as before."""
    if branch == "update":
        await _seed("l2", "FAILED", "ACTIVE", allocation=NIL)
    await _freeze()
    written = await _key_based_build_failure("l2", allocation=None)
    assert (written.intended, written.vlan_assignment_id) == ("ACTIVE", NIL)


@pytest.mark.parametrize("layer", ["l1", "l2", "l3"])
async def test_a_late_build_failure_does_not_undo_a_teardown_park(layer):
    """The teardown parked the row and its removal failed (FAILED intended RELEASED).
    A late key-based build failure for the same key keeps it intended RELEASED; before
    #1501 it flipped the row to intended ACTIVE, which no pass drives."""
    allocation = await _allocation() if layer == "l2" else None
    row_id = await _seed(layer, "FAILED", "RELEASED", allocation=allocation)
    await _freeze()
    await _key_based_build_failure(layer, allocation=allocation)
    assert (await _row(layer, row_id))[:3] == ("FAILED", "RELEASED", 0)


@pytest.mark.parametrize("layer", ["l1", "l2", "l3"])
async def test_a_late_build_failure_never_rewrites_a_released_row(layer):
    """The row was released. A late key-based build failure (its driver call may have
    landed) leaves that row RELEASED and records the build in a new row as a pending
    release, which the next tick removes."""
    allocation = await _allocation() if layer == "l2" else None
    old_id = await _seed(layer, "RELEASED", "RELEASED", allocation=allocation, last_error=None)
    before = await _row(layer, old_id)
    await _freeze()
    await _key_based_build_failure(layer, allocation=allocation)
    assert await _row(layer, old_id) == before
    rows = await _rows(layer)
    new = [r for r in rows if r[0] != old_id]
    assert [r[1:4] for r in new] == [("FAILED", "RELEASED", 0)]

    execute_fn, calls = _recorder()
    stats = await _tick(execute_fn)
    assert RELEASE_ACTION[layer] in calls
    assert stats["released"] == 1
    assert [r[1] for r in await _rows(layer)] == ["RELEASED", "RELEASED"]


async def test_a_late_reconcile_delta_failure_after_the_freeze_is_a_pending_release():
    """`record_route_reconcile_failed` (an intent-delta failure on an ACTIVE pin) follows
    the same rule: on a frozen reservation the pin is FAILED intended RELEASED, attempts
    0, with the routes the delta may have left, which the next tick removes."""
    from app.services.route_service import record_route_reconcile_failed

    r2 = {"destination": "10.8.0.0/24", "next_hop": "10.8.0.1"}
    row_id = await _seed("l3", "ACTIVE", "ACTIVE", attempts=0, last_error=None)
    await _freeze()
    async with TestSessionLocal() as s:
        written = await record_route_reconcile_failed(
            s, RES, str(SWITCH["l3"]), 3, "boom", [ROUTE], possibly_installed=[ROUTE, r2]
        )
    assert (written.status, written.intended, written.attempts) == ("FAILED", "RELEASED", 0)

    removed: list = []

    def execute_fn(driver_path, action, context, **kwargs):
        if action == "remove_route":
            removed.append((kwargs.get("method_kwargs") or {}).get("destination"))
        return SUCCESS

    with ExitStack() as stack:
        reader = _patches(execute_fn, stack)
        from app.services.wiring_retry_service import run_wiring_retry_tick

        await run_wiring_retry_tick(_db_session_factory(), reader=reader)
    assert sorted(removed) == sorted([ROUTE["destination"], r2["destination"]])
    assert (await _row("l3", row_id))[0] == "RELEASED"


async def test_a_reconcile_delta_failure_not_frozen_is_unchanged():
    from app.services.route_service import record_route_reconcile_failed

    await _seed_foreign()
    await _seed("l3", "ACTIVE", "ACTIVE", attempts=1, last_error=None)
    async with TestSessionLocal() as s:
        written = await record_route_reconcile_failed(s, RES, str(SWITCH["l3"]), 3, "boom", [ROUTE])
    assert (written.status, written.intended, written.attempts) == ("FAILED", "ACTIVE", 4)


# --- The issue's interleaving through the real applies -----------------------------


async def _reconcile_build_that_fails(layer: str, allocation=None, *, ends_with=None) -> bool:
    """A reconcile pass that passed its frozen gate before the freeze and whose build
    fails after the teardown ran: the shared apply's key-based failure write. With
    `ends_with` (the terminal event's recorder) the reservation ends while the build is sent.
    Whether the switch was asked for the build."""
    from app.services import nats_consumer
    from app.services.nats_consumer import (
        _apply_l2_memberships,
        _apply_l3_adjacency,
        _apply_wiring_pairs,
    )

    failing, calls = _recorder(fail={BUILD_ACTION[layer]})
    drive = nats_consumer._run_driver_with_retry

    async def _ended_meanwhile(driver_path, action, *args, **kwargs):
        if ends_with is not None and action == BUILD_ACTION[layer]:
            await _terminal_event(ends_with)
        return await drive(driver_path, action, *args, **kwargs)

    with ExitStack() as stack:
        reader = _patches(failing, stack)
        stack.enter_context(patch.object(nats_consumer, "_run_driver_with_retry", _ended_meanwhile))
        ctx = reader
        if layer == "l1":
            await _apply_wiring_pairs(
                str(RES),
                {},
                {str(SWITCH["l1"]): [(PORT_A, PORT_B, None)]},
                [],
                ctx,
                _db_session_factory(),
            )
        elif layer == "l2":
            add = {
                "switch_device_id": str(SWITCH["l2"]),
                "port": L2_PORT,
                "vlan_assignment_id": allocation,
                "vlan_id": VLAN,
            }
            await _apply_l2_memberships(str(RES), [], [add], ctx, _db_session_factory())
        else:
            await _apply_l3_adjacency(
                str(RES),
                [],
                [{"device_id": str(SWITCH["l3"]), "routes": [ROUTE]}],
                ctx,
                _db_session_factory(),
            )
    return BUILD_ACTION[layer] in calls


async def test_an_l2_join_reached_after_the_freeze_is_not_driven():
    """The case below on L2: a reconcile that passed its frozen gate reaches the port after
    the reservation ended. The join's start finds the wiring frozen, so the switch is not
    asked and no row is written (WIRE-L2-9)."""
    allocation = await _allocation()
    nothing, _calls = _recorder()
    await _terminal_event(nothing)
    assert not await _reconcile_build_that_fails("l2", allocation)
    assert await _rows("l2") == []


async def test_an_l1_connect_reached_after_the_freeze_is_not_driven():
    """The same on L1, where the key has no row (WIRE-RETRY-33)."""
    nothing, _calls = _recorder()
    await _terminal_event(nothing)
    assert not await _reconcile_build_that_fails("l1")
    assert await _rows("l1") == []


@pytest.mark.parametrize("layer", ["l1", "l3"])
async def test_a_build_failure_landing_after_the_teardown_is_released_by_the_next_tick(layer):
    """The issue's case 2 on L1 and L3: the reservation ends (freeze, teardown with
    nothing to release), then a reconcile's build fails and records by key. An L1 connect is
    started only before the freeze, so there the end comes while the switch is asked. The row is
    a pending release, and the next tick removes it: every row ends RELEASED. Before
    #1501 the row was FAILED intended ACTIVE and the tick left it out as a frozen build."""
    await _seed_foreign()
    foreign_before = await _foreign_snapshot()
    nothing, calls = _recorder()
    if layer == "l3":
        await _terminal_event(nothing)
    assert await _reconcile_build_that_fails(layer, ends_with=nothing if layer == "l1" else None)
    assert calls == []

    assert [r[1:4] for r in await _rows(layer)] == [("FAILED", "RELEASED", 0)]

    execute_fn, calls = _recorder()
    stats = await _tick(execute_fn)
    assert RELEASE_ACTION[layer] in calls
    assert stats["released"] == 1
    assert [r[1:3] for r in await _rows(layer)] == [("RELEASED", "RELEASED")]
    assert await _foreign_snapshot() == foreign_before


async def test_after_the_teardown_and_a_tick_every_row_is_released():
    """The invariant over a mixed ledger: ACTIVE rows, FAILED build rows (L1, L2, L3),
    and a FAILED release row on every layer, plus a late build failure on L1; one
    teardown whose L1 removal of the failed build fails, then one tick. Every row of
    the reservation is RELEASED, every L2 allocation released, and the other
    reservation's rows are untouched."""
    await _seed_foreign()
    foreign_before = await _foreign_snapshot()
    await _seed("l1", "ACTIVE", "ACTIVE", port="0/0/11", last_error=None)
    failed_build = await _seed("l1", "FAILED", "ACTIVE", port="0/0/12")
    await _seed("l1", "FAILED", "RELEASED", port="0/0/13")
    await _seed("l2", "ACTIVE", "ACTIVE", port="0/0/21", last_error=None)
    await _seed("l2", "FAILED", "ACTIVE", port="0/0/22")
    await _seed("l2", "FAILED", "RELEASED", port="0/0/23")
    await _seed("l3", "FAILED", "ACTIVE")

    def execute_fn(driver_path, action, context, **kwargs):
        if (
            action == "disconnect_ports"
            and (kwargs.get("method_kwargs") or {}).get("port_a") == "0/0/12"
        ):
            return FAILURE
        return SUCCESS

    await _terminal_event(execute_fn)
    assert (await _row("l1", failed_build))[:2] == ("FAILED", "RELEASED")
    await _key_based_build_failure("l1")
    unsettled = {
        layer: [r[1:3] for r in await _rows(layer) if r[1] != "RELEASED"] for layer in MODEL
    }
    assert unsettled == {
        "l1": [("FAILED", "RELEASED")] * 3,
        "l2": [("FAILED", "RELEASED")],
        "l3": [],
    }, "after the teardown only release-direction rows remain, for the tick"

    ok, _calls = _recorder()
    await _tick(ok)

    for layer in MODEL:
        assert {r[1] for r in await _rows(layer)} == {"RELEASED"}, layer
    async with TestSessionLocal() as s:
        statuses = {
            v.status
            for v in (
                await s.execute(select(VlanAssignment).where(VlanAssignment.reservation_id == RES))
            ).scalars()
        }
    assert statuses == {"RELEASED"}
    async with TestSessionLocal() as s:
        state = await s.get(ReservationWiringState, RES)
    assert state.frozen is True
    assert await _foreign_snapshot() == foreign_before


# --- A row a retry pass holds at the teardown is left to that pass ----------------


async def _hold_build(layer: str, row_id):
    """A retry pass claims the build row before the freeze and is inside its drive."""
    from app.services.wiring_claim import WiringRowClaims

    holder = WiringRowClaims()
    async with TestSessionLocal() as s:
        assert await holder.claim(s, MODEL[layer], row_id, intended="ACTIVE") is True
    return holder


async def _held_failure(layer: str, row_id, holder, allocation=None):
    """The holder's connect or join failed (it may have timed out and landed): its
    failure write by row id, under its own claim."""
    from app.services.l1_assignment_service import record_l1_failed
    from app.services.l2_membership_service import record_l2_failed

    async with TestSessionLocal() as s:
        if layer == "l1":
            return await record_l1_failed(
                s,
                RES,
                SWITCH["l1"],
                PORT_A,
                PORT_B,
                3,
                "holder timeout",
                intended="ACTIVE",
                row_id=row_id,
                claims=holder,
            )
        return await record_l2_failed(
            s,
            RES,
            allocation,
            SWITCH["l2"],
            L2_PORT,
            3,
            "holder timeout",
            intended="ACTIVE",
            row_id=row_id,
            claims=holder,
        )


async def _held_success(layer: str, allocation=None):
    """The holder's connect or join succeeded after the freeze: its success record."""
    from app.services.l1_assignment_service import record_l1_connect
    from app.services.l2_membership_service import record_l2_membership_active

    async with TestSessionLocal() as s:
        if layer == "l1":
            return await record_l1_connect(s, RES, SWITCH["l1"], PORT_A, PORT_B)
        return await record_l2_membership_active(s, RES, allocation, SWITCH["l2"], L2_PORT)


async def _allocation_status(allocation) -> str:
    async with TestSessionLocal() as s:
        return (await s.get(VlanAssignment, allocation)).status


@pytest.mark.parametrize("layer", ["l1", "l2"])
async def test_a_held_build_whose_failure_lands_late_is_a_pending_release(layer):
    """A retry pass holds a live claim on a FAILED intended-ACTIVE row when the
    reservation ends. The teardown leaves the row exactly as it is (no park, no driver
    call; on L2 its allocation is not released and no delete_vlan runs, since the join
    may still land). The holder's failure then lands under its own claim as a pending
    release that keeps the holder's reason (WIRE-LEDGER-17), and the tick removes the
    build."""
    allocation = await _allocation(defined=True) if layer == "l2" else None
    row_id = await _seed(layer, "FAILED", "ACTIVE", allocation=allocation)
    holder = await _hold_build(layer, row_id)

    execute_fn, calls = _recorder()
    await _terminal_event(execute_fn)
    assert calls == []

    written = await _held_failure(layer, row_id, holder, allocation)
    assert written is not None
    assert await _row(layer, row_id) == ("FAILED", "RELEASED", 0, "holder timeout")
    if layer == "l2":
        assert await _allocation_status(allocation) == "ACTIVE"
        assert "delete_vlan" not in calls

    execute_fn, calls = _recorder()
    assert (await _tick(execute_fn))["released"] == 1
    assert RELEASE_ACTION[layer] in calls
    assert (await _row(layer, row_id))[:2] == ("RELEASED", "RELEASED")


@pytest.mark.parametrize("layer", ["l1", "l2"])
async def test_a_held_build_whose_success_lands_late_is_a_pending_release(layer):
    """The holder's connect or join succeeds after the teardown left its row alone: the
    record-time freeze check parks it FAILED intended RELEASED (WIRE-LEDGER-4), and the
    tick removes it."""
    allocation = await _allocation(defined=True) if layer == "l2" else None
    row_id = await _seed(layer, "FAILED", "ACTIVE", allocation=allocation)
    await _hold_build(layer, row_id)

    nothing, calls = _recorder()
    await _terminal_event(nothing)
    assert calls == []

    recorded = await _held_success(layer, allocation)
    assert (recorded.id, recorded.status, recorded.intended) == (row_id, "FAILED", "RELEASED")

    execute_fn, calls = _recorder()
    stats = await _tick(execute_fn)
    assert RELEASE_ACTION[layer] in calls
    assert stats["released"] == 1
    assert (await _row(layer, row_id))[:2] == ("RELEASED", "RELEASED")


@pytest.mark.parametrize("layer", ["l1", "l2"])
async def test_a_build_whose_claim_expired_is_parked_and_removed(layer):
    """An expired claim is no claim: the teardown parks and removes the row as any
    unclaimed FAILED build."""
    from datetime import datetime, timedelta, timezone

    expired = datetime.now(timezone.utc) - timedelta(minutes=10)
    row_id = await _seed(layer, "FAILED", "ACTIVE", claimed_until=expired)
    execute_fn, calls = _recorder()
    await _terminal_event(execute_fn)
    assert calls == ["login", RELEASE_ACTION[layer], "logout"]
    assert (await _row(layer, row_id))[:2] == ("RELEASED", "RELEASED")


# --- Twin rows: a FAILED build beside an ACTIVE row of the same key ----------------


@pytest.mark.parametrize("layer", ["l1", "l2"])
async def test_a_failed_build_twinned_by_an_active_row_of_its_key_is_left_alone(layer):
    """An ACTIVE row and a FAILED intended-ACTIVE row of the same key (L1: switch and
    pair; L2: switch, port, and allocation). The teardown drives one removal, through
    the ACTIVE row, and does not park the twin. The removal is made to fail here; a
    successful removal on L1 is
    test_l1_teardown_of_an_active_row_with_a_failed_twin_releases_it_and_goes_on
    in test_nats_consumer_ledger_teardown.py. Since #2029 the one-live-row index
    refuses the twin, so it is seeded below the guard (tests/_ledger_live_key_index.py)."""
    await drop_live_key_indexes(test_engine)
    allocation = await _allocation() if layer == "l2" else None
    await _seed(layer, "ACTIVE", "ACTIVE", allocation=allocation, attempts=0, last_error=None)
    twin = await _seed(layer, "FAILED", "ACTIVE", allocation=allocation)

    execute_fn, calls = _recorder(fail={RELEASE_ACTION[layer]})
    await _teardown(execute_fn)
    # One removal, made of its three in-line attempts (WIRE-DRIVER-2).
    assert calls.count(RELEASE_ACTION[layer]) == 3
    assert await _row(layer, twin) == ("FAILED", "ACTIVE", 3, "driver timeout")


async def test_an_l2_failed_build_on_another_allocation_of_an_active_port_is_removed():
    """ACTIVE on VLAN 100 and a FAILED join of the same (switch, port) on VLAN 200: not
    a twin of the same key, so the teardown parks the FAILED join and removes both
    VLANs from the port; both rows and both allocations end RELEASED."""
    removed: list = []

    def execute_fn(driver_path, action, context, **kwargs):
        if action == "remove_from_vlan":
            removed.append((kwargs.get("method_kwargs") or {}).get("vlan_id"))
        return SUCCESS

    first = await _allocation(vlan=100)
    second = await _allocation(vlan=200)
    await _seed("l2", "ACTIVE", "ACTIVE", allocation=first, attempts=0, last_error=None)
    await _seed("l2", "FAILED", "ACTIVE", allocation=second)

    await _teardown(execute_fn)
    assert sorted(removed) == [100, 200]
    assert {r[1] for r in await _rows("l2")} == {"RELEASED"}
    assert {await _allocation_status(first), await _allocation_status(second)} == {"RELEASED"}


async def test_an_l2_build_failure_with_no_new_allocation_keeps_the_rows_own():
    """A key-based build failure that names no allocation keeps the row's real one, so
    after the freeze it is a pending release like any other (the eligibility reads the
    row's allocation, not only the write's)."""
    allocation = await _allocation()
    await _seed("l2", "FAILED", "ACTIVE", allocation=allocation)
    await _freeze()
    written = await _key_based_build_failure("l2", allocation=None)
    assert (written.intended, written.attempts, written.vlan_assignment_id) == (
        "RELEASED",
        0,
        allocation,
    )


# --- Issue #1814: the teardown's park keeps the row held for its own removal -------
#
# The teardown parks a FAILED intended-ACTIVE row and then drives its removal with no
# claim. A parked row is FAILED intended RELEASED with attempts 0, which the retry
# tick's due select and the claim's compare-and-swap admit on a frozen reservation, so
# a park that cleared the stamp let the tick drive the same removal during the
# teardown's own. The park now leaves the row held; the teardown's release or failure
# write clears the stamp, and a teardown that stops before either leaves a stamp that
# expires by itself. Every layer the teardown parks is covered: L1, L2, and L3.


def _utc(stamp):
    """A `claimed_until` read back from SQLite has no time zone; it is UTC."""
    from datetime import timezone

    if stamp is not None and stamp.tzinfo is None:
        return stamp.replace(tzinfo=timezone.utc)
    return stamp


async def _stamp(layer: str, row_id):
    async with TestSessionLocal() as s:
        return _utc((await s.get(MODEL[layer], row_id)).claimed_until)


def _hold_budget(layer: str, routes: int = 1):
    """The hold a teardown park writes: one row's claim budget on L1 and L2, the
    budget of a deprovision of the pin's routes on L3."""
    from app.services.wiring_claim import claim_budget, l3_pin_claim_budget

    return l3_pin_claim_budget(routes) if layer == "l3" else claim_budget()


async def _due_ids(layer: str, now=None) -> set:
    """The ids the retry tick's real due select of `layer` answers (cap 10)."""
    from app.services.l1_assignment_service import due_failed_rows
    from app.services.l2_membership_service import due_failed_l2_rows
    from app.services.route_service import due_failed_route_rows

    due = {"l1": due_failed_rows, "l2": due_failed_l2_rows, "l3": due_failed_route_rows}[layer]
    async with TestSessionLocal() as s:
        ids = {r.id for r in await due(s, 1000, 10, now)}
        await s.rollback()
    return ids


async def _manual_retry() -> dict:
    from app.services.wiring_retry_service import reattempt_reservation

    with ExitStack() as stack:
        reader = _patches(_recorder()[0], stack)
        result = await reattempt_reservation(RES, _db_session_factory(), reader=reader)
    return {r["id"]: r["outcome"] for r in result["results"]}


async def _foreign_release_row(layer: str):
    """Another reservation's FAILED release row, unclaimed and due: the tick's select
    must still answer it, so a select that answers nothing at all cannot pass."""
    return await _seed(layer, "FAILED", "RELEASED", reservation=FOREIGN, port="0/0/44", attempts=0)


# The rows the teardown holds for its own removal: a FAILED intended-ACTIVE build on
# each layer, which it parks, and an L2 row that owes a lost join's removal, FAILED
# intended RELEASED already, which it holds through the same park without changing it.
CASES = ("l1", "l2", "l3", "l2_owed")


def _layer(case: str) -> str:
    return "l2" if case == "l2_owed" else case


async def _seed_case(case: str):
    from app.services.l2_membership_service import JOIN_UNDO_PENDING_REMOVAL

    if case == "l2_owed":
        return await _seed(
            "l2", "FAILED", "RELEASED", attempts=2, last_error=JOIN_UNDO_PENDING_REMOVAL
        )
    return await _seed(case, "FAILED", "ACTIVE")


def _after_park(case: str) -> tuple:
    """(status, intended, attempts, last_error) of the case's row once the teardown has
    parked it: a build is parked with the teardown reason and attempts 0, an owed row
    keeps its values."""
    from app.services.l2_membership_service import JOIN_UNDO_PENDING_REMOVAL
    from app.services.route_service import TEARDOWN_PENDING_REMOVAL

    if case == "l2_owed":
        return ("FAILED", "RELEASED", 2, JOIN_UNDO_PENDING_REMOVAL)
    reason = TEARDOWN_REASON.get(case, TEARDOWN_PENDING_REMOVAL)
    return ("FAILED", "RELEASED", 0, reason)


async def _foreign_held_row(layer: str, stamp):
    """Another reservation's FAILED release row under a live claim: a teardown's clear
    that is not limited to the holds it wrote shows up against it."""
    return await _seed(
        layer,
        "FAILED",
        "RELEASED",
        reservation=FOREIGN,
        port="0/0/45",
        attempts=0,
        claimed_until=stamp,
    )


def _transient_reader(before_raise=None) -> StubUpstreamReader:
    """A reader whose switch read raises TransientUpstreamError (an upstream outage,
    the message is nacked and redelivered), after awaiting `before_raise` if given."""
    from app.services.wiring.upstream import TransientUpstreamError

    async def _devices(device_id, client=None):
        if before_raise is not None:
            await before_raise()
        raise TransientUpstreamError("inventory 503")

    return StubUpstreamReader(devices=_devices, templates=always(TEMPLATE))


@pytest.mark.parametrize("case", CASES)
async def test_while_the_teardown_drives_a_parked_row_no_retry_can_take_it(case):
    """Inside the teardown's removal driver call of a row it parked (or, for an owed
    row, held), the row is held for one switch's walk (issue #1823; a login, the
    row's removal, a logout), renewed at the start of its switch, so the stamp lies
    between the pass's start and the row's removal call plus that walk: the tick's due
    select does not answer it (while it answers another reservation's due release
    row), a claim of it is lost, and the manual retry reports it `in_progress` with no
    driver call. The removal's release then clears the stamp."""
    from datetime import datetime, timezone

    from app.services.wiring_claim import WiringRowClaims, switch_walk_budget

    layer = _layer(case)
    model = MODEL[layer]
    foreign_row = await _foreign_release_row(layer)
    foreign_before = await _foreign_snapshot()
    row_id = await _seed_case(case)
    await _freeze()
    observed: dict = {}
    driven: list[str] = []

    async def _driver(
        driver_path,
        action,
        context,
        password_keys,
        method_kwargs=None,
        *,
        device_id,
        clearance=None,
    ):
        driven.append(action)
        if action == RELEASE_ACTION[layer] and "stamp" not in observed:
            observed["now"] = datetime.now(timezone.utc)
            observed["row"] = await _row(layer, row_id)
            observed["stamp"] = await _stamp(layer, row_id)
            observed["due"] = await _due_ids(layer)
            claims = WiringRowClaims()
            async with TestSessionLocal() as s:
                observed["claimed"] = await claims.claim(s, model, row_id, intended="RELEASED")
            observed["lost"] = row_id in claims.lost
            observed["manual"] = await _manual_retry()
        return True, 1, None, SUCCESS

    execute_fn, _calls = _recorder()
    started = datetime.now(timezone.utc)
    with ExitStack() as stack:
        reader = _patches(execute_fn, stack)
        stack.enter_context(
            patch("app.services.nats_consumer._run_driver_with_retry", side_effect=_driver)
        )
        await _teardown_from_ledgers(str(RES), reader, _db_session_factory())

    assert driven == ["login", RELEASE_ACTION[layer], "logout"]
    assert observed["row"] == _after_park(case)
    assert foreign_row in observed["due"], "the select answers a due release row"
    assert row_id not in observed["due"], "the tick does not select the held row"
    assert (observed["claimed"], observed["lost"]) == (False, True)
    assert observed["manual"][str(row_id)] == "in_progress"
    now, stamp = observed["now"], observed["stamp"]
    walk = switch_walk_budget(3)
    assert stamp is not None and started + walk <= stamp <= now + walk
    assert (await _row(layer, row_id))[:2] == ("RELEASED", "RELEASED")
    assert await _stamp(layer, row_id) is None, "the release clears the hold"
    assert await _foreign_snapshot() == foreign_before


@pytest.mark.parametrize("case", CASES)
async def test_a_teardown_that_raised_after_its_park_leaves_the_row_due_at_once(case):
    """The teardown parks the row and then raises on its switch read (an upstream
    outage; the message is nacked), so no removal records anything for the row. The
    teardown clears the hold it wrote on its way out: the row is parked (FAILED
    intended RELEASED), unclaimed, and due, and the very next tick removes it. A row of
    another reservation under a live claim keeps its stamp. Before the clear, the hold
    kept the row from the tick and the manual retry for its whole budget."""
    from datetime import datetime, timedelta, timezone

    from app.services.wiring.upstream import TransientUpstreamError

    layer = _layer(case)
    foreign_stamp = datetime.now(timezone.utc) + timedelta(minutes=3)
    foreign_row = await _foreign_held_row(layer, foreign_stamp)
    row_id = await _seed_case(case)
    await _freeze()
    execute_fn, calls = _recorder()
    with ExitStack() as stack:
        _patches(execute_fn, stack)
        with pytest.raises(TransientUpstreamError):
            await _teardown_from_ledgers(str(RES), _transient_reader(), _db_session_factory())
    assert calls == []
    assert await _row(layer, row_id) == _after_park(case)
    assert await _stamp(layer, row_id) is None
    assert row_id in await _due_ids(layer)
    assert await _stamp(layer, foreign_row) == foreign_stamp

    stats = await _tick(execute_fn)
    assert calls == ["login", RELEASE_ACTION[layer], "logout"]
    assert stats["released"] == 1
    assert (await _row(layer, row_id))[:2] == ("RELEASED", "RELEASED")


@pytest.mark.parametrize("case", CASES)
async def test_a_hold_nobody_cleared_expires_by_time(case):
    """A process that dies after the park runs no clear: simulated here by a teardown
    whose clear does nothing. The stamp keeps the manual retry (`in_progress`) and the
    tick (nothing due, no driver call) off the row until it expires: the due select
    answers the row at the stamp's instant and not a microsecond before. Once it has
    expired, the tick removes the row."""
    from datetime import datetime, timedelta, timezone

    from app.services.wiring.upstream import TransientUpstreamError
    from app.services.wiring_claim import ParkHolds

    layer = _layer(case)
    row_id = await _seed_case(case)
    await _freeze()
    execute_fn, calls = _recorder()
    with ExitStack() as stack:
        _patches(execute_fn, stack)
        stack.enter_context(patch.object(ParkHolds, "clear", new=AsyncMock(return_value=0)))
        with pytest.raises(TransientUpstreamError):
            await _teardown_from_ledgers(str(RES), _transient_reader(), _db_session_factory())
    assert calls == []
    assert await _row(layer, row_id) == _after_park(case)
    stamp = await _stamp(layer, row_id)
    assert stamp is not None and stamp > datetime.now(timezone.utc)

    assert await _manual_retry() == {str(row_id): "in_progress"}
    stats = await _tick(execute_fn)
    assert calls == []
    assert stats["rows_due"] == 0

    assert row_id not in await _due_ids(layer, now=stamp - timedelta(microseconds=1))
    assert row_id in await _due_ids(layer, now=stamp)

    async with TestSessionLocal() as s:
        row = await s.get(MODEL[layer], row_id)
        row.claimed_until = datetime.now(timezone.utc) - timedelta(seconds=1)
        await s.commit()
    stats = await _tick(execute_fn)
    assert calls == ["login", RELEASE_ACTION[layer], "logout"]
    assert stats["released"] == 1
    assert (await _row(layer, row_id))[:2] == ("RELEASED", "RELEASED")


@pytest.mark.parametrize("case", CASES)
async def test_a_cancelled_teardown_clears_the_holds_it_wrote(case):
    """The teardown task is cancelled while its removal of the held row is inside the
    driver call (a shutdown, a handler timeout). The cancellation goes on, and on its
    way out the teardown clears its hold: the row is left parked, unclaimed, and due
    for the next tick."""
    import asyncio

    layer = _layer(case)
    row_id = await _seed_case(case)
    await _freeze()
    entered = asyncio.Event()
    observed: dict = {}

    async def _driver(
        driver_path,
        action,
        context,
        password_keys,
        method_kwargs=None,
        *,
        device_id,
        clearance=None,
    ):
        if action == RELEASE_ACTION[layer]:
            observed["stamp"] = await _stamp(layer, row_id)
            entered.set()
            await asyncio.Event().wait()  # only the cancellation ends this call
        return True, 1, None, SUCCESS

    execute_fn, _calls = _recorder()
    with ExitStack() as stack:
        reader = _patches(execute_fn, stack)
        stack.enter_context(
            patch("app.services.nats_consumer._run_driver_with_retry", side_effect=_driver)
        )
        task = asyncio.create_task(_teardown_from_ledgers(str(RES), reader, _db_session_factory()))
        await asyncio.wait_for(entered.wait(), 30)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 30)

    assert observed["stamp"] is not None, "the row was held inside its removal"
    assert await _row(layer, row_id) == _after_park(case)
    assert await _stamp(layer, row_id) is None
    assert row_id in await _due_ids(layer)


@pytest.mark.parametrize("layer", ["l1", "l2", "l3"])
async def test_the_teardowns_clear_leaves_a_stamp_it_did_not_write(layer):
    """The clear is a compare-and-swap on the exact stamp the park wrote. Here the row's
    stamp is replaced after the park (a later claim, after the hold was cleared or had
    expired), then the teardown raises: its clear finds one hold recorded, clears no
    row, and the later stamp stays."""
    from datetime import datetime, timedelta, timezone

    from app.services.wiring.upstream import TransientUpstreamError
    from app.services.wiring_claim import ParkHolds

    row_id = await _seed(layer, "FAILED", "ACTIVE")
    await _freeze()
    later = datetime.now(timezone.utc) + timedelta(hours=1)

    async def _replace_the_stamp():
        async with TestSessionLocal() as s:
            row = await s.get(MODEL[layer], row_id)
            row.claimed_until = later
            await s.commit()

    real_clear = ParkHolds.clear
    cleared: list[tuple[int, int]] = []

    async def _clear(self, get_db_session):
        count = await real_clear(self, get_db_session)
        cleared.append((len(self.held), count))
        return count

    execute_fn, calls = _recorder()
    with ExitStack() as stack:
        _patches(execute_fn, stack)
        stack.enter_context(patch.object(ParkHolds, "clear", new=_clear))
        with pytest.raises(TransientUpstreamError):
            await _teardown_from_ledgers(
                str(RES), _transient_reader(_replace_the_stamp), _db_session_factory()
            )
    assert calls == []
    assert cleared == [(1, 0)]
    assert await _stamp(layer, row_id) == later


async def test_a_teardown_clears_the_hold_its_release_did_not_reach():
    """The teardown's removal of a held L2 row succeeds, but another writer re-pointed
    the row to another allocation during the driver call, so the release (which acts
    only on the allocation it removed) matches nothing and the row stays FAILED. The
    teardown returned normally, and its clear still sets the hold back to null, so the
    row's own pending removal is due for the next tick rather than after the hold's
    budget."""
    row_id = await _seed("l2", "FAILED", "ACTIVE")
    await _freeze()
    other = await _allocation(vlan=VLAN + 1)

    async def _driver(
        driver_path,
        action,
        context,
        password_keys,
        method_kwargs=None,
        *,
        device_id,
        clearance=None,
    ):
        if action == "remove_from_vlan":
            async with TestSessionLocal() as s:
                (await s.get(L2PortAssignment, row_id)).vlan_assignment_id = other
                await s.commit()
        return True, 1, None, SUCCESS

    execute_fn, _calls = _recorder()
    with ExitStack() as stack:
        reader = _patches(execute_fn, stack)
        stack.enter_context(
            patch("app.services.nats_consumer._run_driver_with_retry", side_effect=_driver)
        )
        await _teardown_from_ledgers(str(RES), reader, _db_session_factory())
    assert (await _row("l2", row_id))[:2] == ("FAILED", "RELEASED")
    assert await _stamp("l2", row_id) is None
    assert row_id in await _due_ids("l2")


async def test_a_teardown_clear_that_fails_is_logged_and_raises_nothing(caplog):
    """A clear whose database write fails logs one line with the class name and the
    action `park_hold_clear_failed`, answers 0, and raises nothing, so the
    teardown's own outcome (often an exception being raised) is not replaced; the
    holds then expire by time."""
    import logging
    from datetime import datetime, timezone

    from app.services.wiring_claim import ParkHolds

    holds = ParkHolds()
    holds.record(L1ConnectionAssignment, uuid.uuid4(), datetime.now(timezone.utc))

    class _Broken:
        async def __aenter__(self):
            raise ConnectionResetError("database gone")

        async def __aexit__(self, *args):
            return False

    with caplog.at_level(logging.ERROR, logger="app.services.wiring_claim"):
        assert await holds.clear(lambda: _Broken()) == 0
    (record,) = [r for r in caplog.records if getattr(r, "action", None)]
    assert record.action == "park_hold_clear_failed"
    assert record.error_class == "ConnectionResetError"
    assert "database gone" not in record.getMessage()


@pytest.mark.parametrize("layer", ["l1", "l2", "l3"])
async def test_a_failed_teardown_removal_clears_the_hold_for_the_next_tick(layer):
    """The teardown's removal fails: its failure write (by key) clears the park's hold,
    so the row is due for the very next tick, which removes it, rather than after a
    whole claim budget."""
    row_id = await _seed(layer, "FAILED", "ACTIVE")
    failing, _ = _recorder(fail={RELEASE_ACTION[layer]})
    await _terminal_event(failing)
    assert (await _row(layer, row_id))[:2] == ("FAILED", "RELEASED")
    assert await _stamp(layer, row_id) is None
    assert row_id in await _due_ids(layer)

    execute_fn, calls = _recorder()
    stats = await _tick(execute_fn)
    assert calls == ["login", RELEASE_ACTION[layer], "logout"]
    assert stats["released"] == 1
    assert (await _row(layer, row_id))[:2] == ("RELEASED", "RELEASED")


async def _park(layer: str, row_id, *, hold: bool):
    """The layer's park, as the teardown and the reconcile call it (`hold`: a fresh
    ParkHolds, no `hold_budget`, so the park's own default) or as the retry channels do
    (no ledger). Answers (the park's answer, the ledger)."""
    from app.services.l1_assignment_service import park_stale_l1_build
    from app.services.l2_membership_service import park_stale_l2_build
    from app.services.route_service import park_stale_route_build
    from app.services.wiring_claim import ParkHolds

    park = {"l1": park_stale_l1_build, "l2": park_stale_l2_build, "l3": park_stale_route_build}
    holds = ParkHolds() if hold else None
    async with TestSessionLocal() as s:
        return await park[layer](s, row_id, "parked", hold=holds), holds


@pytest.mark.parametrize("prior", ["never_claimed", "claim_expired"])
@pytest.mark.parametrize("hold", [True, False], ids=["holding_pass", "retry_channels"])
@pytest.mark.parametrize("layer", ["l1", "l2", "l3"])
async def test_only_a_holding_park_keeps_the_row_held(layer, hold, prior):
    """A park with `hold` (the teardown's and, since #1823, the reconcile's) stamps now
    plus the hold budget (here the park's default, one row's) over an unclaimed row,
    never claimed or expired, and records the row and that exact stamp in the pass's
    ledger; a park without it (the retry channels' stale park) clears the stamp, as
    since #817. Both park the row FAILED intended RELEASED, attempts 0, with the reason
    given."""
    from datetime import datetime, timedelta, timezone

    expired = datetime.now(timezone.utc) - timedelta(minutes=1)
    row_id = await _seed(
        layer, "FAILED", "ACTIVE", claimed_until=expired if prior == "claim_expired" else None
    )
    before = datetime.now(timezone.utc)
    parked, holds = await _park(layer, row_id, hold=hold)
    after = datetime.now(timezone.utc)
    assert parked is not None and parked.id == row_id
    assert await _row(layer, row_id) == ("FAILED", "RELEASED", 0, "parked")
    stamp = await _stamp(layer, row_id)
    if hold:
        assert stamp is not None
        assert before + _hold_budget(layer) <= stamp <= after + _hold_budget(layer)
        assert holds.held == [(MODEL[layer], row_id, stamp)]
    else:
        assert stamp is None


async def test_an_l3_holding_park_is_held_for_the_deprovision_of_its_routes():
    """With no `hold_budget` (the reconcile's park, at the pin's own step), an L3 pin's
    hold is sized as a retry's claim of the same deprovision: the pin's recorded routes
    (here ten, 19 minutes at the defaults), not one row's three actions. The teardown
    passes one switch's walk instead and renews it switch by switch (issue #1823)."""
    from datetime import datetime, timezone

    from app.services.wiring_claim import claim_budget, l3_pin_claim_budget

    routes = [{"destination": f"10.8.{i}.0/24", "next_hop": "10.8.0.1"} for i in range(10)]
    row_id = await _seed("l3", "FAILED", "ACTIVE")
    async with TestSessionLocal() as s:
        (await s.get(RouteAssignment, row_id)).routes = routes
        await s.commit()
    before = datetime.now(timezone.utc)
    await _park("l3", row_id, hold=True)
    stamp = await _stamp("l3", row_id)
    assert l3_pin_claim_budget(10) > claim_budget()
    assert stamp is not None and stamp >= before + l3_pin_claim_budget(10)


async def test_an_l3_teardown_park_of_a_pin_another_pass_holds_clears_its_claim():
    """The L3 teardown parks a pin a retry pass holds for a build, still intended
    ACTIVE (WIRE-TEARDOWN-6, as before #1501). The holder's live claim is cleared as
    before #1814, not replaced by a teardown hold, and nothing is recorded for the
    teardown to clear, so the holder's partial-failure write still lands over the pin
    (WIRE-CLAIM-8's wider condition, section 13)."""
    from datetime import datetime, timedelta, timezone

    held = datetime.now(timezone.utc) + timedelta(minutes=3)
    row_id = await _seed("l3", "FAILED", "ACTIVE", claimed_until=held)
    parked, holds = await _park("l3", row_id, hold=True)
    assert parked is not None and parked.id == row_id
    assert await _row("l3", row_id) == ("FAILED", "RELEASED", 0, "parked")
    assert await _stamp("l3", row_id) is None
    assert holds.held == []


@pytest.mark.parametrize("prior", ["held_by_the_other_teardown", "unclaimed"])
async def test_an_l3_teardown_park_leaves_a_pin_already_intended_released(prior):
    """Two terminal events of one reservation run two teardowns (two replicas); the
    second read the pin intended ACTIVE before the first parked it. The first park
    holds the pin; the second park finds it intended RELEASED and answers None,
    writing nothing: the first teardown's hold, attempts, and reason stay, and the
    second records no hold. So the pin stays off the tick until the first teardown
    settles it. The same holds for a pin another writer moved into the release
    direction with no claim: it is left to the retry channels."""
    from datetime import datetime, timezone

    from app.services.route_service import record_route_failed

    row_id = await _seed("l3", "FAILED", "ACTIVE")
    if prior == "held_by_the_other_teardown":
        await _park("l3", row_id, hold=True)
    else:
        async with TestSessionLocal() as s:
            await record_route_failed(
                s, RES, str(SWITCH["l3"]), [ROUTE], 1, "driver timeout", intended="RELEASED"
            )
    before_row = await _row("l3", row_id)
    before_stamp = await _stamp("l3", row_id)
    assert before_row[:2] == ("FAILED", "RELEASED")

    parked, holds = await _park("l3", row_id, hold=True)
    assert parked is None
    assert holds.held == []
    assert await _row("l3", row_id) == before_row
    assert await _stamp("l3", row_id) == before_stamp
    if prior == "held_by_the_other_teardown":
        assert before_stamp is not None and before_stamp > datetime.now(timezone.utc)
        assert row_id not in await _due_ids("l3")
    else:
        assert before_stamp is None
        assert row_id in await _due_ids("l3")


async def test_a_teardown_that_read_a_pin_another_teardown_then_parked_drives_nothing():
    """Through the real teardown: its read of FAILED pins answers the pin intended
    ACTIVE, and another teardown of the reservation parks and holds it right after that
    read. This teardown's park answers None, so it makes no driver call for the pin
    and leaves the other teardown's hold as it was."""
    from app.services import route_service

    row_id = await _seed("l3", "FAILED", "ACTIVE")
    await _freeze()
    real_read = route_service.failed_route_assignments_for_reservation
    sibling: dict = {}

    async def _read_then_sibling_parks(db, reservation_id):
        rows = await real_read(db, reservation_id)
        assert [r.intended for r in rows] == ["ACTIVE"]
        await _park("l3", row_id, hold=True)
        sibling["stamp"] = await _stamp("l3", row_id)
        return rows

    execute_fn, calls = _recorder()
    with ExitStack() as stack:
        reader = _patches(execute_fn, stack)
        stack.enter_context(
            patch.object(
                route_service,
                "failed_route_assignments_for_reservation",
                new=_read_then_sibling_parks,
            )
        )
        await _teardown_from_ledgers(str(RES), reader, _db_session_factory())
    assert calls == []
    assert await _row("l3", row_id) == ("FAILED", "RELEASED", 0, "parked")
    assert sibling["stamp"] is not None
    assert await _stamp("l3", row_id) == sibling["stamp"]


async def test_the_teardown_leaves_an_owed_l2_row_a_retry_pass_holds():
    """An L2 row owing a lost join's removal that a retry pass holds is left to that
    pass, as a held build is on L1 and L2: the teardown makes no driver call for it
    and changes none of its values, the claim included."""
    from datetime import datetime, timedelta, timezone

    from app.services.l2_membership_service import JOIN_UNDO_PENDING_REMOVAL

    held = datetime.now(timezone.utc) + timedelta(minutes=3)
    row_id = await _seed(
        "l2",
        "FAILED",
        "RELEASED",
        attempts=2,
        last_error=JOIN_UNDO_PENDING_REMOVAL,
        claimed_until=held,
    )
    await _freeze()
    execute_fn, calls = _recorder()
    await _teardown(execute_fn)
    assert "remove_from_vlan" not in calls
    assert await _row("l2", row_id) == ("FAILED", "RELEASED", 2, JOIN_UNDO_PENDING_REMOVAL)
    assert await _stamp("l2", row_id) == held


@pytest.mark.parametrize("hold", [True, False], ids=["teardown", "other_callers"])
async def test_an_l2_park_of_a_row_already_in_the_release_direction(hold):
    """A FAILED L2 row another writer moved into the release direction before the park
    (here a lost join's owed removal) keeps its direction, attempts, and reason. The
    teardown removes it all the same, so its park leaves it held; any other park
    writes nothing."""
    from datetime import datetime, timezone

    from app.services.l2_membership_service import JOIN_UNDO_PENDING_REMOVAL

    row_id = await _seed(
        "l2", "FAILED", "RELEASED", attempts=2, last_error=JOIN_UNDO_PENDING_REMOVAL
    )
    before = datetime.now(timezone.utc)
    parked, holds = await _park("l2", row_id, hold=hold)
    assert parked is not None and parked.id == row_id
    assert await _row("l2", row_id) == ("FAILED", "RELEASED", 2, JOIN_UNDO_PENDING_REMOVAL)
    stamp = await _stamp("l2", row_id)
    if hold:
        assert stamp is not None and stamp >= before + _hold_budget("l2")
        assert holds.held == [(L2PortAssignment, row_id, stamp)]
    else:
        assert stamp is None
