"""Integration coverage for the ledger-driven terminal teardown (ADR 0009 phase 6, #416).

End-to-end over a running HERD stack with the checked-in mock L1/L2/L3 drivers. A terminal
transition (here, cancel) releases a reservation's applied wiring from the three ledgers,
not the device set:

- Full three-layer teardown: activate a reservation whose fork wires three independent legs
  (a DUT pair through an L1 switch, a DUT pair through an L2 switch, a DUT pair through an L3
  switch), so a fork save builds an L1 cross-connect, an L2 VLAN membership per switch port,
  and the L3 switch's pinned routes. Cancelling the reservation must drive disconnect_ports,
  remove_from_vlan, and remove_route (the release of each ledger), and leave the L1
  wiring-status RELEASED with no FAILED residue. Asserted through GET /execution/runs (the
  observable proxy for the ledger flips; the layered wiring-status surface is phase 8) plus
  the L1 wiring-status endpoint.
- Failed teardown converges via terminal-status retry (the phase-3 direction-scoped retry,
  now exercised on the ledger-driven teardown path): cancel with the L2 switch's
  remove_from_vlan knob armed lands a FAILED membership row intended RELEASED; clearing the
  knob and hitting POST /reservations/{id}/wiring/retry on the CANCELLED reservation
  converges it "released".

Requires a running stack with NATS reachable from the host; without either it skips or
errors at connect time, which is expected. Live-gated at review.
"""

import asyncio
import io
import tarfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from ._device_teardown import delete_device_checked, delete_devices_checked
from ._nats_helpers import probe_nats
from ._reservation_teardown import cancel_reservation_checked
from ._topology_teardown import delete_topology_checked
from ._wiring_retry import poll_wiring_retry, retire_failed_rows_from_the_tick

pytestmark = pytest.mark.asyncio

_DRIVERS = Path(__file__).resolve().parents[2] / "drivers"

# The routes the L3 switch's config version declares, and therefore the pinned set.
ROUTES = [
    {"destination": "10.20.0.0/24", "next_hop": "192.0.2.1", "interface": "eth0"},
    {"destination": "10.21.0.0/24", "interface": "eth1"},
]


def _tarball(driver_dir: Path) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name in ("driver.py", "driver_metadata.json"):
            tf.add(driver_dir / name, arcname=name)
    return buf.getvalue()


def _admin_session_client(base_url, admin_token):
    return httpx.AsyncClient(
        base_url=base_url,
        verify=False,
        timeout=30.0,
        headers={"Authorization": f"Bearer {admin_token}"},
    )


async def _upload_driver(client, subdir: str, connection_type: str) -> dict:
    files = {"file": (f"{subdir}.tar.gz", _tarball(_DRIVERS / subdir), "application/gzip")}
    data = {
        "name": f"{subdir}-teardown-{uuid.uuid4().hex[:8]}",
        "connection_type": connection_type,
        "description": f"ledger teardown integration mock {connection_type}",
    }
    resp = await client.post("/inventory/drivers", files=files, data=data)
    resp.raise_for_status()
    return resp.json()


async def _create_template(client, driver_id: str, model: str, *, exclusive: bool = True) -> dict:
    payload = {
        "name": f"{model}-teardown-tmpl-{uuid.uuid4().hex[:8]}",
        "template_type": "device",
        "driver_id": driver_id,
        "exclusive": exclusive,
        "vendor": "IntegrationVendor",
        "model": model,
        "sections": [
            {
                "name": "General",
                "fields": [
                    {"key": "model", "label": "Model", "type": "string"},
                    {"key": "mock_fail_actions", "label": "Mock fail", "type": "string"},
                ],
            }
        ],
    }
    resp = await client.post("/inventory/templates", json=payload)
    resp.raise_for_status()
    return resp.json()


