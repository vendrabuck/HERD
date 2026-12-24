"""Tests for L2 membership rows in the wiring retry channels (ADR 0009 phase 4, issue #416).

Covers direction-aware reattempt (an ACTIVE-intended FAILED membership retries add_to_vlan,
a RELEASED-intended one retries remove_from_vlan), the direction-scoped freeze (a build is
refused on a frozen reservation, a release still runs), the cross-reservation supersession
guard, the last-release allocation free, per-layer labeling in a mixed L1+L2 batch, and the
non-retryable pinned-reason classification (no driver call, issue #564).
"""

import logging
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.l2_port_assignment import L2PortAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.models.vlan_assignment import VlanAssignment
from app.services.nats_consumer import WIRING_UNRESOLVABLE_REASON
from app.services.vlan_service import VLAN_MAX, _derive_vlan_id
from app.services.wiring_retry_service import (
    WiringReservationFrozen,
    reattempt_reservation,
    run_wiring_retry_tick,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._driver_audit import FirstAttemptFails, failed_attempt_lines, no_retry_backoff
from tests._ledger_live_key_index import drop_live_key_indexes
from tests._port_clearance import cleared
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


SW_L2 = str(uuid.uuid4())
SW_L1 = str(uuid.uuid4())
DUT = str(uuid.uuid4())
DRIVER_ID = str(uuid.uuid4())
RES_ID = str(uuid.uuid4())
OTHER_RES = str(uuid.uuid4())
FABRIC = uuid.uuid4()

# RES_ID is drawn fresh each session (uuid4 reads os.urandom, which the pytest-randomly
# seed does not cover), and so are the numbers derived from it: the preferred number a
# fresh allocation of RES_ID takes, and the number _seed_released_alloc gives its
# released allocation. A number another reservation holds "in another number" is chosen
# here to differ from both; a literal (777) met the released number whenever RES_ID's
# preferred number was 776, about one session in 4093.
PREFERRED_VLAN = _derive_vlan_id(RES_ID)
RELEASED_VLAN = PREFERRED_VLAN + 1 if PREFERRED_VLAN < VLAN_MAX else PREFERRED_VLAN - 1
OTHER_VLAN = next(n for n in (777, 778, 779) if n not in (PREFERRED_VLAN, RELEASED_VLAN))

SWITCH_DATA = {
    "id": SW_L2,
    "name": "L2",
    "template_id": "tmpl-1",
    "driver_id": DRIVER_ID,
    "driver_sha256": "sha",
    "driver_filename": "driver.zip",
    "connection_type": "Layer 2 Switch",
    "field_data": {"ip": "10.0.0.1"},
}
L1_SWITCH_DATA = {**SWITCH_DATA, "id": SW_L1, "name": "L1", "connection_type": "Layer 1 Switch"}
TEMPLATE_DATA = {"id": "tmpl-1", "name": "L2 Template", "sections": []}
SUCCESS_RESULT = {"success": True, "output": {"result": True}, "error": None, "duration_ms": 5}


def _fork_wire(device_a, port_a, device_b, port_b, edge_key=None):
    return {
        "device_a_id": device_a,
        "port_a": port_a,
        "device_b_id": device_b,
        "port_b": port_b,
        "layer": "L1",
        "physical_connection_id": None,
        "edge_key": edge_key,
    }


# The build-intent revalidation (issue #491) fetches cabling's intended set before any
# build-direction reattempt; the default fork keeps every seeded build intended: the
# (SW_L2, 0/0/1) membership plus an (a1, a2) L1 pair on SW_L1 for the mixed-batch test.
DEFAULT_FORK_WIRES = [
    _fork_wire(DUT, "eth0", SW_L2, "0/0/1"),
    _fork_wire(str(uuid.uuid4()), "eth0", SW_L1, "a1", edge_key="e1"),
    _fork_wire(SW_L1, "a2", str(uuid.uuid4()), "eth0", edge_key="e1"),
]


def _recorder(fail=None):
    fail = fail or set()
    calls = []

    def execute_fn(driver_path, action, context, **kwargs):
        mk = kwargs.get("method_kwargs") or {}
        calls.append((action, mk.get("port")))
        if (action, mk.get("port")) in fail:
            return {"success": False, "output": None, "error": "boom", "duration_ms": 1}
        return SUCCESS_RESULT

    return execute_fn, calls


def _patches(execute_fn, fork_wires=None):
    async def _device(device_id, client=None):
        if str(device_id) == SW_L2:
            return SWITCH_DATA
        if str(device_id) == SW_L1:
            return L1_SWITCH_DATA
        # Wire far ends resolve as plain servers so the revalidation derivations work.
        return {"id": str(device_id), "name": "dut", "connection_type": "Server", "field_data": {}}

    from contextlib import ExitStack

    stack = ExitStack()
    for p in [
        patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/driver")),
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute_fn),
    ]:
        stack.enter_context(p)
    # The upstream reads: `with _patches(...) as up` hands `up.reader` to the code.
    stack.reader = StubUpstreamReader(
        devices=_device,
        templates=always(TEMPLATE_DATA),
        fork_intents=always(DEFAULT_FORK_WIRES if fork_wires is None else fork_wires),
    )
    return stack


async def _seed_alloc(reservation_id=RES_ID, vlan_id=100, sids=None, defined=None):
    async with TestSessionLocal() as s:
        va = VlanAssignment(
            reservation_id=uuid.UUID(reservation_id),
            fabric_id=FABRIC,
            vlan_id=vlan_id,
            switch_device_ids=sids or [SW_L2],
            defined_switch_ids=defined or [],
            created_switch_ids=defined or [],
            status="ACTIVE",
        )
        s.add(va)
        await s.commit()
        await s.refresh(va)
        return va.id


async def _seed_l2_failed(port, intended, va_id, *, reservation_id=RES_ID, attempts=3, err="boom"):
    async with TestSessionLocal() as s:
        row = L2PortAssignment(
            reservation_id=uuid.UUID(reservation_id),
            vlan_assignment_id=va_id,
            switch_device_id=uuid.UUID(SW_L2),
            port=port,
            status="FAILED",
            intended=intended,
            attempts=attempts,
            last_error=err,
        )
        s.add(row)
        await s.commit()
        await s.refresh(row)
        return row.id


async def _seed_l2_active(port, va_id, *, reservation_id=RES_ID):
    async with TestSessionLocal() as s:
        row = L2PortAssignment(
            reservation_id=uuid.UUID(reservation_id),
            vlan_assignment_id=va_id,
            switch_device_id=uuid.UUID(SW_L2),
            port=port,
            status="ACTIVE",
            intended="ACTIVE",
        )
        s.add(row)
        await s.commit()
        await s.refresh(row)
        return row.id


async def _seed_state(frozen=False):
    async with TestSessionLocal() as s:
        s.add(ReservationWiringState(reservation_id=uuid.UUID(RES_ID), frozen=frozen))
        await s.commit()


async def _l2_row(row_id):
    async with TestSessionLocal() as s:
        return (
            await s.execute(select(L2PortAssignment).where(L2PortAssignment.id == row_id))
        ).scalar_one()


# --- direction-aware reattempt ---


async def test_build_direction_retry_drives_add_and_ends_active():
    va = await _seed_alloc()
    rid = await _seed_l2_failed("0/0/1", "ACTIVE", va)
    execute_fn, calls = _recorder()
    with _patches(execute_fn) as up:
        result = await reattempt_reservation(RES_ID, _db_session_factory(), reader=up.reader)
    assert ("add_to_vlan", "0/0/1") in calls
    row = await _l2_row(rid)
    assert row.status == "ACTIVE"
    out = result["results"][0]
    assert out["outcome"] == "reconnected"
    assert out["layer"] == "l2"
    assert out["port"] == "0/0/1"
    assert out["vlan"] == 100


async def test_release_direction_retry_drives_remove_and_frees_last_allocation():
    va = await _seed_alloc()
    rid = await _seed_l2_failed("0/0/1", "RELEASED", va)
    execute_fn, calls = _recorder()
    with _patches(execute_fn) as up:
        result = await reattempt_reservation(RES_ID, _db_session_factory(), reader=up.reader)
    assert ("remove_from_vlan", "0/0/1") in calls
    row = await _l2_row(rid)
    assert row.status == "RELEASED"
    assert result["results"][0]["outcome"] == "released"
    # The last membership left, so its allocation is freed.
    async with TestSessionLocal() as s:
        active = (
            (await s.execute(select(VlanAssignment).where(VlanAssignment.status == "ACTIVE")))
            .scalars()
            .all()
        )
    assert active == []


async def test_release_retry_repeat_failure_stays_failed_released():
    va = await _seed_alloc()
    rid = await _seed_l2_failed("0/0/1", "RELEASED", va, attempts=2)
    execute_fn, _calls = _recorder(fail={("remove_from_vlan", "0/0/1")})
    with _patches(execute_fn) as up:
        result = await reattempt_reservation(RES_ID, _db_session_factory(), reader=up.reader)
    row = await _l2_row(rid)
    assert row.status == "FAILED"
    assert row.intended == "RELEASED"
    assert row.attempts > 2, "attempts accumulate on repeat failure"
    assert result["results"][0]["outcome"] == "still_failed"


async def test_retry_non_retryable_pinned_reason_makes_no_driver_call():
    """A FAILED L2 membership with a pinned reason is reported not_retryable without a
    driver call (issue #564, mirroring the L1 coverage in test_wiring_retry_service.py)."""
    va = await _seed_alloc()
    rid = await _seed_l2_failed("0/0/1", "ACTIVE", va, attempts=0, err=WIRING_UNRESOLVABLE_REASON)
    execute_fn, calls = _recorder()
    with _patches(execute_fn) as up:
        result = await reattempt_reservation(RES_ID, _db_session_factory(), reader=up.reader)
    assert calls == [], "no driver call for a non-retryable intent"
    row = await _l2_row(rid)
    assert row.status == "FAILED"
    assert result["results"] == [
        {
            "id": str(rid),
            "switch_device_id": SW_L2,
            "port": "0/0/1",
            "vlan_assignment_id": str(va),
            "outcome": "not_retryable",
            "status": "FAILED",
            "attempts": 0,
            "last_error": WIRING_UNRESOLVABLE_REASON,
            "layer": "l2",
            "vlan": None,
        }
    ]


# --- frozen direction scoping ---


async def test_frozen_pure_build_l2_raises():
    va = await _seed_alloc()
    await _seed_l2_failed("0/0/1", "ACTIVE", va)
    await _seed_state(frozen=True)
    execute_fn, calls = _recorder()
    with _patches(execute_fn) as up:
        with pytest.raises(WiringReservationFrozen):
            await reattempt_reservation(RES_ID, _db_session_factory(), reader=up.reader)
    assert calls == [], "no driver call for a frozen pure-build retry"


async def test_frozen_processes_release_reports_build_frozen():
    va = await _seed_alloc()
    build_id = await _seed_l2_failed("0/0/1", "ACTIVE", va)
    release_id = await _seed_l2_failed("0/0/2", "RELEASED", va)
    await _seed_state(frozen=True)
    execute_fn, calls = _recorder()
    with _patches(execute_fn) as up:
        result = await reattempt_reservation(RES_ID, _db_session_factory(), reader=up.reader)
    outcomes = {r["id"]: r["outcome"] for r in result["results"]}
    assert outcomes[str(build_id)] == "frozen"
    assert outcomes[str(release_id)] == "released"
    assert ("add_to_vlan", "0/0/1") not in calls, "the build is not driven on a frozen reservation"
    assert ("remove_from_vlan", "0/0/2") in calls


# --- supersession ---


async def test_release_superseded_settles_without_driver_call():
    va1 = await _seed_alloc()
    va2 = await _seed_alloc(reservation_id=OTHER_RES, vlan_id=200)
    rid = await _seed_l2_failed("0/0/1", "RELEASED", va1)
    # Another reservation now holds the same (switch, port) ACTIVE: the port was reclaimed.
    await _seed_l2_active("0/0/1", va2, reservation_id=OTHER_RES)
    execute_fn, calls = _recorder()
    with _patches(execute_fn) as up:
        result = await reattempt_reservation(RES_ID, _db_session_factory(), reader=up.reader)
    assert calls == [], "no driver call: the re-wire already removed the old membership"
    assert result["results"][0]["outcome"] == "superseded"
    row = await _l2_row(rid)
    assert row.status == "RELEASED"
    # Issue #479: the superseded row was its allocation's last membership, and the
    # settlement path (not only _apply_l2_memberships) must free the allocation.
    async with TestSessionLocal() as s:
        va_row = await s.get(VlanAssignment, va1)
        assert va_row.status == "RELEASED"


# --- mixed L1 + L2 batch, per-layer labeling ---


async def test_tick_labels_layers_and_counts_per_layer(monkeypatch):
    monkeypatch.setattr("app.config.settings.wiring_retry_batch_size", 10)
    monkeypatch.setattr("app.config.settings.wiring_retry_max_attempts", 100)
    va = await _seed_alloc()
    await _seed_l2_failed("0/0/1", "ACTIVE", va, attempts=1)
    async with TestSessionLocal() as s:
        s.add(
            L1ConnectionAssignment(
                reservation_id=uuid.UUID(RES_ID),
                switch_device_id=uuid.UUID(SW_L1),
                port_a="a1",
                port_b="a2",
                status="FAILED",
                intended="ACTIVE",
                attempts=1,
                last_error="boom",
            )
        )
        await s.commit()

    execute_fn, _calls = _recorder()
    with _patches(execute_fn) as up:
        stats = await run_wiring_retry_tick(_db_session_factory(), reader=up.reader)

    assert stats["rows_due"] == 2
    assert stats["l1_rows_retried"] == 1
    assert stats["l2_rows_retried"] == 1
    assert stats["rows_retried"] == 2
    assert stats["reconnected"] == 2


# --- nil-allocation build rows re-resolve before driving the driver ---


def _vlan_recorder():
    """(execute_fn, calls): calls records (action, port, vlan_id) for every driver call."""
    calls = []

    def execute_fn(driver_path, action, context, **kwargs):
        mk = kwargs.get("method_kwargs") or {}
        calls.append((action, mk.get("port"), mk.get("vlan_id")))
        return SUCCESS_RESULT

    return execute_fn, calls


async def test_nil_allocation_build_retry_reresolves_and_joins_real_vlan():
    """A build row parked with the nil-UUID allocation (the legacy no-readback park) is
    re-resolved on retry: the driver sees the REAL fabric VLAN, and the row's allocation
    heals to the resolved vlan_assignment (never vlan 0 pointing at the nil allocation)."""
    rid = await _seed_l2_failed("0/0/1", "ACTIVE", uuid.UUID(int=0))
    execute_fn, calls = _vlan_recorder()
    with _patches(execute_fn) as up:
        with patch("app.services.vlan_service.fetch_fabric_id", new=AsyncMock(return_value=FABRIC)):
            result = await reattempt_reservation(RES_ID, _db_session_factory(), reader=up.reader)

    # The fabric's VLAN was allocated fresh by the re-resolution; capture it.
    async with TestSessionLocal() as s:
        va = (
            await s.execute(select(VlanAssignment).where(VlanAssignment.status == "ACTIVE"))
        ).scalar_one()
    add_calls = [c for c in calls if c[0] == "add_to_vlan"]
    assert add_calls, "the retry never drove add_to_vlan"
    assert add_calls[0][2] == va.vlan_id, "the driver saw the resolved VLAN, not 0"
    assert add_calls[0][2] != 0

    row = await _l2_row(rid)
    assert row.status == "ACTIVE"
    assert row.vlan_assignment_id == va.id, "the nil placeholder healed to the real allocation"
    out = result["results"][0]
    assert out["outcome"] == "reconnected"
    assert out["vlan"] == va.vlan_id


async def test_nil_allocation_build_retry_resolution_failure_makes_no_driver_call():
    """When re-resolution fails again, the row is NOT driven: it re-parks FAILED with the
    no-allocation reason and reports still_failed, with zero driver calls for it."""
    rid = await _seed_l2_failed("0/0/1", "ACTIVE", uuid.UUID(int=0), attempts=2)
    execute_fn, calls = _vlan_recorder()
    with _patches(execute_fn) as up:
        # Force re-resolution to yield no allocation for the switch.
        with patch(
            "app.services.nats_consumer._resolve_add_allocations",
            new=AsyncMock(return_value={}),
        ):
            result = await reattempt_reservation(RES_ID, _db_session_factory(), reader=up.reader)

    assert calls == [], "no driver call when the allocation cannot be resolved"
    row = await _l2_row(rid)
    assert row.status == "FAILED"
    assert row.attempts > 2, "attempts accumulate on the re-park"
    assert result["results"][0]["outcome"] == "still_failed"


