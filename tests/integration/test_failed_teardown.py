"""Integration tests for terminal-event provisioning teardown (issue #244).

The invariant under test: a terminal reservation event tears down the provisioning
that landed, or may have landed, before the reservation ended, and nothing of other
reservations: an ACTIVE row, and since issue #1501 a FAILED build row with a
retryable reason (a driver call that timed out may still have landed), which the
teardown parks and removes. As of
ADR 0009 phase 6 the teardown is ledger-driven (an ACTIVE ledger row IS an
applied op), and as of phase 7 the provisioning that writes those ledgers is
fork-driven: each scenario books a reservation against a WIRED parent
topology, so the activation-staged reservation.wiring_changed reconcile
provisions the initial wiring and records the ledger rows the teardown then
releases. reservation.cancelled and reservation.failed drive the identical
teardown code (both are members of nats_consumer.DYNAMIC_TEARDOWN_EVENTS and
share _teardown_from_ledgers), so these scenarios exercise that shared path
regardless of which of the two names the row's real transition.

Hardening: execution's consumer now corroborates every terminal event against
reservations' own record of the row before running any handler (see
nats_consumer._verify_reservation_event); a forged terminal event for a row
reservations still reports ACTIVE is acked without running the teardown. These
tests therefore end the provisioned reservation for REAL, through
`DELETE /reservations/{id}` (_cancel_for_real below), which both flips the row
to CANCELLED and stages a genuine reservation.cancelled event via the outbox in
the same transaction, so the corroboration check sees a reservation that has
actually ended. Once a scenario's reservation is genuinely terminal, a forged
republish for that SAME reservation (used below to test that a redelivery, or
a duplicate event for a row with nothing left to release, tears down nothing
further) is itself corroborated and is not a case of "trust a bare claim":
the row really is terminal by then. Observability is GET /execution/runs
(there is no REST endpoint for vlan/route assignment rows; a SUCCESS remove_*
run driven by the stored state is the end-to-end proof the stored state
existed and was used).

Ordering anchor pattern: the execution consumer processes the reservations
stream sequentially, so publishing a later event and waiting for its runs
proves an earlier event was fully processed; that turns "assert nothing
happened" into a deterministic check instead of a sleep.
"""

import asyncio
import io
import json
import os
import tarfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import nats
import pytest

from ._device_teardown import delete_device_checked, delete_devices_checked
from ._topology_teardown import delete_topology_checked
from ._wiring_retry import retire_failed_rows_from_the_tick

pytestmark = pytest.mark.asyncio

NATS_URL_HOST = os.getenv("NATS_URL_HOST", "nats://localhost:4222")
_DRIVERS_DIR = Path(__file__).resolve().parents[2] / "drivers"

ROUTES = [
    {"destination": "10.44.0.0/24", "next_hop": "192.168.44.1", "interface": "eth0"},
    {"destination": "10.45.0.0/24", "interface": "eth1"},
]


