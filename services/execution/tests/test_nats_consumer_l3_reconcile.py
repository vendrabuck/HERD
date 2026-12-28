"""Consumer tests for the L3 layered adjacency reconcile (ADR 0009 phase 5, issue #416;
routing-intent precedence and delta added ADR 0014 phase 3, issue #34).

Covers the option-C adjacency derivation (a hop terminating on a Layer 3 Switch makes the
reservation adjacent to it; an L3-to-L3 trunk contributes nothing; a hop reaching an L3
switch THROUGH an L1 switch credits the L3 side; multi-hop shared adjacency dedups), the
provision-on-first-adjacency / deprovision-on-last lifecycle, the pinned-set-verbatim
retry in both directions, result-gated pin writes, the #412 ACTIVE-immutable guard, and
the Decision 4 ordering (L3 runs after L2 within one apply), all driven through
handle_wiring_changed with an in-memory SQLite DB and a mocked sandbox, the pattern the L2
reconcile tests use. The phase 3 section below adds: intent-beats-config precedence, the
intent delta on an already-adjacent switch (add-only/remove-only/mixed/unchanged, call
order, frozen direction scoping, partial-failure pin retention), first-adjacency-with
-intent, intent-removed-keeps-the-applied-set, the X-A stale/missing-stamp re-validation
gate, the X-B trunk-override (explicit intent beats the inter-switch "assumed
provisioned" skip), and the X-F VRF-route refusal.
"""

import asyncio
import logging
import uuid
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from app.database import Base
from app.models.execution_run import ExecutionRun
from app.models.route_assignment import RouteAssignment
from app.services.nats_consumer import (
    _apply_l3_adjacency,
    _derive_l3_adjacency,
    _route_run_identity,
    handle_wiring_changed,
)
from app.services.route_service import record_route_active, record_route_failed
from app.services.wiring.upstream import (
    ForkIntent,
    TransientUpstreamError,
    UpstreamReader,
    _fetch_latest_config,
)
from herd_common.l3_route_identity import route_identity_key
from herd_common.l3_route_limit import MAX_ROUTES_PER_SWITCH
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._driver_audit import (
    DRIVER_RAISED_ERROR,
    NIL_USER,
    SECRET_VALUE,
    TEMPLATE_WITH_SECRET,
    FirstAttemptFails,
    SandboxRecorder,
    assert_runs_audit_calls,
    assert_sandbox_call,
    assert_text_stored_nowhere,
    failed_attempt_lines,
    no_retry_backoff,
    read_runs,
    run_input_params,
)
from tests._route_pin_index import restore_pre_2007_index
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


SW_L3 = str(uuid.uuid4())
SW_L3_B = str(uuid.uuid4())
SW_L2 = str(uuid.uuid4())
SW_L1 = str(uuid.uuid4())
DUT1 = str(uuid.uuid4())
DUT2 = str(uuid.uuid4())
DRIVER_ID = str(uuid.uuid4())
RES_ID = str(uuid.uuid4())
FABRIC = uuid.uuid4()

TEMPLATE_DATA = {"id": "tmpl-1", "name": "L3 Template", "sections": []}
SUCCESS_RESULT = {"success": True, "output": {"result": True}, "error": None, "duration_ms": 5}

ROUTES = [
    {"destination": "10.0.0.0/24", "next_hop": "192.168.1.1", "interface": "eth0"},
    {"destination": "10.1.0.0/24", "next_hop": None, "interface": "eth1"},
]
ROUTES_B = [{"destination": "172.16.0.0/16", "next_hop": "192.0.2.1", "interface": "eth9"}]
EDITED_ROUTES = [{"destination": "203.0.113.0/24", "next_hop": "198.51.100.1", "interface": "eth5"}]


def _dev(device_id, ctype, name="d"):
    return {
        "id": device_id,
        "name": name,
        "template_id": "tmpl-1",
        "driver_id": DRIVER_ID,
        "driver_sha256": "sha256abc",
        "driver_filename": "driver.zip",
        "connection_type": ctype,
        "field_data": {"ip": "10.0.0.1"},
    }


DEVICES = {
    SW_L3: _dev(SW_L3, "Layer 3 Switch", "L3-A"),
    SW_L3_B: _dev(SW_L3_B, "Layer 3 Switch", "L3-B"),
    SW_L2: _dev(SW_L2, "Layer 2 Switch", "L2"),
    SW_L1: _dev(SW_L1, "Layer 1 Switch", "L1"),
    DUT1: _dev(DUT1, "Server", "dut1"),
    DUT2: _dev(DUT2, "Server", "dut2"),
}

DEFAULT_CFG_VERSION_ID = "cfg-version-1"

CONFIG_BY_SWITCH = {
    SW_L3: {"id": DEFAULT_CFG_VERSION_ID, "config": {"routes": ROUTES}},
    SW_L3_B: {"id": DEFAULT_CFG_VERSION_ID, "config": {"routes": ROUTES_B}},
}


def _intent_route(
    destination,
    interface,
    next_hop=None,
    virtual_router=None,
    validated_config_version_id=DEFAULT_CFG_VERSION_ID,
    device_id=None,
):
    """One fork `l3_routes` entry (ADR 0014 phase 3, issue #34): the shape
    cabling's internal fork GET returns. Defaults `validated_config_version_id`
    to the DEFAULT_CFG_VERSION_ID every test switch's config carries, so a
    plain delta/precedence test trusts the route verbatim (the X-A re
    -validation gate's fast path) without needing to also stand up a config
    with `interfaces`; X-A-specific tests override this to exercise the slow
    (re-validating) path instead.
    """
    return {
        "device_id": device_id or SW_L3,
        "destination": destination,
        "interface": interface,
        "next_hop": next_hop,
        "virtual_router": virtual_router,
        "validated_config_version_id": validated_config_version_id,
    }


def _wire(device_a, port_a, device_b, port_b):
    return {
        "device_a_id": device_a,
        "port_a": port_a,
        "device_b_id": device_b,
        "port_b": port_b,
        "layer": "L1",
        "physical_connection_id": str(uuid.uuid4()),
        "edge_key": None,
    }


async def _device_fetch(device_id, client=None):
    return DEVICES.get(str(device_id))


async def _config_fetch(device_id, client=None):
    return CONFIG_BY_SWITCH.get(str(device_id))


def _l3_recorder(fail=None):
    """(execute_fn, calls): calls records (action, destination). `fail` fails matches.

    `fail` is a set of (action, destination) tuples whose sandbox op returns success=False;
    a bare action name (str) in the set fails every call of that action.
    """
    fail = fail or set()
    calls = []

    def execute_fn(driver_path, action, context, **kwargs):
        mk = kwargs.get("method_kwargs") or {}
        dest = mk.get("destination")
        calls.append((action, dest))
        if action in fail or (action, dest) in fail:
            return {"success": False, "output": None, "error": "boom", "duration_ms": 1}
        return SUCCESS_RESULT

    return execute_fn, calls


def _reader(
    fork_wires,
    config_fetch=_config_fetch,
    l3_routes=None,
    device_fetch=_device_fetch,
    template=TEMPLATE_DATA,
    client=None,
):
    wires_return = ForkIntent(fork_wires, l3_routes) if l3_routes is not None else fork_wires
    return StubUpstreamReader(
        devices=device_fetch,
        templates=always(template),
        latest_configs=config_fetch,
        fork_intents=always(wires_return),
        client=client,
    )


def _patches(execute_fn, driver_metadata=None):
    # ADR 0014 addendum X-G (issue #755): the capability claim execution reads
    # from the driver's cached metadata. Defaults to the real function, which
    # finds no DriverCache row in these in-memory tests and so answers
    # DEFAULT_DRIVER_METADATA (supports_vrf False), the closed-by-default case.
    metadata_patches = (
        [
            patch(
                "app.services.driver_loader.get_driver_metadata",
                new=AsyncMock(return_value=driver_metadata),
            )
        ]
        if driver_metadata is not None
        else []
    )
    return [
        patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/driver")),
        *metadata_patches,
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute_fn),
        patch("app.services.vlan_service.fetch_fabric_id", new=AsyncMock(return_value=FABRIC)),
    ]


async def _reconcile(
    fork_wires,
    fork_version=1,
    execute_fn=None,
    calls=None,
    config_fetch=None,
    l3_routes=None,
    driver_metadata=None,
    **patch_kwargs,
):
    if execute_fn is None:
        execute_fn, calls = _l3_recorder()
    kwargs = dict(patch_kwargs)
    if config_fetch is not None:
        kwargs["config_fetch"] = config_fetch
    if l3_routes is not None:
        kwargs["l3_routes"] = l3_routes
    with ExitStack() as stack:
        for p in _patches(execute_fn, driver_metadata):
            stack.enter_context(p)
        await handle_wiring_changed(
            {"reservation_id": RES_ID, "fork_version": fork_version},
            _db_session_factory(),
            reader=_reader(fork_wires, **kwargs),
        )
    return calls


async def _rows(status=None):
    async with TestSessionLocal() as s:
        stmt = select(RouteAssignment)
        if status is not None:
            stmt = stmt.where(RouteAssignment.status == status)
        return (await s.execute(stmt)).scalars().all()


async def _active_switches():
    return {str(r.device_id) for r in await _rows("ACTIVE")}


# --- derivation (option C) ---