async def test_nil_allocation_build_retry_fabric_outage_fails_closed():
    """Issue #1003, decision d, on the retry channel: when cabling cannot answer the
    fabric lookup during re-resolution, nothing is allocated and nothing is driven.
    On the manual channel the error propagates (the route maps it to 503). The tick
    catches it for this reservation alone (issue #1204): the row reads back
    still_failed, counted in skipped_upstream, and stays FAILED with its attempts."""
    from app.services.wiring.upstream import TransientUpstreamError

    rid = await _seed_l2_failed("0/0/1", "ACTIVE", uuid.UUID(int=0), attempts=2)
    execute_fn, calls = _vlan_recorder()
    with _patches(execute_fn) as up:
        with patch(
            "app.services.vlan_service.fetch_fabric_id",
            new=AsyncMock(side_effect=TransientUpstreamError("fabric lookup: upstream 503")),
        ):
            with pytest.raises(TransientUpstreamError, match="upstream 503"):
                await reattempt_reservation(RES_ID, _db_session_factory(), reader=up.reader)
        with patch(
            "app.services.vlan_service.fetch_fabric_id",
            new=AsyncMock(side_effect=TransientUpstreamError("fabric lookup: upstream 503")),
        ):
            stats = await run_wiring_retry_tick(_db_session_factory(), reader=up.reader)

    assert calls == [], "no driver call while the fabric is unknown"
    assert stats["rows_due"] == 1, "the tick did pick the row up"
    assert stats["l2_rows_retried"] == 1
    assert stats["still_failed"] == 1
    assert stats["skipped_upstream"] == 1
    row = await _l2_row(rid)
    assert row.status == "FAILED"
    assert row.attempts == 2
    async with TestSessionLocal() as s:
        assert (await s.execute(select(VlanAssignment))).scalars().all() == []


# --- Build-intent revalidation before a build retry (issue #491) ---


async def test_l2_build_intent_gone_parks_and_makes_no_driver_call():
    from app.services.nats_consumer import WIRING_STALE_BUILD_REASON

    va = await _seed_alloc()
    rid = await _seed_l2_failed("0/0/1", "ACTIVE", va, attempts=3)
    execute_fn, calls = _recorder()
    with _patches(execute_fn, fork_wires=[]) as up:
        result = await reattempt_reservation(RES_ID, _db_session_factory(), reader=up.reader)

    assert calls == [], "no driver call for a join whose intent is gone"
    row = await _l2_row(rid)
    assert row.status == "FAILED"
    assert row.intended == "RELEASED", "the direction flipped to the release channel"
    assert row.attempts == 0, "attempts reset: the release direction has not failed yet"
    assert row.last_error == WIRING_STALE_BUILD_REASON
    assert result["results"][0]["outcome"] == "still_failed"


async def test_l2_parked_stale_join_settles_and_frees_allocation_on_next_pass():
    """The #479 chain shape for L2: pass 1 parks the stale join; pass 2 drives the
    remove_from_vlan with the row's recorded VLAN, the row converges RELEASED, and the
    last-free releases the allocation."""
    va = await _seed_alloc()
    rid = await _seed_l2_failed("0/0/1", "ACTIVE", va, attempts=3)
    execute_fn, calls = _recorder()
    with _patches(execute_fn, fork_wires=[]) as up:
        await reattempt_reservation(RES_ID, _db_session_factory(), reader=up.reader)
    with _patches(execute_fn, fork_wires=[]) as up:
        result = await reattempt_reservation(RES_ID, _db_session_factory(), reader=up.reader)

    assert ("remove_from_vlan", "0/0/1") in calls
    assert not any(a == "add_to_vlan" for a, _p in calls)
    row = await _l2_row(rid)
    assert row.status == "RELEASED"
    assert result["results"][0]["outcome"] == "released"
    async with TestSessionLocal() as s:
        va_row = await s.get(VlanAssignment, va)
    assert va_row.status == "RELEASED", "the settled join was its allocation's last member"


async def test_l2_nil_allocation_stale_build_flips_released_and_mints_no_allocation():
    """A nil-allocation build row whose intent is gone is settled BEFORE re-resolution:
    it flips RELEASED directly (no VLAN number exists to remove and the build provably
    never reached the driver), with zero driver calls and NO allocation minted for the
    dead intent (issue #491)."""
    rid = await _seed_l2_failed("0/0/1", "ACTIVE", uuid.UUID(int=0), attempts=3)
    execute_fn, calls = _vlan_recorder()
    with _patches(execute_fn, fork_wires=[]) as up:
        with patch("app.services.vlan_service.fetch_fabric_id", new=AsyncMock(return_value=FABRIC)):
            result = await reattempt_reservation(RES_ID, _db_session_factory(), reader=up.reader)

    assert calls == [], "no driver call and no re-resolution for dead intent"
    row = await _l2_row(rid)
    assert row.status == "RELEASED"
    assert result["results"][0]["outcome"] == "released"
    async with TestSessionLocal() as s:
        vas = (await s.execute(select(VlanAssignment))).scalars().all()
    assert vas == [], "revalidation runs BEFORE re-resolution: no allocation is minted"


async def test_l2_fetch_failure_blocks_builds_but_releases_still_run():
    """An intended-set fetch failure fails closed for the build direction only: the
    build row is left untouched and reports still_failed, while the same reservation's
    release-direction row is still driven (issue #460 philosophy)."""
    from app.services.wiring.upstream import TransientUpstreamError

    va = await _seed_alloc()
    build_id = await _seed_l2_failed("0/0/1", "ACTIVE", va)
    release_id = await _seed_l2_failed("0/0/2", "RELEASED", va)
    execute_fn, calls = _recorder()
    with _patches(execute_fn) as up:
        reader = up.reader.replace(fork_intents=always(TransientUpstreamError("cabling down")))
        result = await reattempt_reservation(RES_ID, _db_session_factory(), reader=reader)

    assert ("add_to_vlan", "0/0/1") not in calls
    assert ("remove_from_vlan", "0/0/2") in calls
    outcomes = {r["id"]: r["outcome"] for r in result["results"]}
    assert outcomes[str(build_id)] == "still_failed"
    assert outcomes[str(release_id)] == "released"
    build_row = await _l2_row(build_id)
    assert build_row.intended == "ACTIVE", "an unverifiable row is left untouched, not parked"
    assert build_row.attempts == 3
    assert build_row.last_error == "boom"


async def test_superseded_settlement_undefines_provably_defined_vlan():
    """Issue #479 + #442: a superseded settlement that last-frees an allocation with
    a provable definition scope drives delete_vlan through the shared release."""
    va1 = await _seed_alloc(defined=[SW_L2])
    va2 = await _seed_alloc(reservation_id=OTHER_RES, vlan_id=200)
    await _seed_l2_failed("0/0/1", "RELEASED", va1)
    await _seed_l2_active("0/0/1", va2, reservation_id=OTHER_RES)
    execute_fn, calls = _recorder()
    with _patches(execute_fn) as up:
        result = await reattempt_reservation(RES_ID, _db_session_factory(), reader=up.reader)
    assert result["results"][0]["outcome"] == "superseded"
    actions = [a for a, _ in calls]
    assert "delete_vlan" in actions, "the freed allocation's provable definition is undefined"
    assert not {"add_to_vlan", "remove_from_vlan"} & set(actions), "no membership ops"

    async with TestSessionLocal() as s:
        va_row = await s.get(VlanAssignment, va1)
        assert va_row.status == "RELEASED"


async def test_reattempt_l2_rows_skips_id_deleted_before_refresh():
    """_reattempt_l2_rows drives the ORM row objects it is handed directly, then
    refetches by id afterward. A row deleted in that window is skipped in the
    returned outcomes rather than raising, even though its driver call still fired
    (the L2 analogue of the L1 _reattempt_rows race)."""
    from app.services.wiring_retry_service import _reattempt_l2_rows

    va = await _seed_alloc()
    rid = await _seed_l2_failed("0/0/1", "ACTIVE", va, attempts=0)
    async with TestSessionLocal() as db:
        rows = (
            (await db.execute(select(L2PortAssignment).where(L2PortAssignment.id == rid)))
            .scalars()
            .all()
        )
    async with TestSessionLocal() as s:
        victim = await s.get(L2PortAssignment, rid)
        await s.delete(victim)
        await s.commit()

    execute_fn, calls = _recorder()
    with _patches(execute_fn) as up:
        outcomes = await _reattempt_l2_rows(rows, _db_session_factory(), ctx=up.reader.fresh())

    assert outcomes == [], "a row missing on refresh contributes no outcome, not an error"
    # Issue #817 changed this deliberately: the per-row drive claim is a
    # compare-and-swap on (id, status FAILED), so a row DELETED before its claim can
    # never be claimed and is never driven. Before the claim the apply keyed off the
    # port pair alone and fired the driver for a ledger row that no longer existed,
    # with nothing left to record the outcome against. Not driving it is the point.
    assert ("add_to_vlan", "0/0/1") not in calls, (
        "the deleted row's driver call must not fire: its claim cannot be taken"
    )


# --- a retry's join that loses to the release of its allocation (issue #1413) ---


def _release_at_record_time(allocation_id, *, release_row=None):
    """A stand-in for vlan_service.hold_active_allocation that first commits the release
    of `allocation_id` (and, when given, a save-driven release of the membership row
    `release_row`) from another session: the retry drove add_to_vlan on an allocation it
    read ACTIVE, and the allocation was released before the join was recorded."""
    from app.services import vlan_service
    from app.services.l2_membership_service import release_l2_membership

    real = vlan_service.hold_active_allocation

    async def _hold(db, va_id):
        async with TestSessionLocal() as s:
            row = await s.get(VlanAssignment, allocation_id)
            row.status = "RELEASED"
            await s.commit()
            if release_row is not None:
                await release_l2_membership(s, uuid.UUID(RES_ID), uuid.UUID(SW_L2), release_row)
        return await real(db, va_id)

    return patch("app.services.vlan_service.hold_active_allocation", new=_hold)


@pytest.mark.parametrize("row_released_meanwhile", [True, False])
async def test_a_retry_join_that_loses_its_allocation_writes_only_the_row_it_loaded(
    row_released_meanwhile,
):
    """Through the real retry entry: the join's failure write is the row-identity
    compare-and-swap with the pass's claims (WIRE-LEDGER-8). When a save released the
    row while add_to_vlan ran, nothing is written and no FAILED row is inserted for the
    port (the #814 zombie), and the row joins the pass's lost set. When the row is still
    the one this pass holds, the failure lands on that row id and its claim is cleared."""
    from app.services.l2_membership_service import JOIN_LOST_ALLOCATION_RELEASED
    from app.services.wiring_claim import WiringRowClaims
    from app.services.wiring_retry_service import _reattempt_l2_rows

    va = await _seed_alloc()
    rid = await _seed_l2_failed("0/0/1", "ACTIVE", va, attempts=2)
    async with TestSessionLocal() as s:
        rows = list(
            (await s.execute(select(L2PortAssignment).where(L2PortAssignment.id == rid)))
            .scalars()
            .all()
        )
    claims = WiringRowClaims()
    execute_fn, calls = _recorder()
    with (
        _patches(execute_fn) as up,
        _release_at_record_time(va, release_row="0/0/1" if row_released_meanwhile else None),
    ):
        await _reattempt_l2_rows(rows, _db_session_factory(), claims=claims, ctx=up.reader.fresh())

    assert ("add_to_vlan", "0/0/1") in calls
    async with TestSessionLocal() as s:
        own = (
            (
                await s.execute(
                    select(L2PortAssignment).where(
                        L2PortAssignment.reservation_id == uuid.UUID(RES_ID)
                    )
                )
            )
            .scalars()
            .all()
        )
    (row,) = own
    assert row.id == rid, "no other row is inserted for the port"
    assert row.claimed_until is None
    if row_released_meanwhile:
        assert (row.status, row.attempts, row.last_error) == ("RELEASED", 2, None)
        assert rid in claims.lost
    else:
        assert (row.status, row.intended, row.attempts, row.last_error) == (
            "FAILED",
            "ACTIVE",
            3,
            JOIN_LOST_ALLOCATION_RELEASED,
        )
        assert row.vlan_assignment_id == va


async def test_each_failed_attempt_line_of_a_lost_join_and_its_undo_names_the_switch(caplog):
    """WIRE-DRIVER-10 through the undo of a lost join (issue #1413), on the real retry
    entry: the retried join loses its allocation at record time and the port is removed
    again, every driver call failing once and succeeding on its retry. Each failed
    attempt, the undo's remove_from_vlan included, logs one `wiring_driver_call_failed`
    line whose device id is SW_L2's."""
    from app.services.l2_membership_service import JOIN_LOST_ALLOCATION_RELEASED
    from app.services.wiring_claim import WiringRowClaims
    from app.services.wiring_retry_service import _reattempt_l2_rows

    va = await _seed_alloc(defined=[SW_L2])
    rid = await _seed_l2_failed("0/0/1", "ACTIVE", va, attempts=2)
    async with TestSessionLocal() as s:
        rows = [await s.get(L2PortAssignment, rid)]
    inner, calls = _vlan_recorder()
    sandbox = FirstAttemptFails(inner)
    with (
        no_retry_backoff(),
        caplog.at_level(logging.WARNING, logger="app.services.nats_consumer"),
        _patches(sandbox) as up,
        _release_at_record_time(va),
    ):
        await _reattempt_l2_rows(
            rows, _db_session_factory(), claims=WiringRowClaims(), ctx=up.reader.fresh()
        )

    assert _membership_ops(calls) == [
        ("add_to_vlan", "0/0/1", 100),
        ("remove_from_vlan", "0/0/1", 100),
    ]
    assert sandbox.failed == [
        (action, SW_L2) for action in ("login", "add_to_vlan", "remove_from_vlan", "logout")
    ]
    assert failed_attempt_lines(caplog.records) == [
        (action, SW_L2, 1) for action, _switch in sandbox.failed
    ]
    (row,) = await _own_rows()
    assert (row.id, row.status, row.intended, row.last_error) == (
        rid,
        "FAILED",
        "ACTIVE",
        JOIN_LOST_ALLOCATION_RELEASED,
    )


# --- a failed join on an allocation read as released is re-resolved (issue #1413) ---


async def _seed_released_alloc() -> tuple[uuid.UUID, int]:
    """A RELEASED allocation of RES_ID on RELEASED_VLAN, whose number differs from the
    one a fresh allocation of RES_ID takes (its preferred number), so a drive of the
    released number cannot pass for the fresh one."""
    async with TestSessionLocal() as s:
        va = VlanAssignment(
            reservation_id=uuid.UUID(RES_ID),
            fabric_id=FABRIC,
            vlan_id=RELEASED_VLAN,
            switch_device_ids=[SW_L2],
            defined_switch_ids=[],
            status="RELEASED",
        )
        s.add(va)
        await s.commit()
        return va.id, RELEASED_VLAN


async def test_a_failed_join_on_a_released_allocation_is_re_resolved_before_its_drive():
    """The row a lost join leaves (and any failed join whose allocation was released
    since) is re-resolved: add_to_vlan names a fresh ACTIVE allocation's number, never
    the released one, and the row heals onto that allocation."""
    from app.services.l2_membership_service import JOIN_LOST_ALLOCATION_RELEASED

    released, released_vlan = await _seed_released_alloc()
    rid = await _seed_l2_failed(
        "0/0/1", "ACTIVE", released, attempts=1, err=JOIN_LOST_ALLOCATION_RELEASED
    )
    execute_fn, calls = _vlan_recorder()
    with _patches(execute_fn) as up:
        with patch("app.services.vlan_service.fetch_fabric_id", new=AsyncMock(return_value=FABRIC)):
            result = await reattempt_reservation(RES_ID, _db_session_factory(), reader=up.reader)

    async with TestSessionLocal() as s:
        fresh = (
            await s.execute(select(VlanAssignment).where(VlanAssignment.status == "ACTIVE"))
        ).scalar_one()
        old = await s.get(VlanAssignment, released)
    assert fresh.id != released and old.status == "RELEASED"
    add_vlans = [c[2] for c in calls if c[0] == "add_to_vlan"]
    assert add_vlans == [fresh.vlan_id]
    assert released_vlan not in [c[2] for c in calls if c[2] is not None]
    row = await _l2_row(rid)
    assert (row.status, row.vlan_assignment_id) == ("ACTIVE", fresh.id)
    assert result["results"][0]["outcome"] == "reconnected"
    assert result["results"][0]["vlan"] == fresh.vlan_id


