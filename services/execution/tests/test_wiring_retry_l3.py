"""Tests for L3 route-pin rows in the wiring retry channels (ADR 0009 phase 5, issue #416).

Covers direction-aware reattempt (an ACTIVE-intended FAILED pin re-provisions the pinned
set via configure_route, a RELEASED-intended one re-removes it via remove_route), the
verbatim-pinned-set discipline (issue #20: the retry drives the STORED routes, never a
re-derived config), the direction-scoped freeze, per-layer labeling in a mixed batch, the
absence of an L3 supersession guard (a per-reservation route set is non-exclusive, so a
stale release cannot harm another reservation), and the non-retryable pinned-reason
classification (no driver call, issue #564).
"""

import uuid
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.models.route_assignment import RouteAssignment
from app.services.nats_consumer import WIRING_UNRESOLVABLE_REASON, ForkIntent
from app.services.wiring_retry_service import (
    WiringReservationFrozen,
    reattempt_reservation,
    run_wiring_retry_tick,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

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


SW_L3 = str(uuid.uuid4())
SW_L3_B = str(uuid.uuid4())
SW_L1 = str(uuid.uuid4())
DUT = str(uuid.uuid4())
DRIVER_ID = str(uuid.uuid4())
RES_ID = str(uuid.uuid4())


def _switch_data(device_id, ctype="Layer 3 Switch"):
    return {
        "id": device_id,
        "name": "L3",
        "template_id": "tmpl-1",
        "driver_id": DRIVER_ID,
        "driver_sha256": "sha",
        "driver_filename": "driver.zip",
        "connection_type": ctype,
        "field_data": {"ip": "10.0.0.1"},
    }


SWITCH_DATA = _switch_data(SW_L3)
SWITCHES = {
    SW_L3: SWITCH_DATA,
    SW_L3_B: _switch_data(SW_L3_B),
    SW_L1: _switch_data(SW_L1, ctype="Layer 1 Switch"),
}
TEMPLATE_DATA = {"id": "tmpl-1", "name": "L3 Template", "sections": []}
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
# build-direction reattempt; the default fork keeps every seeded build intended: SW_L3
# adjacency plus an (a1, a2) L1 pair on SW_L1 for the mixed-batch test.
DEFAULT_FORK_WIRES = [
    _fork_wire(DUT, "eth0", SW_L3, "ge-0/0/1"),
    _fork_wire(str(uuid.uuid4()), "eth0", SW_L1, "a1", edge_key="e1"),
    _fork_wire(SW_L1, "a2", str(uuid.uuid4()), "eth0", edge_key="e1"),
]

PINNED = [
    {"destination": "10.0.0.0/24", "next_hop": "192.168.1.1", "interface": "eth0"},
    {"destination": "10.1.0.0/24", "next_hop": None, "interface": "eth1"},
]
CURRENT_CONFIG = [{"destination": "203.0.113.0/24", "next_hop": None, "interface": "eth9"}]


def _recorder(fail=None):
    fail = fail or set()
    calls = []

    def execute_fn(driver_path, action, context, **kwargs):
        mk = kwargs.get("method_kwargs") or {}
        calls.append((action, mk.get("destination")))
        if action in fail or (action, mk.get("destination")) in fail:
            return {"success": False, "output": None, "error": "boom", "duration_ms": 1}
        return SUCCESS_RESULT

    return execute_fn, calls


CFG_VERSION_ID = "cfg-version-1"


def _patches(execute_fn, fork_wires=None, l3_routes=None, driver_metadata=None, config_fetch=None):
    async def _device(device_id, client=None):
        found = SWITCHES.get(str(device_id))
        if found is not None:
            return found
        # Wire far ends resolve as plain servers so the revalidation derivations work.
        return {"id": str(device_id), "name": "dut", "connection_type": "Server", "field_data": {}}

    # The switch config is EDITED out from under the pin: any retry that re-derives from
    # config (a bug) would drive CURRENT_CONFIG, which the assertions catch. `id` matches
    # _intent_route's default validated_config_version_id below, so an intent-driven test
    # that does not care about X-A re-validation content hits the gate's trusted fast path.
    async def _config(device_id, client=None):
        return {"id": CFG_VERSION_ID, "config": {"routes": CURRENT_CONFIG}}

    # `config_fetch` overrides it for a test that needs the gate's RE-VALIDATING
    # path (a route with no stamp) to read real `interfaces` (ADR 0014 X-A, X-K).
    config_side_effect = config_fetch or _config

    wires_return = (
        ForkIntent(fork_wires if fork_wires is not None else DEFAULT_FORK_WIRES, l3_routes)
        if l3_routes is not None
        else (DEFAULT_FORK_WIRES if fork_wires is None else fork_wires)
    )

    stack = ExitStack()
    for p in [
        patch("app.services.wiring.upstream._fetch_device", new=AsyncMock(side_effect=_device)),
        patch(
            "app.services.nats_consumer._fetch_template", new=AsyncMock(return_value=TEMPLATE_DATA)
        ),
        patch(
            "app.services.wiring.upstream._fetch_latest_config",
            new=AsyncMock(side_effect=config_side_effect),
        ),
        patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/driver")),
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute_fn),
        patch(
            "app.services.nats_consumer._fetch_fork_intended_wires",
            new=AsyncMock(return_value=wires_return),
        ),
        # ADR 0014 addendum X-G (issue #755): the driver's cached capability
        # claim. Left unpatched, the real function finds no DriverCache row here
        # and answers DEFAULT_DRIVER_METADATA (supports_vrf False).
        *(
            [
                patch(
                    "app.services.driver_loader.get_driver_metadata",
                    new=AsyncMock(return_value=driver_metadata),
                )
            ]
            if driver_metadata is not None
            else []
        ),
    ]:
        stack.enter_context(p)
    return stack