@pytest.fixture(scope="session")
async def teardown_drivers(base_url, admin_token):
    """Upload the L1/L2/L3 mock drivers + templates once; clean up after the session."""
    async with _admin_session_client(base_url, admin_token) as client:
        l1_d = await _upload_driver(client, "mock_l1", "Layer 1 Switch")
        l2_d = await _upload_driver(client, "mock_l2", "Layer 2 Switch")
        l3_d = await _upload_driver(client, "mock_l3", "Layer 3 Switch")
        l1_t = await _create_template(client, l1_d["id"], "MockL1Teardown")
        l2_t = await _create_template(client, l2_d["id"], "MockL2Teardown")
        l3_t = await _create_template(client, l3_d["id"], "MockL3Teardown")
        yield {"l1": l1_t, "l2": l2_t, "l3": l3_t}
        for t in (l1_t, l2_t, l3_t):
            await client.delete(f"/inventory/templates/{t['id']}")
        for d in (l1_d, l2_d, l3_d):
            await client.delete(f"/inventory/drivers/{d['id']}")


async def _create_switch(client, template_id: str, name: str, field_data: dict) -> dict:
    resp = await client.post(
        "/inventory/devices",
        json={
            "name": f"{name}-{uuid.uuid4().hex[:8]}",
            "template_id": template_id,
            "topology_type": "PHYSICAL",
            "status": "AVAILABLE",
            "field_data": field_data,
        },
    )
    resp.raise_for_status()
    return resp.json()


async def _set_l3_config(client, switch_id: str) -> None:
    resp = await client.post(
        f"/inventory/devices/{switch_id}/config-versions",
        json={"config": {"routes": ROUTES}, "description": "ledger teardown routes"},
    )
    resp.raise_for_status()


async def _connect(client, dut_id, dut_port, switch_id, switch_port) -> dict:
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


def _node(dev_id):
    return {"id": f"n{dev_id[:8]}", "data": {"device": {"id": dev_id}}}


def _edge(idx, a_id, b_id):
    return {
        "id": f"e{idx}",
        "source": f"n{a_id[:8]}",
        "target": f"n{b_id[:8]}",
        "data": {"layer": "L1", "isProposal": False},
    }


async def _create_topology(client, canvas: dict) -> str:
    resp = await client.post(
        "/cabling/topologies", json={"name": f"int-teardown-{uuid.uuid4().hex[:8]}"}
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
            "purpose": "ledger teardown integration test",
            "start_time": now.isoformat(),
            "end_time": (now + timedelta(hours=1)).isoformat(),
            "topology_id": topology_id,
        },
    )
    resp.raise_for_status()
    return resp.json()


async def _save_fork(client, reservation_id, canvas):
    return await client.post(
        f"/reservations/{reservation_id}/fork/save", json={"canvas_data": canvas}
    )


async def _count_runs(client, reservation_id, action, status="SUCCESS") -> int:
    resp = await client.get(
        "/execution/runs",
        params={"reservation_id": reservation_id, "status": status, "limit": 400},
    )
    if resp.status_code != 200:
        return 0
    return len([r for r in resp.json().get("items", []) if r["action"] == action])


async def _poll_runs(client, reservation_id, action, target=1, *, timeout=30.0) -> int:
    deadline = asyncio.get_event_loop().time() + timeout
    count = 0
    while asyncio.get_event_loop().time() < deadline:
        count = await _count_runs(client, reservation_id, action)
        if count >= target:
            return count
        await asyncio.sleep(0.5)
    return count


async def _poll_success_run_on_port(client, reservation_id, action, port, *, timeout=25.0):
    """Poll for a SUCCESS run of `action` on switch `port` (port_a); the run or None."""
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        resp = await client.get(
            "/execution/runs",
            params={"reservation_id": reservation_id, "status": "SUCCESS", "limit": 400},
        )
        if resp.status_code == 200:
            for run in resp.json().get("items", []):
                if run["action"] == action and run.get("port_a") == port:
                    return run
        await asyncio.sleep(0.5)
    return None