async def test_a_stale_failed_join_on_a_released_allocation_is_removed_from_its_number():
    """A failed join on a released allocation whose intent is gone still has that
    allocation's number, which its add_to_vlan may have landed on: it is parked for the
    release channel (not settled with no driver call), and the next pass drives
    remove_from_vlan with the released number."""
    from app.services.l2_membership_service import JOIN_LOST_ALLOCATION_RELEASED
    from app.services.nats_consumer import WIRING_STALE_BUILD_REASON

    released, released_vlan = await _seed_released_alloc()
    rid = await _seed_l2_failed(
        "0/0/1", "ACTIVE", released, attempts=1, err=JOIN_LOST_ALLOCATION_RELEASED
    )
    execute_fn, calls = _vlan_recorder()
    with _patches(execute_fn, fork_wires=[]) as up:
        await reattempt_reservation(RES_ID, _db_session_factory(), reader=up.reader)
    parked = await _l2_row(rid)
    assert (parked.status, parked.intended, parked.last_error) == (
        "FAILED",
        "RELEASED",
        WIRING_STALE_BUILD_REASON,
    )
    assert calls == []

    with _patches(execute_fn, fork_wires=[]) as up:
        await reattempt_reservation(RES_ID, _db_session_factory(), reader=up.reader)
    assert [c for c in calls if c[0] in ("add_to_vlan", "remove_from_vlan")] == [
        ("remove_from_vlan", "0/0/1", released_vlan)
    ]
    assert (await _l2_row(rid)).status == "RELEASED"


# --- a lost join's add is undone, or its removal stays owed and tracked (issue #1413) ---


def _vlan_recorder_failing(*fail_actions):
    """(execute_fn, calls) like _vlan_recorder; an action in `fail_actions` answers a
    driver failure."""
    calls = []

    def execute_fn(driver_path, action, context, **kwargs):
        mk = kwargs.get("method_kwargs") or {}
        calls.append((action, mk.get("port"), mk.get("vlan_id")))
        if action in fail_actions:
            return {"success": False, "output": None, "error": "boom", "duration_ms": 1}
        return SUCCESS_RESULT

    return execute_fn, calls


def _membership_ops(calls):
    """The membership driver calls, one entry per driven op: the in-line retry of a
    failing call (three attempts) is collapsed into one entry."""
    ops = []
    for c in calls:
        if c[0] in ("add_to_vlan", "remove_from_vlan") and (not ops or ops[-1] != c):
            ops.append(c)
    return ops


async def _first_join(va, execute_fn, *extra):
    """One add_to_vlan of (SW_L2, 0/0/1) on `va` through the shared apply, the reconcile
    shape (no retry row, no claims), with the allocation released at record time."""
    from contextlib import ExitStack

    from app.services.nats_consumer import _apply_one_vlan_action

    with ExitStack() as stack:
        stack.enter_context(_patches(execute_fn))
        stack.enter_context(_release_at_record_time(va))
        for p in extra:
            stack.enter_context(p)
        async with TestSessionLocal() as s:
            await _apply_one_vlan_action(
                s,
                "add_to_vlan",
                "/tmp/driver",
                {},
                set(),
                uuid.UUID(SW_L2),
                uuid.UUID(DRIVER_ID),
                "sha",
                uuid.UUID(RES_ID),
                "0/0/1",
                100,
                va,
                clearance=cleared("add_to_vlan", uuid.UUID(SW_L2), "0/0/1"),
            )


async def _own_rows():
    async with TestSessionLocal() as s:
        return (
            (
                await s.execute(
                    select(L2PortAssignment).where(
                        L2PortAssignment.reservation_id == uuid.UUID(RES_ID)
                    )
                )
            )
            .scalars()
            .all()
        )


async def test_a_lost_first_join_is_undone_and_left_for_re_allocation():
    from app.services.l2_membership_service import JOIN_LOST_ALLOCATION_RELEASED

    va = await _seed_alloc()
    execute_fn, calls = _vlan_recorder()
    await _first_join(va, execute_fn)

    assert _membership_ops(calls) == [
        ("add_to_vlan", "0/0/1", 100),
        ("remove_from_vlan", "0/0/1", 100),
    ]
    (row,) = await _own_rows()
    assert (row.status, row.intended, row.vlan_assignment_id) == ("FAILED", "ACTIVE", va)
    assert (row.last_error, row.attempts) == (JOIN_LOST_ALLOCATION_RELEASED, 1)


async def test_a_lost_first_join_whose_undo_fails_owes_the_removal_on_the_old_number():
    from app.services.l2_membership_service import JOIN_UNDO_PENDING_REMOVAL

    va = await _seed_alloc()
    execute_fn, calls = _vlan_recorder_failing("remove_from_vlan")
    await _first_join(va, execute_fn)

    assert ("remove_from_vlan", "0/0/1", 100) in calls
    (row,) = await _own_rows()
    assert (row.status, row.intended, row.vlan_assignment_id) == ("FAILED", "RELEASED", va)
    assert (row.last_error, row.attempts) == (JOIN_UNDO_PENDING_REMOVAL, 1)


async def test_a_lost_first_join_whose_undo_raises_owes_the_removal_and_raises():
    from app.services.l2_membership_service import JOIN_UNDO_PENDING_REMOVAL

    class _Boom(RuntimeError):
        pass

    va = await _seed_alloc()
    execute_fn, calls = _vlan_recorder()
    with pytest.raises(_Boom):
        await _first_join(
            va,
            execute_fn,
            patch(
                "app.services.l2_membership_service.port_holds_number_live",
                new=AsyncMock(side_effect=_Boom()),
            ),
        )

    assert _membership_ops(calls) == [("add_to_vlan", "0/0/1", 100)]
    (row,) = await _own_rows()
    assert (row.status, row.intended, row.vlan_assignment_id, row.last_error) == (
        "FAILED",
        "RELEASED",
        va,
        JOIN_UNDO_PENDING_REMOVAL,
    )


@pytest.mark.parametrize(
    ("holder", "undone_by_driver"),
    [
        ("same_port_same_number", False),
        ("same_port_other_number", True),
        ("other_port_same_number", True),
        ("same_port_same_number_released_allocation", True),
        ("same_port_same_number_failed_membership", True),
    ],
)
async def test_the_undo_is_skipped_only_when_a_live_membership_holds_the_number_on_the_port(
    holder, undone_by_driver
):
    """The membership supersession rule: the port is left in the number only when an
    ACTIVE membership on that exact (switch, port) sits on an ACTIVE allocation holding
    that number (here another reservation's, given 100 again after the release); a
    FAILED membership on such an allocation does not hold it."""
    va = await _seed_alloc()
    number = 100 if "same_number" in holder else 200
    port = "0/0/1" if "same_port" in holder else "0/0/2"
    async with TestSessionLocal() as s:
        rival = VlanAssignment(
            reservation_id=uuid.UUID(OTHER_RES),
            fabric_id=uuid.uuid4(),
            vlan_id=number,
            switch_device_ids=[SW_L2],
            defined_switch_ids=[],
            status="RELEASED" if holder.endswith("released_allocation") else "ACTIVE",
        )
        s.add(rival)
        await s.commit()
        other = rival.id
    if holder.endswith("failed_membership"):
        await _seed_l2_failed(port, "ACTIVE", other, reservation_id=OTHER_RES, attempts=1)
    else:
        await _seed_l2_active(port, other, reservation_id=OTHER_RES)
    execute_fn, calls = _vlan_recorder()
    await _first_join(va, execute_fn)

    removes = [c for c in calls if c[0] == "remove_from_vlan"]
    assert removes == ([("remove_from_vlan", "0/0/1", 100)] if undone_by_driver else [])
    (row,) = await _own_rows()
    assert (row.intended, row.vlan_assignment_id) == ("ACTIVE", va), "nothing is owed"


@pytest.mark.parametrize("undo_ok", [True, False])
async def test_a_lost_join_on_a_reservation_frozen_meanwhile_is_left_for_removal(undo_ok):
    """A freeze that lands after the record-time frozen check: the key-based write
    follows WIRE-LEDGER-17 (a pending release), and a failed undo owes the removal; in
    both cases the release channel then removes the port from the number and the row
    ends RELEASED, never a pending join."""
    from app.services import vlan_service

    va = await _seed_alloc()
    real_hold = vlan_service.hold_active_allocation

    async def _freeze_then_hold(db, va_id):
        async with TestSessionLocal() as s:
            await s.merge(ReservationWiringState(reservation_id=uuid.UUID(RES_ID), frozen=True))
            await s.commit()
        return await real_hold(db, va_id)

    execute_fn, _calls = _vlan_recorder() if undo_ok else _vlan_recorder_failing("remove_from_vlan")
    with patch("app.services.vlan_service.hold_active_allocation", new=_freeze_then_hold):
        await _first_join(va, execute_fn)
    (row,) = await _own_rows()
    assert (row.status, row.intended, row.vlan_assignment_id) == ("FAILED", "RELEASED", va)

    execute_fn, calls = _vlan_recorder()
    with _patches(execute_fn) as up:
        await reattempt_reservation(RES_ID, _db_session_factory(), reader=up.reader)
    assert _membership_ops(calls) == [("remove_from_vlan", "0/0/1", 100)]
    (row,) = await _own_rows()
    assert (row.status, row.vlan_assignment_id) == ("RELEASED", va)


async def _owed_row(va, *, attempts=1):
    """A row that owes the removal of a lost join's add from `va`'s number."""
    from app.services.l2_membership_service import JOIN_UNDO_PENDING_REMOVAL

    return await _seed_l2_failed(
        "0/0/1", "RELEASED", va, attempts=attempts, err=JOIN_UNDO_PENDING_REMOVAL
    )


@pytest.mark.parametrize("undo_ok", [True, False])
async def test_a_lost_retry_join_is_undone_and_its_failed_undo_stays_owed(undo_ok):
    """Through the real retry entry: the undo drives in the same pass, and a failed one
    leaves the row owing the removal (written by row id, claim cleared)."""
    from app.services.l2_membership_service import (
        JOIN_LOST_ALLOCATION_RELEASED,
        JOIN_UNDO_PENDING_REMOVAL,
    )
    from app.services.wiring_retry_service import _reattempt_l2_rows

    va = await _seed_alloc()
    rid = await _seed_l2_failed("0/0/1", "ACTIVE", va, attempts=2)
    execute_fn, calls = _vlan_recorder() if undo_ok else _vlan_recorder_failing("remove_from_vlan")
    async with TestSessionLocal() as s:
        rows = [await s.get(L2PortAssignment, rid)]
    with _patches(execute_fn) as up, _release_at_record_time(va):
        await _reattempt_l2_rows(rows, _db_session_factory(), ctx=up.reader.fresh())

    assert _membership_ops(calls) == [
        ("add_to_vlan", "0/0/1", 100),
        ("remove_from_vlan", "0/0/1", 100),
    ]
    row = await _l2_row(rid)
    assert (row.vlan_assignment_id, row.claimed_until, row.attempts) == (va, None, 3)
    if undo_ok:
        assert (row.intended, row.last_error) == ("ACTIVE", JOIN_LOST_ALLOCATION_RELEASED)
    else:
        assert (row.intended, row.last_error) == ("RELEASED", JOIN_UNDO_PENDING_REMOVAL)


async def test_an_owed_removal_converges_remove_then_re_allocate_then_add():
    """The retry tick: an owed row is never re-allocated while the removal is owed; a
    failed removal keeps the owed reason (not the driver's text) and the old number; the
    successful removal turns it into a pending join on the same old allocation, with no
    add in that pass; the next tick re-allocates and adds on the new number."""
    from app.services.l2_membership_service import (
        JOIN_LOST_ALLOCATION_RELEASED,
        JOIN_UNDO_PENDING_REMOVAL,
    )

    released, released_vlan = await _seed_released_alloc()
    rid = await _owed_row(released)

    # Tick 1: the removal fails.
    execute_fn, calls = _vlan_recorder_failing("remove_from_vlan")
    with _patches(execute_fn) as up:
        await reattempt_reservation(RES_ID, _db_session_factory(), reader=up.reader)
    assert _membership_ops(calls) == [("remove_from_vlan", "0/0/1", released_vlan)]
    row = await _l2_row(rid)
    assert (row.intended, row.last_error, row.vlan_assignment_id) == (
        "RELEASED",
        JOIN_UNDO_PENDING_REMOVAL,
        released,
    )

    # Tick 2: the removal succeeds; the row is a pending join, still on the old number.
    execute_fn, calls = _vlan_recorder()
    with _patches(execute_fn) as up:
        await reattempt_reservation(RES_ID, _db_session_factory(), reader=up.reader)
    assert _membership_ops(calls) == [("remove_from_vlan", "0/0/1", released_vlan)]
    row = await _l2_row(rid)
    assert (row.status, row.intended, row.last_error, row.attempts) == (
        "FAILED",
        "ACTIVE",
        JOIN_LOST_ALLOCATION_RELEASED,
        0,
    )
    assert row.vlan_assignment_id == released

    # Tick 3: re-allocated, then added on the new number.
    execute_fn, calls = _vlan_recorder()
    with (
        _patches(execute_fn) as up,
        patch("app.services.vlan_service.fetch_fabric_id", new=AsyncMock(return_value=FABRIC)),
    ):
        await reattempt_reservation(RES_ID, _db_session_factory(), reader=up.reader)
    async with TestSessionLocal() as s:
        fresh = (
            await s.execute(select(VlanAssignment).where(VlanAssignment.status == "ACTIVE"))
        ).scalar_one()
    assert _membership_ops(calls) == [("add_to_vlan", "0/0/1", fresh.vlan_id)]
    row = await _l2_row(rid)
    assert (row.status, row.vlan_assignment_id) == ("ACTIVE", fresh.id)


async def test_a_reconcile_add_for_a_port_that_owes_a_removal_is_not_driven():
    """The apply drives no add, no define, and no build write for such a port: the row
    stays on the old number, owing the removal."""
    from app.services.l2_membership_service import JOIN_UNDO_PENDING_REMOVAL
    from app.services.nats_consumer import _apply_l2_memberships

    released, _ = await _seed_released_alloc()
    rid = await _owed_row(released)
    fresh = await _seed_alloc(vlan_id=300)
    add = {"switch_device_id": SW_L2, "port": "0/0/1", "vlan_assignment_id": fresh, "vlan_id": 300}
    execute_fn, calls = _vlan_recorder()
    with _patches(execute_fn) as up:
        await _apply_l2_memberships(RES_ID, [], [add], up.reader.fresh(), _db_session_factory())
    assert calls == []
    row = await _l2_row(rid)
    assert (row.intended, row.last_error, row.vlan_assignment_id) == (
        "RELEASED",
        JOIN_UNDO_PENDING_REMOVAL,
        released,
    )


async def test_the_flip_and_the_failure_writes_keep_a_row_on_the_number_it_owes_a_removal_from():
    """The judges behind the apply's check: the FAILED-to-ACTIVE flip never takes the
    row (since #2132 the join records an ACTIVE row of its own on its allocation), a
    key-based build failure on that allocation lands on the join's ACTIVE row and
    changes nothing, and a release failure keeps the owed row's reason."""
    from app.services.l2_membership_service import (
        JOIN_UNDO_PENDING_REMOVAL,
        record_l2_failed,
        record_l2_membership_active,
    )

    released, _ = await _seed_released_alloc()
    rid = await _owed_row(released)
    fresh = await _seed_alloc(vlan_id=300)
    async with TestSessionLocal() as s:
        await record_l2_membership_active(s, RES_ID, fresh, SW_L2, "0/0/1")
    async with TestSessionLocal() as s:
        await record_l2_failed(
            s, RES_ID, fresh, SW_L2, "0/0/1", 1, "create_vlan failed: x", intended="ACTIVE"
        )
    async with TestSessionLocal() as s:
        await record_l2_failed(
            s, RES_ID, released, SW_L2, "0/0/1", 1, "driver text", intended="RELEASED"
        )
    rows = {r.id: r for r in await _own_rows()}
    row = rows.pop(rid)
    assert (row.status, row.intended, row.vlan_assignment_id) == ("FAILED", "RELEASED", released)
    assert (row.last_error, row.attempts) == (JOIN_UNDO_PENDING_REMOVAL, 2)
    (joined,) = rows.values()
    assert (joined.status, joined.vlan_assignment_id) == ("ACTIVE", fresh)


async def test_the_teardown_removes_a_port_that_owes_a_removal():
    from app.services.nats_consumer import _teardown_from_ledgers

    released, released_vlan = await _seed_released_alloc()
    rid = await _owed_row(released)
    await _seed_state(frozen=True)
    execute_fn, calls = _vlan_recorder()
    with _patches(execute_fn) as up:
        await _teardown_from_ledgers(RES_ID, up.reader.fresh(), _db_session_factory())
    assert _membership_ops(calls) == [("remove_from_vlan", "0/0/1", released_vlan)]
    assert (await _l2_row(rid)).status == "RELEASED"


# --- the terminal teardown keeps a number another membership holds live on the port (#2081) ---


TEARDOWN_HOLDERS = [
    "none",
    "same_port_other_number",
    "same_port_same_number",
    "same_port_same_number_released_allocation",
    "same_port_same_number_failed_membership",
    "same_port_same_number_released_membership",
    "other_port_same_number",
    "own_reservation_same_port_same_number",
]


# A plain retryable build failure (the sandbox's timeout result), for the FAILED
# intended-ACTIVE rows that are not lost joins (review of #2094, finding 2).
TIMED_OUT = "Execution timed out after 30s"