async def test_derive_dut_to_l3_joins_switch():
    ctx = StubUpstreamReader(devices=_device_fetch)
    m = await _derive_l3_adjacency([_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")], ctx)
    assert m == {SW_L3}


async def test_derive_l3_to_l3_trunk_contributes_nothing():
    ctx = StubUpstreamReader(devices=_device_fetch)
    m = await _derive_l3_adjacency([_wire(SW_L3, "xe-0/0/9", SW_L3_B, "xe-0/0/9")], ctx)
    assert m == set(), "an inter-switch L3 trunk is assumed provisioned, no adjacency"


async def test_derive_through_l1_credits_the_l3_side():
    """DUT - L1 - L3: two hops; the L3 switch is credited even though no reserved DUT is
    directly adjacent to it (the divergence from the legacy device-set resolver)."""
    wires = [_wire(DUT1, "eth0", SW_L1, "1/0/1"), _wire(SW_L1, "1/0/2", SW_L3, "ge-0/0/1")]
    ctx = StubUpstreamReader(devices=_device_fetch)
    m = await _derive_l3_adjacency(wires, ctx)
    assert m == {SW_L3}


async def test_derive_dedups_shared_adjacency():
    """Two DUTs both adjacent to one L3 switch collapse to one adjacency entry."""
    wires = [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1"), _wire(DUT2, "eth1", SW_L3, "ge-0/0/2")]
    ctx = StubUpstreamReader(devices=_device_fetch)
    m = await _derive_l3_adjacency(wires, ctx)
    assert m == {SW_L3}


# --- reconcile lifecycle ---


async def test_reconcile_provisions_pinned_routes_on_first_adjacency():
    calls = await _reconcile([_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")])
    assert ("configure_route", "10.0.0.0/24") in calls
    assert ("configure_route", "10.1.0.0/24") in calls
    active = await _active_switches()
    assert active == {SW_L3}
    rows = await _rows("ACTIVE")
    assert rows[0].routes == ROUTES, "the switch's config routes were pinned verbatim"


ROUTES_ECMP = [
    {"destination": "10.5.0.0/24", "next_hop": "192.168.1.1", "interface": "eth0"},
    {"destination": "10.5.0.0/24", "next_hop": "192.168.1.2", "interface": "eth0"},
]


async def test_reconcile_ecmp_siblings_both_configured_not_collapsed():
    """Two ECMP routes to the same destination via different next hops must both be
    configured through the L3 apply path, not collapsed to one (issue #448 item 3).

    Restores end-to-end strength for the ECMP non-collapse property: previously it
    was pinned only at the _route_run_identity identity-function level
    (test_route_run_identity_packs_three_fields below), which proves the two
    siblings WOULD get distinct idempotency keys but never proves the reconcile
    apply loop actually drives a driver call for each one rather than deduping by
    destination somewhere upstream (the retired legacy device-set L3 executor had
    an end-to-end pin for exactly this that was deleted with it in ADR 0009 phase
    7). This test drives the real fork-reconcile path (handle_wiring_changed to
    _reconcile_l3_adjacency to _apply_l3_adjacency) with a switch config carrying
    both siblings and asserts both configure_route calls happen and both routes
    are pinned verbatim.
    """

    async def _ecmp_config_fetch(device_id, client=None):
        if str(device_id) == SW_L3:
            return {"config": {"routes": ROUTES_ECMP}}
        return None

    calls = await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")], config_fetch=_ecmp_config_fetch
    )
    configure_calls = [c for c in calls if c[0] == "configure_route"]
    assert configure_calls.count(("configure_route", "10.5.0.0/24")) == 2, (
        "both ECMP siblings must be configured, not collapsed into a single call"
    )

    rows = await _rows("ACTIVE")
    assert len(rows) == 1
    assert rows[0].routes == ROUTES_ECMP, "the pinned set retains both ECMP siblings verbatim"


async def test_reconcile_deprovisions_on_last_adjacency_lost():
    """Emptying the canvas removes exactly the pinned set and releases the pin."""
    await _reconcile([_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")], fork_version=1)
    calls = await _reconcile([], fork_version=2)
    removed = {d for a, d in calls if a == "remove_route"}
    assert removed == {"10.0.0.0/24", "10.1.0.0/24"}, "exactly the pinned set was removed"
    assert await _active_switches() == set()
    released = await _rows("RELEASED")
    assert len(released) == 1 and str(released[0].device_id) == SW_L3


async def test_reconcile_multi_hop_shared_adjacency_keeps_routes_until_last_hop():
    """Two DUTs behind one L3 switch: releasing one hop keeps the routes while the other
    remains (adjacency is shared derived state; only the intended SET can end it)."""
    await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1"), _wire(DUT2, "eth1", SW_L3, "ge-0/0/2")],
        fork_version=1,
    )
    assert await _active_switches() == {SW_L3}

    # Drop only DUT2's hop: the switch is still adjacent via DUT1, so no deprovision.
    calls = await _reconcile([_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")], fork_version=2)
    assert not any(a == "remove_route" for a, _d in calls), "a still-adjacent switch keeps routes"
    assert await _active_switches() == {SW_L3}

    # Drop the last hop: now the switch is deprovisioned.
    calls = await _reconcile([], fork_version=3)
    assert any(a == "remove_route" for a, _d in calls)
    assert await _active_switches() == set()


async def test_reconcile_reuses_pinned_set_not_edited_config_on_reprovision():
    """After a switch is pinned, a later reconcile that re-adds it (e.g. after a FAILED
    build) reuses the PINNED routes, never the switch's current (edited) config."""
    # First provision fails so the row is FAILED (pin captured), config still ROUTES.
    fail_fn, _ = _l3_recorder(fail={"configure_route"})
    await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")], fork_version=1, execute_fn=fail_fn, calls=[]
    )
    failed = await _rows("FAILED")
    assert len(failed) == 1 and failed[0].routes == ROUTES

    # Now the switch's config is edited, and a fresh reconcile re-provisions it cleanly.
    async def _edited_config(device_id, client=None):
        return {"config": {"routes": EDITED_ROUTES}}

    calls = await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")], fork_version=2, config_fetch=_edited_config
    )
    dests = {d for a, d in calls if a == "configure_route"}
    assert dests == {"10.0.0.0/24", "10.1.0.0/24"}, "the ORIGINAL pinned set, not edited config"
    assert await _active_switches() == {SW_L3}


# --- result gating ---


async def test_each_failed_l3_attempt_line_names_the_switch_the_call_ran_on(caplog):
    """WIRE-DRIVER-10 through the L3 path: an adjacency on each of two switches, every
    driver call failing once and succeeding on its retry. Each failed attempt (login,
    each configure_route, and logout on each switch) logs one
    `wiring_driver_call_failed` line whose device id is the id of the switch the call
    ran on, and both switches' routes are provisioned."""
    inner, _calls = _l3_recorder()
    sandbox = FirstAttemptFails(inner)
    wires = [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1"), _wire(DUT2, "eth0", SW_L3_B, "ge-0/0/1")]
    with (
        no_retry_backoff(),
        caplog.at_level(logging.WARNING, logger="app.services.nats_consumer"),
    ):
        await _reconcile(wires, execute_fn=sandbox, calls=[])

    expected = [
        (action, switch)
        for switch, routes in ((SW_L3, ROUTES), (SW_L3_B, ROUTES_B))
        for action in ["login", *["configure_route"] * len(routes), "logout"]
    ]
    assert sorted(sandbox.failed) == sorted(expected)
    assert failed_attempt_lines(caplog.records) == [
        (action, switch, 1) for action, switch in sandbox.failed
    ]
    assert await _active_switches() == {SW_L3, SW_L3_B}


async def test_reconcile_failed_provision_lands_failed_intended_active():
    execute_fn, calls = _l3_recorder(fail={"configure_route"})
    await _reconcile([_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")], execute_fn=execute_fn, calls=calls)
    rows = await _rows()
    assert len(rows) == 1
    assert rows[0].status == "FAILED"
    assert rows[0].intended == "ACTIVE"
    assert rows[0].routes == ROUTES, "the pinned set is captured even on a failed provision"
    assert await _active_switches() == set()


async def test_reconcile_login_failure_parks_provision_failed_no_configure_call():
    """A per-switch login failure (the L3 analogue of the L2 login-failure park path)
    parks the pinned-set provision FAILED intended ACTIVE with the login error, and
    configure_route never reaches the driver for that switch."""
    execute_fn, calls = _l3_recorder(fail={"login"})
    await _reconcile([_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")], execute_fn=execute_fn, calls=calls)

    assert not any(action == "configure_route" for action, _dest in calls), (
        "a login failure must never reach configure_route"
    )
    rows = await _rows()
    assert len(rows) == 1
    assert rows[0].status == "FAILED"
    assert rows[0].intended == "ACTIVE"
    assert rows[0].routes == ROUTES, "the pinned set is still captured on a login failure"
    assert "driver login failed" in rows[0].last_error
    assert await _active_switches() == set()


async def test_reconcile_present_key_falsy_result_is_failure():
    """configure_route returning {"success": False} in its output (transport ok) fails."""

    def execute_fn(driver_path, action, context, **kwargs):
        if action == "configure_route":
            return {"success": True, "output": {"success": False}, "error": None, "duration_ms": 1}
        return SUCCESS_RESULT

    await _reconcile([_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")], execute_fn=execute_fn, calls=[])
    rows = await _rows()
    assert [r.status for r in rows] == ["FAILED"]


async def test_reconcile_bare_data_output_stays_success():
    """An output dict with no `success` key is a bare-data return and stays SUCCESS."""

    def execute_fn(driver_path, action, context, **kwargs):
        if action == "configure_route":
            return {"success": True, "output": {"applied": True}, "error": None, "duration_ms": 1}
        return SUCCESS_RESULT

    await _reconcile([_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")], execute_fn=execute_fn, calls=[])
    assert await _active_switches() == {SW_L3}


# --- #412 guard ---


async def test_record_route_failed_ignores_stale_build_failure_on_active_row():
    """An ACTIVE pin is immutable to a stale BUILD-direction failure writer (#412)."""
    async with TestSessionLocal() as db:
        await record_route_active(db, RES_ID, SW_L3, ROUTES)
    async with TestSessionLocal() as db:
        row = await record_route_failed(
            db, RES_ID, SW_L3, ROUTES, 3, "late boom", intended="ACTIVE"
        )
    assert row.status == "ACTIVE", "the concurrent-proven ACTIVE row is not downgraded"
    assert row.attempts == 0 and row.last_error is None


async def test_record_route_failed_release_direction_flips_active_to_failed():
    """A RELEASE-direction failure on an ACTIVE row IS recorded (issue #369): the routes
    are still installed, and the removal that failed must be retryable."""
    async with TestSessionLocal() as db:
        await record_route_active(db, RES_ID, SW_L3, ROUTES)
    async with TestSessionLocal() as db:
        row = await record_route_failed(
            db, RES_ID, SW_L3, ROUTES, 2, "remove boom", intended="RELEASED"
        )
    assert row.status == "FAILED" and row.intended == "RELEASED"
    assert row.attempts == 2


# --- ordering (Decision 4: L3 after L2 within one apply) ---


async def test_l3_pass_runs_after_l2_within_one_apply():
    """One save that implies both an L2 membership and an L3 adjacency drives the L2 join
    before the L3 provision (Decision 4 ordering)."""
    wires = [_wire(DUT1, "eth0", SW_L2, "0/0/1"), _wire(DUT2, "eth1", SW_L3, "ge-0/0/1")]
    execute_fn, calls = _l3_recorder()
    await _reconcile(wires, execute_fn=execute_fn, calls=calls)
    actions = [a for a, _d in calls]
    assert "add_to_vlan" in actions and "configure_route" in actions
    assert actions.index("add_to_vlan") < actions.index("configure_route"), (
        "the L2 membership pass must complete before the L3 adjacency pass"
    )


async def test_provision_skips_switch_whose_config_has_no_routes():
    """A newly adjacent L3 switch whose latest config declares no routes provisions
    nothing and pins nothing (re-expresses the retired legacy pin
    test_execute_l3_provision_noops_when_config_has_no_routes on the reconcile path)."""

    async def _no_routes_config(device_id, client=None):
        return {"config": {"routes": []}}

    calls = await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")], config_fetch=_no_routes_config
    )
    assert [c for c in calls if c[0] == "configure_route"] == []
    assert await _rows() == []


async def test_provision_wraps_routes_in_one_login_logout():
    """All of a switch's routes provision inside ONE login/logout session
    (re-expresses the retired legacy pin
    test_execute_l3_provision_wraps_routes_in_one_login_logout)."""
    calls = await _reconcile([_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")])
    actions = [a for a, _ in calls]
    assert actions.count("login") == 1
    assert actions.count("logout") == 1
    assert actions.count("configure_route") == len(ROUTES)
    assert actions.index("login") < actions.index("configure_route")
    assert actions.index("logout") > max(i for i, a in enumerate(actions) if a == "configure_route")


# --- surviving-helper unit tests (moved here when the retired device-set L3
# --- executor tests in test_nats_consumer_l3.py were deleted for ADR 0009 phase 7) ---


def test_route_run_identity_packs_four_fields():
    """A route's idempotency identity puts destination in port_a and packs
    interface, next_hop, and virtual_router into port_b as
    "interface|next_hop|virtual_router"; an absent next_hop or virtual_router
    renders as an empty string (ADR 0014 addendum X-G, issue #755, widened the
    packing from three fields to four)."""
    assert _route_run_identity("10.0.0.0/24", "192.168.1.1", "eth0") == (
        "10.0.0.0/24",
        "eth0|192.168.1.1|",
    )
    # None next_hop (an interface route) renders empty between the pipes.
    assert _route_run_identity("10.1.0.0/24", None, "eth1") == ("10.1.0.0/24", "eth1||")


def test_route_run_identity_distinguishes_routes_that_differ_only_by_vrf():
    """Two routes identical but for their VRF land in different kernel routing
    tables on the device, so they must NOT collapse into one guarded action
    (the same non-collapse property ECMP siblings have)."""
    default_table = _route_run_identity("10.0.0.0/24", "192.168.1.1", "eth0", None)
    in_blue = _route_run_identity("10.0.0.0/24", "192.168.1.1", "eth0", "blue")
    in_green = _route_run_identity("10.0.0.0/24", "192.168.1.1", "eth0", "green")
    assert default_table != in_blue
    assert in_blue != in_green
    assert in_blue == ("10.0.0.0/24", "eth0|192.168.1.1|blue")


async def test_config_fetch_5xx_raises_transient_for_nak():
    """An inventory 5xx while fetching a switch's latest config must NAK the event
    (raise TransientUpstreamError), not silently skip the reconcile."""

    class _Resp:
        status_code = 500

    client = AsyncMock()
    client.get = AsyncMock(return_value=_Resp())
    with pytest.raises(TransientUpstreamError):
        await _fetch_latest_config(SW_L3, client)


async def test_config_fetch_404_returns_none():
    """A 404 (no config version for the switch) resolves to None, a clean no-op."""

    class _Resp:
        status_code = 404

    client = AsyncMock()
    client.get = AsyncMock(return_value=_Resp())
    assert await _fetch_latest_config(SW_L3, client) is None


# --- Stale-intent settlement in the full reconcile (issue #491) ---


async def _seed_l3_failed(*, routes=None, attempts=2, err="boom"):
    async with TestSessionLocal() as db:
        row = await record_route_failed(
            db,
            RES_ID,
            SW_L3,
            routes if routes is not None else ROUTES,
            attempts,
            err,
            intended="ACTIVE",
        )
        return row.id


async def test_reconcile_settles_stale_failed_provision_through_remove():
    """A FAILED intended-ACTIVE pin whose switch left the intended adjacency rides the
    deprovision path: remove_route drives the PINNED set verbatim and the row lands
    RELEASED (issue #491)."""
    rid = await _seed_l3_failed()
    calls = await _reconcile([])

    removed = {d for a, d in calls if a == "remove_route"}
    assert removed == {"10.0.0.0/24", "10.1.0.0/24"}, "exactly the pinned set was removed"
    assert not any(a == "configure_route" for a, _d in calls), (
        "a stale provision must never be rebuilt"
    )
    released = await _rows("RELEASED")
    assert [r.id for r in released] == [rid], "the same row settled RELEASED in place"
    assert await _rows("FAILED") == []


async def test_reconcile_still_rebuilds_failed_provision_that_is_still_intended():
    """The asymmetry pin (issue #491): the deprovision diff is widened with FAILED
    intended-ACTIVE pins, but the ADD diff keeps comparing intended against ACTIVE rows
    only, so a failed provision whose switch is STILL adjacent is rebuilt (with its
    pinned set, issue #20), never deprovisioned."""
    rid = await _seed_l3_failed()
    calls = await _reconcile([_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")])

    dests = {d for a, d in calls if a == "configure_route"}
    assert dests == {"10.0.0.0/24", "10.1.0.0/24"}
    assert not any(a == "remove_route" for a, _d in calls)
    active = await _rows("ACTIVE")
    assert [r.id for r in active] == [rid], "the FAILED row flipped ACTIVE in place"
    assert await _rows("FAILED") == []


# --- switch cannot be driven: parks its pinned set FAILED, no driver call -----
#
# Both live callers of _apply_l3_adjacency pre-filter an unresolvable switch out of
# `provisions`/`deprovisions` before this function ever sees it (derivation
# classifies the endpoint device first, the L2 twin of this same gap), so these
# exercise the function's own defensive branches directly.


async def test_apply_l3_adjacency_switch_not_found_parks_provision_failed():
    gone_switch = str(uuid.uuid4())

    async def device_fetch(device_id, client=None):
        return None if str(device_id) == gone_switch else DEVICES.get(str(device_id))

    execute_fn, calls = _l3_recorder()
    ctx = StubUpstreamReader(devices=device_fetch, templates=always(TEMPLATE_DATA))
    with (
        patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/driver")),
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute_fn),
    ):
        await _apply_l3_adjacency(
            RES_ID,
            [],
            [{"device_id": gone_switch, "routes": ROUTES}],
            ctx,
            _db_session_factory(),
        )

    assert calls == [], "an unresolvable switch must never be driven"
    rows = await _rows()
    assert len(rows) == 1
    assert rows[0].status == "FAILED"
    assert rows[0].intended == "ACTIVE"
    assert "L3 switch" in rows[0].last_error
    assert "not found" in rows[0].last_error


async def test_apply_l3_adjacency_template_not_found_parks_provision_failed():
    execute_fn, calls = _l3_recorder()
    ctx = StubUpstreamReader(devices=_device_fetch, templates=always(None))
    with (
        patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/driver")),
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute_fn),
    ):
        await _apply_l3_adjacency(
            RES_ID,
            [],
            [{"device_id": SW_L3, "routes": ROUTES}],
            ctx,
            _db_session_factory(),
        )

    assert calls == [], "a missing template must never be driven"
    rows = await _rows()
    assert len(rows) == 1
    assert rows[0].status == "FAILED"
    assert "template for L3 switch" in rows[0].last_error
    assert "not found" in rows[0].last_error


async def test_apply_l3_adjacency_driver_load_raises_parks_provision_failed():
    """A broken package (DriverPackageError) parks the provision FAILED with the
    pinned non-retryable reason and the sanitized class name, never the message
    (issue #1002; the transient case is in test_wiring_driver_load_classification)."""
    from app.services.driver_loader import DriverPackageError

    execute_fn, calls = _l3_recorder()
    ctx = StubUpstreamReader(devices=_device_fetch, templates=always(TEMPLATE_DATA))
    with (
        patch(
            "app.services.driver_loader.load_driver",
            new=AsyncMock(side_effect=DriverPackageError("package corrupt")),
        ),
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute_fn),
    ):
        await _apply_l3_adjacency(
            RES_ID,
            [],
            [{"device_id": SW_L3, "routes": ROUTES}],
            ctx,
            _db_session_factory(),
        )

    assert calls == [], "a driver that cannot load must never be driven"
    rows = await _rows()
    assert len(rows) == 1
    assert rows[0].status == "FAILED"
    assert rows[0].last_error == (
        "recorded hop unresolvable: driver load failed: DriverPackageError"
    )
    assert rows[0].attempts == 0


async def test_apply_l3_adjacency_deprovision_switch_not_found_parks_failed():
    """A deprovision (a switch losing adjacency) whose switch itself no longer
    resolves is the same park path, tagged intended RELEASED."""
    gone_switch = str(uuid.uuid4())
    async with TestSessionLocal() as s:
        await record_route_active(s, RES_ID, gone_switch, ROUTES)

    async def device_fetch(device_id, client=None):
        return None if str(device_id) == gone_switch else DEVICES.get(str(device_id))

    execute_fn, calls = _l3_recorder()
    ctx = StubUpstreamReader(devices=device_fetch, templates=always(TEMPLATE_DATA))
    with (
        patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/driver")),
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute_fn),
    ):
        await _apply_l3_adjacency(
            RES_ID,
            [{"device_id": gone_switch, "routes": ROUTES}],
            [],
            ctx,
            _db_session_factory(),
        )

    assert calls == [], "an unresolvable switch must never be driven"
    rows = await _rows()
    assert len(rows) == 1
    assert rows[0].status == "FAILED"
    assert rows[0].intended == "RELEASED"
    assert "L3 switch" in rows[0].last_error
    assert "not found" in rows[0].last_error


# --- ADR 0014 phase 3 (issue #34): routing-intent precedence and delta ------


CFG_WITH_INTERFACES_ID = "cfg-version-with-interfaces"


async def _config_with_interfaces(device_id, client=None):
    """A config carrying `interfaces`, for the X-A re-validation tests: the
    default `_config_fetch`/CONFIG_BY_SWITCH configs carry no `interfaces` key
    at all (irrelevant to every pre-phase-3 test, which never re-validates).

    ADR 0014 addendum X-J/X-K (issue #756): every test switch here is cabled on
    port `ge-0/0/1` (see `_wire`), so `eth1`, the interface the re-validating
    tests route through, declares that port explicitly. `eth2` is an SVI
    (logical, exempt from the interface-level check) and `eth9` is a physical
    interface with no cable at all, which is what
    `test_gate_route_on_an_unwired_interface_fails_the_switch` drives.
    """
    return {
        "id": CFG_WITH_INTERFACES_ID,
        "config": {
            "interfaces": [
                {"name": "eth1", "ip": "10.20.0.1/24", "port": "ge-0/0/1"},
                {"name": "eth2", "ip": None, "kind": "logical"},
                {"name": "eth9", "ip": "10.99.0.1/24"},
            ],
            "routes": ROUTES,
        },
    }


# --- precedence (Decision 2, addendum X2) ---


async def test_precedence_intent_beats_config_on_first_adjacency():
    """When the fork carries intent for a newly adjacent switch, that IS the
    route set driven, not the switch's config version."""
    intent = [_intent_route("10.9.0.0/24", "eth3")]
    calls = await _reconcile([_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")], l3_routes={SW_L3: intent})
    dests = {d for a, d in calls if a == "configure_route"}
    assert dests == {"10.9.0.0/24"}, "the intent route drove, not the config's ROUTES"
    rows = await _rows("ACTIVE")
    assert len(rows) == 1
    assert {r["destination"] for r in rows[0].routes} == {"10.9.0.0/24"}


async def test_precedence_no_intent_still_falls_back_to_config():
    """A switch with no fork intent at all is unaffected by phase 3: today's
    config-version fallback rule is unchanged (l3_routes={} is the default)."""
    calls = await _reconcile([_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")], l3_routes={})
    dests = {d for a, d in calls if a == "configure_route"}
    assert dests == {r["destination"] for r in ROUTES}


async def test_precedence_decided_per_switch_in_one_reconcile():
    """One reconcile, two switches: SW_L3 carries intent (drives it), SW_L3_B
    carries none (falls back to its own config) -- precedence is per switch."""
    intent = [_intent_route("10.9.0.0/24", "eth3", device_id=SW_L3)]
    calls = await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1"), _wire(DUT2, "eth1", SW_L3_B, "ge-0/0/2")],
        l3_routes={SW_L3: intent},
    )
    configured = {d for a, d in calls if a == "configure_route"}
    assert "10.9.0.0/24" in configured, "SW_L3 drove its intent"
    assert {r["destination"] for r in ROUTES_B} <= configured, "SW_L3_B fell back to its config"
    assert await _active_switches() == {SW_L3, SW_L3_B}


# --- intent delta on an already-adjacent switch (Decision 3, addendum X3) ---


async def test_delta_add_only_configures_only_the_new_route():
    intent_v1 = [_intent_route("10.20.0.0/24", "eth1")]
    await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")], fork_version=1, l3_routes={SW_L3: intent_v1}
    )

    intent_v2 = intent_v1 + [_intent_route("10.21.0.0/24", "eth2")]
    calls = await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")], fork_version=2, l3_routes={SW_L3: intent_v2}
    )

    assert {d for a, d in calls if a == "configure_route"} == {"10.21.0.0/24"}
    assert not any(a == "remove_route" for a, _d in calls)
    active = await _rows("ACTIVE")
    assert {r["destination"] for r in active[0].routes} == {"10.20.0.0/24", "10.21.0.0/24"}


async def test_delta_remove_only_removes_only_the_dropped_route():
    intent_v1 = [_intent_route("10.20.0.0/24", "eth1"), _intent_route("10.21.0.0/24", "eth2")]
    await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")], fork_version=1, l3_routes={SW_L3: intent_v1}
    )

    intent_v2 = [_intent_route("10.20.0.0/24", "eth1")]
    calls = await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")], fork_version=2, l3_routes={SW_L3: intent_v2}
    )

    assert {d for a, d in calls if a == "remove_route"} == {"10.21.0.0/24"}
    assert not any(a == "configure_route" for a, _d in calls)
    active = await _rows("ACTIVE")
    assert {r["destination"] for r in active[0].routes} == {"10.20.0.0/24"}


async def test_delta_mixed_removes_and_adds_in_one_reconcile():
    intent_v1 = [_intent_route("10.20.0.0/24", "eth1")]
    await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")], fork_version=1, l3_routes={SW_L3: intent_v1}
    )

    intent_v2 = [_intent_route("10.22.0.0/24", "eth3")]
    calls = await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")], fork_version=2, l3_routes={SW_L3: intent_v2}
    )

    assert {d for a, d in calls if a == "remove_route"} == {"10.20.0.0/24"}
    assert {d for a, d in calls if a == "configure_route"} == {"10.22.0.0/24"}
    active = await _rows("ACTIVE")
    assert {r["destination"] for r in active[0].routes} == {"10.22.0.0/24"}


async def test_delta_unchanged_intent_makes_no_driver_call():
    """Also the "redelivery" shape: applying the same intent twice drives nothing
    the second time (S5's delta-gating, mirrored at drive time)."""
    intent = [_intent_route("10.20.0.0/24", "eth1")]
    await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")], fork_version=1, l3_routes={SW_L3: intent}
    )
    calls = await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")], fork_version=2, l3_routes={SW_L3: intent}
    )
    assert calls == [], "an unchanged intent drives nothing"


async def test_delta_call_order_removes_before_adds_one_login_logout():
    intent_v1 = [_intent_route("10.20.0.0/24", "eth1")]
    await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")], fork_version=1, l3_routes={SW_L3: intent_v1}
    )

    intent_v2 = [_intent_route("10.30.0.0/24", "eth5")]
    calls = await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")], fork_version=2, l3_routes={SW_L3: intent_v2}
    )

    actions = [a for a, _d in calls]
    assert actions.count("login") == 1
    assert actions.count("logout") == 1
    assert actions.index("remove_route") < actions.index("configure_route"), (
        "remove_route calls must run before configure_route calls within the delta"
    )


async def test_delta_partial_failure_records_possibly_installed_routes_lands_failed():
    """A delta whose remove confirmed but whose add failed lands FAILED intended ACTIVE,
    and the row records what may now be on the switch: not the removed route, but the
    route the pass tried to add (issue #1001; before it, the row kept the previous pin
    and named a route that was gone while forgetting one that may be installed)."""
    intent_v1 = [_intent_route("10.20.0.0/24", "eth1")]
    await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")], fork_version=1, l3_routes={SW_L3: intent_v1}
    )

    intent_v2 = [_intent_route("10.30.0.0/24", "eth5")]
    execute_fn, calls = _l3_recorder(fail={"configure_route"})
    await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")],
        fork_version=2,
        l3_routes={SW_L3: intent_v2},
        execute_fn=execute_fn,
        calls=calls,
    )

    rows = await _rows()
    assert len(rows) == 1
    assert rows[0].status == "FAILED"
    assert rows[0].intended == "ACTIVE"
    assert {r["destination"] for r in rows[0].routes} == {"10.30.0.0/24"}, (
        "the confirmed removal leaves the record and the attempted add joins it"
    )
    assert rows[0].attempts >= 1
    assert rows[0].last_error


# --- first adjacency with intent / intent removed (addenda X2, X4) ---


async def test_first_adjacency_with_intent_pins_the_intent():
    """Re-expresses test_precedence_intent_beats_config_on_first_adjacency's
    pin-side assertion explicitly for the brief's "first adjacency with intent"
    item."""
    intent = [_intent_route("10.40.0.0/24", "eth7")]
    await _reconcile([_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")], l3_routes={SW_L3: intent})
    active = await _rows("ACTIVE")
    assert len(active) == 1
    assert {r["destination"] for r in active[0].routes} == {"10.40.0.0/24"}


async def test_intent_removed_keeps_the_applied_set():
    """ADR 0014 addendum X4: a switch whose intent disappears while it stays
    adjacent keeps its currently-applied set; no surprise teardown mid-save."""
    intent_v1 = [_intent_route("10.20.0.0/24", "eth1")]
    await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")], fork_version=1, l3_routes={SW_L3: intent_v1}
    )

    calls = await _reconcile([_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")], fork_version=2, l3_routes={})

    assert calls == [], "intent disappearing drives no teardown and no re-derive"
    active = await _rows("ACTIVE")
    assert {r["destination"] for r in active[0].routes} == {"10.20.0.0/24"}


# --- frozen direction scoping on a reconcile item (addendum X3) -------------
# (handle_wiring_changed's own entry guard no-ops the WHOLE event before any
# driver call when frozen, so a frozen reconcile item is only reachable via a
# genuine mid-flight race; these two tests drive _apply_l3_adjacency directly,
# mirroring the "switch cannot be driven" direct-call tests below.)


async def test_apply_l3_adjacency_frozen_reconcile_runs_removes_skips_adds():
    async with TestSessionLocal() as s:
        s.add(
            RouteAssignment(
                reservation_id=uuid.UUID(RES_ID),
                device_id=uuid.UUID(SW_L3),
                routes=[{"destination": "10.20.0.0/24", "interface": "eth1", "next_hop": None}],
                status="ACTIVE",
                intended="ACTIVE",
            )
        )
        from app.models.reservation_wiring_state import ReservationWiringState

        s.add(ReservationWiringState(reservation_id=uuid.UUID(RES_ID), frozen=True))
        await s.commit()

    execute_fn, calls = _l3_recorder()
    ctx = StubUpstreamReader(devices=_device_fetch, templates=always(TEMPLATE_DATA))
    with (
        patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/driver")),
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute_fn),
    ):
        await _apply_l3_adjacency(
            RES_ID,
            [],
            [],
            ctx,
            _db_session_factory(),
            reconciles=[
                {
                    "device_id": SW_L3,
                    "remove_routes": [
                        {"destination": "10.20.0.0/24", "interface": "eth1", "next_hop": None}
                    ],
                    "add_routes": [
                        {"destination": "10.99.0.0/24", "interface": "eth9", "next_hop": None}
                    ],
                    "intent": [
                        {"destination": "10.99.0.0/24", "interface": "eth9", "next_hop": None}
                    ],
                    "previous_routes": [
                        {"destination": "10.20.0.0/24", "interface": "eth1", "next_hop": None}
                    ],
                }
            ],
        )

    assert {d for a, d in calls if a == "remove_route"} == {"10.20.0.0/24"}
    assert not any(a == "configure_route" for a, _d in calls), "adds must not drive while frozen"
    row = (await _rows())[0]
    assert row.status == "FAILED"
    assert row.intended == "RELEASED"
    assert {r["destination"] for r in row.routes} == {"10.20.0.0/24"}, "the PRIOR pin survives"


async def test_apply_l3_adjacency_frozen_reconcile_only_adds_is_noop():
    async with TestSessionLocal() as s:
        s.add(
            RouteAssignment(
                reservation_id=uuid.UUID(RES_ID),
                device_id=uuid.UUID(SW_L3),
                routes=[{"destination": "10.20.0.0/24", "interface": "eth1", "next_hop": None}],
                status="ACTIVE",
                intended="ACTIVE",
            )
        )
        from app.models.reservation_wiring_state import ReservationWiringState

        s.add(ReservationWiringState(reservation_id=uuid.UUID(RES_ID), frozen=True))
        await s.commit()

    execute_fn, calls = _l3_recorder()
    ctx = StubUpstreamReader(devices=_device_fetch, templates=always(TEMPLATE_DATA))
    with (
        patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/driver")),
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=execute_fn),
    ):
        await _apply_l3_adjacency(
            RES_ID,
            [],
            [],
            ctx,
            _db_session_factory(),
            reconciles=[
                {
                    "device_id": SW_L3,
                    "remove_routes": [],
                    "add_routes": [
                        {"destination": "10.99.0.0/24", "interface": "eth9", "next_hop": None}
                    ],
                    "intent": [
                        {"destination": "10.20.0.0/24", "interface": "eth1", "next_hop": None},
                        {"destination": "10.99.0.0/24", "interface": "eth9", "next_hop": None},
                    ],
                }
            ],
        )

    assert calls == [], "a frozen reconcile with only additions drives nothing at all"
    row = (await _rows())[0]
    assert row.status == "ACTIVE", "the row is untouched: no bookkeeping call was even made"
    assert {r["destination"] for r in row.routes} == {"10.20.0.0/24"}


# --- X-A: stale or missing validated_config_version_id re-validates ---------


async def test_gate_missing_validation_stamp_revalidates_and_drives_clean_route():
    """A route with no validated_config_version_id (tolerant activation, or a
    reconcile that skipped the gate) is RE-VALIDATED before any driver call; a
    route that passes re-validation still drives normally."""
    intent = [_intent_route("10.20.0.0/24", "eth1", validated_config_version_id=None)]
    calls = await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")],
        l3_routes={SW_L3: intent},
        config_fetch=_config_with_interfaces,
    )
    assert {d for a, d in calls if a == "configure_route"} == {"10.20.0.0/24"}
    assert await _active_switches() == {SW_L3}


async def test_gate_stale_validation_stamp_revalidates_against_current_config():
    """A route stamped against a DIFFERENT (stale) config version id is also
    re-validated, not merely a missing stamp. The route names an interface the
    CURRENT config does not declare, so only re-validation can refuse it: a
    stale stamp trusted verbatim would drive login, configure_route, logout."""
    intent = [
        _intent_route(
            "10.20.0.0/24", "eth-does-not-exist", validated_config_version_id="an-old-version"
        )
    ]
    calls = await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")],
        l3_routes={SW_L3: intent},
        config_fetch=_config_with_interfaces,
    )
    assert calls == [], "re-validation refused the route before any driver call"
    rows = await _rows("FAILED")
    assert len(rows) == 1
    assert rows[0].last_error == "l3_unknown_interface"
    assert rows[0].intended == "ACTIVE"


async def test_gate_current_validation_stamp_trusts_verbatim_no_content_check():
    """A route whose stamp matches the switch's CURRENT config version is
    trusted verbatim: no interfaces are consulted (a config with none still
    drives cleanly, proving no re-validation ran)."""

    async def _config_no_interfaces(device_id, client=None):
        return {"id": CFG_WITH_INTERFACES_ID, "config": {"routes": ROUTES}}

    intent = [
        _intent_route("10.20.0.0/24", "eth1", validated_config_version_id=CFG_WITH_INTERFACES_ID)
    ]
    calls = await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")],
        l3_routes={SW_L3: intent},
        config_fetch=_config_no_interfaces,
    )
    assert {d for a, d in calls if a == "configure_route"} == {"10.20.0.0/24"}


async def test_gate_missing_config_version_lands_unconfigured_failed_no_driver_call():
    """A switch whose current config version is 404 (no config at all) lands the
    switch FAILED with l3_switch_unconfigured and drives nothing."""

    async def _no_config(device_id, client=None):
        return None

    intent = [_intent_route("10.20.0.0/24", "eth1", validated_config_version_id=None)]
    calls = await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")], l3_routes={SW_L3: intent}, config_fetch=_no_config
    )
    assert calls == []
    rows = await _rows("FAILED")
    assert len(rows) == 1
    assert rows[0].last_error == "l3_switch_unconfigured"
    assert rows[0].intended == "ACTIVE"


async def test_gate_unknown_interface_among_intent_fails_whole_switch_no_driver_call():
    """One bad route among a switch's intent fails the WHOLE switch's drive this
    pass (the per-switch ledger cannot record a partial pin): a clean route on
    the SAME switch also does not drive."""
    intent = [
        _intent_route("10.20.0.0/24", "eth1", validated_config_version_id=None),
        _intent_route("10.30.0.0/24", "eth-does-not-exist", validated_config_version_id=None),
    ]
    calls = await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")],
        l3_routes={SW_L3: intent},
        config_fetch=_config_with_interfaces,
    )
    assert calls == [], "no driver call for either route once one fails the gate"
    rows = await _rows("FAILED")
    assert len(rows) == 1
    assert rows[0].last_error == "l3_unknown_interface"