def _mock_tarball(package: str) -> bytes:
    """Package a checked-in drivers/<package> into a .tar.gz for upload."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name in ("driver.py", "driver_metadata.json"):
            tf.add(_DRIVERS_DIR / package / name, arcname=name)
    return buf.getvalue()


def _admin_session_client(base_url, admin_token):
    return httpx.AsyncClient(
        base_url=base_url,
        verify=False,
        timeout=30.0,
        headers={"Authorization": f"Bearer {admin_token}"},
    )


async def _publish_event(event: str, reservation_id: str, device_ids: list[str]) -> dict:
    """Publish a synthetic reservation lifecycle event to the reservations stream.

    Stamps a fresh event_id (as the outbox relay does); publishing the SAME
    returned payload again simulates a JetStream redelivery / relay republish of
    one logical event.

    Since the corroboration gate (nats_consumer._verify_reservation_event) now
    checks every terminal/created/updated/wiring_changed event's claim against
    reservations' own record, a forged event only reaches the handler here when
    the reservation is ALREADY genuinely terminal (via _cancel_for_real below)
    or does not exist at all (a 404 is its own, equally safe, unverified path).
    Never use this to claim a status change for a reservation that is still
    ACTIVE; that is exactly the forged-event attack the gate closes.
    """
    payload = {
        "event": event,
        "event_id": str(uuid.uuid4()),
        "reservation_id": reservation_id,
        "user_id": str(uuid.uuid4()),
        "device_ids": device_ids,
    }
    await _publish_raw(f"herd.reservations.{event.split('.')[1]}", json.dumps(payload).encode())
    return payload


async def _cancel_for_real(client, reservation_id: str) -> None:
    """End a reservation through the real API instead of forging its terminal
    event. DELETE /reservations/{id} (reservation_service.cancel_reservation)
    flips the row to CANCELLED and stages a genuine reservation.cancelled event
    via the outbox in the same transaction, so by the time execution's consumer
    processes it, the corroboration gate sees a reservation that has actually
    ended. cancelled and failed drive the identical ledger-driven teardown code
    (nats_consumer.DYNAMIC_TEARDOWN_EVENTS / _teardown_from_ledgers), so this
    exercises the same invariant issue #244 is about.
    """
    resp = await client.delete(f"/reservations/{reservation_id}")
    resp.raise_for_status()


async def _publish_raw(subject: str, payload: bytes) -> None:
    nc = await nats.connect(NATS_URL_HOST, connect_timeout=5)
    try:
        js = nc.jetstream()
        # Confirm the stream exists rather than re-declaring it: the stream is
        # created by the reservations/execution lifespan, and add_stream
        # against an existing stream with a different config (e.g. a
        # configured max_age, issue #620) raises instead of returning it.
        await js.stream_info("HERD_RESERVATIONS")
        await js.publish(subject, payload)
    finally:
        await nc.close()


async def _runs(client, reservation_id: str, action: str | None = None, status: str | None = None):
    params = {"reservation_id": reservation_id, "limit": 200}
    if status:
        params["status"] = status
    resp = await client.get("/execution/runs", params=params)
    resp.raise_for_status()
    items = resp.json().get("items", [])
    if action:
        items = [r for r in items if r["action"] == action]
    return items


async def _poll_runs(
    client,
    reservation_id: str,
    action: str,
    *,
    status: str = "SUCCESS",
    count: int = 1,
    timeout: float = 30.0,
    interval: float = 0.5,
) -> list[dict]:
    """Poll GET /execution/runs until `count` runs of (action, status) appear.

    Returns the matching runs (possibly short on timeout; callers assert).
    Provisioning is asynchronous (NATS event to consumer to driver subprocess),
    so tests wait rather than asserting immediately after the publish.
    """
    deadline = asyncio.get_event_loop().time() + timeout
    matched: list[dict] = []
    while asyncio.get_event_loop().time() < deadline:
        matched = await _runs(client, reservation_id, action, status)
        if len(matched) >= count:
            return matched
        await asyncio.sleep(interval)
    return matched


async def _settled_runs(
    client,
    reservation_id: str,
    action: str,
    *,
    count: int,
    settle: float = 3.0,
    timeout: float = 45.0,
    interval: float = 0.5,
) -> list[dict]:
    """Every run of `action` for the reservation, once they have stopped changing.

    Polls until there are at least `count` such runs, none of them PENDING or RUNNING,
    and the same set of run ids is read again after `settle` seconds (longer than one
    retry tick's drive of a row, as `retire_failed_rows_from_the_tick` settles), so a
    run another channel started meanwhile is in the answer. Returns the last read
    (possibly short or unsettled on timeout; callers assert).
    """
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout
    runs: list[dict] = []
    while loop.time() < deadline:
        runs = await _runs(client, reservation_id, action)
        if len(runs) >= count and all(r["status"] not in ("PENDING", "RUNNING") for r in runs):
            await asyncio.sleep(settle)
            again = await _runs(client, reservation_id, action)
            if {r["id"] for r in again} == {r["id"] for r in runs} and all(
                r["status"] not in ("PENDING", "RUNNING") for r in again
            ):
                return again
            continue
        await asyncio.sleep(interval)
    return runs


def _method_kwargs(run: dict) -> dict:
    return run["input_params"]["method_kwargs"]


async def _wiring_status(client, reservation_id: str) -> dict:
    resp = await client.get(f"/reservations/{reservation_id}/wiring-status")
    resp.raise_for_status()
    return resp.json()


@pytest.fixture(scope="session")
async def teardown_drivers(base_url, admin_token):
    """Upload the three mock switch drivers once per session."""
    uploaded = {}
    async with _admin_session_client(base_url, admin_token) as client:
        for package, ctype in (
            ("mock_l1", "Layer 1 Switch"),
            ("mock_l2", "Layer 2 Switch"),
            ("mock_l3", "Layer 3 Switch"),
        ):
            files = {"file": (f"{package}.tar.gz", _mock_tarball(package), "application/gzip")}
            data = {
                "name": f"{package}-failed-{uuid.uuid4().hex[:8]}",
                "connection_type": ctype,
                "description": f"issue #244 failed-teardown {package} driver",
            }
            resp = await client.post("/inventory/drivers", files=files, data=data)
            resp.raise_for_status()
            uploaded[package] = resp.json()
        yield uploaded
        for driver in uploaded.values():
            await client.delete(f"/inventory/drivers/{driver['id']}")


@pytest.fixture(scope="session")
async def teardown_templates(base_url, admin_token, teardown_drivers):
    """One template per mock driver; each declares the failure-injection field
    so a switch device can carry per-action knobs in its field_data."""
    templates = {}
    async with _admin_session_client(base_url, admin_token) as client:
        for package, driver in teardown_drivers.items():
            payload = {
                "name": f"{package}-failed-tmpl-{uuid.uuid4().hex[:8]}",
                "template_type": "device",
                "driver_id": driver["id"],
                # mock_l3 is non-exclusive: the L3 redelivery test below books
                # the SAME switch as a canvas endpoint device into two
                # overlapping reservations (res_a, res_b), which a still-
                # exclusive switch would 409 as a time conflict (issue #701
                # phase 2's membership check now requires every canvas
                # endpoint device to be booked).
                "exclusive": package != "mock_l3",
                "vendor": "IntegrationVendor",
                "model": f"FailedTeardown-{package}",
                "sections": [
                    {
                        "name": "General",
                        "fields": [
                            {"key": "model", "label": "Model", "type": "string"},
                            {
                                "key": "mock_raise_actions",
                                "label": "Mock raise actions",
                                "type": "string",
                            },
                        ],
                    }
                ],
            }
            resp = await client.post("/inventory/templates", json=payload)
            resp.raise_for_status()
            templates[package] = resp.json()
        yield templates
        for template in templates.values():
            await client.delete(f"/inventory/templates/{template['id']}")


async def _create_switch(client, template_id: str, name: str, raise_actions: str = "") -> dict:
    resp = await client.post(
        "/inventory/devices",
        json={
            "name": name,
            "template_id": template_id,
            "topology_type": "PHYSICAL",
            "status": "AVAILABLE",
            "field_data": {"model": "sw", "mock_raise_actions": raise_actions},
        },
    )
    resp.raise_for_status()
    return resp.json()


async def _connect(client, dut_id: str, dut_port: str, switch_id: str, switch_port: str) -> dict:
    resp = await client.post(
        "/cabling/connections",
        json={
            "device_a_id": dut_id,
            "port_a": dut_port,
            "device_b_id": switch_id,
            "port_b": switch_port,
            "connection_type": "L1",
        },
    )
    resp.raise_for_status()
    return resp.json()


async def _create_config_version(client, device_id: str, routes: list[dict]) -> dict:
    resp = await client.post(
        f"/inventory/devices/{device_id}/config-versions",
        json={"config": {"routes": routes}, "description": "issue #244 teardown routes"},
    )
    resp.raise_for_status()
    return resp.json()


def _canvas(edges: list[tuple[str, str]]) -> dict:
    """A committed canvas wiring each (a_id, b_id) pair (React Flow shape)."""
    node_ids: dict[str, str] = {}
    nodes = []
    for a_id, b_id in edges:
        for device_id in (a_id, b_id):
            if device_id not in node_ids:
                node_ids[device_id] = f"n{len(node_ids)}"
                nodes.append({"id": node_ids[device_id], "data": {"device": {"id": device_id}}})
    return {
        "nodes": nodes,
        "edges": [
            {
                "id": f"e{i}",
                "source": node_ids[a_id],
                "target": node_ids[b_id],
                "data": {"layer": "L1", "isProposal": False},
            }
            for i, (a_id, b_id) in enumerate(edges, start=1)
        ],
    }


async def _create_topology(client, canvas: dict) -> str:
    resp = await client.post(
        "/cabling/topologies", json={"name": f"int-244-{uuid.uuid4().hex[:8]}"}
    )
    resp.raise_for_status()
    topology_id = resp.json()["id"]
    put = await client.put(f"/cabling/topologies/{topology_id}", json={"canvas_data": canvas})
    put.raise_for_status()
    return topology_id


async def _reserve(client, device_ids: list[str], topology_id: str) -> dict:
    now = datetime.now(timezone.utc)
    resp = await client.post(
        "/reservations/",
        json={
            "device_ids": device_ids,
            "topology_id": topology_id,
            "purpose": "issue #244 failed-teardown test",
            "start_time": now.isoformat(),
            "end_time": (now + timedelta(hours=1)).isoformat(),
        },
    )
    resp.raise_for_status()
    return resp.json()


async def test_l3_failed_event_removes_pinned_routes_and_redelivery_is_idempotent(
    admin_client, teardown_templates, fresh_devices
):
    """Ending a fully-L3-provisioned reservation removes exactly the pinned
    routes; a redelivered terminal event for the now-terminal row tears down
    nothing more."""
    suffix = uuid.uuid4().hex[:8]
    switch = await _create_switch(
        admin_client, teardown_templates["mock_l3"]["id"], f"failed-l3-sw-{suffix}"
    )
    dut_a, dut_b = await fresh_devices(2)
    connections = []
    topology_ids = []
    reservations = []
    try:
        await _create_config_version(admin_client, switch["id"], ROUTES)
        connections.append(
            await _connect(admin_client, dut_a["id"], "eth0", switch["id"], "ge-0/0/1")
        )

        # Provision through the phase-7 path: a wired reservation whose activation
        # stages the wiring_changed reconcile that pins and configures the routes.
        topo_a = await _create_topology(admin_client, _canvas([(dut_a["id"], switch["id"])]))
        topology_ids.append(topo_a)
        res_a = await _reserve(admin_client, [dut_a["id"], switch["id"]], topo_a)
        reservations.append(res_a)
        res_id = res_a["id"]
        assert len(
            await _poll_runs(admin_client, res_id, "configure_route", count=len(ROUTES))
        ) == len(ROUTES), "provisioning never completed, cannot test failed teardown"

        # End the reservation for real (DELETE) rather than forging its terminal
        # event: the corroboration gate acks an unverified event without running
        # the handler, so a forged reservation.failed for a row reservations
        # still reports ACTIVE would no longer tear anything down.
        await _cancel_for_real(admin_client, res_id)
        remove_runs = await _poll_runs(admin_client, res_id, "remove_route", count=len(ROUTES))
        assert len(remove_runs) == len(ROUTES), "cancelling did not remove the pinned routes"
        removed = {
            (k["destination"], k.get("next_hop"), k["interface"])
            for k in (_method_kwargs(r) for r in remove_runs)
        }
        assert removed == {(r["destination"], r.get("next_hop"), r["interface"]) for r in ROUTES}

        # Redelivery: a duplicate terminal event for the SAME reservation. The row
        # is genuinely CANCELLED now, so the gate corroborates it (any terminal
        # status satisfies any terminal event), and the pinned set is already
        # RELEASED, so the ledger teardown finds nothing applied and no further
        # teardown may run. Anchor on a later provisioning event (a second wired
        # reservation on the same switch) to avoid a sleep.
        await _publish_event("reservation.failed", res_id, [dut_a["id"]])
        connections.append(
            await _connect(admin_client, dut_b["id"], "eth0", switch["id"], "ge-0/0/2")
        )
        topo_b = await _create_topology(admin_client, _canvas([(dut_b["id"], switch["id"])]))
        topology_ids.append(topo_b)
        res_b = await _reserve(admin_client, [dut_b["id"], switch["id"]], topo_b)
        reservations.append(res_b)
        assert await _poll_runs(admin_client, res_b["id"], "configure_route"), (
            "anchor reservation was never provisioned"
        )
        assert len(await _runs(admin_client, res_id, "remove_route", "SUCCESS")) == len(ROUTES), (
            "a redelivered terminal event re-ran teardown"
        )
    finally:
        for res in reservations:
            await admin_client.delete(f"/reservations/{res['id']}")
        for topology_id in topology_ids:
            await delete_topology_checked(admin_client, topology_id)
        for connection in connections:
            await admin_client.delete(f"/cabling/connections/{connection['id']}")
        await delete_device_checked(admin_client, switch["id"])


@pytest.mark.timeout(150)
async def test_l1_failed_event_disconnects_applied_pairs_and_failed_builds(
    admin_client, teardown_templates, fresh_devices
):
    """Half-provisioned L1: the switch whose connect_ports succeeded is disconnected
    as before, and, since issue #1501, so is the switch whose connect_ports FAILED.

    A connect that did not confirm may still have landed (a driver call that timed
    out), so the terminal teardown parks the FAILED intended-ACTIVE row intended
    RELEASED and drives disconnect_ports for its pair (WIRE-TEARDOWN-6). The broken
    switch raises on connect_ports only (`mock_raise_actions`), and the stateless mock
    acknowledges a disconnect of a pair it never connected, so that disconnect is a
    SUCCESS run and both rows end RELEASED on the wiring-status surface. Each switch is
    disconnected exactly once: since issue #1814 the teardown's park leaves the broken
    row held until its own disconnect is recorded, so the background retry tick cannot
    drive that disconnect a second time meanwhile. A redelivered terminal event is then
    a no-op on both switches: the set of disconnect runs, read once it stopped changing
    before the redelivery, is the same after it.

    Before the cancel, the broken row is pushed past the retry tick's attempts cap
    with manual retries (`retire_failed_rows_from_the_tick`): the teardown leaves a row
    alone while a retry pass holds a live claim on it, so a cancel inside a tick's
    drive of the row would see that documented outcome instead. That keeps the tick
    off the row only until the teardown parks it, since the park resets its attempts
    to 0; from then on the park's hold does (#1814). A FAILED row with a
    pinned (non-retryable) reason is left alone by the teardown; this seam cannot
    produce one on a real switch pair (the stack's driver upload refuses a package
    that cannot load), so that case is pinned by the execution unit suite
    (`test_teardown_leaves_a_pinned_reason_build_row_alone`)."""
    suffix = uuid.uuid4().hex[:8]
    template_id = teardown_templates["mock_l1"]["id"]
    sw_ok = await _create_switch(admin_client, template_id, f"failed-l1-ok-{suffix}")
    # mock_raise_actions: connect_ports raises in the driver subprocess, which the
    # sandbox records as a FAILED run, so this switch's build lands a FAILED row.
    sw_broken = await _create_switch(
        admin_client, template_id, f"failed-l1-broken-{suffix}", raise_actions="connect_ports"
    )
    duts = await fresh_devices(4)
    connections = []
    topology_id = None
    reservation = None
    anchor = None
    anchor_topology_id = None
    device_ids = [d["id"] for d in duts]
    try:
        # One DUT pair cabled through each switch, and one canvas edge per pair, so
        # the fork's hops resolve deterministically: (dut0, dut1) through sw_ok and
        # (dut2, dut3) through sw_broken. (A single DUT pair cabled to BOTH switches
        # would leave the pathfinder free to pick either, making which switch
        # provisions nondeterministic.)
        for i, dut in enumerate(duts[:2], start=1):
            connections.append(
                await _connect(admin_client, dut["id"], "eth0", sw_ok["id"], f"ok-p{i}")
            )
        for i, dut in enumerate(duts[2:], start=1):
            connections.append(
                await _connect(admin_client, dut["id"], "eth0", sw_broken["id"], f"bad-p{i}")
            )
        topology_id = await _create_topology(
            admin_client,
            _canvas([(duts[0]["id"], duts[1]["id"]), (duts[2]["id"], duts[3]["id"])]),
        )
        reservation = await _reserve(admin_client, device_ids, topology_id)
        res_id = reservation["id"]

        ok_connects = await _poll_runs(admin_client, res_id, "connect_ports")
        assert ok_connects, "connect_ports never succeeded on the healthy switch"
        assert {str(r["device_id"]) for r in ok_connects} == {sw_ok["id"]}
        failed_connects = await _poll_runs(admin_client, res_id, "connect_ports", status="FAILED")
        assert failed_connects, "the broken switch was supposed to raise on connect_ports"
        assert {str(r["device_id"]) for r in failed_connects} == {sw_broken["id"]}

        retired = await retire_failed_rows_from_the_tick(admin_client, res_id)
        assert retired is not None, "the broken switch's FAILED row never passed the tick cap"
        assert {str(r["switch_device_id"]) for r in retired} == {sw_broken["id"]}

        # End the reservation for real: a forged reservation.failed for this
        # still-ACTIVE row would now be acked, unverified, by the corroboration
        # gate rather than driving any teardown.
        await _cancel_for_real(admin_client, res_id)
        disconnects = await _settled_runs(admin_client, res_id, "disconnect_ports", count=2)
        assert sorted(str(r["device_id"]) for r in disconnects) == sorted(
            [sw_ok["id"], sw_broken["id"]]
        ), (
            "teardown must disconnect the applied pair and the failed build's pair, each "
            "exactly once (a second disconnect of the parked pair means a retry drove it "
            "while the teardown did)"
        )
        assert all(r["status"] == "SUCCESS" for r in disconnects), disconnects
        before_redelivery = {r["id"] for r in disconnects}

        def _pairs(runs, switch_id):
            return {
                (k["port_a"], k["port_b"])
                for k in (_method_kwargs(r) for r in runs if str(r["device_id"]) == switch_id)
            }

        assert _pairs(disconnects, sw_ok["id"]) == _pairs(ok_connects, sw_ok["id"])
        assert _pairs(disconnects, sw_broken["id"]) == _pairs(failed_connects, sw_broken["id"])

        status = await _wiring_status(admin_client, res_id)
        l1_rows = [c for c in status.get("connections", []) if c.get("layer") == "l1"]
        assert {str(c["switch_device_id"]) for c in l1_rows} == {sw_ok["id"], sw_broken["id"]}
        assert all(c["status"] == "RELEASED" for c in l1_rows), l1_rows

        # Redelivery: a duplicate terminal event for the now-CANCELLED reservation.
        # Both rows are RELEASED, so the teardown finds nothing to drive: the disconnect
        # runs after it are exactly the settled set read above. Ordering anchor (issue
        # #1147): book a later wired reservation on the healthy switch and wait for its
        # connect; the consumer handles the stream in order, so the redelivered event
        # was fully processed by then.
        await _publish_event("reservation.failed", res_id, device_ids)
        dut_c, dut_d = await fresh_devices(2)
        connections.append(await _connect(admin_client, dut_c["id"], "eth0", sw_ok["id"], "ok-p3"))
        connections.append(await _connect(admin_client, dut_d["id"], "eth0", sw_ok["id"], "ok-p4"))
        anchor_topology_id = await _create_topology(
            admin_client, _canvas([(dut_c["id"], dut_d["id"])])
        )
        anchor = await _reserve(admin_client, [dut_c["id"], dut_d["id"]], anchor_topology_id)
        assert await _poll_runs(admin_client, anchor["id"], "connect_ports"), (
            "anchor reservation was never provisioned"
        )
        after = {r["id"] for r in await _runs(admin_client, res_id, "disconnect_ports")}
        assert after == before_redelivery, "the redelivered terminal event drove a disconnect"
    finally:
        if anchor:
            await admin_client.delete(f"/reservations/{anchor['id']}")
        if anchor_topology_id:
            await delete_topology_checked(admin_client, anchor_topology_id)
        if reservation:
            await admin_client.delete(f"/reservations/{reservation['id']}")
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
        for connection in connections:
            await admin_client.delete(f"/cabling/connections/{connection['id']}")
        await delete_devices_checked(admin_client, [sw_ok["id"], sw_broken["id"]])


async def test_failed_event_without_provisioning_tears_down_nothing_then_l2_teardown_works(
    admin_client, teardown_templates, fresh_device
):
    """Phase 1: a terminal event for a reservation that was never created drives
    zero driver runs (in particular no derived-VLAN fallback teardown); this is
    now also the corroboration gate's own 404 path (the row does not exist, so
    it cannot be verified either), which is exactly the outcome this phase
    wants. Phase 2: the same topology provisioned then genuinely ended removes
    the STORED VLAN membership.

    The teardown is ledger-driven (ADR 0009 phase 6): it reads the
    l2_port_assignments membership rows (written by the fork-driven reconcile,
    phase 7) and drives remove_from_vlan per port, then frees the
    vlan_assignments allocation IN THE DATABASE (the phase-4 allocation lifecycle
    coupling). As of issue #442 the last-free also undefines the VLAN on the
    switch: the observable release is the remove_from_vlan run carrying the
    STORED VLAN id, followed by a delete_vlan run with the same id."""
    suffix = uuid.uuid4().hex[:8]
    switch = await _create_switch(
        admin_client, teardown_templates["mock_l2"]["id"], f"failed-l2-sw-{suffix}"
    )
    connection = None
    topology_id = None
    reservation = None
    unprovisioned_res_id = str(uuid.uuid4())
    try:
        connection = await _connect(
            admin_client, fresh_device["id"], "eth0", switch["id"], "ge-0/0/1"
        )

        # Phase 1: failed for a reservation id that was never created; the
        # provisioning of the next (real, wired) reservation is the ordering
        # anchor proving it was fully processed.
        await _publish_event("reservation.failed", unprovisioned_res_id, [fresh_device["id"]])
        topology_id = await _create_topology(
            admin_client, _canvas([(fresh_device["id"], switch["id"])])
        )
        reservation = await _reserve(admin_client, [fresh_device["id"], switch["id"]], topology_id)
        provisioned_res_id = reservation["id"]
        add_runs = await _poll_runs(admin_client, provisioned_res_id, "add_to_vlan")
        assert add_runs, "anchor provisioning never completed"
        assert await _runs(admin_client, unprovisioned_res_id) == [], (
            "a never-provisioned FAILED reservation must not produce any driver run"
        )

        # Phase 2: end the provisioned reservation for real (a forged failed event
        # for this still-ACTIVE row would now be acked, unverified, without
        # driving any teardown); the ledger-driven teardown removes the stored
        # membership (remove_from_vlan with the stored VLAN id), frees the
        # allocation in the DB, and undefines the VLAN via delete_vlan (issue #442).
        await _cancel_for_real(admin_client, provisioned_res_id)
        remove_runs = await _poll_runs(admin_client, provisioned_res_id, "remove_from_vlan")
        assert remove_runs, "cancelling did not remove the stored VLAN membership"
        provisioned_vlan = _method_kwargs(add_runs[0])["vlan_id"]
        torn_down_vlans = {_method_kwargs(r)["vlan_id"] for r in remove_runs}
        assert torn_down_vlans == {provisioned_vlan}, (
            "teardown must drive the stored VLAN id, not a re-derived one"
        )
        # Undefine on last-free (issue #442): the freed allocation drives delete_vlan
        # with the same stored VLAN id, on the same switch.
        delete_runs = await _poll_runs(admin_client, provisioned_res_id, "delete_vlan")
        assert delete_runs, (
            "no SUCCESS delete_vlan run after teardown: issue #442 undefines on last-free"
        )
        assert {_method_kwargs(r)["vlan_id"] for r in delete_runs} == {provisioned_vlan}
        assert str(delete_runs[0]["device_id"]) == switch["id"]
    finally:
        if reservation:
            await admin_client.delete(f"/reservations/{reservation['id']}")
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
        if connection:
            await admin_client.delete(f"/cabling/connections/{connection['id']}")
        await delete_device_checked(admin_client, switch["id"])