async def _teardown_row(kind: str, va: uuid.UUID) -> uuid.UUID:
    """The row the teardown (or, for the last two kinds, the reconcile) would remove
    from `va`'s number on (SW_L2, 0/0/1): one that owes a lost join's removal ("owed"),
    a lost join left FAILED intended ACTIVE on its released allocation (the row an undo
    skipped for a live holder leaves, "lost_join"), or an ordinary failed build, here a
    timed-out one, FAILED intended ACTIVE on that allocation ("ordinary")."""
    from app.services.l2_membership_service import JOIN_LOST_ALLOCATION_RELEASED

    if kind == "owed":
        return await _owed_row(va)
    err = JOIN_LOST_ALLOCATION_RELEASED if kind == "lost_join" else TIMED_OUT
    return await _seed_l2_failed("0/0/1", "ACTIVE", va, attempts=1, err=err)


async def _seed_teardown_holder(holder: str, number: int) -> uuid.UUID | None:
    """A membership row on SW_L2 for `holder` (TEARDOWN_HOLDERS), on an allocation of its
    own; None for "none". Every holder but the own-reservation one is OTHER_RES's."""
    if holder == "none":
        return None
    own = holder.startswith("own_reservation")
    async with TestSessionLocal() as s:
        alloc = VlanAssignment(
            reservation_id=uuid.UUID(RES_ID if own else OTHER_RES),
            fabric_id=uuid.uuid4(),
            vlan_id=number if "same_number" in holder else OTHER_VLAN,
            switch_device_ids=[SW_L2],
            defined_switch_ids=[],
            created_switch_ids=[],
            status="RELEASED" if holder.endswith("released_allocation") else "ACTIVE",
        )
        s.add(alloc)
        await s.flush()
        status = "ACTIVE"
        if holder.endswith("failed_membership"):
            status = "FAILED"
        elif holder.endswith("released_membership"):
            status = "RELEASED"
        row = L2PortAssignment(
            reservation_id=alloc.reservation_id,
            vlan_assignment_id=alloc.id,
            switch_device_id=uuid.UUID(SW_L2),
            port="0/0/2" if holder.startswith("other_port") else "0/0/1",
            status=status,
            intended="RELEASED" if status == "RELEASED" else "ACTIVE",
            attempts=1 if status == "FAILED" else 0,
            last_error="boom" if status == "FAILED" else None,
        )
        s.add(row)
        await s.commit()
        return row.id


def _row_values(row: L2PortAssignment) -> tuple:
    return (
        row.status,
        row.intended,
        row.vlan_assignment_id,
        row.attempts,
        row.last_error,
        row.released_at,
        row.claimed_until,
    )


@pytest.mark.parametrize("kind", ["owed", "lost_join", "ordinary"])
@pytest.mark.parametrize("holder", TEARDOWN_HOLDERS)
async def test_the_teardown_never_removes_a_number_another_membership_holds_live_on_the_port(
    kind, holder
):
    """Issue #2081, through `_teardown_from_ledgers`. A row the teardown would remove
    from its released allocation's number N on port P (a lost join's owed removal, a
    lost join left FAILED intended ACTIVE, or an ordinary timed-out build) is released
    with no driver call, unparked and unheld, only when another reservation's ACTIVE
    membership on P sits on an ACTIVE allocation holding N. A holder in another number,
    on a released allocation, not ACTIVE itself, or on another port leaves the removal
    of N from P driven. The
    reservation's own ACTIVE row on P in N is torn down with the rest, so N is removed
    from P all the same, by that row's removal, once. Every foreign row is untouched."""
    from app.services.nats_consumer import _teardown_from_ledgers

    released, released_vlan = await _seed_released_alloc()
    rid = await _teardown_row(kind, released)
    holder_id = await _seed_teardown_holder(holder, released_vlan)
    foreign = holder_id is not None and not holder.startswith("own_reservation")
    if foreign:
        before = _row_values(await _l2_row(holder_id))
    await _seed_state(frozen=True)

    execute_fn, calls = _vlan_recorder()
    with _patches(execute_fn) as up:
        await _teardown_from_ledgers(RES_ID, up.reader.fresh(), _db_session_factory())

    if holder == "same_port_same_number":
        assert _membership_ops(calls) == []
    else:
        assert _membership_ops(calls) == [("remove_from_vlan", "0/0/1", released_vlan)]
    row = await _l2_row(rid)
    assert (row.status, row.intended, row.last_error, row.claimed_until) == (
        "RELEASED",
        "RELEASED",
        None,
        None,
    )
    assert row.vlan_assignment_id == released
    if foreign:
        assert _row_values(await _l2_row(holder_id)) == before
    if holder.startswith("own_reservation"):
        assert (await _l2_row(holder_id)).status == "RELEASED"


async def test_an_owed_row_with_no_resolvable_number_is_removed_as_before():
    """The own-number rule needs a number: an owed row whose allocation is gone is
    parked and driven as before #2081 (the removal names the number 0 the teardown
    falls back to), even with another reservation ACTIVE on the port, and its holder's
    row is untouched."""
    from app.services.nats_consumer import _teardown_from_ledgers

    rid = await _owed_row(uuid.uuid4())
    holder_id = await _seed_teardown_holder("same_port_other_number", 0)
    before = _row_values(await _l2_row(holder_id))
    await _seed_state(frozen=True)

    execute_fn, calls = _vlan_recorder()
    with _patches(execute_fn) as up:
        await _teardown_from_ledgers(RES_ID, up.reader.fresh(), _db_session_factory())

    assert _membership_ops(calls) == [("remove_from_vlan", "0/0/1", 0)]
    assert (await _l2_row(rid)).status == "RELEASED"
    assert _row_values(await _l2_row(holder_id)) == before


def _vlan_recorder_answering(failure: str):
    """(execute_fn, calls) like _vlan_recorder; every remove_from_vlan fails the way
    `failure` names: a driver refusal, the sandbox's timeout result, or an exception."""
    calls = []

    def execute_fn(driver_path, action, context, **kwargs):
        mk = kwargs.get("method_kwargs") or {}
        calls.append((action, mk.get("port"), mk.get("vlan_id")))
        if action != "remove_from_vlan":
            return SUCCESS_RESULT
        if failure == "raised":
            raise RuntimeError("driver crashed")
        error = "Execution timed out after 30s" if failure == "timed_out" else "boom"
        return {"success": False, "output": None, "error": error, "duration_ms": 1}

    return execute_fn, calls


@pytest.mark.parametrize("failure", ["failed", "timed_out", "raised"])
@pytest.mark.parametrize("kind", ["owed", "lost_join"])
@pytest.mark.parametrize("held", [True, False])
async def test_a_teardown_removal_that_fails_stays_due_and_a_held_one_is_never_driven(
    failure, kind, held
):
    """With no live holder of the number, the removal is driven, and when it fails (a
    refusal, a timeout, an exception) the row is left FAILED intended RELEASED with its
    hold cleared, so the release-direction retry finishes it; an owed row keeps its
    reason. With a live holder no removal is driven at all, so the failing driver is
    never reached and the row is released."""
    from app.services.l2_membership_service import JOIN_UNDO_PENDING_REMOVAL
    from app.services.nats_consumer import _teardown_from_ledgers

    released, released_vlan = await _seed_released_alloc()
    rid = await _teardown_row(kind, released)
    if held:
        await _seed_teardown_holder("same_port_same_number", released_vlan)
    await _seed_state(frozen=True)

    execute_fn, calls = _vlan_recorder_answering(failure)
    with _patches(execute_fn) as up, no_retry_backoff():
        await _teardown_from_ledgers(RES_ID, up.reader.fresh(), _db_session_factory())

    row = await _l2_row(rid)
    if held:
        assert _membership_ops(calls) == []
        assert (row.status, row.claimed_until) == ("RELEASED", None)
        return
    assert _membership_ops(calls) == [("remove_from_vlan", "0/0/1", released_vlan)]
    assert (row.status, row.intended, row.claimed_until) == ("FAILED", "RELEASED", None)
    assert row.vlan_assignment_id == released
    if kind == "owed":
        assert row.last_error == JOIN_UNDO_PENDING_REMOVAL
    else:
        assert (
            row.last_error
            == {
                "failed": "boom",
                "timed_out": "Execution timed out after 30s",
                "raised": "driver raised RuntimeError",
            }[failure]
        )


def _after_the_failed_rows_read(step):
    """Patch the read of the reservation's FAILED rows (the teardown's, or the
    reconcile's) to run `step` (an async callable) once that read returned, before any
    row is locked: a writer that commits between the pass's read and its check."""
    from app.services import l2_membership_service

    real = l2_membership_service.failed_memberships_for_reservation

    async def _read_then_step(db, reservation_id):
        rows = await real(db, reservation_id)
        await step()
        return rows

    return patch.object(
        l2_membership_service, "failed_memberships_for_reservation", new=_read_then_step
    )


@pytest.mark.parametrize("kind", ["owed", "lost_join"])
async def test_a_holder_committed_after_the_teardown_read_still_keeps_the_port(kind):
    """The check reads the ledger as it stands under the row's lock, not the teardown's
    earlier read: another reservation's ACTIVE membership of the number on the port,
    committed after that read, keeps the removal from being driven."""
    from app.services.nats_consumer import _teardown_from_ledgers

    released, released_vlan = await _seed_released_alloc()
    rid = await _teardown_row(kind, released)
    await _seed_state(frozen=True)
    seeded = []

    async def _holder_joins():
        seeded.append(await _seed_teardown_holder("same_port_same_number", released_vlan))

    execute_fn, calls = _vlan_recorder()
    with _patches(execute_fn) as up, _after_the_failed_rows_read(_holder_joins):
        await _teardown_from_ledgers(RES_ID, up.reader.fresh(), _db_session_factory())

    assert len(seeded) == 1
    assert _membership_ops(calls) == []
    assert (await _l2_row(rid)).status == "RELEASED"
    assert (await _l2_row(seeded[0])).status == "ACTIVE"


async def test_an_owed_row_moved_after_the_teardown_read_is_left_as_it_stands():
    """A row that another writer moved onto another allocation after the teardown read
    it is not released by the check (only the row on the allocation the teardown read
    is), and the number the teardown read, held live on the port, is not removed: the
    row stays FAILED on its new allocation, unheld, for the retry channels."""
    from app.services.l2_membership_service import JOIN_UNDO_PENDING_REMOVAL
    from app.services.nats_consumer import _teardown_from_ledgers

    released, released_vlan = await _seed_released_alloc()
    rid = await _owed_row(released)
    await _seed_teardown_holder("same_port_same_number", released_vlan)
    other = await _seed_alloc(vlan_id=OTHER_VLAN)
    await _seed_state(frozen=True)

    async def _moved():
        async with TestSessionLocal() as s:
            row = await s.get(L2PortAssignment, rid)
            row.vlan_assignment_id = other
            await s.commit()

    execute_fn, calls = _vlan_recorder()
    with _patches(execute_fn) as up, _after_the_failed_rows_read(_moved):
        await _teardown_from_ledgers(RES_ID, up.reader.fresh(), _db_session_factory())

    assert _membership_ops(calls) == []
    row = await _l2_row(rid)
    assert (row.status, row.intended, row.vlan_assignment_id) == ("FAILED", "RELEASED", other)
    assert (row.last_error, row.claimed_until) == (JOIN_UNDO_PENDING_REMOVAL, None)


@pytest.mark.parametrize("held", [True, False])
async def test_a_terminal_event_keeps_a_number_another_reservation_holds_on_the_port(held):
    """Functional, through `handle_reservation_event` with a terminal event: the same
    seeded state as above (an owed row and a lost join on two ports, each on a released
    number), with another reservation holding the first port's number live. The driver
    calls recorded and both reservations' rows afterwards."""
    from app.services.l2_membership_service import JOIN_LOST_ALLOCATION_RELEASED
    from app.services.nats_consumer import handle_reservation_event

    released, released_vlan = await _seed_released_alloc()
    owed = await _owed_row(released)
    lost = await _seed_l2_failed(
        "0/0/3", "ACTIVE", released, attempts=1, err=JOIN_LOST_ALLOCATION_RELEASED
    )
    holder_id = None
    if held:
        holder_id = await _seed_teardown_holder("same_port_same_number", released_vlan)
        before = _row_values(await _l2_row(holder_id))

    execute_fn, calls = _vlan_recorder()
    event = {
        "event": "reservation.cancelled",
        "reservation_id": RES_ID,
        "user_id": str(uuid.uuid4()),
        "device_ids": [DUT],
    }
    with (
        _patches(execute_fn) as up,
        patch("app.services.nats_consumer.apply_reservation_event_tiers", new=AsyncMock()),
        patch("app.services.nats_consumer._execute_dynamic_teardown", new=AsyncMock()),
    ):
        await handle_reservation_event(event, _db_session_factory(), reader=up.reader)

    expected = [("remove_from_vlan", "0/0/3", released_vlan)]
    if not held:
        expected.insert(0, ("remove_from_vlan", "0/0/1", released_vlan))
    assert sorted(_membership_ops(calls)) == sorted(expected)
    for rid in (owed, lost):
        row = await _l2_row(rid)
        assert (row.status, row.claimed_until) == ("RELEASED", None)
    if held:
        assert _row_values(await _l2_row(holder_id)) == before


def _stamp(minutes: int):
    """A `claimed_until` `minutes` from now (negative: an expired claim)."""
    from datetime import datetime, timedelta, timezone

    return datetime.now(timezone.utc) + timedelta(minutes=minutes)


async def _set_stamp(row_id, stamp):
    async with TestSessionLocal() as s:
        row = await s.get(L2PortAssignment, row_id)
        row.claimed_until = stamp
        await s.commit()


def _same_stamp(stored, stamp) -> bool:
    """SQLite drops the time zone; both are UTC here."""
    return stored is not None and stored.replace(tzinfo=None) == stamp.replace(tzinfo=None)


@pytest.mark.parametrize("kind", ["owed", "lost_join"])
async def test_the_teardown_leaves_a_row_a_retry_pass_holds_even_when_its_number_is_held(kind):
    """Review of #2094, finding 1. A row another pass holds a live claim on is that
    pass's: the teardown neither checks nor settles it, also when another reservation
    holds the row's number live on the port. No driver call, and every value of the row
    is unchanged, the claim included. Fails when the own-number check runs ahead of the
    claim check (the release would clear the other pass's claim)."""
    from app.services.nats_consumer import _teardown_from_ledgers

    released, released_vlan = await _seed_released_alloc()
    rid = await _teardown_row(kind, released)
    held = _stamp(3)
    await _set_stamp(rid, held)
    holder_id = await _seed_teardown_holder("same_port_same_number", released_vlan)
    before = _row_values(await _l2_row(rid))
    holder_before = _row_values(await _l2_row(holder_id))
    await _seed_state(frozen=True)

    execute_fn, calls = _vlan_recorder()
    with _patches(execute_fn) as up:
        await _teardown_from_ledgers(RES_ID, up.reader.fresh(), _db_session_factory())

    assert _membership_ops(calls) == []
    after = await _l2_row(rid)
    assert _row_values(after)[:-1] == before[:-1]
    assert _same_stamp(after.claimed_until, held)
    assert _row_values(await _l2_row(holder_id)) == holder_before


@pytest.mark.parametrize(
    "site,kind",
    [
        ("teardown", "owed"),
        ("teardown", "lost_join"),
        ("teardown", "ordinary"),
        ("reconcile", "lost_join"),
        ("reconcile", "ordinary"),
    ],
)
async def test_a_row_settled_for_a_live_holder_has_its_expired_claim_cleared(site, kind):
    """Review of #2094, finding 3. A row whose claim has expired is admitted by both
    passes; when another reservation holds its number live on the port, the settlement
    releases it through `release_l2_membership`, and that write clears the expired
    stamp: no driver call, and the row ends RELEASED with `claimed_until` null."""
    from app.services.nats_consumer import _reconcile_l2_memberships, _teardown_from_ledgers

    released, released_vlan = await _seed_released_alloc()
    rid = await _teardown_row(kind, released)
    await _set_stamp(rid, _stamp(-5))
    holder_id = await _seed_teardown_holder("same_port_same_number", released_vlan)
    holder_before = _row_values(await _l2_row(holder_id))
    await _seed_state(frozen=site == "teardown")

    execute_fn, calls = _vlan_recorder()
    with _patches(execute_fn, fork_wires=[]) as up:
        if site == "teardown":
            await _teardown_from_ledgers(RES_ID, up.reader.fresh(), _db_session_factory())
        else:
            await _reconcile_l2_memberships(RES_ID, [], up.reader.fresh(), _db_session_factory())

    assert _membership_ops(calls) == []
    row = await _l2_row(rid)
    assert (row.status, row.intended, row.claimed_until) == ("RELEASED", "RELEASED", None)
    assert _row_values(await _l2_row(holder_id)) == holder_before