async def test_gate_reconcile_failure_keeps_previous_pin_via_reconcile_failed_path():
    """The X-A gate also guards the delta path: a re-validation failure on an
    already-adjacent switch's intent change lands FAILED via
    record_route_reconcile_failed, keeping the prior pin untouched."""
    intent_v1 = [_intent_route("10.20.0.0/24", "eth1")]
    await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")], fork_version=1, l3_routes={SW_L3: intent_v1}
    )

    intent_v2 = [
        _intent_route("10.30.0.0/24", "eth-does-not-exist", validated_config_version_id=None)
    ]
    calls = await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")],
        fork_version=2,
        l3_routes={SW_L3: intent_v2},
        config_fetch=_config_with_interfaces,
    )
    assert calls == [], "the gate failure makes no driver call"
    rows = await _rows()
    assert len(rows) == 1
    assert rows[0].status == "FAILED"
    assert rows[0].intended == "ACTIVE"
    assert rows[0].last_error == "l3_unknown_interface"
    assert {r["destination"] for r in rows[0].routes} == {"10.20.0.0/24"}, (
        "the previous pin survives a gate failure on the delta path too"
    )


# --- X-K: interface-level attachment at drive time (issue #756) -------------
#
# The reason vocabulary and its order live in the shared validator's own tests
# (services/common/tests/test_l3_validation.py). What is pinned HERE is that this
# side threads the fork's OWN intended wires into the gate: delete the
# `wired_ports=` argument at either `_gate_l3_drive_routes` call site and
# `test_gate_route_on_an_unwired_interface_fails_the_switch` goes green-to-red.