async def _poll_active(client, reservation_id, *, timeout=15.0) -> bool:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        resp = await client.get(f"/reservations/{reservation_id}")
        if resp.status_code == 200 and resp.json().get("status") == "ACTIVE":
            return True
        await asyncio.sleep(0.5)
    return False


async def _wiring_status(client, reservation_id) -> dict:
    resp = await client.get(f"/reservations/{reservation_id}/wiring-status")
    resp.raise_for_status()
    return resp.json()


async def _poll_wiring_conn(client, reservation_id, predicate, *, timeout=25.0):
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        for conn in (await _wiring_status(client, reservation_id)).get("connections", []):
            if predicate(conn):
                return conn
        await asyncio.sleep(0.5)
    return None


async def _poll_retry_l2(
    client, reservation_id, port, outcome, *, failed_row_id=None, timeout=25.0
):
    """Poll POST wiring/retry until a layer-l2 outcome for `port` matches `outcome`.

    None unless the wanted outcome was seen. With `failed_row_id` (the id of the row
    already seen FAILED) a row the background retry tick converged first is accepted
    from wiring-status by that id. On this file's CANCELLED reservation the retry
    answers 409 (wiring frozen) once no release-direction FAILED row is left, so
    without the fallback a tick that got there first could never be seen; see
    _wiring_retry.poll_wiring_retry (issue #1158)."""
    return await poll_wiring_retry(
        client,
        reservation_id,
        lambda row: row.get("layer") == "l2" and row.get("port") == port,
        outcome,
        failed_row_id=failed_row_id,
        timeout=timeout,
    )


async def test_cancel_releases_all_three_ledgers(
    base_url, admin_token, admin_client, fresh_devices, teardown_drivers
):
    """A reservation wired through L1+L2+L3 switches via a fork save releases every ledger on
    cancel: disconnect_ports, remove_from_vlan, and remove_route all fire, and every
    wiring-status row (L1, L2, L3) ends RELEASED with no FAILED residue."""
    nats_err = await probe_nats()
    if nats_err:
        pytest.skip(nats_err)

    a1, a2, b1, b2, c1, c2 = await fresh_devices(6)
    l1_sw = await _create_switch(admin_client, teardown_drivers["l1"]["id"], "l1sw", {"model": "t"})
    l2_sw = await _create_switch(admin_client, teardown_drivers["l2"]["id"], "l2sw", {"model": "t"})
    l3_sw = await _create_switch(admin_client, teardown_drivers["l3"]["id"], "l3sw", {"model": "t"})
    switches = [l1_sw, l2_sw, l3_sw]
    connections = []
    rid = None
    topology_id = None
    try:
        await _set_l3_config(admin_client, l3_sw["id"])
        # L1 leg (a1-L1-a2), L2 leg (b1-L2-b2), L3 leg (c1-L3-c2).
        connections.append(await _connect(admin_client, a1["id"], "eth0", l1_sw["id"], "p1"))
        connections.append(await _connect(admin_client, a2["id"], "eth0", l1_sw["id"], "p2"))
        connections.append(await _connect(admin_client, b1["id"], "eth0", l2_sw["id"], "1"))
        connections.append(await _connect(admin_client, b2["id"], "eth0", l2_sw["id"], "2"))
        connections.append(await _connect(admin_client, c1["id"], "eth0", l3_sw["id"], "1"))
        connections.append(await _connect(admin_client, c2["id"], "eth0", l3_sw["id"], "2"))

        topology_id = await _create_topology(admin_client, {"nodes": [], "edges": []})
        device_ids = [d["id"] for d in (a1, a2, b1, b2, c1, c2)] + [s["id"] for s in switches]
        res = await _reserve(admin_client, device_ids, topology_id)
        rid = res["id"]
        assert await _poll_active(admin_client, rid), "reservation never activated"

        # Fork save that wires all three legs: L1 builds the cross-connect, L2 joins the
        # VLAN, L3 pins and configures the routes.
        canvas = {
            "nodes": [_node(d["id"]) for d in (a1, a2, b1, b2, c1, c2)],
            "edges": [
                _edge(1, a1["id"], a2["id"]),
                _edge(2, b1["id"], b2["id"]),
                _edge(3, c1["id"], c2["id"]),
            ],
        }
        saved = await _save_fork(admin_client, rid, canvas)
        assert saved.status_code == 200, saved.text
        assert await _poll_runs(admin_client, rid, "connect_ports", 1), "L1 never built"
        assert await _poll_runs(admin_client, rid, "add_to_vlan", 1), "L2 membership never joined"
        assert await _poll_runs(admin_client, rid, "configure_route", 1), "L3 routes never pinned"

        # Cancel: the ledger-driven teardown releases every layer.
        cancelled = await admin_client.delete(f"/reservations/{rid}")
        assert cancelled.status_code == 204, cancelled.text

        assert await _poll_runs(admin_client, rid, "disconnect_ports", 1), "L1 never disconnected"
        assert await _poll_runs(admin_client, rid, "remove_from_vlan", 1), "L2 never left the VLAN"
        assert await _poll_runs(admin_client, rid, "remove_route", 1), "L3 routes never removed"

        # Every ledger row, on all three layers, ends RELEASED with no FAILED residue.
        # Polled to the END state (issue #1147): reading FAILED rows the instant the
        # first L1 row is RELEASED raced the L2 and L3 passes of the same teardown.
        def _all_released(status: dict) -> bool:
            rows = status.get("connections", [])
            return {c["layer"] for c in rows} == {"l1", "l2", "l3"} and all(
                c["status"] == "RELEASED" for c in rows
            )

        deadline = asyncio.get_event_loop().time() + 25.0
        status = await _wiring_status(admin_client, rid)
        while not _all_released(status) and asyncio.get_event_loop().time() < deadline:
            await asyncio.sleep(0.5)
            status = await _wiring_status(admin_client, rid)
        assert _all_released(status), (
            f"every ledger row must end RELEASED after a clean teardown: {status}"
        )
    finally:
        if rid:
            await cancel_reservation_checked(admin_client, rid)
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
        for conn in connections:
            await admin_client.delete(f"/cabling/connections/{conn['id']}")
        await delete_devices_checked(admin_client, [sw["id"] for sw in switches])