async def test_the_settlement_releases_the_row_it_checked_not_the_keys_first():
    """Review of #2094, finding 6 (the #2029 state). One key holds two FAILED rows on
    the same allocation: the older one under another pass's live claim, the newer one
    the row the pass checked. With the number held live on the port, the settlement
    releases the newer row by its id; the older row, first in the key's order, keeps
    every value, its claim included. Fails when the release picks by key alone. Since
    #2029 the one-live-row index refuses that key, so it is seeded below the guard
    (tests/_ledger_live_key_index.py)."""
    from app.services.l2_membership_service import settle_removal_if_number_held

    await drop_live_key_indexes(test_engine)
    released, released_vlan = await _seed_released_alloc()
    older = await _teardown_row("lost_join", released)
    claim = _stamp(3)
    await _set_stamp(older, claim)
    async with TestSessionLocal() as s:
        # First in the key's order (KEY_ROW_ORDER) by its age, not by a tie on the clock.
        (await s.get(L2PortAssignment, older)).created_at = _stamp(-60)
        await s.commit()
    newer = await _teardown_row("ordinary", released)
    await _seed_teardown_holder("same_port_same_number", released_vlan)
    older_before = _row_values(await _l2_row(older))
    checked = await _l2_row(newer)

    async with TestSessionLocal() as s:
        assert await settle_removal_if_number_held(s, checked, released_vlan) is True

    assert (await _l2_row(newer)).status == "RELEASED"
    after = await _l2_row(older)
    assert _row_values(after)[:-1] == older_before[:-1]
    assert _same_stamp(after.claimed_until, claim)


# --- the wiring_changed reconcile keeps a number a live membership holds on the port (#2092) ---


# The reservation's own ACTIVE row on the port shares the stale row's key, which the
# reconcile leaves out of its stale set before any check (WIRE-STALE-2: a key that is
# ACTIVE is not stale), so the own-reservation holder of the teardown's matrix has no
# stale row to judge here.
RECONCILE_HOLDERS = [h for h in TEARDOWN_HOLDERS if not h.startswith("own_reservation")]


async def _reconcile_stale(execute_fn, *extra):
    """One wiring_changed L2 reconcile of RES_ID with nothing intended, so every FAILED
    intended-ACTIVE row of the reservation is a stale join it settles."""
    from contextlib import ExitStack

    from app.services.nats_consumer import _reconcile_l2_memberships

    with ExitStack() as stack:
        up = stack.enter_context(_patches(execute_fn, fork_wires=[]))
        stack.enter_context(
            patch("app.services.vlan_service.fetch_fabric_id", new=AsyncMock(return_value=FABRIC))
        )
        for p in extra:
            stack.enter_context(p)
        await _reconcile_l2_memberships(RES_ID, [], up.reader.fresh(), _db_session_factory())


@pytest.mark.parametrize("kind", ["lost_join", "ordinary"])
@pytest.mark.parametrize("holder", RECONCILE_HOLDERS)
async def test_the_reconcile_never_removes_a_number_another_membership_holds_live_on_the_port(
    kind, holder
):
    """Issue #2092, through `_reconcile_l2_memberships`. A stale join on its released
    allocation's number N on port P (a lost join, or an ordinary timed-out build) is
    released with no driver call, unparked and unheld, only when another reservation's
    ACTIVE membership on P sits on an ACTIVE allocation holding N. A holder in another
    number, on a released allocation, not ACTIVE itself, or on another port leaves the
    removal of N from P driven, and the row ends RELEASED through it. Every foreign row
    is untouched."""
    released, released_vlan = await _seed_released_alloc()
    rid = await _teardown_row(kind, released)
    holder_id = await _seed_teardown_holder(holder, released_vlan)
    if holder_id is not None:
        before = _row_values(await _l2_row(holder_id))

    execute_fn, calls = _vlan_recorder()
    await _reconcile_stale(execute_fn)

    if holder == "same_port_same_number":
        assert _membership_ops(calls) == []
    else:
        assert _membership_ops(calls) == [("remove_from_vlan", "0/0/1", released_vlan)]
    row = await _l2_row(rid)
    assert (row.status, row.intended, row.last_error, row.claimed_until) == (
        "RELEASED",
        "RELEASED",
        None,
        None,
    )
    assert row.vlan_assignment_id == released
    if holder_id is not None:
        assert _row_values(await _l2_row(holder_id)) == before


@pytest.mark.parametrize("held", [True, False])
async def test_the_reconcile_parks_a_row_under_a_live_build_claim_and_drives_nothing_when_held(
    held,
):
    """The decision for a stale join another pass holds a live build claim on (issue
    #2092). Either way it is parked FAILED intended RELEASED, attempts 0, under the
    stale-build reason, with that claim cleared and no hold. With its number held live
    on the port no removal is driven and the row stays parked for the release retry;
    with no such holder the removal is driven and the row ends RELEASED, as before
    #2092."""
    from app.services.nats_consumer import WIRING_STALE_BUILD_REASON

    released, released_vlan = await _seed_released_alloc()
    rid = await _teardown_row("lost_join", released)
    await _set_stamp(rid, _stamp(3))
    holder_id = None
    if held:
        holder_id = await _seed_teardown_holder("same_port_same_number", released_vlan)
        holder_before = _row_values(await _l2_row(holder_id))

    execute_fn, calls = _vlan_recorder()
    await _reconcile_stale(execute_fn)

    row = await _l2_row(rid)
    if held:
        assert _membership_ops(calls) == []
        assert (row.status, row.intended, row.attempts, row.last_error, row.claimed_until) == (
            "FAILED",
            "RELEASED",
            0,
            WIRING_STALE_BUILD_REASON,
            None,
        )
        assert row.vlan_assignment_id == released
        assert _row_values(await _l2_row(holder_id)) == holder_before
        return
    assert _membership_ops(calls) == [("remove_from_vlan", "0/0/1", released_vlan)]
    assert (row.status, row.claimed_until) == ("RELEASED", None)


@pytest.mark.parametrize("kind", ["lost_join", "ordinary"])
async def test_a_holder_committed_after_the_reconcile_read_still_keeps_the_port(kind):
    """The check reads the ledger under the row's lock at its step, not the reconcile's
    earlier read: another reservation's ACTIVE membership of the number on the port,
    committed after that read, keeps the removal from being driven."""
    released, released_vlan = await _seed_released_alloc()
    rid = await _teardown_row(kind, released)
    seeded = []

    async def _holder_joins():
        seeded.append(await _seed_teardown_holder("same_port_same_number", released_vlan))

    execute_fn, calls = _vlan_recorder()
    await _reconcile_stale(execute_fn, _after_the_failed_rows_read(_holder_joins))

    assert len(seeded) == 1
    assert _membership_ops(calls) == []
    assert (await _l2_row(rid)).status == "RELEASED"
    assert (await _l2_row(seeded[0])).status == "ACTIVE"


async def test_a_holder_committed_at_the_rows_own_step_still_keeps_the_port():
    """The check runs at the row's own step in the apply, after the plan: a holder that
    joins once the reconcile has planned the row and logged in to its switch, right
    before the row's park, still keeps the removal from being driven. A check made when
    the row is planned would miss it."""
    from app.services import wiring_claim

    released, released_vlan = await _seed_released_alloc()
    rid = await _teardown_row("lost_join", released)
    seeded = []
    real = wiring_claim.park_planned

    async def _holder_then_park(parks, db, key, **kwargs):
        if parks is not None and parks.planned(key) and not seeded:
            seeded.append(await _seed_teardown_holder("same_port_same_number", released_vlan))
        return await real(parks, db, key, **kwargs)

    execute_fn, calls = _vlan_recorder()
    await _reconcile_stale(
        execute_fn, patch.object(wiring_claim, "park_planned", new=_holder_then_park)
    )

    assert len(seeded) == 1
    assert [c[0] for c in calls] == ["login", "logout"]
    assert (await _l2_row(rid)).status == "RELEASED"
    assert (await _l2_row(seeded[0])).status == "ACTIVE"


@pytest.mark.parametrize("held", [True, False], ids=["number_held", "number_free"])
async def test_a_build_in_flight_when_the_reconcile_reaches_its_row_ends_undone(held):
    """Review of #2102, must-fix 1. A lost join's build retry has claimed its row, read
    the intent before the save, resolved a fresh allocation, and is inside its
    `add_to_vlan` when the save drops the port and the wiring_changed reconcile reaches
    the row. The reconcile parks the row with the build claim cleared. With the row's
    old number held live on the port by another reservation it drives nothing; with no
    holder it removes that number. Either way the reservation-wide check releases the
    fresh allocation, the build's success loses to that release and its add is undone,
    and its failure write is refused. A later retry settles the parked row: with
    the number held, RELEASED with no driver call (WIRE-LEDGER-16). The held number is
    never removed from the port, and the holder's row keeps every value."""
    import asyncio

    from app.services.nats_consumer import WIRING_STALE_BUILD_REASON, _reconcile_l2_memberships
    from app.services.wiring_retry_service import reattempt_reservation

    released, released_vlan = await _seed_released_alloc()
    rid = await _teardown_row("lost_join", released)
    holder_id = None
    if held:
        holder_id = await _seed_teardown_holder("same_port_same_number", released_vlan)
        holder_before = _row_values(await _l2_row(holder_id))
    loop = asyncio.get_running_loop()
    calls = []
    at_add = {}

    async def _device(device_id, client=None):
        if str(device_id) == SW_L2:
            return SWITCH_DATA
        return {"id": str(device_id), "name": "dut", "connection_type": "Server", "field_data": {}}

    async def _save_lands():
        at_add["claimed"] = (await _l2_row(rid)).claimed_until is not None
        # The save dropped the port: the reconcile reads no intended wire. Its driver
        # calls go through the same patched sandbox, so `calls` records them in order.
        after_save = StubUpstreamReader(
            devices=_device, templates=always(TEMPLATE_DATA), fork_intents=always([])
        )
        await _reconcile_l2_memberships(RES_ID, [], after_save, _db_session_factory())
        at_add["parked"] = _row_values(await _l2_row(rid))

    def execute_fn(driver_path, action, context, **kwargs):
        mk = kwargs.get("method_kwargs") or {}
        calls.append((action, mk.get("port"), mk.get("vlan_id")))
        if action == "add_to_vlan" and not at_add:
            # The driver runs in a worker thread: the save lands while it is on the wire.
            asyncio.run_coroutine_threadsafe(_save_lands(), loop).result(30)
        return SUCCESS_RESULT

    with (
        _patches(execute_fn) as up,
        patch("app.services.vlan_service.fetch_fabric_id", new=AsyncMock(return_value=FABRIC)),
    ):
        await reattempt_reservation(RES_ID, _db_session_factory(), reader=up.reader)

    assert at_add["claimed"] is True
    # Parked, the claim cleared and no hold; with no holder the reconcile's removal then
    # released it.
    assert at_add["parked"][:5] == (
        ("FAILED", "RELEASED", released, 0, WIRING_STALE_BUILD_REASON)
        if held
        else ("RELEASED", "RELEASED", released, 0, None)
    )
    assert at_add["parked"][6] is None
    reconcile_removal = [] if held else [("remove_from_vlan", "0/0/1", released_vlan)]
    assert _membership_ops(calls) == [
        ("add_to_vlan", "0/0/1", PREFERRED_VLAN),
        *reconcile_removal,
        ("remove_from_vlan", "0/0/1", PREFERRED_VLAN),
    ]
    async with TestSessionLocal() as s:
        fresh = (
            (
                await s.execute(
                    select(VlanAssignment).where(VlanAssignment.vlan_id == PREFERRED_VLAN)
                )
            )
            .scalars()
            .all()
        )
    assert [a.status for a in fresh] == ["RELEASED"]
    row = await _l2_row(rid)
    if not held:
        assert (row.status, row.claimed_until) == ("RELEASED", None)
        return
    # Parked, the failure write of the build refused: the row is as the reconcile left it.
    assert _row_values(row) == at_add["parked"]
    assert _row_values(await _l2_row(holder_id)) == holder_before

    later, later_calls = _vlan_recorder()
    with _patches(later, fork_wires=[]) as up:
        await reattempt_reservation(RES_ID, _db_session_factory(), reader=up.reader)
    assert _membership_ops(later_calls) == []
    row = await _l2_row(rid)
    assert (row.status, row.intended, row.claimed_until) == ("RELEASED", "RELEASED", None)
    assert _row_values(await _l2_row(holder_id)) == holder_before


async def test_a_stale_row_moved_after_the_reconcile_read_is_left_as_it_stands():
    """A stale join another writer moved onto another allocation after the reconcile
    read it is not released by the check (only the row on the allocation the reconcile
    read is), and the number the reconcile read, held live on the port, is not removed:
    the row keeps every value on its new allocation for the retry channels."""
    released, released_vlan = await _seed_released_alloc()
    rid = await _teardown_row("lost_join", released)
    await _seed_teardown_holder("same_port_same_number", released_vlan)
    other = await _seed_alloc(vlan_id=OTHER_VLAN)

    async def _moved():
        async with TestSessionLocal() as s:
            row = await s.get(L2PortAssignment, rid)
            row.vlan_assignment_id = other
            await s.commit()

    execute_fn, calls = _vlan_recorder()
    await _reconcile_stale(execute_fn, _after_the_failed_rows_read(_moved))

    assert _membership_ops(calls) == []
    row = await _l2_row(rid)
    assert (row.status, row.intended, row.vlan_assignment_id) == ("FAILED", "ACTIVE", other)
    assert row.claimed_until is None


# --- a landed add's pending removal is superseded only on its own number (issue #1413) ---


@pytest.mark.parametrize("reason", ["owed_undo", "frozen_join", "plain"])
@pytest.mark.parametrize(
    "holder",
    [
        "none",
        "same_port_other_number",
        "same_port_same_number",
        "same_port_same_number_released_allocation",
        "same_port_same_number_failed_membership",
        "other_port_same_number",
    ],
)
async def test_a_landed_add_pending_removal_is_superseded_only_by_a_live_holder_of_its_number(
    reason, holder
):
    """Through the retry entry. A row parked for an add known to have landed on its own
    number N (a lost join's owed undo, or a join recorded on a frozen reservation) is
    settled with no driver call only when an ACTIVE membership on that (switch, port)
    sits on an ACTIVE allocation holding N; a holder in another number, on a released
    allocation, or not ACTIVE itself leaves the removal driven. Any other release row
    keeps WIRE-LEDGER-16 as it was: another reservation's ACTIVE row on the port
    supersedes it, whatever its number."""
    from app.services.l2_membership_service import (
        FROZEN_JOIN_PENDING_REMOVAL,
        JOIN_LOST_ALLOCATION_RELEASED,
        JOIN_UNDO_PENDING_REMOVAL,
    )

    released, released_vlan = await _seed_released_alloc()
    err = {
        "owed_undo": JOIN_UNDO_PENDING_REMOVAL,
        "frozen_join": FROZEN_JOIN_PENDING_REMOVAL,
        "plain": "remove_from_vlan failed: boom",
    }[reason]
    rid = await _seed_l2_failed("0/0/1", "RELEASED", released, attempts=1, err=err)
    if reason == "frozen_join":
        await _seed_state(frozen=True)
    if holder != "none":
        async with TestSessionLocal() as s:
            rival = VlanAssignment(
                reservation_id=uuid.UUID(OTHER_RES),
                fabric_id=uuid.uuid4(),
                vlan_id=released_vlan if "same_number" in holder else OTHER_VLAN,
                switch_device_ids=[SW_L2],
                defined_switch_ids=[SW_L2],
                created_switch_ids=[SW_L2],
                status="RELEASED" if holder.endswith("released_allocation") else "ACTIVE",
            )
            s.add(rival)
            await s.commit()
            rival_id = rival.id
        port = "0/0/1" if holder.startswith("same_port") else "0/0/2"
        if holder.endswith("failed_membership"):
            foreign = await _seed_l2_failed(
                port, "ACTIVE", rival_id, reservation_id=OTHER_RES, attempts=1
            )
        else:
            foreign = await _seed_l2_active(port, rival_id, reservation_id=OTHER_RES)
        foreign_before = await _l2_row(foreign)

    execute_fn, calls = _vlan_recorder()
    with _patches(execute_fn) as up:
        result = await reattempt_reservation(RES_ID, _db_session_factory(), reader=up.reader)

    if reason == "plain":
        superseded = holder.startswith("same_port") and not holder.endswith("failed_membership")
    else:
        superseded = holder == "same_port_same_number"
    row = await _l2_row(rid)
    if superseded:
        assert _membership_ops(calls) == []
        assert row.status == "RELEASED"
        assert result["results"][0]["outcome"] == "superseded"
    else:
        assert _membership_ops(calls) == [("remove_from_vlan", "0/0/1", released_vlan)]
        if reason == "owed_undo":
            assert (row.status, row.intended, row.last_error) == (
                "FAILED",
                "ACTIVE",
                JOIN_LOST_ALLOCATION_RELEASED,
            )
        else:
            assert row.status == "RELEASED"
    if holder != "none":
        kept = await _l2_row(foreign)
        assert (kept.status, kept.intended, kept.vlan_assignment_id) == (
            foreign_before.status,
            foreign_before.intended,
            foreign_before.vlan_assignment_id,
        )