def _intent_route(
    destination,
    interface,
    next_hop=None,
    virtual_router=None,
    validated_config_version_id=CFG_VERSION_ID,
    device_id=SW_L3,
):
    return {
        "device_id": device_id,
        "destination": destination,
        "interface": interface,
        "next_hop": next_hop,
        "virtual_router": virtual_router,
        "validated_config_version_id": validated_config_version_id,
    }


async def _seed_l3_failed(
    intended, *, device_id=SW_L3, routes=None, attempts=3, err="boom", reservation_id=RES_ID
):
    async with TestSessionLocal() as s:
        row = RouteAssignment(
            reservation_id=uuid.UUID(reservation_id),
            device_id=uuid.UUID(device_id),
            routes=routes if routes is not None else PINNED,
            status="FAILED",
            intended=intended,
            attempts=attempts,
            last_error=err,
        )
        s.add(row)
        await s.commit()
        await s.refresh(row)
        return row.id


async def _seed_state(frozen=False):
    async with TestSessionLocal() as s:
        s.add(ReservationWiringState(reservation_id=uuid.UUID(RES_ID), frozen=frozen))
        await s.commit()


async def _l3_row(row_id):
    async with TestSessionLocal() as s:
        return (
            await s.execute(select(RouteAssignment).where(RouteAssignment.id == row_id))
        ).scalar_one()


# --- direction-aware reattempt ---


async def test_build_direction_retry_reconfigures_pinned_set_and_ends_active():
    rid = await _seed_l3_failed("ACTIVE")
    execute_fn, calls = _recorder()
    with _patches(execute_fn):
        result = await reattempt_reservation(RES_ID, _db_session_factory())
    dests = {d for a, d in calls if a == "configure_route"}
    assert dests == {"10.0.0.0/24", "10.1.0.0/24"}, "the PINNED set, not the edited config"
    assert not any(d == "203.0.113.0/24" for _a, d in calls), "never re-derives from config"
    row = await _l3_row(rid)
    assert row.status == "ACTIVE"
    out = result["results"][0]
    assert out["outcome"] == "reconnected"
    assert out["layer"] == "l3"
    assert out["route_count"] == 2
    assert out["switch_device_id"] == SW_L3