def test_wired_ports_by_device_groups_both_endpoints_and_skips_malformed_rows():
    from app.services.nats_consumer import _wired_ports_by_device

    wires = [
        _wire(DUT1, "eth0", SW_L3, "ge-0/0/1"),
        _wire(DUT2, "eth1", SW_L3, "ge-0/0/2"),
        {"device_a_id": DUT1, "port_a": None, "device_b_id": None, "port_b": "ge-0/0/9"},
    ]
    assert _wired_ports_by_device(wires) == {
        DUT1: {"eth0"},
        DUT2: {"eth1"},
        SW_L3: {"ge-0/0/1", "ge-0/0/2"},
    }


async def test_gate_route_on_an_unwired_interface_fails_the_switch():
    """The switch IS adjacent (ge-0/0/1 carries the hop) but the route names
    eth9, a physical interface with no hop on its port: FAILED, no driver call."""
    intent = [_intent_route("10.20.0.0/24", "eth9", validated_config_version_id=None)]
    calls = await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")],
        l3_routes={SW_L3: intent},
        config_fetch=_config_with_interfaces,
    )
    assert calls == [], "an unwired interface never reaches the driver"
    rows = await _rows("FAILED")
    assert len(rows) == 1
    assert rows[0].last_error == "l3_interface_unwired"
    assert rows[0].intended == "ACTIVE"


async def test_gate_route_on_a_logical_interface_drives_normally():
    """eth2 is declared logical (an SVI): it has no port of its own, so the
    interface-level check does not apply and the switch's adjacency stands."""
    intent = [_intent_route("10.20.0.0/24", "eth2", validated_config_version_id=None)]
    calls = await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")],
        l3_routes={SW_L3: intent},
        config_fetch=_config_with_interfaces,
    )
    assert {d for a, d in calls if a == "configure_route"} == {"10.20.0.0/24"}
    assert await _active_switches() == {SW_L3}


async def test_gate_declared_port_is_what_the_interface_resolves_against():
    """eth1's own name is not a port of this switch; only its declared `port`
    (ge-0/0/1) is, and the route drives because of that mapping. Wire the switch
    on a DIFFERENT port and the same route refuses."""
    intent = [_intent_route("10.20.0.0/24", "eth1", validated_config_version_id=None)]
    calls = await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/2")],
        l3_routes={SW_L3: intent},
        config_fetch=_config_with_interfaces,
    )
    assert calls == [], "the hop lands on ge-0/0/2, not the port eth1 declares"
    rows = await _rows("FAILED")
    assert len(rows) == 1
    assert rows[0].last_error == "l3_interface_unwired"


async def test_gate_current_validation_stamp_skips_the_interface_check_too():
    """X-A's deliberate gap (the S6 amendment) is unchanged by X-K: a route whose
    stamp matches the switch's CURRENT config version is trusted verbatim, so an
    unwired interface on a freshly-validated route still drives. Cabling's save
    gate is what judged it, against the same wiring."""
    intent = [
        _intent_route("10.20.0.0/24", "eth9", validated_config_version_id=CFG_WITH_INTERFACES_ID)
    ]
    calls = await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")],
        l3_routes={SW_L3: intent},
        config_fetch=_config_with_interfaces,
    )
    assert {d for a, d in calls if a == "configure_route"} == {"10.20.0.0/24"}


# --- X-B: explicit intent overrides the inter-switch trunk inference --------


async def test_derive_l3_to_l3_trunk_with_intent_on_both_ends_is_adjacent():
    """The exact scenario from the phase 3 brief's addendum X-B."""
    ctx = StubUpstreamReader(devices=_device_fetch)
    intent_map = {
        SW_L3: [_intent_route("10.2.0.0/24", "eth1", next_hop="10.0.0.2", device_id=SW_L3)],
        SW_L3_B: [_intent_route("10.1.0.0/24", "eth1", next_hop="10.0.0.1", device_id=SW_L3_B)],
    }
    m = await _derive_l3_adjacency([_wire(SW_L3, "eth1", SW_L3_B, "eth1")], ctx, intent_map)
    assert m == {SW_L3, SW_L3_B}, "both trunk-skipped ends join adjacency once they carry intent"


async def test_derive_l3_to_l3_trunk_with_intent_on_one_end_only():
    ctx = StubUpstreamReader(devices=_device_fetch)
    intent_map = {SW_L3: [_intent_route("10.2.0.0/24", "eth1", device_id=SW_L3)]}
    m = await _derive_l3_adjacency([_wire(SW_L3, "eth1", SW_L3_B, "eth1")], ctx, intent_map)
    assert m == {SW_L3}, "only the side carrying intent joins; the other stays trunk-skipped"


async def test_trunk_override_intent_drives_both_switches_end_to_end():
    """The full reconcile-level version of the X-B scenario: both switches'
    intent actually drives a configure_route call, with the pin recording the
    intent on both, no trunk skip."""
    intent_a = [_intent_route("10.2.0.0/24", "eth1", next_hop="10.0.0.2", device_id=SW_L3)]
    intent_b = [_intent_route("10.1.0.0/24", "eth1", next_hop="10.0.0.1", device_id=SW_L3_B)]
    calls = await _reconcile(
        [_wire(SW_L3, "eth1", SW_L3_B, "eth1")],
        l3_routes={SW_L3: intent_a, SW_L3_B: intent_b},
    )
    configured = {d for a, d in calls if a == "configure_route"}
    assert configured == {"10.2.0.0/24", "10.1.0.0/24"}, "both switches drove their own intent"
    assert await _active_switches() == {SW_L3, SW_L3_B}


# --- X-F: a VRF-bearing route fails the whole switch, no driver call --------


async def test_vrf_route_fails_switch_with_no_driver_call():
    intent = [
        _intent_route("10.20.0.0/24", "eth1"),
        _intent_route("10.30.0.0/24", "eth2", virtual_router="red"),
    ]
    calls = await _reconcile([_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")], l3_routes={SW_L3: intent})
    assert calls == [], "no driver call for either route once one carries a virtual_router"
    rows = await _rows("FAILED")
    assert len(rows) == 1
    assert rows[0].last_error == "l3_vrf_unsupported"
    assert rows[0].intended == "ACTIVE"


async def test_vrf_route_on_delta_fails_via_reconcile_failed_path():
    """Same refusal, but discovered on an intent DELTA (an already-adjacent,
    already-pinned switch): the previous pin survives, matching the ordinary
    gate-failure-on-delta behavior."""
    intent_v1 = [_intent_route("10.20.0.0/24", "eth1")]
    await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")], fork_version=1, l3_routes={SW_L3: intent_v1}
    )

    intent_v2 = [_intent_route("10.30.0.0/24", "eth2", virtual_router="red")]
    calls = await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")], fork_version=2, l3_routes={SW_L3: intent_v2}
    )
    assert calls == []
    rows = await _rows()
    assert len(rows) == 1
    assert rows[0].status == "FAILED"
    assert rows[0].last_error == "l3_vrf_unsupported"
    assert {r["destination"] for r in rows[0].routes} == {"10.20.0.0/24"}


# --- X-G: the VRF refusal is capability-conditional, and the keyword only
# --- reaches a driver that declared support (issue #755) --------------------


def _kwargs_recorder():
    """(execute_fn, calls): records (action, method_kwargs) for every sandbox op,
    so a test can assert on the EXACT keyword set a driver would receive."""
    calls = []

    def execute_fn(driver_path, action, context, **kwargs):
        calls.append((action, dict(kwargs.get("method_kwargs") or {})))
        return SUCCESS_RESULT

    return execute_fn, calls


async def test_vrf_route_drives_when_the_driver_declares_supports_vrf():
    """The mirror of test_vrf_route_fails_switch_with_no_driver_call: the SAME
    intent, against a driver whose cached metadata declares supports_vrf, passes
    the gate and is driven with the virtual_router keyword."""
    execute_fn, calls = _kwargs_recorder()
    intent = [_intent_route("10.30.0.0/24", "eth2", virtual_router="blue")]
    await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")],
        execute_fn=execute_fn,
        l3_routes={SW_L3: intent},
        driver_metadata={"supports_dry_run": False, "supports_vrf": True},
    )
    configure = [kw for action, kw in calls if action == "configure_route"]
    assert len(configure) == 1, f"expected exactly one configure_route, got {calls!r}"
    assert configure[0]["virtual_router"] == "blue"
    assert configure[0]["destination"] == "10.30.0.0/24"
    rows = await _rows("ACTIVE")
    assert len(rows) == 1 and rows[0].last_error is None


async def test_declaring_driver_receives_virtual_router_null_for_a_default_table_route():
    """X-G: a declaring driver receives the keyword on EVERY route call, null
    included, so it never has to guess whether the absence means "default table"
    or "an older HERD"."""
    execute_fn, calls = _kwargs_recorder()
    intent = [_intent_route("10.30.0.0/24", "eth2")]
    await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")],
        execute_fn=execute_fn,
        l3_routes={SW_L3: intent},
        driver_metadata={"supports_dry_run": False, "supports_vrf": True},
    )
    configure = [kw for action, kw in calls if action == "configure_route"]
    assert len(configure) == 1
    assert "virtual_router" in configure[0]
    assert configure[0]["virtual_router"] is None


async def test_non_declaring_driver_is_never_handed_the_virtual_router_keyword():
    """The trap X-G exists to close: every shipped L3 signature ends in **_, so a
    non-declaring driver handed the keyword would swallow it in silence. It must
    not appear in method_kwargs AT ALL, not even as None."""
    execute_fn, calls = _kwargs_recorder()
    intent = [_intent_route("10.30.0.0/24", "eth2")]
    await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")],
        execute_fn=execute_fn,
        l3_routes={SW_L3: intent},
        driver_metadata={"supports_dry_run": True},
    )
    configure = [kw for action, kw in calls if action == "configure_route"]
    assert len(configure) == 1
    assert "virtual_router" not in configure[0], (
        f"a driver that never declared supports_vrf received the keyword: {configure[0]!r}"
    )


async def test_vrf_route_still_fails_when_the_driver_declares_only_dry_run():
    """A driver with metadata but no supports_vrf key is a non-declaring driver:
    the flag is opt-in, so an unrelated declaration never grants VRF support."""
    intent = [_intent_route("10.30.0.0/24", "eth2", virtual_router="red")]
    calls = await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")],
        l3_routes={SW_L3: intent},
        driver_metadata={"supports_dry_run": True},
    )
    assert calls == []
    rows = await _rows("FAILED")
    assert len(rows) == 1 and rows[0].last_error == "l3_vrf_unsupported"


# --- X-E: the shared herd_common identity is what the delta diffs on --------


def test_route_set_identity_uses_the_shared_herd_common_helper():
    """_route_set_identity_keys (the delta's unchanged-check) matches
    route_identity_key exactly, including virtual_router participating in
    identity (S4): two routes differing only by virtual_router are distinct."""
    from app.services.nats_consumer import _route_set_identity_keys

    routes = [{"destination": "10.0.0.0/24", "interface": "eth0", "next_hop": "10.0.0.1"}]
    assert _route_set_identity_keys(routes) == {
        route_identity_key("10.0.0.0/24", "eth0", "10.0.0.1", None)
    }
    with_vrf = [dict(routes[0], virtual_router="red")]
    assert _route_set_identity_keys(with_vrf) != _route_set_identity_keys(routes)


# --- Issue #1001: a failed route change leaves no untracked route behind -----
# A FAILED intended-ACTIVE pin records what may be installed. Terminal teardown removes
# it (parking the row release-direction first), and a later save or retry that rebuilds
# the switch removes the routes its new intent drops before configuring the intent.