async def test_a_landed_add_pending_removal_with_no_resolvable_number_is_never_superseded():
    """With the row's allocation gone there is no number to judge a holder by, so the
    row is not settled with no driver call, even with another reservation ACTIVE on the
    port (which would supersede an ordinary release row)."""
    from app.services.l2_membership_service import (
        JOIN_UNDO_PENDING_REMOVAL,
        supersede_l2_release_if_reclaimed,
    )

    rid = await _seed_l2_failed(
        "0/0/1", "RELEASED", uuid.uuid4(), attempts=1, err=JOIN_UNDO_PENDING_REMOVAL
    )
    other = await _seed_alloc(reservation_id=OTHER_RES, vlan_id=OTHER_VLAN)
    await _seed_l2_active("0/0/1", other, reservation_id=OTHER_RES)
    loaded = await _l2_row(rid)
    async with TestSessionLocal() as s:
        assert await supersede_l2_release_if_reclaimed(s, loaded) is False
    assert (await _l2_row(rid)).status == "FAILED"


@pytest.mark.parametrize("ledger_owes_undo", [True, False])
async def test_whether_a_row_owes_its_removal_is_read_from_the_ledger_not_the_loaded_row(
    ledger_owes_undo,
):
    """The retry loads its rows before the supersession check, and another pass can
    change a row in between (a lost join's key-based write makes a release row owe the
    removal). The check reads the row as it stands: a holder in another number
    supersedes the row only when the ledger, not the loaded copy, says it owes nothing."""
    from app.services.l2_membership_service import (
        JOIN_UNDO_PENDING_REMOVAL,
        supersede_l2_release_if_reclaimed,
    )

    released, _ = await _seed_released_alloc()
    plain = "remove_from_vlan failed: boom"
    rid = await _seed_l2_failed(
        "0/0/1",
        "RELEASED",
        released,
        attempts=1,
        err=JOIN_UNDO_PENDING_REMOVAL if ledger_owes_undo else plain,
    )
    other = await _seed_alloc(reservation_id=OTHER_RES, vlan_id=OTHER_VLAN)
    await _seed_l2_active("0/0/1", other, reservation_id=OTHER_RES)
    loaded = await _l2_row(rid)
    loaded.last_error = plain if ledger_owes_undo else JOIN_UNDO_PENDING_REMOVAL

    async with TestSessionLocal() as s:
        superseded = await supersede_l2_release_if_reclaimed(s, loaded)
    assert superseded is (not ledger_owes_undo)
    assert (await _l2_row(rid)).status == ("FAILED" if ledger_owes_undo else "RELEASED")


# --- a cancelled undo still records the owed removal (issue #1413) ---


def _sandbox_blocking_on(action_name, started):
    """A stand-in for nats_consumer._run_sandbox that answers success, except that
    `action_name` sets `started` and then waits until its task is cancelled."""
    import asyncio

    async def _sandbox(driver_path, action, context, **kwargs):
        if action == action_name:
            started.set()
            await asyncio.Event().wait()
        return SUCCESS_RESULT

    return patch("app.services.nats_consumer._run_sandbox", new=_sandbox)


@pytest.mark.parametrize("path", ["reconcile", "retry"])
@pytest.mark.parametrize("cancelled_in", ["supersession_check", "driver_call"])
async def test_a_cancelled_undo_records_the_removal_as_owed_and_stays_cancelled(path, cancelled_in):
    """A cancellation that lands inside the undo, at its supersession check or in its
    remove_from_vlan (a real task.cancel), may leave the add on the port: the row is
    recorded owing the removal from the released number, by key on the reconcile and by
    row id with the pass's claims on the retry, and the CancelledError still goes on."""
    import asyncio

    from app.services.l2_membership_service import JOIN_UNDO_PENDING_REMOVAL
    from app.services.wiring_claim import WiringRowClaims
    from app.services.wiring_retry_service import _reattempt_l2_rows

    va = await _seed_alloc()
    started = asyncio.Event()
    execute_fn, _calls = _vlan_recorder()
    if cancelled_in == "driver_call":
        interrupt = _sandbox_blocking_on("remove_from_vlan", started)
    else:
        interrupt = patch(
            "app.services.l2_membership_service.port_holds_number_live",
            new=AsyncMock(side_effect=asyncio.CancelledError()),
        )

    if path == "reconcile":
        work = _first_join(va, execute_fn, interrupt)
    else:
        rid = await _seed_l2_failed("0/0/1", "ACTIVE", va, attempts=2)
        async with TestSessionLocal() as s:
            rows = [await s.get(L2PortAssignment, rid)]

        async def _retry():
            with _patches(execute_fn) as up, _release_at_record_time(va), interrupt:
                await _reattempt_l2_rows(
                    rows, _db_session_factory(), claims=WiringRowClaims(), ctx=up.reader.fresh()
                )

        work = _retry()

    task = asyncio.create_task(work)
    if cancelled_in == "driver_call":
        await asyncio.wait_for(started.wait(), 10)
        task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    (row,) = await _own_rows()
    assert (row.status, row.intended, row.vlan_assignment_id, row.last_error) == (
        "FAILED",
        "RELEASED",
        va,
        JOIN_UNDO_PENDING_REMOVAL,
    )
    assert row.claimed_until is None
    if path == "retry":
        assert (row.id, row.attempts) == (rid, 3)
    else:
        assert row.attempts == 1


async def test_a_failed_owed_write_after_a_cancelled_undo_is_logged_and_the_cancel_wins(
    caplog,
):
    """When the owed write itself raises after an interrupted undo, one line names the
    write's error class and the cancellation, not the write's error, is what goes on."""
    import asyncio
    import logging

    va = await _seed_alloc()
    execute_fn, _calls = _vlan_recorder()
    caplog.set_level(logging.ERROR, logger="app.services.l2_membership_service")
    with pytest.raises(asyncio.CancelledError):
        await _first_join(
            va,
            execute_fn,
            patch(
                "app.services.l2_membership_service.port_holds_number_live",
                new=AsyncMock(side_effect=asyncio.CancelledError()),
            ),
            patch(
                "app.services.l2_membership_service.record_l2_failed",
                new=AsyncMock(side_effect=RuntimeError("db gone")),
            ),
        )
    lines = [
        r for r in caplog.records if getattr(r, "action", None) == "l2_join_undo_owed_write_failed"
    ]
    assert len(lines) == 1
    assert lines[0].error_class == "RuntimeError"
    assert "db gone" not in lines[0].getMessage()
    assert await _own_rows() == []


# --- the lost join's rollback comes before its undo (issue #1413) ---


@pytest.mark.parametrize("undo_ok", [True, False])
async def test_a_lost_join_rolls_back_its_park_of_a_frozen_holder_before_the_undo(undo_ok):
    """The record parks a frozen other reservation's ACTIVE row on the port in the
    join's session before it learns the join lost. The undo commits in that session
    (its execution run), so the rollback must come first: the frozen holder's row is
    left ACTIVE, whether the undo succeeds or fails."""
    from app.services.nats_consumer import _apply_one_vlan_action

    va = await _seed_alloc()
    other_va = await _seed_alloc(reservation_id=OTHER_RES, vlan_id=555)
    foreign = await _seed_l2_active("0/0/1", other_va, reservation_id=OTHER_RES)
    async with TestSessionLocal() as s:
        s.add(ReservationWiringState(reservation_id=uuid.UUID(OTHER_RES), frozen=True))
        await s.commit()
    execute_fn, calls = _vlan_recorder() if undo_ok else _vlan_recorder_failing("remove_from_vlan")
    with (
        _patches(execute_fn),
        patch(
            "app.services.vlan_service.hold_active_allocation", new=AsyncMock(return_value=False)
        ),
    ):
        async with TestSessionLocal() as s:
            await _apply_one_vlan_action(
                s,
                "add_to_vlan",
                "/tmp/driver",
                {},
                set(),
                uuid.UUID(SW_L2),
                uuid.UUID(DRIVER_ID),
                "sha",
                uuid.UUID(RES_ID),
                "0/0/1",
                100,
                va,
                clearance=cleared("add_to_vlan", uuid.UUID(SW_L2), "0/0/1"),
            )
    assert ("remove_from_vlan", "0/0/1", 100) in _membership_ops(calls)
    kept = await _l2_row(foreign)
    assert (kept.status, kept.intended, kept.last_error) == ("ACTIVE", "ACTIVE", None)
    (own,) = await _own_rows()
    assert own.intended == ("ACTIVE" if undo_ok else "RELEASED")


# --- what one row per (reservation, switch, port) cannot track (issue #1413) ---


async def test_a_failed_undo_written_by_key_leaves_a_concurrent_active_row_and_owes_its_own():
    """Pass B recorded this reservation's port ACTIVE on N' while pass A's join on N was
    in flight; A loses and its undo fails. Since #2132 A's key-based owed write never
    takes B's ACTIVE row (a release failure that names N takes only the port's row on N
    or a pending join): B's row stays ACTIVE on N', and the owed removal is recorded on
    a fresh row on N. The retry removes the port from N and releases that row (the port's
    join is tracked by B's row, so it does not become a pending join), and drives
    nothing for N'. Before, the owed write moved B's row onto N, and no row named N'."""
    from app.services.l2_membership_service import JOIN_UNDO_PENDING_REMOVAL

    va = await _seed_alloc()
    fresh = await _seed_alloc(vlan_id=300)
    b_row = await _seed_l2_active("0/0/1", fresh)
    execute_fn, _calls = _vlan_recorder_failing("remove_from_vlan")
    await _first_join(va, execute_fn)
    b = await _l2_row(b_row)
    assert (b.status, b.intended, b.vlan_assignment_id, b.last_error) == (
        "ACTIVE",
        "ACTIVE",
        fresh,
        None,
    )
    (owed,) = [r for r in await _own_rows() if r.id != b_row]
    assert (owed.status, owed.intended, owed.vlan_assignment_id, owed.last_error) == (
        "FAILED",
        "RELEASED",
        va,
        JOIN_UNDO_PENDING_REMOVAL,
    )

    execute_fn, calls = _vlan_recorder()
    with _patches(execute_fn) as up:
        await reattempt_reservation(RES_ID, _db_session_factory(), reader=up.reader)
    assert _membership_ops(calls) == [("remove_from_vlan", "0/0/1", 100)]
    assert (await _l2_row(owed.id)).status == "RELEASED"

    execute_fn, calls = _vlan_recorder()
    with _patches(execute_fn) as up:
        await reattempt_reservation(RES_ID, _db_session_factory(), reader=up.reader)
    assert _membership_ops(calls) == []
    live = [r for r in await _own_rows() if r.status != "RELEASED"]
    assert [(r.id, r.status, r.vlan_assignment_id) for r in live] == [(b_row, "ACTIVE", fresh)]


@pytest.mark.parametrize("reason", ["owed_undo", "frozen_join", "plain"])
async def test_a_frozen_join_never_moves_a_row_parked_for_a_landed_add_off_its_number(
    reason, caplog
):
    """A join on N' recorded after the reservation froze, over this reservation's row
    on N that owes a removal from N: a row parked for an add known to have landed on N
    (a lost join's owed removal, or an earlier frozen join) and, since #2132, a plain
    failed leave are each left as they are, still owing the removal from N, and the
    join parks a row of its own on N' (FROZEN_JOIN_PENDING_REMOVAL), so nothing is
    undone and no `l2_frozen_join_left_owed_row` line is logged. Before #2132 a landed
    add's row was left while N' was undone, and a plain failed leave was moved onto N',
    its removal from N lost."""
    import logging

    from app.services.l2_membership_service import (
        FROZEN_JOIN_PENDING_REMOVAL,
        JOIN_UNDO_PENDING_REMOVAL,
        record_l2_membership_active,
    )

    released, _ = await _seed_released_alloc()
    err = {
        "owed_undo": JOIN_UNDO_PENDING_REMOVAL,
        "frozen_join": FROZEN_JOIN_PENDING_REMOVAL,
        "plain": "remove_from_vlan failed: boom",
    }[reason]
    rid = await _seed_l2_failed("0/0/1", "RELEASED", released, attempts=2, err=err)
    fresh = await _seed_alloc(vlan_id=300)
    await _seed_state(frozen=True)
    caplog.set_level(logging.WARNING, logger="app.services.l2_membership_service")
    async with TestSessionLocal() as s:
        returned = await record_l2_membership_active(s, RES_ID, fresh, SW_L2, "0/0/1")
    row = await _l2_row(rid)
    lines = [
        r for r in caplog.records if getattr(r, "action", None) == "l2_frozen_join_left_owed_row"
    ]
    assert (row.status, row.intended, row.vlan_assignment_id, row.last_error) == (
        "FAILED",
        "RELEASED",
        released,
        err,
    )
    assert row.attempts == 2
    assert lines == []
    assert returned.id != rid
    assert (returned.status, returned.intended, returned.vlan_assignment_id) == (
        "FAILED",
        "RELEASED",
        fresh,
    )
    assert returned.last_error == FROZEN_JOIN_PENDING_REMOVAL


async def test_a_frozen_join_left_off_an_owed_row_still_parks_a_frozen_holder():
    """The frozen park's other write in the same session, a frozen other reservation's
    ACTIVE row on the port, is still committed when the own row is left owing."""
    from app.services.l2_membership_service import (
        STALE_JOIN_SUPERSEDED_PENDING_REMOVAL,
        record_l2_membership_active,
    )

    released, _ = await _seed_released_alloc()
    await _owed_row(released)
    fresh = await _seed_alloc(vlan_id=300)
    other_va = await _seed_alloc(reservation_id=OTHER_RES, vlan_id=555)
    foreign = await _seed_l2_active("0/0/1", other_va, reservation_id=OTHER_RES)
    await _seed_state(frozen=True)
    async with TestSessionLocal() as s:
        s.add(ReservationWiringState(reservation_id=uuid.UUID(OTHER_RES), frozen=True))
        await s.commit()
    async with TestSessionLocal() as s:
        await record_l2_membership_active(s, RES_ID, fresh, SW_L2, "0/0/1")
    parked = await _l2_row(foreign)
    assert (parked.status, parked.intended, parked.last_error) == (
        "FAILED",
        "RELEASED",
        STALE_JOIN_SUPERSEDED_PENDING_REMOVAL,
    )


# --- a removal planned on one number never settles a row that owes another (#1413) ---


async def _released_alloc_with(vlan_id):
    async with TestSessionLocal() as s:
        va = VlanAssignment(
            reservation_id=uuid.UUID(RES_ID),
            fabric_id=FABRIC,
            vlan_id=vlan_id,
            switch_device_ids=[SW_L2],
            defined_switch_ids=[],
            status="RELEASED",
        )
        s.add(va)
        await s.commit()
        return va.id


@pytest.mark.parametrize("planned_from", ["plain_release", "owed_undo", "reconcile"])
async def test_a_removal_planned_on_one_number_never_settles_a_row_that_owes_another(
    planned_from,
):
    """A pass plans the removal of the port from N1 (the retry, from the copy it
    loaded; or the reconcile, from its delta). Before it drives, another writer records
    a lost join's owed removal from N2. Inside #1413's own flow (the other channel
    settled the owed row on N1 into a pending join, whose re-allocated join then lost
    on N2) that write moves the pending join onto N2: the removal of N1 succeeds, the
    row is neither settled into a pending join nor released, and still owes N2. Over a
    plain failed leave, since #2132 the owed write records a row of its own on N2 and
    the leave keeps N1: the removal of N1 releases the leave, and the row on N2 is left
    owing. Either way the next pass removes the port from N2 and settles the row that
    owes it into a pending join."""
    from app.services.l2_membership_service import (
        JOIN_LOST_ALLOCATION_RELEASED,
        JOIN_UNDO_PENDING_REMOVAL,
        record_l2_failed,
        settle_undone_join,
    )
    from app.services.nats_consumer import _apply_one_vlan_action
    from app.services.wiring_claim import WiringRowClaims
    from app.services.wiring_retry_service import _reattempt_l2_rows

    n1 = await _released_alloc_with(1402)
    n2 = await _released_alloc_with(2222)
    first = JOIN_UNDO_PENDING_REMOVAL if planned_from == "owed_undo" else "boom"
    rid = await _seed_l2_failed("0/0/1", "RELEASED", n1, attempts=1, err=first)
    loaded = await _l2_row(rid)

    if planned_from == "owed_undo":
        async with TestSessionLocal() as s:
            assert await settle_undone_join(s, RES_ID, SW_L2, "0/0/1", vlan_assignment_id=n1)
    async with TestSessionLocal() as s:
        await record_l2_failed(
            s, RES_ID, n2, SW_L2, "0/0/1", 1, JOIN_UNDO_PENDING_REMOVAL, intended="RELEASED"
        )

    execute_fn, calls = _vlan_recorder()
    with _patches(execute_fn) as up:
        if planned_from == "reconcile":
            async with TestSessionLocal() as s:
                await _apply_one_vlan_action(
                    s,
                    "remove_from_vlan",
                    "/tmp/driver",
                    {},
                    set(),
                    uuid.UUID(SW_L2),
                    uuid.UUID(DRIVER_ID),
                    "sha",
                    uuid.UUID(RES_ID),
                    "0/0/1",
                    1402,
                    n1,
                    clearance=cleared("remove_from_vlan", uuid.UUID(SW_L2), "0/0/1"),
                )
        else:
            await _reattempt_l2_rows(
                [loaded], _db_session_factory(), claims=WiringRowClaims(), ctx=up.reader.fresh()
            )
    assert _membership_ops(calls) == [("remove_from_vlan", "0/0/1", 1402)]
    owing = rid
    if planned_from != "owed_undo":
        leave = await _l2_row(rid)
        assert (leave.status, leave.vlan_assignment_id) == ("RELEASED", n1)
        (owing,) = [r.id for r in await _own_rows() if r.status != "RELEASED"]
    row = await _l2_row(owing)
    assert (row.status, row.intended, row.vlan_assignment_id, row.last_error) == (
        "FAILED",
        "RELEASED",
        n2,
        JOIN_UNDO_PENDING_REMOVAL,
    )

    # The claim the lost settle left is let lapse; the next pass drives N2.
    async with TestSessionLocal() as s:
        (await s.get(L2PortAssignment, owing)).claimed_until = None
        await s.commit()
    execute_fn, calls = _vlan_recorder()
    with _patches(execute_fn) as up:
        await reattempt_reservation(RES_ID, _db_session_factory(), reader=up.reader)
    assert _membership_ops(calls) == [("remove_from_vlan", "0/0/1", 2222)]
    row = await _l2_row(owing)
    assert (row.status, row.intended, row.vlan_assignment_id, row.last_error) == (
        "FAILED",
        "ACTIVE",
        n2,
        JOIN_LOST_ALLOCATION_RELEASED,
    )