async def test_release_direction_retry_removes_pinned_set_and_ends_released():
    rid = await _seed_l3_failed("RELEASED")
    execute_fn, calls = _recorder()
    with _patches(execute_fn):
        result = await reattempt_reservation(RES_ID, _db_session_factory())
    dests = {d for a, d in calls if a == "remove_route"}
    assert dests == {"10.0.0.0/24", "10.1.0.0/24"}
    row = await _l3_row(rid)
    assert row.status == "RELEASED"
    assert result["results"][0]["outcome"] == "released"


async def test_build_retry_repeat_failure_accumulates_attempts():
    rid = await _seed_l3_failed("ACTIVE", attempts=3)
    execute_fn, _calls = _recorder(fail={"configure_route"})
    with _patches(execute_fn):
        result = await reattempt_reservation(RES_ID, _db_session_factory())
    row = await _l3_row(rid)
    assert row.status == "FAILED"
    assert row.intended == "ACTIVE"
    assert row.attempts > 3, "attempts accumulate on repeat failure"
    assert result["results"][0]["outcome"] == "still_failed"


async def test_retry_non_retryable_pinned_reason_makes_no_driver_call():
    """A FAILED L3 route pin with a pinned reason is reported not_retryable without a
    driver call (issue #564, mirroring the L1 coverage in test_wiring_retry_service.py)."""
    rid = await _seed_l3_failed("ACTIVE", attempts=0, err=WIRING_UNRESOLVABLE_REASON)
    execute_fn, calls = _recorder()
    with _patches(execute_fn):
        result = await reattempt_reservation(RES_ID, _db_session_factory())
    assert calls == [], "no driver call for a non-retryable intent"
    row = await _l3_row(rid)
    assert row.status == "FAILED"
    assert result["results"] == [
        {
            "id": str(rid),
            "switch_device_id": SW_L3,
            "route_count": 2,
            "outcome": "not_retryable",
            "status": "FAILED",
            "attempts": 0,
            "last_error": WIRING_UNRESOLVABLE_REASON,
            "layer": "l3",
        }
    ]


# --- frozen direction scoping ---


async def test_frozen_pure_build_l3_raises():
    await _seed_l3_failed("ACTIVE")
    await _seed_state(frozen=True)
    execute_fn, calls = _recorder()
    with _patches(execute_fn):
        with pytest.raises(WiringReservationFrozen):
            await reattempt_reservation(RES_ID, _db_session_factory())
    assert calls == [], "no driver call for a frozen pure-build L3 retry"


async def test_frozen_processes_release_reports_build_frozen():
    build_id = await _seed_l3_failed("ACTIVE", device_id=SW_L3)
    # A second SWITCH's release row on the same reservation (the ledger keys pins on
    # (reservation, device), so a build and a release live on distinct switches).
    release_id = await _seed_l3_failed("RELEASED", device_id=SW_L3_B)
    await _seed_state(frozen=True)
    execute_fn, calls = _recorder()
    with _patches(execute_fn):
        result = await reattempt_reservation(RES_ID, _db_session_factory())
    outcomes = {r["id"]: r["outcome"] for r in result["results"]}
    assert outcomes[str(build_id)] == "frozen"
    assert outcomes[str(release_id)] == "released"
    assert not any(a == "configure_route" for a, _d in calls), "build not driven while frozen"
    assert any(a == "remove_route" for a, _d in calls)


# --- no supersession for L3 (documented-away): a release still fires its driver removal ---


async def test_l3_release_is_not_superseded_by_another_reservation_on_same_switch():
    """Route pins are per-reservation and non-exclusive, so another reservation holding
    ACTIVE routes on the same switch does NOT supersede this reservation's stuck release:
    the removal must still run (removing THIS reservation's routes never touches theirs)."""
    other_res = str(uuid.uuid4())
    async with TestSessionLocal() as s:
        s.add(
            RouteAssignment(
                reservation_id=uuid.UUID(other_res),
                device_id=uuid.UUID(SW_L3),
                routes=PINNED,
                status="ACTIVE",
                intended="ACTIVE",
            )
        )
        await s.commit()
    rid = await _seed_l3_failed("RELEASED")
    execute_fn, calls = _recorder()
    with _patches(execute_fn):
        result = await reattempt_reservation(RES_ID, _db_session_factory())
    assert any(a == "remove_route" for a, _d in calls), "the release must still fire its driver"
    assert result["results"][0]["outcome"] == "released"
    row = await _l3_row(rid)
    assert row.status == "RELEASED"