async def test_wiring_with_port_names_of_the_full_width_applies_and_tears_down(
    base_url, admin_token, admin_client, fresh_devices, teardown_drivers
):
    """Issue #1822: switch ports named with 255 characters, the width cabling and
    inventory hold, are wired and released. Before the fix the ledger insert after a
    successful connect_ports or add_to_vlan was refused (the ledger columns were
    varchar(128)), the wiring pass stopped, and the teardown had no row to release."""
    nats_err = await probe_nats()
    if nats_err:
        pytest.skip(nats_err)

    a1, a2, b1, b2 = await fresh_devices(4)
    l1_sw = await _create_switch(
        admin_client, teardown_drivers["l1"]["id"], "l1wide", {"model": "t"}
    )
    l2_sw = await _create_switch(
        admin_client, teardown_drivers["l2"]["id"], "l2wide", {"model": "t"}
    )
    switches = [l1_sw, l2_sw]
    # Unique per run, exactly 255 characters each.
    tag = uuid.uuid4().hex[:8]
    wide = {key: f"{key}-{tag}-".ljust(255, "x") for key in ("l1a", "l1b", "l2a", "l2b")}
    assert {len(v) for v in wide.values()} == {255}
    connections = []
    rid = None
    topology_id = None
    try:
        connections.append(await _connect(admin_client, a1["id"], "eth0", l1_sw["id"], wide["l1a"]))
        connections.append(await _connect(admin_client, a2["id"], "eth0", l1_sw["id"], wide["l1b"]))
        connections.append(await _connect(admin_client, b1["id"], "eth0", l2_sw["id"], wide["l2a"]))
        connections.append(await _connect(admin_client, b2["id"], "eth0", l2_sw["id"], wide["l2b"]))

        topology_id = await _create_topology(admin_client, {"nodes": [], "edges": []})
        device_ids = [d["id"] for d in (a1, a2, b1, b2)] + [s["id"] for s in switches]
        res = await _reserve(admin_client, device_ids, topology_id)
        rid = res["id"]
        assert await _poll_active(admin_client, rid), "reservation never activated"

        canvas = {
            "nodes": [_node(d["id"]) for d in (a1, a2, b1, b2)],
            "edges": [_edge(1, a1["id"], a2["id"]), _edge(2, b1["id"], b2["id"])],
        }
        saved = await _save_fork(admin_client, rid, canvas)
        assert saved.status_code == 200, saved.text
        assert await _poll_runs(admin_client, rid, "connect_ports", 1), "L1 never built"
        assert await _poll_runs(admin_client, rid, "add_to_vlan", 2), "L2 never joined"

        def _layers_active(status: dict) -> bool:
            rows = status.get("connections", [])
            return {c["layer"] for c in rows} == {"l1", "l2"} and all(
                c["status"] == "ACTIVE" for c in rows
            )

        deadline = asyncio.get_event_loop().time() + 25.0
        status = await _wiring_status(admin_client, rid)
        while not _layers_active(status) and asyncio.get_event_loop().time() < deadline:
            await asyncio.sleep(0.5)
            status = await _wiring_status(admin_client, rid)
        assert _layers_active(status), f"the wide-port wiring never recorded ACTIVE: {status}"

        cancelled = await admin_client.delete(f"/reservations/{rid}")
        assert cancelled.status_code == 204, cancelled.text
        assert await _poll_runs(admin_client, rid, "disconnect_ports", 1), "L1 never disconnected"
        assert await _poll_runs(admin_client, rid, "remove_from_vlan", 2), "L2 never left"

        def _all_released(status: dict) -> bool:
            rows = status.get("connections", [])
            return {c["layer"] for c in rows} == {"l1", "l2"} and all(
                c["status"] == "RELEASED" for c in rows
            )

        deadline = asyncio.get_event_loop().time() + 25.0
        status = await _wiring_status(admin_client, rid)
        while not _all_released(status) and asyncio.get_event_loop().time() < deadline:
            await asyncio.sleep(0.5)
            status = await _wiring_status(admin_client, rid)
        assert _all_released(status), f"every wide-port row must end RELEASED: {status}"
    finally:
        if rid:
            await cancel_reservation_checked(admin_client, rid)
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
        for conn in connections:
            await admin_client.delete(f"/cabling/connections/{conn['id']}")
        await delete_devices_checked(admin_client, [sw["id"] for sw in switches])