@pytest.mark.parametrize("removal_driven", [True, False])
@pytest.mark.parametrize(
    "kind",
    ["owed_undo", "failed_leave", "pending_join", "active"],
)
@pytest.mark.parametrize("on_expected", [True, False])
async def test_the_release_skips_a_row_moved_onto_another_allocation(
    kind, on_expected, removal_driven
):
    """release_l2_membership with the allocation the caller acted on. A row on another
    allocation is never released, in either mode: a FAILED row (an owed undo, a plain
    failed leave, a pending join) keeps its own removal or join pending, and an ACTIVE
    row records a membership in another number. On that allocation, after a removal
    every kind is released; with no driver call only a FAILED row is (nothing was
    removed, so an ACTIVE row recorded since is a live membership)."""
    from app.services.l2_membership_service import (
        JOIN_LOST_ALLOCATION_RELEASED,
        JOIN_UNDO_PENDING_REMOVAL,
        release_l2_membership,
    )

    n1 = await _released_alloc_with(1402)
    n2 = await _released_alloc_with(2222)
    on = n1 if on_expected else n2
    if kind == "active":
        rid = await _seed_l2_active("0/0/1", on)
    else:
        intended, err = {
            "owed_undo": ("RELEASED", JOIN_UNDO_PENDING_REMOVAL),
            "failed_leave": ("RELEASED", "remove_from_vlan failed: boom"),
            "pending_join": ("ACTIVE", JOIN_LOST_ALLOCATION_RELEASED),
        }[kind]
        rid = await _seed_l2_failed("0/0/1", intended, on, attempts=1, err=err)
    async with TestSessionLocal() as s:
        released = await release_l2_membership(
            s,
            RES_ID,
            SW_L2,
            "0/0/1",
            expected_vlan_assignment_id=n1,
            removal_driven=removal_driven,
        )
    taken = on_expected and (removal_driven or kind != "active")
    row = await _l2_row(rid)
    if taken:
        assert released is not None and row.status == "RELEASED"
    else:
        assert released is None and row.status != "RELEASED"


@pytest.mark.parametrize("expected", ["not_given", "nil"])
async def test_a_nil_expected_allocation_is_not_the_same_as_none_given(expected):
    """The nil placeholder is an allocation like any other here: given, it spares a row
    on a real allocation; None (not given) releases whatever row the key finds."""
    from app.services.l2_membership_service import (
        JOIN_UNDO_PENDING_REMOVAL,
        release_l2_membership,
    )

    n1 = await _released_alloc_with(1402)
    rid = await _seed_l2_failed("0/0/1", "RELEASED", n1, attempts=1, err=JOIN_UNDO_PENDING_REMOVAL)
    kwargs = (
        {}
        if expected == "not_given"
        else {"expected_vlan_assignment_id": uuid.UUID(int=0), "removal_driven": False}
    )
    async with TestSessionLocal() as s:
        await release_l2_membership(s, RES_ID, SW_L2, "0/0/1", **kwargs)
    assert (await _l2_row(rid)).status == ("RELEASED" if expected == "not_given" else "FAILED")


@pytest.mark.parametrize("moved", ["owed_on_real_number", "active_on_another", "active_on_same"])
@pytest.mark.parametrize("site", ["reconcile", "retry", "teardown"])
async def test_a_settlement_with_no_driver_call_spares_a_row_moved_onto_a_real_number(site, moved):
    """The three settlements of a nil-allocation build with no driver call (the
    reconcile's stale build, the retry's build whose intent is gone, the teardown) read
    the row, then release it by key, given the allocation they read and no driver call.
    A write that lands in between is never released over:

    - `owed_on_real_number`: a lost join's key-based owed write moves the row onto a
      real number N; the row is left owing the removal from N.
    - `active_on_another`: another pass's join records the row ACTIVE on a live
      allocation; the row is left ACTIVE there (WIRE-LEDGER-9, both modes).
    - `active_on_same`: the row is ACTIVE on the very allocation the settlement read.
      The shipped writers never record ACTIVE on the nil placeholder (an ACTIVE write
      needs an ACTIVE allocation), so this state is seeded directly; it pins that a
      settlement with no driver call takes only a FAILED row, at each site."""
    from app.services import nats_consumer
    from app.services.l2_membership_service import JOIN_UNDO_PENDING_REMOVAL, record_l2_failed
    from app.services.nats_consumer import (
        _reconcile_l2_memberships,
        _teardown_from_ledgers,
    )
    from app.services.wiring_retry_service import _reattempt_l2_rows

    released, _ = await _seed_released_alloc()
    live = await _seed_alloc(vlan_id=300) if moved == "active_on_another" else None
    rid = await _seed_l2_failed(
        "0/0/1", "ACTIVE", uuid.UUID(int=0), attempts=0, err="recorded hop unresolvable"
    )
    if site == "teardown":
        await _seed_state(frozen=True)

    async def _move():
        async with TestSessionLocal() as s:
            if moved == "owed_on_real_number":
                await record_l2_failed(
                    s,
                    RES_ID,
                    released,
                    SW_L2,
                    "0/0/1",
                    1,
                    JOIN_UNDO_PENDING_REMOVAL,
                    intended="RELEASED",
                )
                return
            row = await s.get(L2PortAssignment, rid)
            row.status, row.intended, row.last_error = "ACTIVE", "ACTIVE", None
            if moved == "active_on_another":
                row.vlan_assignment_id = live
            await s.commit()

    real_vlan_ids_for = nats_consumer._vlan_ids_for

    async def _vlan_ids_for(ids, get_db_session):
        await _move()
        return await real_vlan_ids_for(ids, get_db_session)

    async def _no_intent(*args, **kwargs):
        await _move()
        return []

    execute_fn, calls = _vlan_recorder()
    with (
        _patches(execute_fn, fork_wires=[]) as up,
        patch("app.services.vlan_service.fetch_fabric_id", new=AsyncMock(return_value=FABRIC)),
    ):
        if site == "retry":
            async with TestSessionLocal() as s:
                rows = [await s.get(L2PortAssignment, rid)]
            await _reattempt_l2_rows(
                rows, _db_session_factory(), ctx=up.reader.replace(fork_intents=_no_intent)
            )
        else:
            with patch("app.services.nats_consumer._vlan_ids_for", new=_vlan_ids_for):
                if site == "reconcile":
                    await _reconcile_l2_memberships(
                        RES_ID, [], up.reader.fresh(), _db_session_factory()
                    )
                else:
                    await _teardown_from_ledgers(RES_ID, up.reader.fresh(), _db_session_factory())
    assert _membership_ops(calls) == []
    row = await _l2_row(rid)
    expected = {
        "owed_on_real_number": ("FAILED", "RELEASED", released, JOIN_UNDO_PENDING_REMOVAL),
        "active_on_another": ("ACTIVE", "ACTIVE", live, None),
        "active_on_same": ("ACTIVE", "ACTIVE", uuid.UUID(int=0), None),
    }[moved]
    assert (row.status, row.intended, row.vlan_assignment_id, row.last_error) == expected


# --- a failed removal keeps a landed add's reason and its own-number rule (#1413) ---


@pytest.mark.parametrize("reason", ["owed_undo", "frozen_join"])
async def test_a_failed_removal_keeps_a_landed_adds_reason_so_the_next_tick_still_drives(
    reason, caplog
):
    """Another reservation holds the port in another number. Tick 1 drives the removal
    of the row's number and it fails: the row keeps its reason (one WARNING line with
    a fixed action says so), so tick 2 still judges it by its own number and drives the
    removal again instead of settling it with no driver call."""
    import logging

    from app.services.l2_membership_service import (
        FROZEN_JOIN_PENDING_REMOVAL,
        JOIN_UNDO_PENDING_REMOVAL,
    )

    err = JOIN_UNDO_PENDING_REMOVAL if reason == "owed_undo" else FROZEN_JOIN_PENDING_REMOVAL
    released, released_vlan = await _seed_released_alloc()
    rid = await _seed_l2_failed("0/0/1", "RELEASED", released, attempts=1, err=err)
    if reason == "frozen_join":
        await _seed_state(frozen=True)
    other = await _seed_alloc(reservation_id=OTHER_RES, vlan_id=OTHER_VLAN)
    await _seed_l2_active("0/0/1", other, reservation_id=OTHER_RES)
    caplog.set_level(logging.WARNING, logger="app.services.l2_membership_service")

    execute_fn, calls = _vlan_recorder_failing("remove_from_vlan")
    with _patches(execute_fn) as up:
        await reattempt_reservation(RES_ID, _db_session_factory(), reader=up.reader)
    assert _membership_ops(calls) == [("remove_from_vlan", "0/0/1", released_vlan)]
    row = await _l2_row(rid)
    assert (row.status, row.intended, row.last_error) == ("FAILED", "RELEASED", err)
    lines = [
        r for r in caplog.records if getattr(r, "action", None) == "l2_landed_add_removal_failed"
    ]
    assert len(lines) == 1 and "boom" not in lines[0].getMessage()

    execute_fn, calls = _vlan_recorder()
    with _patches(execute_fn) as up:
        result = await reattempt_reservation(RES_ID, _db_session_factory(), reader=up.reader)
    assert _membership_ops(calls) == [("remove_from_vlan", "0/0/1", released_vlan)]
    assert result["results"][0]["outcome"] != "superseded"


@pytest.mark.parametrize("failure", ["retryable", "pinned"])
@pytest.mark.parametrize("path", ["key", "row_id"])
@pytest.mark.parametrize("reason", ["owed_undo", "frozen_join", "failed_leave"])
async def test_a_failed_removal_keeps_only_a_landed_adds_reason(path, reason, failure, caplog):
    """By key and by row id, a failed removal of a landed add's row keeps its reason and
    logs one line with a fixed action and no error text; an ordinary failed leave takes
    the new failure's reason and logs no such line. A pinned non-retryable failure (a
    deleted switch, a broken driver package) is recorded on every row, a landed add's
    included, with no such line, so the tick stops selecting a row it cannot drive
    instead of re-reading inventory every tick."""
    import logging

    from app.services.l2_membership_service import (
        FROZEN_JOIN_PENDING_REMOVAL,
        JOIN_UNDO_PENDING_REMOVAL,
        record_l2_failed,
    )
    from app.services.wiring_retry_service import is_retryable_failure

    err = {
        "owed_undo": JOIN_UNDO_PENDING_REMOVAL,
        "frozen_join": FROZEN_JOIN_PENDING_REMOVAL,
        "failed_leave": "old",
    }[reason]
    new_error = (
        "remove_from_vlan failed: secret driver text"
        if failure == "retryable"
        else f"{WIRING_UNRESOLVABLE_REASON}: switch not found"
    )
    released, _ = await _seed_released_alloc()
    rid = await _seed_l2_failed("0/0/1", "RELEASED", released, attempts=1, err=err)
    caplog.set_level(logging.WARNING, logger="app.services.l2_membership_service")
    async with TestSessionLocal() as s:
        await record_l2_failed(
            s,
            RES_ID,
            released,
            SW_L2,
            "0/0/1",
            1,
            new_error,
            intended="RELEASED",
            row_id=rid if path == "row_id" else None,
        )
    row = await _l2_row(rid)
    lines = [
        r for r in caplog.records if getattr(r, "action", None) == "l2_landed_add_removal_failed"
    ]
    if reason == "failed_leave" or failure == "pinned":
        assert row.last_error == new_error
        assert lines == []
    else:
        assert row.last_error == err
        assert len(lines) == 1 and "secret" not in lines[0].getMessage()
        assert "execution run" not in lines[0].getMessage()
    assert is_retryable_failure(row.last_error) is (failure == "retryable")


# --- the frozen park on a row that moved since it was read (#1413) ---


def _row_moves_after_read(change):
    """A stand-in for _find_reusable_failed that returns the row as read, then applies
    `change` to it from another session before the caller writes."""
    from app.services import l2_membership_service

    real = l2_membership_service._find_reusable_failed

    async def _read_then_move(db, res, sw, port, prefer_allocation):
        row, parked_on = await real(db, res, sw, port, prefer_allocation)
        async with TestSessionLocal() as s:
            await change(s, await s.get(L2PortAssignment, row.id))
            await s.commit()
        return row, parked_on

    return patch("app.services.l2_membership_service._find_reusable_failed", new=_read_then_move)


async def test_a_frozen_park_never_rewrites_a_row_released_since_it_was_read():
    """The row (a pending join, which the park may take) is released after the park
    read it: the park's UPDATE (which requires FAILED) matches nothing, the RELEASED row
    is left as it is, and a fresh row records this join's allocation for the release
    channel."""
    from datetime import datetime, timezone

    from app.services.l2_membership_service import (
        FROZEN_JOIN_PENDING_REMOVAL,
        record_l2_membership_active,
    )

    n1 = await _released_alloc_with(1402)
    rid = await _seed_l2_failed("0/0/1", "ACTIVE", n1, attempts=1, err="boom")
    fresh = await _seed_alloc(vlan_id=300)
    await _seed_state(frozen=True)

    async def _release(s, row):
        row.status, row.intended, row.last_error = "RELEASED", "RELEASED", None
        row.released_at = datetime.now(timezone.utc)

    with _row_moves_after_read(_release):
        async with TestSessionLocal() as s:
            returned = await record_l2_membership_active(s, RES_ID, fresh, SW_L2, "0/0/1")
    old = await _l2_row(rid)
    assert (old.status, old.vlan_assignment_id, old.last_error) == ("RELEASED", n1, None)
    assert returned.id != rid
    new = await _l2_row(returned.id)
    assert (new.status, new.intended, new.vlan_assignment_id, new.last_error) == (
        "FAILED",
        "RELEASED",
        fresh,
        FROZEN_JOIN_PENDING_REMOVAL,
    )


async def test_a_frozen_park_leaves_a_row_recorded_active_since_and_undoes_its_add(caplog):
    """Another pass recorded the row (a pending join, which the park may take) ACTIVE
    on another allocation after the park read it: the row is left ACTIVE (never a
    second live row for the key), the left line is logged, and this join's add is
    undone at once."""
    import logging

    from app.services.l2_membership_service import record_l2_membership_active

    n1 = await _released_alloc_with(1402)
    other = await _seed_alloc(vlan_id=500)
    rid = await _seed_l2_failed("0/0/1", "ACTIVE", n1, attempts=1, err="boom")
    fresh = await _seed_alloc(vlan_id=300)
    await _seed_state(frozen=True)

    async def _activate(s, row):
        row.status, row.intended, row.vlan_assignment_id = "ACTIVE", "ACTIVE", other

    undo = AsyncMock(return_value=True)
    caplog.set_level(logging.WARNING, logger="app.services.l2_membership_service")
    with _row_moves_after_read(_activate):
        async with TestSessionLocal() as s:
            await record_l2_membership_active(s, RES_ID, fresh, SW_L2, "0/0/1", undo_lost_join=undo)
    row = await _l2_row(rid)
    assert (row.status, row.vlan_assignment_id) == ("ACTIVE", other)
    assert len(await _own_rows()) == 1
    undo.assert_awaited_once()
    assert [
        r for r in caplog.records if getattr(r, "action", None) == "l2_frozen_join_left_live_row"
    ]