# --- mixed L1 + L3 batch, per-layer labeling ---


async def test_tick_labels_layers_and_counts_l3(monkeypatch):
    monkeypatch.setattr("app.config.settings.wiring_retry_batch_size", 10)
    monkeypatch.setattr("app.config.settings.wiring_retry_max_attempts", 100)
    await _seed_l3_failed("ACTIVE", attempts=1)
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
    with _patches(execute_fn):
        stats = await run_wiring_retry_tick(_db_session_factory())

    assert stats["rows_due"] == 2
    assert stats["l1_rows_retried"] == 1
    assert stats["l3_rows_retried"] == 1
    assert stats["rows_retried"] == 2
    assert stats["reconnected"] == 2


# --- Build-intent revalidation before a build retry (issue #491) ---


async def test_l3_build_intent_gone_parks_and_makes_no_driver_call():
    from app.services.nats_consumer import WIRING_STALE_BUILD_REASON

    rid = await _seed_l3_failed("ACTIVE", attempts=3)
    execute_fn, calls = _recorder()
    with _patches(execute_fn, fork_wires=[]):
        result = await reattempt_reservation(RES_ID, _db_session_factory())

    assert calls == [], "no driver call for a provision whose adjacency is gone"
    row = await _l3_row(rid)
    assert row.status == "FAILED"
    assert row.intended == "RELEASED", "the direction flipped to the release channel"
    assert row.attempts == 0, "attempts reset: the release direction has not failed yet"
    assert row.last_error == WIRING_STALE_BUILD_REASON
    assert row.routes == PINNED, "the pinned set survives the park verbatim (issue #20)"
    assert result["results"][0]["outcome"] == "still_failed"


async def test_l3_parked_stale_provision_settles_through_remove_on_next_pass():
    """The #479 chain shape for L3: pass 1 parks the stale provision; pass 2 drives
    remove_route for the PINNED set verbatim and the row converges RELEASED."""
    rid = await _seed_l3_failed("ACTIVE", attempts=3)
    execute_fn, calls = _recorder()
    with _patches(execute_fn, fork_wires=[]):
        await reattempt_reservation(RES_ID, _db_session_factory())
    with _patches(execute_fn, fork_wires=[]):
        result = await reattempt_reservation(RES_ID, _db_session_factory())

    removed = {d for a, d in calls if a == "remove_route"}
    assert removed == {"10.0.0.0/24", "10.1.0.0/24"}, "the PINNED set, never re-derived"
    assert not any(a == "configure_route" for a, _d in calls)
    row = await _l3_row(rid)
    assert row.status == "RELEASED"
    assert result["results"][0]["outcome"] == "released"


async def test_l3_fetch_failure_leaves_build_row_untouched():
    from app.services.nats_consumer import TransientUpstreamError

    rid = await _seed_l3_failed("ACTIVE", attempts=3)
    execute_fn, calls = _recorder()
    with _patches(execute_fn):
        with patch(
            "app.services.nats_consumer._fetch_fork_intended_wires",
            new=AsyncMock(side_effect=TransientUpstreamError("cabling down")),
        ):
            result = await reattempt_reservation(RES_ID, _db_session_factory())

    assert calls == [], "unverifiable intent never drives hardware"
    row = await _l3_row(rid)
    assert row.status == "FAILED"
    assert row.intended == "ACTIVE", "an unverifiable row is left untouched, not parked"
    assert row.attempts == 3
    assert row.last_error == "boom"
    assert result["results"][0]["outcome"] == "still_failed"