@pytest.mark.timeout(150)
async def test_cancel_while_every_build_is_failed_releases_every_row(
    base_url, admin_token, admin_client, fresh_devices, teardown_drivers
):
    """Issue #1501: a reservation ended while its wires are FAILED ends with every row
    RELEASED. Each switch's build action is armed to fail (connect_ports, add_to_vlan,
    configure_route), so the fork save lands an L1, an L2, and an L3 row FAILED intended
    ACTIVE. Cancel with the knobs still armed (only the builds fail): the teardown parks
    each failed build intended RELEASED and drives its removal (a driver call that timed
    out may have landed), and every wiring-status row ends RELEASED. Before #1501 the L1
    and L2 rows stayed FAILED forever; the L3 pin was already settled (#1001)."""
    nats_err = await probe_nats()
    if nats_err:
        pytest.skip(nats_err)

    a1, a2, b1, b2, c1, c2 = await fresh_devices(6)
    l1_sw = await _create_switch(
        admin_client,
        teardown_drivers["l1"]["id"],
        "l1sw",
        {"model": "t", "mock_fail_actions": "connect_ports"},
    )
    l2_sw = await _create_switch(
        admin_client,
        teardown_drivers["l2"]["id"],
        "l2sw",
        {"model": "t", "mock_fail_actions": "add_to_vlan"},
    )
    l3_sw = await _create_switch(
        admin_client,
        teardown_drivers["l3"]["id"],
        "l3sw",
        {"model": "t", "mock_fail_actions": "configure_route"},
    )
    switches = [l1_sw, l2_sw, l3_sw]
    connections = []
    rid = None
    topology_id = None
    try:
        await _set_l3_config(admin_client, l3_sw["id"])
        connections.append(await _connect(admin_client, a1["id"], "eth0", l1_sw["id"], "p1"))
        connections.append(await _connect(admin_client, a2["id"], "eth0", l1_sw["id"], "p2"))
        connections.append(await _connect(admin_client, b1["id"], "eth0", l2_sw["id"], "1"))
        connections.append(await _connect(admin_client, b2["id"], "eth0", l2_sw["id"], "2"))
        connections.append(await _connect(admin_client, c1["id"], "eth0", l3_sw["id"], "1"))
        connections.append(await _connect(admin_client, c2["id"], "eth0", l3_sw["id"], "2"))

        topology_id = await _create_topology(admin_client, {"nodes": [], "edges": []})
        device_ids = [d["id"] for d in (a1, a2, b1, b2, c1, c2)] + [s["id"] for s in switches]
        res = await _reserve(admin_client, device_ids, topology_id)
        rid = res["id"]
        assert await _poll_active(admin_client, rid), "reservation never activated"

        canvas = {
            "nodes": [_node(d["id"]) for d in (a1, a2, b1, b2, c1, c2)],
            "edges": [
                _edge(1, a1["id"], a2["id"]),
                _edge(2, b1["id"], b2["id"]),
                _edge(3, c1["id"], c2["id"]),
            ],
        }
        saved = await _save_fork(admin_client, rid, canvas)
        assert saved.status_code == 200, saved.text

        def _failed_builds(status: dict) -> bool:
            rows = status.get("connections", [])
            return {c["layer"] for c in rows} == {"l1", "l2", "l3"} and all(
                c["status"] == "FAILED" for c in rows
            )

        deadline = asyncio.get_event_loop().time() + 30.0
        status = await _wiring_status(admin_client, rid)
        while not _failed_builds(status) and asyncio.get_event_loop().time() < deadline:
            await asyncio.sleep(0.5)
            status = await _wiring_status(admin_client, rid)
        assert _failed_builds(status), f"every build must land FAILED first: {status}"
        assert await _count_runs(admin_client, rid, "connect_ports") == 0
        assert await _count_runs(admin_client, rid, "add_to_vlan") == 0

        # The teardown leaves a row alone while a retry pass holds a live claim on it,
        # so push every FAILED row past the background tick's attempts cap first: a
        # cancel inside a tick's drive would otherwise see that documented outcome.
        retired = await retire_failed_rows_from_the_tick(admin_client, rid)
        assert retired is not None, "the FAILED builds never passed the tick's attempts cap"
        assert {r["layer"] for r in retired} == {"l1", "l2", "l3"}

        cancelled = await admin_client.delete(f"/reservations/{rid}")
        assert cancelled.status_code == 204, cancelled.text

        assert await _poll_runs(admin_client, rid, "disconnect_ports", 1), (
            "the failed L1 build was never disconnected"
        )
        assert await _poll_runs(admin_client, rid, "remove_from_vlan", 1), (
            "the failed L2 join was never removed"
        )
        assert await _poll_runs(admin_client, rid, "remove_route", 1), (
            "the failed L3 provision was never removed"
        )

        def _all_released(status: dict) -> bool:
            rows = status.get("connections", [])
            return {c["layer"] for c in rows} == {"l1", "l2", "l3"} and all(
                c["status"] == "RELEASED" for c in rows
            )

        deadline = asyncio.get_event_loop().time() + 25.0
        status = await _wiring_status(admin_client, rid)
        while not _all_released(status) and asyncio.get_event_loop().time() < deadline:
            await asyncio.sleep(0.5)
            status = await _wiring_status(admin_client, rid)
        assert _all_released(status), f"every ledger row must end RELEASED: {status}"
    finally:
        if rid:
            await cancel_reservation_checked(admin_client, rid)
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
        for conn in connections:
            await admin_client.delete(f"/cabling/connections/{conn['id']}")
        await delete_devices_checked(admin_client, [sw["id"] for sw in switches])