@pytest.mark.parametrize("undo", ["removed", "failed", "held_live", "plain_row_parked"])
async def test_a_frozen_join_left_off_an_owed_row_is_undone_at_once(undo, caplog):
    """Through the apply: a frozen reservation's join on N' lands on a port whose row
    on N' itself owes the removal of a lost join's add from N'. The row stays as it is,
    and N''s add is undone in the same switch session: removed, or, when that removal
    fails, logged with a fixed action; no removal when a live membership holds N''s
    number on the port. A plain failed leave on another allocation N is left as it is
    and the join parks a row of its own on N', with no undo (#2132; such a row on
    another allocation, of any reason, is never the park's row)."""
    import logging

    from app.services.l2_membership_service import (
        FROZEN_JOIN_PENDING_REMOVAL,
        JOIN_UNDO_PENDING_REMOVAL,
    )
    from app.services.nats_consumer import _apply_one_vlan_action

    released, _ = await _seed_released_alloc()
    fresh = await _seed_alloc(vlan_id=300)
    if undo == "plain_row_parked":
        rid = await _seed_l2_failed("0/0/1", "RELEASED", released, attempts=1, err="boom")
    else:
        rid = await _owed_row(fresh)
    await _seed_state(frozen=True)
    if undo == "held_live":
        async with TestSessionLocal() as s:
            rival = VlanAssignment(
                reservation_id=uuid.UUID(OTHER_RES),
                fabric_id=uuid.uuid4(),
                vlan_id=300,
                switch_device_ids=[SW_L2],
                defined_switch_ids=[SW_L2],
                created_switch_ids=[SW_L2],
                status="ACTIVE",
            )
            s.add(rival)
            await s.commit()
            rival_id = rival.id
        await _seed_l2_active("0/0/1", rival_id, reservation_id=OTHER_RES)
    execute_fn, calls = (
        _vlan_recorder_failing("remove_from_vlan") if undo == "failed" else _vlan_recorder()
    )
    caplog.set_level(logging.WARNING, logger="app.services.l2_membership_service")
    with _patches(execute_fn):
        async with TestSessionLocal() as s:
            await _apply_one_vlan_action(
                s,
                "add_to_vlan",
                "/tmp/driver",
                {},
                set(),
                uuid.UUID(SW_L2),
                uuid.UUID(DRIVER_ID),
                "sha",
                uuid.UUID(RES_ID),
                "0/0/1",
                300,
                fresh,
                clearance=cleared("add_to_vlan", uuid.UUID(SW_L2), "0/0/1"),
            )
    expected = [("add_to_vlan", "0/0/1", 300)]
    if undo in ("removed", "failed"):
        expected.append(("remove_from_vlan", "0/0/1", 300))
    assert _membership_ops(calls) == expected
    row = await _l2_row(rid)
    if undo == "plain_row_parked":
        # The leave keeps N; the join is parked on N' on its own row, with no undo.
        assert (row.status, row.intended, row.vlan_assignment_id, row.last_error) == (
            "FAILED",
            "RELEASED",
            released,
            "boom",
        )
        (parked,) = [r for r in await _own_rows() if r.id != rid]
        assert (parked.status, parked.intended, parked.vlan_assignment_id) == (
            "FAILED",
            "RELEASED",
            fresh,
        )
        assert parked.last_error == FROZEN_JOIN_PENDING_REMOVAL
    else:
        assert (row.status, row.intended, row.vlan_assignment_id, row.last_error) == (
            "FAILED",
            "RELEASED",
            fresh,
            JOIN_UNDO_PENDING_REMOVAL,
        )
    failed_lines = [
        r for r in caplog.records if getattr(r, "action", None) == "l2_frozen_join_undo_failed"
    ]
    assert len(failed_lines) == (1 if undo == "failed" else 0)


# --- an undo interrupted inside a flush or commit still records the removal (#1413) ---


@pytest.mark.parametrize("raised", ["IntegrityError", "CancelledError"])
async def test_an_undo_interrupted_inside_a_flush_still_records_the_owed_removal(raised):
    """The undo's execution-run write (only the undo's: the add's own run is written
    as usual) fails inside its flush, leaving the session in
    need of a rollback, and the undo ends with that error or with a cancellation raised
    while handling it. The handler rolls back before the owed write, so the row lands
    owing the removal and the undo's exception goes on."""
    import asyncio

    from app.services import execution_service
    from app.services.l2_membership_service import JOIN_UNDO_PENDING_REMOVAL
    from sqlalchemy.exc import IntegrityError

    real_run = execution_service.create_execution_run

    async def _broken_run(db, *args, **kwargs):
        if args[3] != "remove_from_vlan":
            return await real_run(db, *args, **kwargs)
        db.add(
            L2PortAssignment(
                reservation_id=uuid.UUID(OTHER_RES),
                vlan_assignment_id=uuid.uuid4(),
                switch_device_id=uuid.UUID(SW_L2),
                port=None,
                status="FAILED",
                intended="RELEASED",
            )
        )
        try:
            await db.flush()
        except IntegrityError:
            if raised == "CancelledError":
                raise asyncio.CancelledError() from None
            raise

    va = await _seed_alloc()
    execute_fn, _calls = _vlan_recorder()
    expected = IntegrityError if raised == "IntegrityError" else asyncio.CancelledError
    with pytest.raises(expected):
        await _first_join(
            va,
            execute_fn,
            patch("app.services.execution_service.create_execution_run", new=_broken_run),
        )
    (row,) = await _own_rows()
    assert (row.status, row.intended, row.vlan_assignment_id, row.last_error) == (
        "FAILED",
        "RELEASED",
        va,
        JOIN_UNDO_PENDING_REMOVAL,
    )


@pytest.mark.parametrize("exc_type", [GeneratorExit, KeyboardInterrupt, SystemExit])
async def test_an_undo_ended_by_a_closing_or_exiting_exception_writes_nothing(exc_type):
    """GeneratorExit (the coroutine is being closed, nothing may be awaited),
    KeyboardInterrupt, and SystemExit are not caught by the undo's handler: no rollback
    is awaited, no owed row is written, and the exception goes on unchanged, the same
    state as a process that dies inside the undo."""
    from app.services.l2_membership_service import record_l2_membership_active

    va = await _seed_alloc()

    async def _undo():
        raise exc_type()

    with patch(
        "app.services.vlan_service.hold_active_allocation", new=AsyncMock(return_value=False)
    ):
        async with TestSessionLocal() as s:
            with pytest.raises(exc_type):
                await record_l2_membership_active(
                    s, RES_ID, va, SW_L2, "0/0/1", undo_lost_join=_undo
                )
    assert await _own_rows() == []


@pytest.mark.parametrize("reason", ["owed_undo", "frozen_join", "failed_leave"])
async def test_the_stale_build_park_leaves_a_row_already_in_the_release_direction(reason):
    """A row read as a pending build that another writer moved into the release
    direction before the park (a lost join's owed removal, a frozen join, a failed
    leave) keeps its reason and attempts: the park takes only a FAILED intended-ACTIVE
    row (issue #1413)."""
    from app.services.l2_membership_service import (
        FROZEN_JOIN_PENDING_REMOVAL,
        JOIN_UNDO_PENDING_REMOVAL,
        park_stale_l2_build,
    )

    err = {
        "owed_undo": JOIN_UNDO_PENDING_REMOVAL,
        "frozen_join": FROZEN_JOIN_PENDING_REMOVAL,
        "failed_leave": "remove_from_vlan failed: boom",
    }[reason]
    released, _ = await _seed_released_alloc()
    rid = await _seed_l2_failed("0/0/1", "RELEASED", released, attempts=4, err=err)
    async with TestSessionLocal() as s:
        await park_stale_l2_build(s, rid, "stale build reason")
    row = await _l2_row(rid)
    assert (row.status, row.intended, row.last_error, row.attempts) == (
        "FAILED",
        "RELEASED",
        err,
        4,
    )


@pytest.mark.parametrize("moved", ["failed_on_n2", "active_on_n2", "active_on_n1"])
async def test_a_supersession_never_releases_a_row_moved_onto_another_allocation(moved):
    """The any-number supersession of an ordinary release row: the retry loaded it
    FAILED on N1, and another writer moved it before the check: onto N2 as a FAILED
    row, or recorded it ACTIVE (a join's FAILED flip) on N2 or on N1 itself. Another
    reservation holds the port, but the row is not released by the check (it is not the
    FAILED row on N1 the caller read, and nothing was removed), and the check answers
    False, so the caller goes on to its planned removal."""
    from app.services.l2_membership_service import supersede_l2_release_if_reclaimed

    n1 = await _released_alloc_with(1402)
    n2 = await _released_alloc_with(2222)
    rid = await _seed_l2_failed("0/0/1", "RELEASED", n1, attempts=1, err="boom")
    loaded = await _l2_row(rid)
    target = n1 if moved == "active_on_n1" else n2
    async with TestSessionLocal() as s:
        row = await s.get(L2PortAssignment, rid)
        row.vlan_assignment_id = target
        if moved != "failed_on_n2":
            row.status, row.intended, row.last_error = "ACTIVE", "ACTIVE", None
        await s.commit()
    other = await _seed_alloc(reservation_id=OTHER_RES, vlan_id=OTHER_VLAN)
    await _seed_l2_active("0/0/1", other, reservation_id=OTHER_RES)
    async with TestSessionLocal() as s:
        assert await supersede_l2_release_if_reclaimed(s, loaded) is False
    row = await _l2_row(rid)
    assert (row.status, row.vlan_assignment_id) == (
        "FAILED" if moved == "failed_on_n2" else "ACTIVE",
        target,
    )


# --- round 7 of the #1413 review ---


@pytest.mark.parametrize("on", ["another", "same"])
async def test_a_removal_planned_on_one_number_leaves_a_row_recorded_active_on_another(on):
    """Through the apply (the reconcile's shape): a removal planned from N1 succeeds.
    The row is ACTIVE: on N1 it is the ordinary leave and is released; on N2 (another
    pass's join recorded it there after the removal was planned) it is left ACTIVE on
    N2, since on a device that keeps one membership per number (the SR Linux driver)
    the port is still in N2, and releasing the row would leave N2 with no row naming
    it (WIRE-LEDGER-9)."""
    from app.services.nats_consumer import _apply_one_vlan_action

    n1 = await _seed_alloc(vlan_id=1402)
    n2 = await _seed_alloc(vlan_id=2222)
    rid = await _seed_l2_active("0/0/1", n1 if on == "same" else n2)
    execute_fn, calls = _vlan_recorder()
    with _patches(execute_fn):
        async with TestSessionLocal() as s:
            await _apply_one_vlan_action(
                s,
                "remove_from_vlan",
                "/tmp/driver",
                {},
                set(),
                uuid.UUID(SW_L2),
                uuid.UUID(DRIVER_ID),
                "sha",
                uuid.UUID(RES_ID),
                "0/0/1",
                1402,
                n1,
                clearance=cleared("remove_from_vlan", uuid.UUID(SW_L2), "0/0/1"),
            )
    assert _membership_ops(calls) == [("remove_from_vlan", "0/0/1", 1402)]
    row = await _l2_row(rid)
    if on == "same":
        assert (row.status, row.vlan_assignment_id) == ("RELEASED", n1)
    else:
        assert (row.status, row.intended, row.vlan_assignment_id) == ("ACTIVE", "ACTIVE", n2)


@pytest.mark.parametrize("frozen", [True, False])
@pytest.mark.parametrize("row_kind", ["owed_undo", "frozen_join", "active"])
async def test_a_key_based_build_failure_leaves_a_landed_add_or_active_row_as_it_is(
    row_kind, frozen
):
    """A key-based build failure (the reconcile's, with a retryable reason and a real
    allocation, so on a frozen reservation the #1501 park would apply) over a row
    parked for an add that landed on its number (a lost join's owed removal, or a
    frozen join) or over an ACTIVE row writes nothing: the row keeps its number,
    reason, intent, and attempts. Both returns end the transaction, so the row lock the
    key read took is not held past the call. The parked row is on the failure's own
    allocation: since #2132 one on another allocation is never the key path's row, and
    the failure records a row of its own (test_l2_owed_removal_keeps_its_row.py)."""
    from app.services.l2_membership_service import (
        FROZEN_JOIN_PENDING_REMOVAL,
        JOIN_UNDO_PENDING_REMOVAL,
        record_l2_failed,
    )

    released, _ = await _seed_released_alloc()
    fresh = await _seed_alloc(vlan_id=300)
    if row_kind == "active":
        rid = await _seed_l2_active("0/0/1", fresh)
    else:
        err = JOIN_UNDO_PENDING_REMOVAL if row_kind == "owed_undo" else FROZEN_JOIN_PENDING_REMOVAL
        rid = await _seed_l2_failed("0/0/1", "RELEASED", fresh, attempts=2, err=err)
    await _seed_state(frozen=frozen)
    before = await _l2_row(rid)
    async with TestSessionLocal() as s:
        returned = await record_l2_failed(
            s, RES_ID, fresh, SW_L2, "0/0/1", 1, "add_to_vlan failed: boom", intended="ACTIVE"
        )
        assert not s.in_transaction()
    assert returned.id == rid
    row = await _l2_row(rid)
    fields = ("status", "intended", "vlan_assignment_id", "last_error", "attempts")
    assert [getattr(row, f) for f in fields] == [getattr(before, f) for f in fields]


@pytest.mark.parametrize("exc_type", ["RuntimeError", "CancelledError"])
async def test_a_frozen_joins_undo_ended_by_an_exception_is_logged_and_raised(exc_type, caplog):
    """The frozen park left the row owing its own removal and undoes this join's add at
    once. An undo that ends by an exception, a cancellation included, logs one ERROR
    line with the action `l2_frozen_join_undo_failed` and the class name only, then the
    exception goes on; the row is unchanged."""
    import asyncio
    import logging

    from app.services.l2_membership_service import (
        JOIN_UNDO_PENDING_REMOVAL,
        record_l2_membership_active,
    )

    exc = {"RuntimeError": RuntimeError("secret text"), "CancelledError": asyncio.CancelledError()}[
        exc_type
    ]
    # The owed row is on the join's own allocation: since #2132 one on another
    # allocation is never the frozen park's row, so nothing would be undone.
    fresh = await _seed_alloc(vlan_id=300)
    rid = await _owed_row(fresh)
    await _seed_state(frozen=True)
    caplog.set_level(logging.WARNING, logger="app.services.l2_membership_service")
    undo = AsyncMock(side_effect=exc)
    with pytest.raises(type(exc)):
        async with TestSessionLocal() as s:
            await record_l2_membership_active(s, RES_ID, fresh, SW_L2, "0/0/1", undo_lost_join=undo)
    undo.assert_awaited_once()
    row = await _l2_row(rid)
    assert (row.status, row.intended, row.vlan_assignment_id, row.last_error) == (
        "FAILED",
        "RELEASED",
        fresh,
        JOIN_UNDO_PENDING_REMOVAL,
    )
    lines = [
        r for r in caplog.records if getattr(r, "action", None) == "l2_frozen_join_undo_failed"
    ]
    assert len(lines) == 1
    assert lines[0].error_class == exc_type
    assert "secret" not in lines[0].getMessage()


async def test_a_frozen_park_labels_a_row_by_its_state_as_re_read_not_as_first_read(caplog):
    """The frozen park read this reservation's row on the join's own allocation as a
    plain failed leave; before its UPDATE, a lost join's owed write moved it to owe a
    removal. The UPDATE misses, and the re-read refreshes the copy the session already
    holds, so the line names the row as owing (`l2_frozen_join_left_owed_row`), not as
    live."""
    import logging

    from app.services.l2_membership_service import (
        JOIN_UNDO_PENDING_REMOVAL,
        record_l2_membership_active,
    )

    fresh = await _seed_alloc(vlan_id=300)
    rid = await _seed_l2_failed("0/0/1", "RELEASED", fresh, attempts=1, err="boom")
    await _seed_state(frozen=True)

    async def _owe(s, row):
        row.last_error = JOIN_UNDO_PENDING_REMOVAL

    undo = AsyncMock(return_value=True)
    caplog.set_level(logging.WARNING, logger="app.services.l2_membership_service")
    with _row_moves_after_read(_owe):
        async with TestSessionLocal() as s:
            await record_l2_membership_active(s, RES_ID, fresh, SW_L2, "0/0/1", undo_lost_join=undo)
    undo.assert_awaited_once()
    actions = [getattr(r, "action", None) for r in caplog.records]
    assert "l2_frozen_join_left_owed_row" in actions
    assert "l2_frozen_join_left_live_row" not in actions
    row = await _l2_row(rid)
    assert (row.vlan_assignment_id, row.last_error) == (fresh, JOIN_UNDO_PENDING_REMOVAL)