async def test_reattempt_l3_rows_skips_id_deleted_before_refresh():
    """_reattempt_l3_rows drives the ORM row objects it is handed directly, then
    refetches by id afterward. A row deleted in that window is skipped in the
    returned outcomes rather than raising, even though its driver call still fired
    (the L3 analogue of the L1 _reattempt_rows race)."""
    from app.services.wiring_retry_service import _reattempt_l3_rows

    rid = await _seed_l3_failed("ACTIVE", attempts=0)
    async with TestSessionLocal() as db:
        rows = (
            (await db.execute(select(RouteAssignment).where(RouteAssignment.id == rid)))
            .scalars()
            .all()
        )
    async with TestSessionLocal() as s:
        victim = await s.get(RouteAssignment, rid)
        await s.delete(victim)
        await s.commit()

    execute_fn, calls = _recorder()
    with _patches(execute_fn):
        outcomes = await _reattempt_l3_rows(rows, _db_session_factory())

    assert outcomes == [], "a row missing on refresh contributes no outcome, not an error"
    # Issue #817 changed this deliberately: the per-row drive claim is a
    # compare-and-swap on (id, status FAILED), so a row DELETED before its claim can
    # never be claimed and is never driven. Before the claim the apply keyed off the
    # port pair alone and fired the driver for a ledger row that no longer existed,
    # with nothing left to record the outcome against. Not driving it is the point.
    assert not any(c[0] in ("configure_route", "remove_route") for c in calls), (
        "the deleted pin's driver call must not fire: its claim cannot be taken"
    )


# --- ADR 0014 addendum X5 (issue #34 phase 3): retry-channel intent revalidation ---


async def test_l3_build_retry_with_current_intent_drives_intent_not_stale_pin():
    """When the fork carries CURRENT intent for a still-adjacent switch, the
    retry drives that intent instead of the FAILED row's own (possibly stale)
    `routes`, and the pin advances to match."""
    rid = await _seed_l3_failed("ACTIVE", routes=PINNED)
    new_intent = [_intent_route("10.77.0.0/24", "eth7")]
    execute_fn, calls = _recorder()
    with _patches(execute_fn, l3_routes={SW_L3: new_intent}):
        result = await reattempt_reservation(RES_ID, _db_session_factory())

    dests = {d for a, d in calls if a == "configure_route"}
    assert dests == {"10.77.0.0/24"}, "the CURRENT intent drove, not the stale row.routes (PINNED)"
    row = await _l3_row(rid)
    assert row.status == "ACTIVE"
    assert {r["destination"] for r in row.routes} == {"10.77.0.0/24"}, "the pin advanced to intent"
    assert result["results"][0]["outcome"] == "reconnected"


async def test_l3_build_retry_without_intent_drives_row_routes_verbatim():
    """A switch with no CURRENT fork intent (never had any, or it was removed
    since the row failed) retries with the row's own pinned `routes` verbatim,
    unchanged from before phase 3 (addendum X4's "keep the applied set")."""
    rid = await _seed_l3_failed("ACTIVE", routes=PINNED)
    execute_fn, calls = _recorder()
    with _patches(execute_fn):
        await reattempt_reservation(RES_ID, _db_session_factory())
    dests = {d for a, d in calls if a == "configure_route"}
    assert dests == {"10.0.0.0/24", "10.1.0.0/24"}
    row = await _l3_row(rid)
    assert row.status == "ACTIVE"


async def test_l3_build_retry_with_intent_gate_failure_makes_no_driver_call():
    """A retry whose CURRENT intent fails the X-A/X-F gate (here: a VRF route,
    X-F) drives nothing and re-records the row FAILED with the gate's reason."""
    rid = await _seed_l3_failed("ACTIVE", routes=PINNED, attempts=1)
    bad_intent = [_intent_route("10.80.0.0/24", "eth1", virtual_router="red")]
    execute_fn, calls = _recorder()
    with _patches(execute_fn, l3_routes={SW_L3: bad_intent}):
        result = await reattempt_reservation(RES_ID, _db_session_factory())
    assert calls == [], "no driver call once the gate refuses the intent"
    row = await _l3_row(rid)
    assert row.status == "FAILED"
    assert row.intended == "ACTIVE"
    assert row.last_error == "l3_vrf_unsupported"
    assert result["results"][0]["outcome"] == "still_failed"