async def test_cancel_teardown_failure_converges_on_terminal_retry(
    base_url, admin_token, admin_client, fresh_devices, teardown_drivers
):
    """A cancel whose L2 remove_from_vlan is forced to fail lands a FAILED membership row
    intended RELEASED; the terminal-status manual retry (phase-3 direction-scoped, now on the
    ledger-driven teardown path) converges it "released" once the knob is cleared."""
    nats_err = await probe_nats()
    if nats_err:
        pytest.skip(nats_err)

    b1, b2 = await fresh_devices(2)
    l2_sw = await _create_switch(admin_client, teardown_drivers["l2"]["id"], "l2sw", {"model": "t"})
    connections = []
    rid = None
    topology_id = None
    try:
        connections.append(await _connect(admin_client, b1["id"], "eth0", l2_sw["id"], "1"))
        connections.append(await _connect(admin_client, b2["id"], "eth0", l2_sw["id"], "2"))
        topology_id = await _create_topology(admin_client, {"nodes": [], "edges": []})
        res = await _reserve(admin_client, [b1["id"], b2["id"], l2_sw["id"]], topology_id)
        rid = res["id"]
        assert await _poll_active(admin_client, rid), "reservation never activated"

        canvas = {
            "nodes": [_node(b1["id"]), _node(b2["id"])],
            "edges": [_edge(1, b1["id"], b2["id"])],
        }
        saved = await _save_fork(admin_client, rid, canvas)
        assert saved.status_code == 200, saved.text
        assert await _poll_runs(admin_client, rid, "add_to_vlan", 1), "L2 membership never joined"

        # Arm the remove knob, then cancel: the ledger teardown's remove_from_vlan fails and
        # parks a FAILED membership row intended RELEASED.
        armed = await admin_client.put(
            f"/inventory/devices/{l2_sw['id']}",
            json={"field_data": {"model": "t", "mock_fail_actions": "remove_from_vlan"}},
        )
        assert armed.status_code == 200, armed.text
        cancelled = await admin_client.delete(f"/reservations/{rid}")
        assert cancelled.status_code == 204, cancelled.text

        failed = await _poll_retry_l2(admin_client, rid, "1", "still_failed")
        assert failed is not None and failed["outcome"] == "still_failed", (
            "no FAILED L2 release row surfaced as still_failed while the knob was armed"
        )

        # Clear the knob and retry on the CANCELLED reservation: the release converges.
        cleared = await admin_client.put(
            f"/inventory/devices/{l2_sw['id']}",
            json={"field_data": {"model": "t", "mock_fail_actions": ""}},
        )
        assert cleared.status_code == 200, cleared.text
        released = await _poll_retry_l2(
            admin_client, rid, "1", "released", failed_row_id=failed["id"]
        )
        assert released is not None, "the L2 release never converged after clearing the knob"
        assert released["status"] == "RELEASED", released
        # RELEASED by id does not say the driver ran: the supersession guard settles a
        # release with no driver call. The shared apply records the run SUCCESS before
        # it flips the row, on either channel, and no remove on this port could succeed
        # while the knob was armed, so this run is the cleared retry's own.
        assert await _poll_success_run_on_port(admin_client, rid, "remove_from_vlan", "1"), (
            "the membership read RELEASED but no remove_from_vlan succeeded on port 1"
        )
    finally:
        if rid:
            await cancel_reservation_checked(admin_client, rid)
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
        for conn in connections:
            await admin_client.delete(f"/cabling/connections/{conn['id']}")
        await delete_device_checked(admin_client, l2_sw["id"])