ROUTE_A = "10.20.0.0/24"
ROUTE_B = "10.30.0.0/24"
L3_WIRES = [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")]


async def _failed_delta_a_to_b():
    """Pin {A}, then change intent to {B} with every remove_route failing: the add of B
    runs anyway, so the switch may now hold both A and B."""
    await _reconcile(L3_WIRES, fork_version=1, l3_routes={SW_L3: [_intent_route(ROUTE_A, "eth1")]})
    execute_fn, calls = _l3_recorder(fail={"remove_route"})
    await _reconcile(
        L3_WIRES,
        fork_version=2,
        l3_routes={SW_L3: [_intent_route(ROUTE_B, "eth5")]},
        execute_fn=execute_fn,
        calls=calls,
    )
    assert ("remove_route", ROUTE_A) in calls
    assert ("configure_route", ROUTE_B) in calls


async def _freeze():
    from app.models.reservation_wiring_state import ReservationWiringState

    async with TestSessionLocal() as s:
        state = await s.get(ReservationWiringState, uuid.UUID(RES_ID))
        state.frozen = True
        await s.commit()


async def _teardown(execute_fn):
    from app.services.nats_consumer import _teardown_from_ledgers

    with ExitStack() as stack:
        for p in _patches(execute_fn):
            stack.enter_context(p)
        await _teardown_from_ledgers(RES_ID, _reader(L3_WIRES), _db_session_factory())


async def _retry_tick(execute_fn, l3_routes=None):
    from app.services.wiring_retry_service import run_wiring_retry_tick

    kwargs = {"l3_routes": l3_routes} if l3_routes is not None else {}
    with ExitStack() as stack:
        for p in _patches(execute_fn):
            stack.enter_context(p)
        return await run_wiring_retry_tick(
            _db_session_factory(), reader=_reader(L3_WIRES, **kwargs)
        )


async def test_failed_delta_records_previous_and_added_routes_when_remove_fails():
    await _failed_delta_a_to_b()
    rows = await _rows()
    assert len(rows) == 1
    assert rows[0].status == "FAILED"
    assert rows[0].intended == "ACTIVE"
    assert [r["destination"] for r in rows[0].routes] == [ROUTE_A, ROUTE_B], (
        "the unconfirmed removal and the attempted add are both possibly installed"
    )


async def test_teardown_removes_every_route_a_failed_delta_may_have_left():
    """Issue #1001 sequence 1: the reservation ends before any retry succeeds. The
    teardown issues remove_route for the old route AND the added one, and releases."""
    await _failed_delta_a_to_b()
    await _freeze()

    execute_fn, calls = _l3_recorder()
    await _teardown(execute_fn)

    assert {d for a, d in calls if a == "remove_route"} == {ROUTE_A, ROUTE_B}
    assert not any(a == "configure_route" for a, _d in calls)
    rows = await _rows()
    assert [r.status for r in rows] == ["RELEASED"]


async def test_teardown_removal_failure_parks_release_direction_and_tick_finishes_it():
    """The teardown's own removal fails too: the row is parked FAILED intended
    RELEASED (never left build-direction, which a frozen reservation never retries),
    and the next retry tick drives the removal while frozen and releases it."""
    from app.services.route_service import TEARDOWN_PENDING_REMOVAL

    await _failed_delta_a_to_b()
    await _freeze()

    execute_fn, calls = _l3_recorder(fail={"remove_route"})
    await _teardown(execute_fn)
    rows = await _rows()
    assert len(rows) == 1
    assert rows[0].status == "FAILED"
    assert rows[0].intended == "RELEASED"
    assert [r["destination"] for r in rows[0].routes] == [ROUTE_A, ROUTE_B]
    assert {d for a, d in calls if a == "remove_route"} == {ROUTE_A, ROUTE_B}

    execute_fn, calls = _l3_recorder()
    stats = await _retry_tick(execute_fn)
    assert stats["skipped_frozen"] == 0
    assert stats["released"] == 1
    assert {d for a, d in calls if a == "remove_route"} == {ROUTE_A, ROUTE_B}
    assert [r.status for r in await _rows()] == ["RELEASED"]
    assert TEARDOWN_PENDING_REMOVAL  # the parking reason is exported for the docs


async def test_teardown_parks_failed_build_with_the_teardown_reason_before_driving():
    """The park happens before any driver call: a teardown whose driver cannot even
    log in still leaves the row release-direction with the teardown reason replaced by
    the login failure, never as a build row."""
    await _failed_delta_a_to_b()
    await _freeze()

    execute_fn, calls = _l3_recorder(fail={"login"})
    await _teardown(execute_fn)
    rows = await _rows()
    assert rows[0].status == "FAILED"
    assert rows[0].intended == "RELEASED"
    assert rows[0].last_error.startswith("driver login failed")
    assert not any(a == "remove_route" for a, _d in calls)


async def test_teardown_releases_a_failed_build_with_no_routes_without_a_driver_call():
    """A FAILED intended-ACTIVE pin that records no routes (a gate refusal on a fresh
    provision) has nothing on the switch: teardown releases it with no driver session."""
    async with TestSessionLocal() as s:
        await record_route_failed(
            s, RES_ID, SW_L3, None, 0, "l3_interface_unwired", intended="ACTIVE"
        )
    execute_fn, calls = _l3_recorder()
    await _teardown(execute_fn)
    assert calls == []
    assert [r.status for r in await _rows()] == ["RELEASED"]


# --- a key holding an ACTIVE and a FAILED pin (issue #1987) ---
#
# Before issue #2007 the one-pin index covered ACTIVE rows only, so (reservation, switch)
# could hold an ACTIVE pin and a FAILED one, each recording its own routes; the
# one-live-pin index now refuses that, and `_seed_two_pins` writes it below the guard
# (tests/_route_pin_index.py), as a database written before migration 0029 held it.
# Each case is run with the ACTIVE
# pin written first and with the FAILED pin written first (older, smaller id), so no
# answer can come from the order the rows were written in.

ACTIVE_ROUTES = [{"destination": ROUTE_A, "next_hop": "192.0.2.1", "interface": "eth1"}]
FAILED_ROUTES = [{"destination": ROUTE_B, "next_hop": "192.0.2.2", "interface": "eth5"}]
TWO_PIN_ORDERS = pytest.mark.parametrize(
    "active_first", [True, False], ids=["active-written-first", "failed-written-first"]
)


async def _seed_two_pins(active_first, *, failed_intended, failed_routes=FAILED_ROUTES):
    """Write an ACTIVE pin and a FAILED pin for (RES_ID, SW_L3), below the one-live-pin
    index; answer their ids."""
    from datetime import datetime, timedelta, timezone

    await restore_pre_2007_index(test_engine)

    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    low = uuid.UUID("00000000-0000-4000-8000-000000000001")
    high = uuid.UUID("ffffffff-ffff-4fff-bfff-fffffffffffe")
    pins = [
        ("active", "ACTIVE", "ACTIVE", ACTIVE_ROUTES),
        ("failed", "FAILED", failed_intended, failed_routes),
    ]
    if not active_first:
        pins.reverse()
    ids = {}
    async with TestSessionLocal() as s:
        for (name, status, intended, routes), (at, row_id) in zip(
            pins, [(t0, low), (t0 + timedelta(minutes=1), high)], strict=True
        ):
            s.add(
                RouteAssignment(
                    id=row_id,
                    reservation_id=uuid.UUID(RES_ID),
                    device_id=uuid.UUID(SW_L3),
                    routes=routes,
                    status=status,
                    intended=intended,
                    attempts=1 if status == "FAILED" else 0,
                    last_error="seeded failure" if status == "FAILED" else None,
                    created_at=at,
                )
            )
            ids[name] = row_id
        await s.commit()
    return ids


async def _frozen_teardown(execute_fn):
    from app.services.l1_assignment_service import freeze_reservation_wiring

    async with TestSessionLocal() as s:
        await freeze_reservation_wiring(s, RES_ID)
    await _teardown(execute_fn)


async def _pin(row_id):
    async with TestSessionLocal() as s:
        row = await s.get(RouteAssignment, row_id)
        return row.status, row.intended, row.last_error, row.routes


@TWO_PIN_ORDERS
async def test_teardown_of_a_key_with_an_active_and_a_failed_pin_removes_both_pins_routes(
    active_first,
):
    """The ACTIVE pin's deprovision removes the routes it installed (before #1987 the
    effective pin read answered the FAILED pin's, so the ACTIVE pin's routes stayed on
    the switch while its row was released); the parked FAILED pin's removes its own."""
    ids = await _seed_two_pins(active_first, failed_intended="ACTIVE")
    execute_fn, calls = _l3_recorder()
    await _frozen_teardown(execute_fn)
    removes = [d for a, d in calls if a == "remove_route"]
    assert sorted(removes) == sorted([ROUTE_A, ROUTE_B]), "each pin's routes removed once"
    assert not any(a == "configure_route" for a, _d in calls)
    assert (await _pin(ids["active"]))[0] == "RELEASED"
    assert (await _pin(ids["failed"]))[0] == "RELEASED"


@TWO_PIN_ORDERS
async def test_teardown_releases_a_parked_pin_with_no_routes_by_its_id_not_the_active_pin(
    active_first,
):
    """A FAILED build that records no routes is released at its park with no driver
    call, by its own id: the ACTIVE pin of the same key stays for its deprovision, so
    when that removal fails the ACTIVE pin is the one left owing it (FAILED intended
    RELEASED with its routes), never the empty pin."""
    ids = await _seed_two_pins(active_first, failed_intended="ACTIVE", failed_routes=[])
    execute_fn, calls = _l3_recorder(fail={"remove_route"})
    await _frozen_teardown(execute_fn)
    assert {d for a, d in calls if a == "remove_route"} == {ROUTE_A}
    assert (await _pin(ids["failed"]))[:2] == ("RELEASED", "RELEASED")
    status, intended, last_error, routes = await _pin(ids["active"])
    assert (status, intended, last_error, routes) == ("FAILED", "RELEASED", "boom", ACTIVE_ROUTES)


@TWO_PIN_ORDERS
async def test_teardown_releases_the_parked_pin_its_removal_was_for_when_the_active_pins_failed(
    active_first,
):
    """The ACTIVE pin's removal fails (that pin is left FAILED intended RELEASED with
    its routes) and the parked FAILED pin's removal succeeds: the release after it is
    the parked pin's, by its id, never the other FAILED pin the key now also holds."""
    ids = await _seed_two_pins(active_first, failed_intended="ACTIVE")
    execute_fn, calls = _l3_recorder(fail={("remove_route", ROUTE_A)})
    await _frozen_teardown(execute_fn)
    assert {d for a, d in calls if a == "remove_route"} == {ROUTE_A, ROUTE_B}
    assert (await _pin(ids["failed"]))[:2] == ("RELEASED", "RELEASED")
    assert await _pin(ids["active"]) == ("FAILED", "RELEASED", "boom", ACTIVE_ROUTES)


@TWO_PIN_ORDERS
async def test_a_release_retry_on_a_key_that_also_holds_an_active_pin_releases_the_retried_pin(
    active_first,
):
    """The retry tick removes a FAILED intended-RELEASED pin's routes and releases that
    pin by its id; the ACTIVE pin of the same key is not released (its routes were not
    removed) and is left exactly as it was."""
    ids = await _seed_two_pins(active_first, failed_intended="RELEASED")
    before = await _pin(ids["active"])
    execute_fn, calls = _l3_recorder()
    stats = await _retry_tick(execute_fn)
    assert [d for a, d in calls if a == "remove_route"] == [ROUTE_B]
    assert stats["released"] == 1
    assert (await _pin(ids["failed"]))[:2] == ("RELEASED", "RELEASED")
    assert await _pin(ids["active"]) == before


async def test_a_provision_racing_another_replicas_failed_build_leaves_one_pin_kept_by_teardown():
    """Issue #2007, the issue's reproduction through the real consumer: two execution
    replicas handle one reservation's wiring at once; this one's reconcile provisions the
    switch while the other's build of the same switch fails, and the other's failure
    write commits between this provision's reads and its insert. Before #2007 both
    inserts landed (the index covered ACTIVE pins only): the key held an ACTIVE and a
    FAILED pin, and a terminal teardown whose two removals both failed wrote the second
    failure over the ACTIVE pin's routes. Now the provision's insert is refused, and in
    its lost round it flips the other replica's FAILED pin ACTIVE with the routes that
    pin recorded (what the failed pass may have installed) and the routes it configured,
    since neither writer saw the other's routes; the teardown drives the removal of all
    of them, and its failed removal leaves that one pin FAILED intended RELEASED with
    every one, which the wiring-status route reports as the key's one live L3 row."""
    from app.database import get_db
    from app.main import app
    from app.services import route_service
    from httpx import ASGITransport, AsyncClient

    real_insert = route_service._insert_live_pin
    raced = []

    async def insert_after_the_other_replica(db, row):
        if not raced:
            raced.append(row.status)
            async with TestSessionLocal() as other:
                await record_route_failed(
                    other, RES_ID, SW_L3, FAILED_ROUTES, 1, "boom", intended="ACTIVE"
                )
        return await real_insert(db, row)

    with patch.object(route_service, "_insert_live_pin", new=insert_after_the_other_replica):
        calls = await _reconcile(L3_WIRES)
    assert raced == ["ACTIVE"], "the provision reached its insert"
    configured = [d for a, d in calls if a == "configure_route"]
    assert sorted(configured) == sorted(r["destination"] for r in ROUTES)
    live = [r for r in await _rows() if r.status != "RELEASED"]
    assert len(live) == 1, "one live pin for the key"
    assert (live[0].status, live[0].routes) == ("ACTIVE", FAILED_ROUTES + ROUTES)

    await _freeze()
    execute_fn, calls = _l3_recorder(fail={"remove_route"})
    await _teardown(execute_fn)
    # Each removal was attempted (the in-line retry drives each one more than once).
    assert {d for a, d in calls if a == "remove_route"} == {
        r["destination"] for r in FAILED_ROUTES + ROUTES
    }
    rows = await _rows()
    live = [r for r in rows if r.status != "RELEASED"]
    assert len(rows) == 1 and len(live) == 1
    assert (live[0].status, live[0].intended, live[0].routes) == (
        "FAILED",
        "RELEASED",
        FAILED_ROUTES + ROUTES,
    )

    async def _db():
        async with TestSessionLocal() as session:
            yield session

    app.dependency_overrides[get_db] = _db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            resp = await ac.get(
                f"/internal/reservations/{RES_ID}/wiring-status",
                headers={"X-Internal-Token": "test-token"},
            )
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 200
    l3 = [r for r in resp.json()["connections"] if r["layer"] == "l3"]
    assert [(r["id"], r["status"], r["intended"], r["route_count"]) for r in l3] == [
        (str(live[0].id), "FAILED", "RELEASED", len(FAILED_ROUTES + ROUTES))
    ]


async def test_save_after_failed_delta_removes_the_routes_its_intent_drops():
    """Issue #1001 sequence 2: a later save rebuilds the switch. It removes the route the
    failed delta could not remove before configuring the intent, pins only the intent,
    and a teardown afterwards removes only that, leaving nothing behind."""
    await _failed_delta_a_to_b()

    execute_fn, calls = _l3_recorder()
    await _reconcile(
        L3_WIRES,
        fork_version=3,
        l3_routes={SW_L3: [_intent_route(ROUTE_B, "eth5")]},
        execute_fn=execute_fn,
        calls=calls,
    )
    route_calls = [(a, d) for a, d in calls if a in ("remove_route", "configure_route")]
    assert route_calls == [("remove_route", ROUTE_A), ("configure_route", ROUTE_B)], (
        "the residue is removed before the intent is configured"
    )
    active = await _rows("ACTIVE")
    assert len(active) == 1
    assert [r["destination"] for r in active[0].routes] == [ROUTE_B]

    await _freeze()
    execute_fn, calls = _l3_recorder()
    await _teardown(execute_fn)
    assert {d for a, d in calls if a == "remove_route"} == {ROUTE_B}


async def test_retry_after_failed_delta_removes_the_routes_its_intent_drops():
    """The build-direction retry channel rebuilds from the fork's current intent: it
    computes its residue from the row's recorded routes, not from an empty set."""
    await _failed_delta_a_to_b()

    execute_fn, calls = _l3_recorder()
    stats = await _retry_tick(execute_fn, l3_routes={SW_L3: [_intent_route(ROUTE_B, "eth5")]})
    assert stats["reconnected"] == 1
    route_calls = [(a, d) for a, d in calls if a in ("remove_route", "configure_route")]
    assert route_calls == [("remove_route", ROUTE_A), ("configure_route", ROUTE_B)]
    active = await _rows("ACTIVE")
    assert [r["destination"] for r in active[0].routes] == [ROUTE_B]


async def test_rebuild_whose_residue_removal_fails_keeps_the_residue_recorded():
    """A rebuild whose residue removal fails again lands FAILED and still records the
    unremoved route next to the intent, so nothing is forgotten on a second failure."""
    await _failed_delta_a_to_b()

    execute_fn, calls = _l3_recorder(fail={"remove_route"})
    await _reconcile(
        L3_WIRES,
        fork_version=3,
        l3_routes={SW_L3: [_intent_route(ROUTE_B, "eth5")]},
        execute_fn=execute_fn,
        calls=calls,
    )
    rows = await _rows()
    assert len(rows) == 1
    assert rows[0].status == "FAILED"
    assert rows[0].intended == "ACTIVE"
    assert {r["destination"] for r in rows[0].routes} == {ROUTE_A, ROUTE_B}


# --- Issue #1004: a refused intent leaves no applied set behind ---------------
# A drive-gate refusal on a newly adjacent switch with nothing applied records a FAILED
# row with no routes. That row records that nothing is installed, so it is not a pin:
# with no intent the switch falls back to its configured routes (ADR 0014 Decision 2),
# and a retry never pins an empty set ACTIVE or reports a session that drove no route as
# reconnected. A switch that had an applied set keeps it (addendum X4, unchanged).

VRF_REFUSED_INTENT = [_intent_route("10.50.0.0/24", "eth2", virtual_router="red")]


async def _no_config_routes(device_id, client=None):
    return {"id": DEFAULT_CFG_VERSION_ID, "config": {"routes": []}}


async def _refuse_first_adjacency():
    """Fork version 1 carries a VRF route the default driver cannot drive: the switch is
    refused before any driver call and the row records no routes."""
    calls = await _reconcile(L3_WIRES, fork_version=1, l3_routes={SW_L3: VRF_REFUSED_INTENT})
    assert calls == []
    rows = await _rows()
    assert len(rows) == 1
    assert rows[0].status == "FAILED"
    assert rows[0].intended == "ACTIVE"
    assert rows[0].last_error == "l3_vrf_unsupported"
    assert rows[0].routes == []


async def test_refused_intent_then_removed_save_drives_the_configured_routes():
    await _refuse_first_adjacency()

    calls = await _reconcile(L3_WIRES, fork_version=2, l3_routes={})

    assert {d for a, d in calls if a == "configure_route"} == {r["destination"] for r in ROUTES}
    rows = await _rows()
    assert [r.status for r in rows] == ["ACTIVE"]
    assert rows[0].routes == ROUTES


async def test_refused_intent_then_removed_retry_drives_the_configured_routes():
    """Before the fix the tick drove the row's empty route list: a login and a logout,
    no route call, the row ACTIVE with no routes, and the outcome reconnected."""
    await _refuse_first_adjacency()

    execute_fn, calls = _l3_recorder()
    stats = await _retry_tick(execute_fn, l3_routes={})

    assert {d for a, d in calls if a == "configure_route"} == {r["destination"] for r in ROUTES}
    assert stats["reconnected"] == 1
    rows = await _rows()
    assert [r.status for r in rows] == ["ACTIVE"]
    assert rows[0].routes == ROUTES


async def test_refused_intent_then_fixed_save_drives_the_intent():
    await _refuse_first_adjacency()

    fixed = [_intent_route("10.50.0.0/24", "eth2")]
    calls = await _reconcile(L3_WIRES, fork_version=2, l3_routes={SW_L3: fixed})

    route_calls = [(a, d) for a, d in calls if a in ("remove_route", "configure_route")]
    assert route_calls == [("configure_route", "10.50.0.0/24")]
    rows = await _rows()
    assert [r.status for r in rows] == ["ACTIVE"]
    assert [r["destination"] for r in rows[0].routes] == ["10.50.0.0/24"]


async def test_refused_intent_then_fixed_retry_drives_the_intent():
    await _refuse_first_adjacency()

    execute_fn, calls = _l3_recorder()
    stats = await _retry_tick(
        execute_fn, l3_routes={SW_L3: [_intent_route("10.50.0.0/24", "eth2")]}
    )

    assert stats["reconnected"] == 1
    route_calls = [(a, d) for a, d in calls if a in ("remove_route", "configure_route")]
    assert route_calls == [("configure_route", "10.50.0.0/24")]
    rows = await _rows()
    assert [r["destination"] for r in rows[0].routes] == ["10.50.0.0/24"]


async def test_failed_intent_provision_then_intent_removed_keeps_that_set_not_config():
    """Addendum X4 for a switch that had an applied set: the intent provision failed
    after its routes were attempted, so the row records them as possibly installed.
    Removing the intent re-drives that set on the next save, never the config routes."""
    intent = [_intent_route(ROUTE_A, "eth1")]
    execute_fn, calls = _l3_recorder(fail={"configure_route"})
    await _reconcile(
        L3_WIRES, fork_version=1, l3_routes={SW_L3: intent}, execute_fn=execute_fn, calls=calls
    )
    assert [r["destination"] for r in (await _rows("FAILED"))[0].routes] == [ROUTE_A]

    calls = await _reconcile(L3_WIRES, fork_version=2, l3_routes={})

    assert {d for a, d in calls if a == "configure_route"} == {ROUTE_A}
    rows = await _rows()
    assert [r.status for r in rows] == ["ACTIVE"]
    assert [r["destination"] for r in rows[0].routes] == [ROUTE_A]


async def test_failed_intent_provision_then_intent_removed_retry_keeps_that_set():
    intent = [_intent_route(ROUTE_A, "eth1")]
    execute_fn, calls = _l3_recorder(fail={"configure_route"})
    await _reconcile(
        L3_WIRES, fork_version=1, l3_routes={SW_L3: intent}, execute_fn=execute_fn, calls=calls
    )

    execute_fn, calls = _l3_recorder()
    stats = await _retry_tick(execute_fn, l3_routes={})

    assert stats["reconnected"] == 1
    assert {d for a, d in calls if a == "configure_route"} == {ROUTE_A}


async def test_refused_intent_removed_with_no_configured_routes_save_releases_the_row():
    """No intent and no configured routes: nothing is installed and nothing is due, so
    the refused row is settled RELEASED with no driver session (WIRE-L3-4: no pin)."""
    await _refuse_first_adjacency()

    calls = await _reconcile(L3_WIRES, fork_version=2, l3_routes={}, config_fetch=_no_config_routes)

    assert calls == []
    assert [r.status for r in await _rows()] == ["RELEASED"]


async def test_refused_intent_removed_with_no_configured_routes_retry_releases_the_row():
    await _refuse_first_adjacency()

    execute_fn, calls = _l3_recorder()
    with ExitStack() as stack:
        for p in _patches(execute_fn):
            stack.enter_context(p)
        from app.services.wiring_retry_service import run_wiring_retry_tick

        stats = await run_wiring_retry_tick(
            _db_session_factory(),
            reader=_reader(L3_WIRES, config_fetch=_no_config_routes, l3_routes={}),
        )

    assert calls == [], "no login and logout around zero route calls"
    assert stats["reconnected"] == 0
    assert stats["released"] == 1
    assert [r.status for r in await _rows()] == ["RELEASED"]


async def test_apply_l3_adjacency_provision_with_no_routes_drives_and_records_nothing():
    """A provision item with no routes has nothing to configure: no login, no logout,
    and the FAILED row stays as it was rather than being pinned ACTIVE with no routes."""
    await _refuse_first_adjacency()

    execute_fn, calls = _l3_recorder()
    with ExitStack() as stack:
        for p in _patches(execute_fn):
            stack.enter_context(p)
        await _apply_l3_adjacency(
            RES_ID,
            [],
            [{"device_id": SW_L3, "routes": []}],
            _reader(L3_WIRES),
            _db_session_factory(),
        )

    assert calls == []
    rows = await _rows()
    assert [(r.status, r.last_error) for r in rows] == [("FAILED", "l3_vrf_unsupported")]


# --- issue #1216: a 401 or 403 on the latest-config read NAKs, never "no config" ---
#
# Inventory answers a wrong X-Internal-Token with 403 "Invalid internal token". Before
# #1216 _fetch_latest_config read every answer below 500 other than 200 as "no config":
# with no intent the switch was skipped as having no routes (none installed) while the
# fork version was stamped, so nothing drove it again; with intent awaiting
# re-validation the switch landed FAILED with the misleading `l3_switch_unconfigured`.
# These run the REAL _fetch_latest_config on an httpx MockTransport.


async def _last_applied():
    from app.services.l1_assignment_service import get_wiring_state

    async with TestSessionLocal() as s:
        state = await get_wiring_state(s, RES_ID)
        return state.last_applied_fork_version if state is not None else None


def _inventory_config_patches(
    execute_fn,
    denied_status,
    config_body,
    l3_routes=None,
    denied_detail="Invalid internal token",
):
    """The `_patches` set, and a stub reader whose latest-config read is the REAL one
    (not stubbed) over an httpx client on a MockTransport answering `denied_status`
    (with `denied_detail`) when set and otherwise 200 with `config_body`. Returns
    (patches, reader, unexpected), `unexpected` recording any other request."""
    config_path = f"/devices/{SW_L3}/config-versions/latest/internal"
    unexpected: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == config_path:
            if denied_status is not None:
                return httpx.Response(denied_status, json={"detail": denied_detail})
            return httpx.Response(200, json=config_body)
        unexpected.append((request.method, str(request.url)))
        return httpx.Response(404, json={"detail": "unexpected request"})

    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    kwargs = {"l3_routes": l3_routes} if l3_routes is not None else {}
    patches = [
        # nats_consumer.httpx is the httpx module itself, so this covers every client
        # the code under test opens.
        patch(
            "app.services.nats_consumer.httpx.AsyncClient",
            new=lambda *a, **kw: real_client(transport=transport),
        ),
        *_patches(execute_fn),
    ]
    reader = _reader(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")],
        config_fetch=None,
        client=real_client(transport=transport),
        **kwargs,
    )
    return patches, reader, unexpected


async def _reconcile_through_inventory(execute_fn, denied_status, config_body, l3_routes=None):
    """One full reconcile of a DUT-to-L3 wire with the real latest-config read; returns
    the requests the transport did not expect."""
    patches, reader, unexpected = _inventory_config_patches(
        execute_fn, denied_status, config_body, l3_routes
    )
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await handle_wiring_changed(
            {"reservation_id": RES_ID, "fork_version": 1}, _db_session_factory(), reader=reader
        )
    return unexpected


@pytest.mark.parametrize("status", [401, 403])
async def test_config_read_auth_error_without_intent_naks_then_installs_routes(status):
    """No intent: the switch's configured routes are what is provisioned. A 401 or 403
    on the latest-config read raises TransientUpstreamError (NAK), drives nothing,
    writes no route row, and leaves the fork version unstamped; the redelivery
    installs the configured routes and stamps the version."""
    execute_fn, calls = _l3_recorder()
    with pytest.raises(TransientUpstreamError) as exc_info:
        await _reconcile_through_inventory(execute_fn, status, None)
    assert str(exc_info.value) == f"fetch latest config for device {SW_L3}: upstream {status}"
    assert calls == []
    assert await _rows() == []
    assert await _last_applied() is None, "a NAK must not stamp the fork version"

    unexpected = await _reconcile_through_inventory(execute_fn, None, CONFIG_BY_SWITCH[SW_L3])
    assert {d for a, d in calls if a == "configure_route"} == {"10.0.0.0/24", "10.1.0.0/24"}
    assert await _active_switches() == {SW_L3}
    assert (await _rows("ACTIVE"))[0].routes == ROUTES
    assert await _last_applied() == 1
    assert unexpected == []


@pytest.mark.parametrize("status", [401, 403])
async def test_config_read_auth_error_on_intent_gate_naks_not_unconfigured(status):
    """Intent awaiting re-validation (no validation stamp): a 401 or 403 on the
    latest-config read raises TransientUpstreamError (NAK) instead of landing the switch
    FAILED `l3_switch_unconfigured`, and drives nothing; the redelivery re-validates
    against the real config and drives the route."""
    intent = {SW_L3: [_intent_route("10.20.0.0/24", "eth1", validated_config_version_id=None)]}
    execute_fn, calls = _l3_recorder()
    with pytest.raises(TransientUpstreamError) as exc_info:
        await _reconcile_through_inventory(execute_fn, status, None, l3_routes=intent)
    assert str(exc_info.value) == f"fetch latest config for device {SW_L3}: upstream {status}"
    assert calls == []
    assert await _rows() == [], "no FAILED row, in particular no l3_switch_unconfigured"
    assert await _last_applied() is None

    unexpected = await _reconcile_through_inventory(
        execute_fn, None, await _config_with_interfaces(SW_L3), l3_routes=intent
    )
    assert {d for a, d in calls if a == "configure_route"} == {"10.20.0.0/24"}
    assert await _active_switches() == {SW_L3}
    assert await _last_applied() == 1
    assert unexpected == []


# The retry channels' configured-routes read (issue #1004 fallback): a FAILED row that
# records no routes and has no intent is driven with the switch's configured routes, and
# released with no driver call when there are none. Before #1216 a 401 or 403 on that
# read was "no routes", so the row was RELEASED (outcome "released") with its switch's
# routes never installed. Now the read raises, the row is skipped for this pass with
# every column unchanged (outcome "still_failed"), and a later pass drives it.


def _row_columns(row):
    return {c.key: getattr(row, c.key) for c in RouteAssignment.__mapper__.column_attrs}


@pytest.mark.parametrize("status", [401, 403])
async def test_retry_tick_config_read_token_refusal_skips_the_row_then_drives_it(status):
    from app.services.wiring_retry_service import run_wiring_retry_tick

    await _refuse_first_adjacency()
    [before] = await _rows()

    execute_fn, calls = _l3_recorder()
    patches, reader, unexpected = _inventory_config_patches(execute_fn, status, None, l3_routes={})
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        stats = await run_wiring_retry_tick(_db_session_factory(), reader=reader)

    assert calls == [], "no driver session on a refused read"
    assert stats["released"] == 0
    assert stats["reconnected"] == 0
    [after] = await _rows()
    assert _row_columns(after) == _row_columns(before), "skipped, not released"

    patches, reader, _ = _inventory_config_patches(
        execute_fn, None, CONFIG_BY_SWITCH[SW_L3], l3_routes={}
    )
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        stats = await run_wiring_retry_tick(_db_session_factory(), reader=reader)

    assert stats["reconnected"] == 1
    assert {d for a, d in calls if a == "configure_route"} == {r["destination"] for r in ROUTES}
    rows = await _rows()
    assert [(r.status, r.routes) for r in rows] == [("ACTIVE", ROUTES)]
    assert unexpected == []


@pytest.mark.parametrize("status", [401, 403])
async def test_manual_retry_config_read_token_refusal_reports_still_failed(status):
    """The manual channel takes the same per-row skip: the row is reported
    "still_failed" with every column unchanged (not "released", and not a 503: the
    read's failure is caught per row, as a transport failure already was), and the next
    manual retry, with inventory answering, reconnects it."""
    from app.services.wiring_retry_service import reattempt_reservation

    await _refuse_first_adjacency()
    [before] = await _rows()

    execute_fn, calls = _l3_recorder()
    patches, reader, unexpected = _inventory_config_patches(execute_fn, status, None, l3_routes={})
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        result = await reattempt_reservation(RES_ID, _db_session_factory(), reader=reader)

    assert [r["outcome"] for r in result["results"]] == ["still_failed"]
    assert calls == []
    [after] = await _rows()
    assert _row_columns(after) == _row_columns(before)

    patches, reader, _ = _inventory_config_patches(
        execute_fn, None, CONFIG_BY_SWITCH[SW_L3], l3_routes={}
    )
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        result = await reattempt_reservation(RES_ID, _db_session_factory(), reader=reader)

    assert [r["outcome"] for r in result["results"]] == ["reconnected"]
    assert {d for a, d in calls if a == "configure_route"} == {r["destination"] for r in ROUTES}
    assert unexpected == []


# --- issue #1842: inventory refuses a stored latest config, never "no config" ---
#
# Inventory answers its internal latest read with 409 for a version stored nested
# deeper than its bound (CFG-VER-3). Read as "no config", a switch whose routes come
# from its config was skipped, or its unapplied FAILED row released, as having no
# routes, with no FAILED row left to show the routes are missing. The 409 is its own
# outcome (StoredConfigRefused): the switch is recorded FAILED intended ACTIVE
# `l3_switch_unconfigured`, with no attempt counted and no driver loaded, and nothing
# applied is removed. A 404 (no version) still reads as no config: the contrast case.
# These run the REAL _fetch_latest_config on an httpx MockTransport.

STORED_CONFIG_REFUSED_DETAIL = (
    "Stored configuration is nested deeper than 63 levels and cannot be read or "
    "restored; create a new version to replace it"
)


def _refused_config_run(status, l3_routes):
    """The patches and reader of `_inventory_config_patches` answering `status` on the
    latest read (409 with inventory's fixed detail, or 404), plus a held driver-load
    mock entered after the helper's own, so the test can assert it was never awaited."""
    execute_fn, calls = _l3_recorder()
    detail = STORED_CONFIG_REFUSED_DETAIL if status == 409 else "No config versions for device"
    patches, reader, unexpected = _inventory_config_patches(
        execute_fn, status, None, l3_routes=l3_routes, denied_detail=detail
    )
    load = AsyncMock(return_value="/tmp/driver")
    patches.append(patch("app.services.driver_loader.load_driver", new=load))
    return patches, reader, unexpected, calls, load


@pytest.mark.parametrize("prior_refusal", [False, True], ids=["fresh", "after-refused-intent"])
@pytest.mark.parametrize("status", [409, 404])
async def test_reconcile_records_a_refused_stored_config_failed_never_skips_or_releases(
    status, prior_refusal
):
    """No intent, so the switch's routes come from its latest config. A 409 records the
    switch FAILED intended ACTIVE `l3_switch_unconfigured` with 0 attempts, no driver
    load, and no route call, and the event completes (the fork version is stamped, the
    retry channel owns the row); the unapplied FAILED row of an earlier refusal is kept,
    not released. A 404 (no version) is unchanged: nothing is written for a fresh
    switch, and the unapplied row is released (WIRE-L3-4)."""
    if prior_refusal:
        await _refuse_first_adjacency()
    patches, reader, unexpected, calls, load = _refused_config_run(status, l3_routes={})
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await handle_wiring_changed(
            {"reservation_id": RES_ID, "fork_version": 2}, _db_session_factory(), reader=reader
        )

    assert calls == []
    load.assert_not_awaited()
    assert unexpected == []
    assert await _last_applied() == 2
    rows = await _rows()
    if status == 409:
        assert [
            (str(r.device_id), r.status, r.intended, r.last_error, r.attempts, r.routes)
            for r in rows
        ] == [(SW_L3, "FAILED", "ACTIVE", "l3_switch_unconfigured", 0, [])]
    elif prior_refusal:
        assert [r.status for r in rows] == ["RELEASED"]
    else:
        assert rows == []


@pytest.mark.parametrize("validated", [None, DEFAULT_CFG_VERSION_ID], ids=["unstamped", "stamped"])
async def test_intent_gate_records_a_refused_stored_config_unconfigured(validated):
    """With intent, both of the gate's reads (the stamp check, and the re-validation of
    an unstamped route) take the 409 as `l3_switch_unconfigured` with no driver load and
    no attempt counted, as for a switch with no config version (WIRE-L3-16)."""
    intent = {SW_L3: [_intent_route("10.20.0.0/24", "eth1", validated_config_version_id=validated)]}
    patches, reader, unexpected, calls, load = _refused_config_run(409, l3_routes=intent)
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        await handle_wiring_changed(
            {"reservation_id": RES_ID, "fork_version": 1}, _db_session_factory(), reader=reader
        )

    assert calls == []
    load.assert_not_awaited()
    assert unexpected == []
    rows = await _rows()
    assert [(r.status, r.intended, r.last_error, r.attempts) for r in rows] == [
        ("FAILED", "ACTIVE", "l3_switch_unconfigured", 0)
    ]


@pytest.mark.parametrize("status", [409, 404])
async def test_retry_tick_records_a_refused_stored_config_failed_never_releases(status):
    """The retry channels' configured-routes read for a FAILED row that records no routes
    and has no intent (issue #1004 fallback). A 409 records the row FAILED intended
    ACTIVE `l3_switch_unconfigured` through the row's compare-and-swap, adding no
    attempt, with no driver load: the outcome is still_failed, not released. A 404 (no
    version) still releases it with no driver call (WIRE-L3-4)."""
    from app.services.wiring_retry_service import run_wiring_retry_tick

    await _refuse_first_adjacency()
    [before] = await _rows()

    patches, reader, unexpected, calls, load = _refused_config_run(status, l3_routes={})
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        stats = await run_wiring_retry_tick(_db_session_factory(), reader=reader)

    assert calls == []
    load.assert_not_awaited()
    assert unexpected == []
    assert stats["reconnected"] == 0
    [after] = await _rows()
    assert after.id == before.id
    if status == 409:
        assert stats["released"] == 0
        assert (after.status, after.intended, after.last_error, after.routes) == (
            "FAILED",
            "ACTIVE",
            "l3_switch_unconfigured",
            [],
        )
        assert after.attempts == before.attempts == 0
    else:
        assert stats["released"] == 1
        assert after.status == "RELEASED"


# --- Issue #1493: the per-switch route limit at drive time --------------------
# Cabling refuses a save over the limit, so these are the paths it cannot see: intent
# stored before the limit existed (the gate), a switch's configured routes and a pin
# reused verbatim (the provision choke point in `_apply_l3_adjacency`), and a retry
# of either. Every refusal is the fixed reason, before any driver call.


def _limit_routes(count, start=0):
    return [
        {"destination": f"10.{i // 256}.{i % 256}.0/24", "next_hop": None, "interface": "eth0"}
        for i in range(start, start + count)
    ]


def _limit_intent(count):
    return [_intent_route(r["destination"], r["interface"]) for r in _limit_routes(count)]


def _counting_config_fetch(config_by_switch):
    reads = []

    async def _fetch(device_id, client=None):
        reads.append(str(device_id))
        return config_by_switch.get(str(device_id))

    return _fetch, reads


async def test_gate_refuses_an_over_limit_stored_intent_with_no_driver_call_or_read():
    """An intent of 1,001 routes stored before the limit existed lands the newly
    adjacent switch FAILED `l3_too_many_routes` recording nothing installed, with no
    driver call and not even the gate's config read."""
    config_fetch, reads = _counting_config_fetch(CONFIG_BY_SWITCH)
    calls = await _reconcile(
        L3_WIRES,
        l3_routes={SW_L3: _limit_intent(MAX_ROUTES_PER_SWITCH + 1)},
        config_fetch=config_fetch,
    )
    assert calls == []
    assert reads == []
    [row] = await _rows()
    assert (row.status, row.intended, row.last_error) == ("FAILED", "ACTIVE", "l3_too_many_routes")
    assert row.routes == []
    assert row.attempts == 0


async def test_gate_refuses_an_over_limit_delta_and_keeps_the_previous_pin():
    await _reconcile(L3_WIRES, fork_version=1, l3_routes={SW_L3: [_intent_route(ROUTE_A, "eth1")]})
    execute_fn, calls = _l3_recorder()
    await _reconcile(
        L3_WIRES,
        fork_version=2,
        l3_routes={SW_L3: _limit_intent(MAX_ROUTES_PER_SWITCH + 1)},
        execute_fn=execute_fn,
        calls=calls,
    )
    assert calls == []
    [row] = await _rows()
    assert (row.status, row.last_error) == ("FAILED", "l3_too_many_routes")
    assert [r["destination"] for r in row.routes] == [ROUTE_A]


async def test_gate_passes_an_intent_at_the_limit_counting_a_duplicate_once():
    from app.services.nats_consumer import _gate_l3_drive_routes

    intent = _limit_intent(MAX_ROUTES_PER_SWITCH)
    intent_with_duplicate = intent + [dict(intent[0])]
    clean, reason = await _gate_l3_drive_routes(
        SW_L3,
        intent_with_duplicate,
        StubUpstreamReader(latest_configs=_config_fetch),
        _db_session_factory(),
        wired_ports=set(),
    )
    assert reason is None
    assert clean == intent_with_duplicate
    clean, reason = await _gate_l3_drive_routes(
        SW_L3,
        _limit_intent(MAX_ROUTES_PER_SWITCH + 1),
        StubUpstreamReader(latest_configs=_config_fetch),
        _db_session_factory(),
        wired_ports=set(),
    )
    assert (clean, reason) == ([], "l3_too_many_routes")


async def test_configured_routes_over_the_limit_are_refused_with_no_driver_call():
    """The inventory-config path: no intent, and the switch's latest config carries
    1,001 routes. The provision is refused at the choke point; nothing is recorded as
    installed, so a config edit under the limit is driven by the next pass."""
    config = {
        SW_L3: {"id": DEFAULT_CFG_VERSION_ID, "config": {"routes": _limit_routes(1001)}},
    }
    config_fetch, _reads = _counting_config_fetch(config)
    calls = await _reconcile(L3_WIRES, l3_routes={}, config_fetch=config_fetch)
    assert calls == []
    [row] = await _rows()
    assert (row.status, row.intended, row.last_error) == ("FAILED", "ACTIVE", "l3_too_many_routes")
    assert row.routes == []

    config[SW_L3]["config"]["routes"] = _limit_routes(2)
    calls = await _reconcile(L3_WIRES, fork_version=2, l3_routes={}, config_fetch=config_fetch)
    assert {d for a, d in calls if a == "configure_route"} == {"10.0.0.0/24", "10.0.1.0/24"}
    assert await _active_switches() == {SW_L3}


async def test_configured_routes_at_the_limit_drive_once_each_even_when_duplicated():
    """1,000 distinct configured routes plus a duplicate of each are at the limit, and
    the drive configures each distinct route exactly once and pins the 1,000."""
    routes = _limit_routes(MAX_ROUTES_PER_SWITCH)
    config = {SW_L3: {"id": DEFAULT_CFG_VERSION_ID, "config": {"routes": routes + routes}}}
    config_fetch, _reads = _counting_config_fetch(config)
    calls = await _reconcile(L3_WIRES, l3_routes={}, config_fetch=config_fetch)
    configured = [d for a, d in calls if a == "configure_route"]
    assert len(configured) == MAX_ROUTES_PER_SWITCH
    assert len(set(configured)) == MAX_ROUTES_PER_SWITCH
    [row] = await _rows("ACTIVE")
    assert row.routes == routes


async def test_a_retry_refuses_a_pin_stored_over_the_limit_and_keeps_it():
    """A FAILED intended-ACTIVE pin recorded before the limit, with no intent: the
    retry channel would drive the row's own routes verbatim, and the choke point
    refuses them, keeps them recorded (they may be installed), and counts one attempt
    so the tick's attempts cap ends the retries."""
    stored = _limit_routes(MAX_ROUTES_PER_SWITCH + 1)
    async with TestSessionLocal() as db:
        await record_route_failed(db, RES_ID, SW_L3, stored, 1, "boom", intended="ACTIVE")

    execute_fn, calls = _l3_recorder()
    stats = await _retry_tick(execute_fn)
    assert calls == []
    assert stats["reconnected"] == 0
    [row] = await _rows()
    assert (row.status, row.intended, row.last_error) == ("FAILED", "ACTIVE", "l3_too_many_routes")
    assert row.routes == stored
    assert row.attempts == 2


async def test_a_reconcile_refusal_keeps_the_routes_a_failed_row_records():
    """The reconcile path (no retry row id, the key-based write): a switch with no
    intent whose FAILED pin records more routes than the limit (stored before it) is
    rebuilt from those routes (WIRE-L3-3) and refused at the choke point. The refusal
    keeps what the row records as possibly installed; it must never overwrite it with
    an empty list, which would forget routes that may be on the switch."""
    stored = _limit_routes(MAX_ROUTES_PER_SWITCH + 1)
    async with TestSessionLocal() as db:
        await record_route_failed(db, RES_ID, SW_L3, stored, 1, "boom", intended="ACTIVE")

    calls = await _reconcile(L3_WIRES, l3_routes={})
    assert calls == []
    [row] = await _rows()
    assert (row.status, row.intended, row.last_error) == ("FAILED", "ACTIVE", "l3_too_many_routes")
    assert row.routes == stored
    assert row.attempts == 1, "the reconcile path counts no attempt"


def _row_state(row):
    return (
        row.status,
        row.intended,
        row.attempts,
        row.last_error,
        row.claimed_until,
        row.routes,
    )


async def _seed_retry_row(routes):
    async with TestSessionLocal() as db:
        row = await record_route_failed(db, RES_ID, SW_L3, routes, 1, "boom", intended="ACTIVE")
        return row.id


async def _retry_refusal(row_id, claims, ctx=None):
    """Drive one over-limit provision through `_apply_l3_adjacency` the way a retry
    pass does (its loaded row id and its claim ledger), as if the pass planned it
    before the row changed. `ctx` defaults to a real reader with no client."""
    item = {"device_id": SW_L3, "routes": _limit_routes(MAX_ROUTES_PER_SWITCH + 1)}
    with patch("app.services.driver_sandbox.execute_driver_method") as sandbox:
        await _apply_l3_adjacency(
            RES_ID,
            [],
            [item],
            ctx if ctx is not None else UpstreamReader(None),
            _db_session_factory(),
            retry_row_ids={SW_L3: row_id},
            claims=claims,
        )
    sandbox.assert_not_called()


async def test_a_retry_refusal_writes_nothing_on_a_row_parked_since_it_was_planned():
    """WIRE-CLAIM-10: a retry's route-limit refusal is a compare-and-swap on the row id,
    taken before any claim, so a row parked intended RELEASED after the pass planned
    its build keeps every value, and the refusal is classed as wrong direction."""
    from app.services.route_service import park_stale_route_build
    from app.services.wiring_claim import WiringRowClaims

    row_id = await _seed_retry_row(_limit_routes(3))
    async with TestSessionLocal() as db:
        await park_stale_route_build(db, row_id, "build intent gone; pending release")
    [before] = await _rows()
    assert before.intended == "RELEASED"

    claims = WiringRowClaims()
    await _retry_refusal(row_id, claims)
    [after] = await _rows()
    assert _row_state(after) == _row_state(before)
    assert claims.wrong_direction == {row_id}


async def test_a_retry_refusal_writes_nothing_on_a_row_another_pass_holds():
    from datetime import datetime, timedelta, timezone

    from app.services.wiring_claim import WiringRowClaims

    row_id = await _seed_retry_row(_limit_routes(3))
    async with TestSessionLocal() as db:
        row = await db.get(RouteAssignment, row_id)
        row.claimed_until = datetime.now(timezone.utc) + timedelta(hours=1)
        await db.commit()
    [before] = await _rows()

    claims = WiringRowClaims()
    await _retry_refusal(row_id, claims)
    [after] = await _rows()
    assert _row_state(after) == _row_state(before)
    assert claims.lost == {row_id}


async def test_a_retry_refusal_writes_nothing_on_a_row_released_since_and_inserts_none():
    from app.services.wiring_claim import WiringRowClaims

    row_id = await _seed_retry_row(_limit_routes(3))
    async with TestSessionLocal() as db:
        row = await db.get(RouteAssignment, row_id)
        row.status = "RELEASED"
        row.intended = "RELEASED"
        await db.commit()
    [before] = await _rows()

    await _retry_refusal(row_id, WiringRowClaims())
    rows = await _rows()
    assert len(rows) == 1, "a refusal on a released row must not resurrect the pin"
    assert _row_state(rows[0]) == _row_state(before)


async def test_the_route_limit_refusal_comes_before_the_residue_read_claim_and_load():
    """WIRE-L3-20's order: an over-limit provision is refused before the residue read,
    the drive claim, the switch read, the template read, and the driver load, so none
    of them runs. Driven as a retry, the one caller that claims."""
    from app.services import route_service
    from app.services.wiring_claim import WiringRowClaims

    row_id = await _seed_retry_row(_limit_routes(3))

    class _SpyClaims(WiringRowClaims):
        def __init__(self):
            super().__init__()
            self.claim_calls = 0

        async def claim(self, *args, **kwargs):
            self.claim_calls += 1
            return await super().claim(*args, **kwargs)

    claims = _SpyClaims()
    residue_read = AsyncMock(side_effect=route_service.possibly_installed_routes)
    device_read = AsyncMock(side_effect=_device_fetch)
    template_read = AsyncMock(return_value=TEMPLATE_DATA)
    driver_load = AsyncMock(return_value="/tmp/driver")
    with (
        patch("app.services.route_service.possibly_installed_routes", new=residue_read),
        patch("app.services.driver_loader.load_driver", new=driver_load),
    ):
        await _retry_refusal(
            row_id, claims, StubUpstreamReader(devices=device_read, templates=template_read)
        )

    assert claims.claim_calls == 0
    residue_read.assert_not_awaited()
    device_read.assert_not_awaited()
    template_read.assert_not_awaited()
    driver_load.assert_not_awaited()
    [row] = await _rows()
    assert (row.status, row.intended, row.last_error) == ("FAILED", "ACTIVE", "l3_too_many_routes")
    assert row.attempts == 2


async def test_a_reconcile_route_limit_refusal_after_the_freeze_keeps_the_teardown_park():
    """WIRE-L3-20 with WIRE-LEDGER-17: a reconcile planned, before the freeze, to
    rebuild a FAILED pin stored over the limit verbatim (WIRE-L3-3). The reservation
    then ends: the teardown parks the pin intended RELEASED and its removal fails (the
    login), so the pin is release-direction work that only the retry channels finish.
    The late reconcile then reaches the route-limit refusal, which is the key-based
    write (no retry row id). On the frozen reservation that write records the
    teardown's park, so the pin stays intended RELEASED with the routes it records, and
    the refusal makes no driver call. Before #1501 it set the pin back to intended
    ACTIVE, which no pass drives on a frozen reservation, stranding its routes."""
    from app.models.reservation_wiring_state import ReservationWiringState
    from app.services.route_service import TEARDOWN_PENDING_REMOVAL

    stored = _limit_routes(MAX_ROUTES_PER_SWITCH + 1)
    async with TestSessionLocal() as db:
        await record_route_failed(db, RES_ID, SW_L3, stored, 1, "boom", intended="ACTIVE")
        await db.merge(ReservationWiringState(reservation_id=uuid.UUID(RES_ID), frozen=True))
        await db.commit()

    execute_fn, calls = _l3_recorder(fail={"login"})
    await _teardown(execute_fn)
    assert not any(a == "remove_route" for a, _d in calls)
    [parked] = await _rows()
    assert (parked.status, parked.intended) == ("FAILED", "RELEASED")
    assert parked.routes == stored

    with patch("app.services.driver_sandbox.execute_driver_method") as sandbox:
        await _apply_l3_adjacency(
            RES_ID,
            [],
            [{"device_id": SW_L3, "routes": stored}],
            UpstreamReader(None),
            _db_session_factory(),
        )
    sandbox.assert_not_called()

    [row] = await _rows()
    assert row.id == parked.id
    assert (row.status, row.intended, row.attempts, row.last_error) == (
        "FAILED",
        "RELEASED",
        0,
        TEARDOWN_PENDING_REMOVAL,
    ), "the refusal must not set the parked pin back to a build"
    assert row.routes == stored
    assert row.claimed_until is None


# --- Every L3 driver action is audited and called exactly (WIRE-DRIVER-5) ----

# The switch as these tests serve it: a password-typed field, so the sandbox's
# password_keys and the row's redaction are both observable.
AUDIT_DEVICES = {
    **DEVICES,
    SW_L3: {**DEVICES[SW_L3], "field_data": {"ip": "10.0.0.1", "password": SECRET_VALUE}},
}
# The context the driver must receive, written out: the password as stored on the
# device, the reservation, and the nil UUID as the acting user.
AUDIT_CONTEXT = {
    "HERD_ip": "10.0.0.1",
    "HERD_password": SECRET_VALUE,
    "HERD_device_id": SW_L3,
    "HERD_device_name": "L3-A",
    "HERD_connection_type": "Layer 3 Switch",
    "HERD_reservation_id": RES_ID,
    "HERD_user_id": "00000000-0000-0000-0000-000000000000",
}
# Each of ROUTES as its run records it (port_a, port_b) and as the driver receives it.
ROUTE_RUN_IDENTITY = {
    "10.0.0.0/24": ("10.0.0.0/24", "eth0|192.168.1.1|"),
    "10.1.0.0/24": ("10.1.0.0/24", "eth1||"),
}
ROUTE_KWARGS = {
    "10.0.0.0/24": {"destination": "10.0.0.0/24", "next_hop": "192.168.1.1", "interface": "eth0"},
    "10.1.0.0/24": {"destination": "10.1.0.0/24", "next_hop": None, "interface": "eth1"},
}


async def _audit_device_fetch(device_id, client=None):
    return AUDIT_DEVICES.get(str(device_id))


def _session_shape(calls):
    """The (action, destination) sequence with each action's retried attempts collapsed."""
    out = []
    for call in calls:
        key = (call.action, (call.args["method_kwargs"] or {}).get("destination"))
        if not out or out[-1] != key:
            out.append(key)
    return out


# Every keyword the wiring retry passes to the sandbox, written out: no timeout of its
# own, no dry run, no metadata, and no per-attempt dependency install (issue #1495).
WIRING_CALL = {
    "driver_path": "/tmp/driver",
    "context": AUDIT_CONTEXT,
    "port_a": None,
    "port_b": None,
    "timeout": None,
    "dry_run": False,
    "driver_metadata": None,
    "password_keys": {"HERD_password"},
    "install_dependencies": False,
}
# The L3 actions whose run stores no output when the sandbox answers an empty one.
L3_DROPS_EMPTY_OUTPUT = frozenset({"configure_route", "remove_route", "logout"})


@pytest.mark.parametrize(
    "method, recorder_kwargs",
    [
        ("configure_route", {}),
        ("configure_route", {"empty_output": True}),
        ("configure_route", {"fail": ("login",)}),
        ("configure_route", {"fail": ("configure_route",)}),
        ("configure_route", {"fail": ("logout",)}),
        ("configure_route", {"raises": ("login",)}),
        ("configure_route", {"raises": ("configure_route",)}),
        ("configure_route", {"raises": ("logout",)}),
        ("remove_route", {}),
        ("remove_route", {"empty_output": True}),
        ("remove_route", {"fail": ("login",)}),
        ("remove_route", {"fail": ("remove_route",)}),
        ("remove_route", {"fail": ("logout",)}),
        ("remove_route", {"raises": ("login",)}),
        ("remove_route", {"raises": ("remove_route",)}),
        ("remove_route", {"raises": ("logout",)}),
    ],
    ids=[
        "provision_succeeds",
        "provision_succeeds_empty_output",
        "provision_login_fails",
        "provision_route_fails",
        "provision_logout_fails",
        "provision_login_raises",
        "provision_route_raises",
        "provision_logout_raises",
        "deprovision_succeeds",
        "deprovision_succeeds_empty_output",
        "deprovision_login_fails",
        "deprovision_route_fails",
        "deprovision_logout_fails",
        "deprovision_login_raises",
        "deprovision_route_raises",
        "deprovision_logout_raises",
    ],
)
async def test_every_l3_driver_action_writes_one_run_matching_its_sandbox_call(
    method, recorder_kwargs
):
    """A provision (first adjacency) drives login, configure_route per pinned route,
    and logout; a deprovision (last adjacency lost) drives login, remove_route per
    pinned route, and logout. Login comes first and logout last (WIRE-L3-9); the
    route calls between them are compared as a set, since no rule orders them. Each
    action writes exactly one run, and nothing else writes one, whose status, output,
    error, and timestamps are the sandbox's answer to its last attempt, with the
    switch, driver, reservation, nil user, the route's identity in port_a and port_b,
    the redacted context, and the route as its argument (WIRE-DRIVER-5). An empty
    output is stored as JSON null on the login run and as no output on the route and
    logout runs. Each sandbox call carries exactly the wiring retry's keywords. A
    failing login drives nothing more. A raise is recorded by its class name,
    `driver raised SandboxCallRaised`, on the action's run and on the route row it
    fails, and its message is stored in no row."""
    audit = {"device_fetch": _audit_device_fetch, "template": TEMPLATE_WITH_SECRET}
    wires = [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")]
    if method == "remove_route":
        await _reconcile(wires, fork_version=1, **audit)
        async with TestSessionLocal() as s:
            await s.execute(delete(ExecutionRun))
            await s.commit()

    recorder = SandboxRecorder(**recorder_kwargs)
    with no_retry_backoff():
        await _reconcile(
            wires if method == "configure_route" else [],
            fork_version=1 if method == "configure_route" else 2,
            execute_fn=recorder,
            calls=[],
            **audit,
        )

    routes = [(method, "10.0.0.0/24"), (method, "10.1.0.0/24")]
    shape = _session_shape(recorder.calls)
    if ("login",) in (recorder_kwargs.get("fail"), recorder_kwargs.get("raises")):
        expected = [("login", None)]
        assert shape == expected
    else:
        expected = [("login", None), *routes, ("logout", None)]
        assert (shape[0], shape[-1]) == (("login", None), ("logout", None))
        assert sorted(shape[1:-1]) == sorted(routes)
    runs = await read_runs(TestSessionLocal)
    assert sorted(((r.action, r.port_a) for r in runs), key=str) == sorted(expected, key=str)
    assert_runs_audit_calls(runs, recorder, drops_empty_output=L3_DROPS_EMPTY_OUTPUT)
    for run in runs:
        destination = run.port_a
        port_a, port_b = ROUTE_RUN_IDENTITY.get(destination, (None, None))
        assert (
            run.device_id,
            run.driver_id,
            run.driver_sha256,
            run.user_id,
            run.initiator,
            run.retried_by,
            run.reservation_id,
            run.port_a,
            run.port_b,
        ) == (
            uuid.UUID(SW_L3),
            uuid.UUID(DRIVER_ID),
            "sha256abc",
            NIL_USER,
            "wiring",
            None,
            uuid.UUID(RES_ID),
            port_a,
            port_b,
        )
        assert run.input_params == run_input_params(AUDIT_CONTEXT, ROUTE_KWARGS.get(destination))
    for call in recorder.calls:
        destination = (call.args["method_kwargs"] or {}).get("destination")
        assert_sandbox_call(
            call,
            **WIRING_CALL,
            action=call.action,
            method_kwargs=ROUTE_KWARGS.get(destination),
        )
    if recorder_kwargs.get("raises") in (("login",), (method,)):
        login = "driver login failed: " if recorder_kwargs["raises"] == ("login",) else ""
        async with TestSessionLocal() as s:
            rows = (await s.execute(select(RouteAssignment))).scalars().all()
        assert [(r.status, r.last_error) for r in rows] == [
            ("FAILED", f"{login}{DRIVER_RAISED_ERROR}")
        ]
    await assert_text_stored_nowhere(TestSessionLocal)


# --- the drive-time re-validation reads the switch's declared VRFs -----------


async def _config_with_virtual_routers(device_id, client=None):
    """eth2 (logical) is a member of the declared VRF "blue"; eth1 is in none."""
    return {
        "id": CFG_WITH_INTERFACES_ID,
        "config": {
            "interfaces": [
                {"name": "eth1", "ip": "10.20.0.1/24", "port": "ge-0/0/1"},
                {"name": "eth2", "ip": None, "kind": "logical"},
            ],
            "virtual_routers": [{"name": "blue", "interfaces": ["eth2"]}],
            "routes": [],
        },
    }


@pytest.mark.parametrize(
    "interface, virtual_router, refusal",
    [
        ("eth2", "blue", None),
        ("eth1", None, None),
        ("eth2", None, "l3_interface_bound_to_virtual_router"),
        ("eth2", "red", "l3_unknown_virtual_router"),
        ("eth1", "blue", "l3_interface_outside_virtual_router"),
    ],
    ids=[
        "member_in_its_vrf",
        "default_table_off_any_vrf",
        "default_table_on_a_vrf_member",
        "undeclared_vrf",
        "interface_outside_its_vrf",
    ],
)
async def test_drive_time_revalidation_judges_a_route_against_the_declared_vrfs(
    interface, virtual_router, refusal
):
    """A route re-validated at drive time (no current validation stamp) is judged
    against the VRFs the switch's current config declares (ADR 0014 addendum X-I): a
    route in a declared VRF on a member interface drives, as does a default-table
    route on an interface no VRF claims; a default-table route on a VRF member, a
    route naming an undeclared VRF, and a route whose interface is outside its VRF
    each fail the switch with that reason and drive nothing. The driver declares VRF
    support, so the X-F capability gate passes every case."""
    intent = [
        _intent_route(
            "10.30.0.0/24",
            interface,
            virtual_router=virtual_router,
            validated_config_version_id=None,
        )
    ]
    execute_fn, calls = _kwargs_recorder()
    await _reconcile(
        [_wire(DUT1, "eth0", SW_L3, "ge-0/0/1")],
        execute_fn=execute_fn,
        l3_routes={SW_L3: intent},
        config_fetch=_config_with_virtual_routers,
        driver_metadata={"supports_dry_run": False, "supports_vrf": True},
    )
    configured = [kw for action, kw in calls if action == "configure_route"]
    rows = await _rows()
    assert len(rows) == 1
    if refusal is None:
        assert configured == [
            {
                "destination": "10.30.0.0/24",
                "next_hop": None,
                "interface": interface,
                "virtual_router": virtual_router,
            }
        ]
        assert (rows[0].status, rows[0].last_error) == ("ACTIVE", None)
    else:
        assert calls == [], "a refused route set reaches no driver"
        assert (rows[0].status, rows[0].intended, rows[0].last_error) == (
            "FAILED",
            "ACTIVE",
            refusal,
        )


# --- a key-based failure write racing the retry tick (issue #2008) ---


async def test_a_failed_provision_whose_pin_the_tick_flips_active_after_its_read_stays_active():
    """The consumer's provision of a FAILED build pin fails and records it by key; right
    after that write reads the pin (under its row lock, FOR UPDATE), the retry tick drives
    the same pin successfully and flips it ACTIVE. The failure then writes nothing: the
    pin stays ACTIVE with no reason and the attempts the tick left, as the retry's routes
    are on the switch. SQLite takes no row lock, so it is the write's compare on the
    status it read that refuses here; on PostgreSQL the tick's flip waits for the lock
    (test_wiring_ledger_key_writes_live_pg.py). Before #2008 the failure's reason and
    attempts were written on the ACTIVE pin."""
    from app.services import route_service

    intent = {SW_L3: [_intent_route(ROUTE_A, "eth1")]}
    fail_fn, _calls = _l3_recorder(fail={"configure_route"})
    await _reconcile(L3_WIRES, fork_version=1, execute_fn=fail_fn, l3_routes=intent)
    [pin] = await _rows()
    assert (pin.status, pin.intended) == ("FAILED", "ACTIVE")
    attempts_before = pin.attempts

    real = route_service.record_route_failed
    tick: dict = {}

    async def _failure_write_with_the_tick_after_its_read(db, *args, **kwargs):
        if kwargs.get("row_id") is None and not tick:
            real_execute = db.execute

            async def _execute(statement, *a, **k):
                result = await real_execute(statement, *a, **k)
                lock = getattr(statement, "_for_update_arg", None)
                if lock is not None and not lock.read and not tick:
                    ok_fn, ok_calls = _l3_recorder()
                    # Another replica's, so a task of its own (tests/conftest.py).
                    tick["stats"] = await asyncio.create_task(_retry_tick(ok_fn, l3_routes=intent))
                    tick["calls"] = ok_calls
                return result

            db.execute = _execute
        return await real(db, *args, **kwargs)

    fail_fn, calls = _l3_recorder(fail={"configure_route"})
    with patch.object(
        route_service, "record_route_failed", new=_failure_write_with_the_tick_after_its_read
    ):
        await _reconcile(L3_WIRES, fork_version=2, execute_fn=fail_fn, l3_routes=intent)

    assert ("configure_route", ROUTE_A) in calls, "the consumer's provision was driven"
    assert tick, "the failure write never read its pin FOR UPDATE"
    assert ("configure_route", ROUTE_A) in tick["calls"], "the tick drove the pin"
    [pin] = await _rows()
    assert (pin.status, pin.intended, pin.last_error) == ("ACTIVE", "ACTIVE", None)
    assert [r["destination"] for r in pin.routes] == [ROUTE_A]
    assert pin.attempts == attempts_before