async def test_l3_build_retry_with_vrf_intent_drives_when_the_driver_declares_support():
    """The X-G mirror of the test above: the same VRF intent, against a driver
    whose cached metadata declares supports_vrf, passes the gate and is driven
    with the keyword through the retry channel too."""
    rid = await _seed_l3_failed("ACTIVE", routes=PINNED, attempts=1)
    vrf_intent = [_intent_route("10.80.0.0/24", "eth1", virtual_router="red")]
    seen = []

    def execute_fn(driver_path, action, context, **kwargs):
        seen.append((action, dict(kwargs.get("method_kwargs") or {})))
        return {"success": True, "output": {}, "error": None, "duration_ms": 1}

    with _patches(
        execute_fn,
        l3_routes={SW_L3: vrf_intent},
        driver_metadata={"supports_vrf": True},
    ):
        result = await reattempt_reservation(RES_ID, _db_session_factory())

    configure = [kw for action, kw in seen if action == "configure_route"]
    assert len(configure) == 1, f"expected one configure_route, got {seen!r}"
    assert configure[0]["virtual_router"] == "red"
    row = await _l3_row(rid)
    assert row.status == "ACTIVE"
    assert result["results"][0]["outcome"] == "reconnected"


async def test_l3_build_retry_trunk_skipped_switch_still_retried_when_intent_present():
    """ADR 0014 addendum X-B applies to the retry channel's adjacency check too:
    a switch the inter-switch trunk inference would normally exclude is still
    considered adjacent, and so IS retried, when it carries fork intent."""
    rid = await _seed_l3_failed("ACTIVE", routes=PINNED, device_id=SW_L3)
    trunk_wire = _fork_wire(SW_L3, "eth1", SW_L3_B, "eth1")
    intent = [_intent_route("10.90.0.0/24", "eth1", device_id=SW_L3)]
    execute_fn, calls = _recorder()
    with _patches(execute_fn, fork_wires=[trunk_wire], l3_routes={SW_L3: intent}):
        result = await reattempt_reservation(RES_ID, _db_session_factory())
    assert {d for a, d in calls if a == "configure_route"} == {"10.90.0.0/24"}
    row = await _l3_row(rid)
    assert row.status == "ACTIVE"
    assert result["results"][0]["outcome"] == "reconnected"


# --- ADR 0014 addendum X-K (issue #756): the retry channel's wired ports -----


async def _config_with_interfaces(device_id, client=None):
    """A config whose interfaces declare X-J's mapping: eth1 is the physical
    interface behind port ge-0/0/1 (what DEFAULT_FORK_WIRES cables SW_L3 on),
    and eth9 is a physical interface with no cable at all."""
    return {
        "id": "cfg-version-with-interfaces",
        "config": {
            "interfaces": [
                {"name": "eth1", "ip": "10.77.0.1/24", "port": "ge-0/0/1"},
                {"name": "eth9", "ip": "10.99.0.1/24"},
            ],
            "routes": CURRENT_CONFIG,
        },
    }


async def test_l3_build_retry_gate_refuses_intent_on_an_unwired_interface():
    """The retry channel derives the gate's wired ports from the SAME fork fetch
    its adjacency check uses: a route on eth9 (no hop on its port) is refused
    with l3_interface_unwired and drives nothing. Drop the `wired_ports=`
    argument at that call site and this test goes green-to-red."""
    rid = await _seed_l3_failed("ACTIVE", routes=PINNED, attempts=1)
    intent = [_intent_route("10.80.0.0/24", "eth9", validated_config_version_id=None)]
    execute_fn, calls = _recorder()
    with _patches(execute_fn, l3_routes={SW_L3: intent}, config_fetch=_config_with_interfaces):
        result = await reattempt_reservation(RES_ID, _db_session_factory())
    assert calls == [], "no driver call for a route on an unwired interface"
    row = await _l3_row(rid)
    assert row.status == "FAILED"
    assert row.intended == "ACTIVE"
    assert row.last_error == "l3_interface_unwired"
    assert result["results"][0]["outcome"] == "still_failed"


