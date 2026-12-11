"""Every L3 route-pin read and write touches only the pin its key names (the used-ledger rule).

A route pin is keyed by (reservation, switch). Each reader and writer here runs
against a ledger holding, beside the pin it means (or in place of it), a pin of
another reservation on the same switch, a pin of the same reservation on another
switch, and where a status decides, a pin of the same key in another status. The
answer and every neighbor are checked: a neighbor is never answered, reused, parked,
reconciled, or written. Where a write runs a compare-and-swap or races a concurrent
insert, the race is run too (WIRE-L3 and WIRE-LEDGER rules in
provisioning-and-wiring.md).
"""

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from app.database import Base
from app.models.route_assignment import RouteAssignment
from app.services.l1_assignment_service import freeze_reservation_wiring
from app.services.route_service import (
    FROZEN_PROVISION_PENDING_REMOVAL,
    all_route_assignments_for_reservation,
    failed_route_assignments_for_reservation,
    get_effective_pinned_routes,
    get_route_assignments,
    possibly_installed_routes,
    record_route_active,
    record_route_failed,
    record_route_reconcile_failed,
    record_route_reconciled,
    release_route_membership,
    release_unapplied_route_pin,
    route_needs_remove,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

test_engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(test_engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def setup_db():
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


RES = uuid.uuid4()
RES_2 = uuid.uuid4()
SW = uuid.uuid4()
SW_2 = uuid.uuid4()
KEY = (RES, SW)
NEIGHBOR_KEYS = {"other-reservation": (RES_2, SW), "other-switch": (RES, SW_2)}


def _route(n):
    return {"destination": f"10.{n}.0.0/24", "next_hop": f"192.168.{n}.1", "interface": f"eth{n}"}


OLD = [_route(1)]
NEW = [_route(2)]
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


async def _seed(key, status, *, routes=None, intended=None, attempts=0, last_error=None, at=None):
    res, sw = key
    async with TestSessionLocal() as s:
        row = RouteAssignment(
            reservation_id=res,
            device_id=sw,
            routes=OLD if routes is None else routes,
            status=status,
            intended=intended or ("RELEASED" if status == "RELEASED" else "ACTIVE"),
            attempts=attempts,
            last_error=last_error,
            released_at=T0 if status == "RELEASED" else None,
        )
        if at is not None:
            row.created_at = at
        s.add(row)
        await s.commit()
        await s.refresh(row)
        return row.id


async def _seed_neighbors(status, **kwargs):
    return {name: await _seed(key, status, **kwargs) for name, key in NEIGHBOR_KEYS.items()}


async def _snapshot(ids):
    async with TestSessionLocal() as s:
        out = {}
        for name, row_id in ids.items():
            r = await s.get(RouteAssignment, row_id)
            out[name] = (r.status, r.intended, r.attempts, r.last_error, r.routes)
        return out


async def _rows_of_key(key=KEY):
    async with TestSessionLocal() as s:
        rows = (await s.execute(select(RouteAssignment))).scalars().all()
    return [r for r in rows if (r.reservation_id, r.device_id) == key]


# --- readers ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "intended", "expected"),
    [
        (None, None, False),
        ("FAILED", "ACTIVE", False),
        ("RELEASED", "RELEASED", False),
        ("FAILED", "RELEASED", True),
        ("ACTIVE", "ACTIVE", True),
    ],
    ids=["no-pin", "failed-build", "released", "failed-release", "active"],
)
async def test_route_needs_remove_is_true_only_for_a_pin_believed_installed(
    status, intended, expected
):
    await _seed_neighbors("ACTIVE")
    if status is not None:
        await _seed(KEY, status, intended=intended)
    async with TestSessionLocal() as s:
        assert await route_needs_remove(s, RES, SW) is expected


async def test_possibly_installed_routes_reads_only_the_keys_own_failed_pin():
    await _seed_neighbors("FAILED", routes=NEW)
    async with TestSessionLocal() as s:
        assert await possibly_installed_routes(s, RES, SW) == []
    await _seed(KEY, "FAILED", routes=OLD)
    async with TestSessionLocal() as s:
        assert await possibly_installed_routes(s, RES, SW) == OLD


async def test_the_effective_pin_is_the_keys_own_live_pin():
    await _seed_neighbors("ACTIVE", routes=NEW)
    await _seed(KEY, "RELEASED", routes=NEW)
    async with TestSessionLocal() as s:
        assert await get_effective_pinned_routes(s, RES, SW) is None
    await _seed(KEY, "FAILED", routes=OLD)
    async with TestSessionLocal() as s:
        assert await get_effective_pinned_routes(s, RES, SW) == OLD


async def test_the_effective_pin_of_a_key_with_an_active_and_a_failed_row_is_the_failed_rows():
    """Pins what the function RETURNS TODAY, not what its comment says. One key can
    hold an ACTIVE and a FAILED pin at once (the one-pin index covers ACTIVE rows
    only). The query orders the string `status` descending, which puts FAILED before
    ACTIVE, so the FAILED row's routes are returned; the product comment on that
    ORDER BY says "ACTIVE before FAILED", which disagrees. That disagreement is
    being filed as a defect; until it is decided, this test fails on a change in
    either direction, so the decision is made on purpose."""
    await _seed(KEY, "ACTIVE", routes=OLD)
    await _seed(KEY, "FAILED", routes=NEW)
    async with TestSessionLocal() as s:
        assert await get_effective_pinned_routes(s, RES, SW) == NEW


async def test_the_reservation_listings_hold_only_its_rows_in_creation_order():
    late = await _seed((RES, SW), "FAILED", at=T0 + timedelta(minutes=2))
    early = await _seed((RES, SW_2), "FAILED", at=T0)
    active = await _seed((RES, uuid.uuid4()), "ACTIVE", at=T0 + timedelta(minutes=1))
    await _seed((RES_2, SW), "FAILED", at=T0 - timedelta(minutes=1))
    await _seed((RES_2, SW_2), "ACTIVE", at=T0 - timedelta(minutes=1))
    async with TestSessionLocal() as s:
        every = [r.id for r in await all_route_assignments_for_reservation(s, RES)]
        failed = [r.id for r in await failed_route_assignments_for_reservation(s, RES)]
        active_rows = [r.id for r in await get_route_assignments(s, str(RES))]
    assert every == [early, active, late]
    assert failed == [early, late]
    assert active_rows == [active]


# --- record_route_active ----------------------------------------------------------


async def test_a_provision_returns_and_reuses_only_its_own_pin():
    """Another key's ACTIVE pin is never answered as already active, another key's
    FAILED pin and this key's RELEASED pin are never reused: a new ACTIVE pin is
    written with the routes given."""
    neighbors = await _seed_neighbors("ACTIVE")
    neighbors |= {f"{k}-failed": v for k, v in (await _seed_neighbors("FAILED")).items()}
    neighbors["released"] = await _seed(KEY, "RELEASED")
    before = await _snapshot(neighbors)
    async with TestSessionLocal() as s:
        row = await record_route_active(s, RES, SW, NEW)
    assert row.id not in neighbors.values()
    assert (row.status, row.intended, row.routes) == ("ACTIVE", "ACTIVE", NEW)
    assert await _snapshot(neighbors) == before


async def test_a_provision_over_its_own_failed_pin_settles_that_pin_active():
    own = await _seed(KEY, "FAILED", intended="RELEASED", attempts=2, last_error="old")
    async with TestSessionLocal() as s:
        row = await record_route_active(s, RES, SW, NEW)
    assert row.id == own
    assert (row.status, row.intended, row.routes, row.last_error, row.released_at) == (
        "ACTIVE",
        "ACTIVE",
        NEW,
        None,
        None,
    )
    async with TestSessionLocal() as s:
        stored = await s.get(RouteAssignment, own)
    assert (stored.status, stored.intended, stored.last_error) == ("ACTIVE", "ACTIVE", None)


async def test_a_provision_on_a_frozen_reservation_parks_only_its_own_key():
    neighbors = await _seed_neighbors("FAILED")
    neighbors["released"] = await _seed(KEY, "RELEASED")
    before = await _snapshot(neighbors)
    async with TestSessionLocal() as s:
        await freeze_reservation_wiring(s, RES)
    async with TestSessionLocal() as s:
        row = await record_route_active(s, RES, SW, NEW)
    assert row.id not in neighbors.values()
    assert (row.status, row.intended, row.attempts, row.last_error, row.routes) == (
        "FAILED",
        "RELEASED",
        0,
        FROZEN_PROVISION_PENDING_REMOVAL,
        NEW,
    )
    assert row.created_at is not None
    assert await _snapshot(neighbors) == before


async def test_a_provision_that_loses_the_insert_race_answers_the_winning_pin():
    """A concurrent writer pins the key ACTIVE between the provision's lookup and its
    insert: the insert fails on the one-ACTIVE-pin index and the provision answers
    the winner, never another key's ACTIVE pin. The winner lands right after the
    provision's first read of the route table (its existing-pin lookup), whatever
    else the provision reads before it inserts."""
    neighbors = await _seed_neighbors("ACTIVE")
    neighbors["released"] = await _seed(KEY, "RELEASED")
    winner = {}

    async with TestSessionLocal() as s:
        real_execute = s.execute

        async def execute_then_concurrent_pin(statement, *args, **kwargs):
            result = await real_execute(statement, *args, **kwargs)
            reads_pins = getattr(statement, "is_select", False) and any(
                getattr(f, "name", None) == RouteAssignment.__tablename__
                for f in statement.get_final_froms()
            )
            if reads_pins and not winner:
                winner["id"] = await _seed(KEY, "ACTIVE", routes=OLD)
            return result

        with patch.object(s, "execute", new=execute_then_concurrent_pin):
            row = await record_route_active(s, RES, SW, NEW)
    assert "id" in winner, "the provision never read the route table"
    assert row is not None
    assert row.id == winner["id"] and row.id not in neighbors.values()
    assert (row.status, row.routes) == ("ACTIVE", OLD)


# --- the reconcile writes -----------------------------------------------------------


async def test_a_reconcile_writes_only_its_own_active_pin():
    neighbors = await _seed_neighbors("ACTIVE", routes=OLD)
    neighbors["failed"] = await _seed(KEY, "FAILED", routes=OLD)
    before = await _snapshot(neighbors)
    async with TestSessionLocal() as s:
        assert await record_route_reconciled(s, RES, SW, NEW, OLD) is None
    async with TestSessionLocal() as s:
        assert await record_route_reconcile_failed(s, RES, SW, 2, "boom", OLD) is None
    assert await _snapshot(neighbors) == before


# --- record_route_failed --------------------------------------------------------------


async def test_a_release_failure_by_key_writes_only_its_own_pin_with_its_values():
    neighbors = await _seed_neighbors("FAILED", attempts=1, last_error="old")
    before = await _snapshot(neighbors)
    async with TestSessionLocal() as s:
        row = await record_route_failed(s, RES, SW, NEW, 3, "remove failed", intended="RELEASED")
    assert row.id not in neighbors.values()
    assert (row.status, row.intended, row.attempts, row.last_error, row.routes) == (
        "FAILED",
        "RELEASED",
        3,
        "remove failed",
        NEW,
    )
    assert await _snapshot(neighbors) == before


async def test_a_repeat_release_failure_by_key_accumulates_its_attempts():
    await _seed(KEY, "FAILED", intended="RELEASED", attempts=2)
    async with TestSessionLocal() as s:
        row = await record_route_failed(s, RES, SW, None, 3, "remove failed", intended="RELEASED")
    assert (row.attempts, row.last_error, row.routes) == (5, "remove failed", OLD)


async def test_a_failure_by_row_identity_writes_only_that_pin():
    target = await _seed(KEY, "FAILED", intended="RELEASED", attempts=1)
    neighbors = await _seed_neighbors("FAILED", intended="RELEASED", attempts=1, last_error="old")
    before = await _snapshot(neighbors)
    async with TestSessionLocal() as s:
        row = await record_route_failed(
            s, RES, SW, None, 3, "remove failed", intended="RELEASED", row_id=target
        )
    assert row.id == target
    assert (row.attempts, row.last_error) == (4, "remove failed")
    assert await _snapshot(neighbors) == before


# --- release ------------------------------------------------------------------------


async def test_an_unapplied_pin_release_frees_only_its_own_empty_failed_pin():
    neighbors = await _seed_neighbors("FAILED", routes=[])
    neighbors["active"] = await _seed(KEY, "ACTIVE", routes=[])
    before = await _snapshot(neighbors)
    async with TestSessionLocal() as s:
        assert await release_unapplied_route_pin(s, RES, SW) is None
    assert await _snapshot(neighbors) == before


async def test_releasing_a_membership_answers_the_released_pin():
    own = await _seed(KEY, "ACTIVE")
    async with TestSessionLocal() as s:
        row = await release_route_membership(s, RES, SW)
    assert row is not None and row.id == own
    assert (row.status, row.intended) == ("RELEASED", "RELEASED")


# --- through the real route ---------------------------------------------------------


async def test_the_wiring_status_route_lists_only_the_reservations_rows_in_creation_order():
    """GET /internal/reservations/{id}/wiring-status reads the L2 and L3 ledgers
    through the reservation listings: another reservation's rows never appear, and
    each layer's rows come in creation order whatever order they were written in."""
    from app.database import get_db
    from app.main import app
    from app.models.l2_port_assignment import L2PortAssignment
    from app.models.vlan_assignment import VlanAssignment
    from httpx import ASGITransport, AsyncClient

    async with TestSessionLocal() as s:
        va = VlanAssignment(
            reservation_id=RES,
            fabric_id=uuid.uuid4(),
            vlan_id=100,
            switch_device_ids=[str(SW)],
            defined_switch_ids=[str(SW)],
            status="ACTIVE",
        )
        s.add(va)
        await s.commit()
        await s.refresh(va)
        l2 = {}
        for name, res, port, minute in [
            ("late", RES, "0/0/2", 2),
            ("early", RES, "0/0/1", 0),
            ("foreign", RES_2, "0/0/3", -1),
        ]:
            row = L2PortAssignment(
                reservation_id=res,
                vlan_assignment_id=va.id,
                switch_device_id=SW,
                port=port,
                status="ACTIVE",
                intended="ACTIVE",
                created_at=T0 + timedelta(minutes=minute),
            )
            s.add(row)
            await s.commit()
            l2[name] = str(row.id)
    l3_late = await _seed((RES, SW), "ACTIVE", at=T0 + timedelta(minutes=2))
    l3_early = await _seed((RES, SW_2), "FAILED", at=T0)
    await _seed((RES_2, SW), "ACTIVE", at=T0 - timedelta(minutes=1))

    async def _db():
        async with TestSessionLocal() as session:
            yield session

    app.dependency_overrides[get_db] = _db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            resp = await ac.get(
                f"/internal/reservations/{RES}/wiring-status",
                headers={"X-Internal-Token": "test-token"},
            )
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 200
    rows = resp.json()["connections"]
    assert [r["id"] for r in rows if r["layer"] == "l2"] == [l2["early"], l2["late"]]
    assert [r["id"] for r in rows if r["layer"] == "l3"] == [str(l3_early), str(l3_late)]