async def test_l3_build_retry_drives_intent_on_the_interface_that_is_wired():
    """The positive control for the test above: the same config, a route on
    eth1, whose declared port IS the one the fork's wires land on."""
    rid = await _seed_l3_failed("ACTIVE", routes=PINNED, attempts=1)
    intent = [_intent_route("10.81.0.0/24", "eth1", validated_config_version_id=None)]
    execute_fn, calls = _recorder()
    with _patches(execute_fn, l3_routes={SW_L3: intent}, config_fetch=_config_with_interfaces):
        result = await reattempt_reservation(RES_ID, _db_session_factory())
    assert {d for a, d in calls if a == "configure_route"} == {"10.81.0.0/24"}
    row = await _l3_row(rid)
    assert row.status == "ACTIVE"
    assert result["results"][0]["outcome"] == "reconnected"


# --- ADR 0014 phase 3 review fix P1: gate TransientUpstreamError isolation ---


async def test_l3_build_retry_gate_transient_failure_isolated_per_row(monkeypatch):
    """Review fix P1 (issue #34 phase 3 review): a TransientUpstreamError from
    the X-A gate's config re-validation for ONE row, in ONE reservation, must
    not drop every OTHER reservation's already-accumulated retry entries for
    the tick. Before the fix, an unwrapped `_gate_l3_drive_routes` call let this
    exception escape `_reattempt_l3_rows` entirely, discarding every other
    reservation's `by_res` entries too, not just the raising row's."""
    monkeypatch.setattr("app.config.settings.wiring_retry_batch_size", 10)
    monkeypatch.setattr("app.config.settings.wiring_retry_max_attempts", 100)

    res_a = str(uuid.uuid4())
    res_b = str(uuid.uuid4())
    rid_a = await _seed_l3_failed("ACTIVE", routes=PINNED, device_id=SW_L3, reservation_id=res_a)
    rid_b = await _seed_l3_failed("ACTIVE", routes=PINNED, device_id=SW_L3_B, reservation_id=res_b)

    intent_a = [
        _intent_route("10.95.0.0/24", "eth1", validated_config_version_id=None, device_id=SW_L3)
    ]
    intent_b = [_intent_route("10.96.0.0/24", "eth1", device_id=SW_L3_B)]

    fork_wires = [
        _fork_wire(DUT, "eth0", SW_L3, "ge-0/0/1"),
        _fork_wire(str(uuid.uuid4()), "eth0", SW_L3_B, "ge-0/0/2"),
    ]

    async def _config_raising_for_sw_l3(device_id, client=None):
        from app.services.nats_consumer import TransientUpstreamError

        if str(device_id) == SW_L3:
            raise TransientUpstreamError("inventory hiccup")
        return {"id": CFG_VERSION_ID, "config": {"routes": CURRENT_CONFIG}}

    async def _device(device_id, client=None):
        found = SWITCHES.get(str(device_id))
        if found is not None:
            return found
        return {"id": str(device_id), "name": "dut", "connection_type": "Server", "field_data": {}}

    execute_fn, calls = _recorder()
    with (
        patch("app.services.wiring.upstream._fetch_device", new=AsyncMock(side_effect=_device)),
        patch(
            "app.services.nats_consumer._fetch_template", new=AsyncMock(return_value=TEMPLATE_DATA)
        ),
        patch(
            "app.services.wiring.upstream._fetch_latest_config",
            new=AsyncMock(side_effect=_config_raising_for_sw_l3),
        ),
        patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/driver")),
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute_fn),
        patch(
            "app.services.nats_consumer._fetch_fork_intended_wires",
            new=AsyncMock(
                return_value=ForkIntent(fork_wires, {SW_L3: intent_a, SW_L3_B: intent_b})
            ),
        ),
    ):
        await run_wiring_retry_tick(_db_session_factory())

    # RES_B's row was still driven despite RES_A's gate failure.
    assert {d for a, d in calls if a == "configure_route"} == {"10.96.0.0/24"}
    row_b = await _l3_row(rid_b)
    assert row_b.status == "ACTIVE"

    # RES_A's row is untouched: stays FAILED, not driven, not corrupted, not
    # dropped from the tick's bookkeeping entirely.
    row_a = await _l3_row(rid_a)
    assert row_a.status == "FAILED"
    assert row_a.routes == PINNED
