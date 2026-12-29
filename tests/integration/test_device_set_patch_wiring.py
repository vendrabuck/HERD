"""End-to-end pin of ADR 0009 Decision 6: device-set PATCH wiring semantics.

The one user-visible semantics change of the ADR 0009 phase 7 unification. ADD half:
adding a device via the device-set PATCH wires NOTHING (the PATCH keeps only its
dynamic-instance and health-tier roles); the device is wired exactly when a fork save
draws its connections. REMOVE half: removing a device prunes its nodes/edges from the
fork through the save reconcile, releasing its cross-connects and freeing its port
claims for other reservations.

The ADD proof is deterministic via a same-reservation ordering anchor: the execution
consumer processes the reservations stream sequentially, so once the wiring_changed
staged by the LATER fork save (for this same reservation) has provisioned, the
PATCH's earlier reservation.updated was provably consumed; had it wired anything,
that run would already be visible in /execution/runs, and the total connect_ports
count would exceed the save's one.

The REMOVE proof asserts both observables: the released pair's disconnect_ports
SUCCESS run, and the freed port claim (a second reservation's fork save claims the
same switch port without the cross-reservation 409).

Self-seeds the mock L1 driver (session fixtures), per the integration-test
seeding convention.
"""

import asyncio
import contextlib
import io
import tarfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from ._device_teardown import delete_device_checked
from ._reservation_teardown import cancel_reservation_checked, cancel_reservations_checked
from ._topology_teardown import delete_topology_checked
from .conftest import _psql

pytestmark = pytest.mark.asyncio

_MOCK_L1_DIR = Path(__file__).resolve().parents[2] / "drivers" / "mock_l1"


def _mock_l1_tarball() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name in ("driver.py", "driver_metadata.json"):
            tf.add(_MOCK_L1_DIR / name, arcname=name)
    return buf.getvalue()


def _admin_session_client(base_url, admin_token):
    return httpx.AsyncClient(
        base_url=base_url,
        verify=False,
        timeout=30.0,
        headers={"Authorization": f"Bearer {admin_token}"},
    )


@pytest.fixture(scope="session")
async def patch_l1_driver(base_url, admin_token):
    async with _admin_session_client(base_url, admin_token) as client:
        files = {"file": ("mock_l1.tar.gz", _mock_l1_tarball(), "application/gzip")}
        data = {
            "name": f"mock-l1-d6-{uuid.uuid4().hex[:8]}",
            "connection_type": "Layer 1 Switch",
            "description": "Decision 6 device-set PATCH wiring test driver",
        }
        resp = await client.post("/inventory/drivers", files=files, data=data)
        resp.raise_for_status()
        driver = resp.json()
        yield driver
        await client.delete(f"/inventory/drivers/{driver['id']}")


@pytest.fixture(scope="session")
async def patch_l1_template(base_url, admin_token, patch_l1_driver):
    async with _admin_session_client(base_url, admin_token) as client:
        payload = {
            "name": f"mock-l1-d6-tmpl-{uuid.uuid4().hex[:8]}",
            "template_type": "device",
            "driver_id": patch_l1_driver["id"],
            "vendor": "IntegrationVendor",
            "model": "MockL1SwitchDecision6",
            "sections": [
                {
                    "name": "General",
                    "fields": [{"key": "model", "label": "Model", "type": "string"}],
                }
            ],
        }
        resp = await client.post("/inventory/templates", json=payload)
        resp.raise_for_status()
        template = resp.json()
        yield template
        await client.delete(f"/inventory/templates/{template['id']}")


async def _create_device(client, template_id: str, name: str) -> dict:
    resp = await client.post(
        "/inventory/devices",
        json={
            "name": name,
            "template_id": template_id,
            "topology_type": "PHYSICAL",
            "status": "AVAILABLE",
            "field_data": {"model": "test"},
        },
    )
    resp.raise_for_status()
    return resp.json()


async def _connect(client, dut_id: str, switch_id: str, switch_port: str) -> dict:
    resp = await client.post(
        "/cabling/connections",
        json={
            "device_a_id": dut_id,
            "port_a": "eth0",
            "device_b_id": switch_id,
            "port_b": switch_port,
            "connection_type": "L1",
        },
    )
    resp.raise_for_status()
    return resp.json()


def _canvas(
    device_ids: list[str], edges: list[tuple[str, str]], *, edge_ids: list[str] | None = None
) -> dict:
    """`edge_ids` names the lines, as the editor does anew for each line it draws; by
    default they are e1, e2, and so on."""
    node_ids = {device_id: f"n{i}" for i, device_id in enumerate(device_ids)}
    return {
        "nodes": [
            {"id": node_ids[device_id], "data": {"device": {"id": device_id}}}
            for device_id in device_ids
        ],
        "edges": [
            {
                "id": edge_ids[i - 1] if edge_ids else f"e{i}",
                "source": node_ids[a_id],
                "target": node_ids[b_id],
                "data": {"layer": "L1", "isProposal": False},
            }
            for i, (a_id, b_id) in enumerate(edges, start=1)
        ],
    }


async def _create_topology(client, canvas: dict) -> str:
    resp = await client.post("/cabling/topologies", json={"name": f"int-d6-{uuid.uuid4().hex[:8]}"})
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
            "purpose": "Decision 6 device-set PATCH wiring test",
            "start_time": now.isoformat(),
            "end_time": (now + timedelta(hours=1)).isoformat(),
        },
    )
    # The answer says why: a device another suite booked on this stack reads as a 422.
    assert resp.status_code == 201, f"booking refused {resp.status_code}: {resp.text}"
    return resp.json()


async def _poll_active(client, reservation_id: str, *, timeout: float = 20.0) -> bool:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        resp = await client.get(f"/reservations/{reservation_id}")
        if resp.status_code == 200 and resp.json().get("status") == "ACTIVE":
            return True
        await asyncio.sleep(0.5)
    return False


async def _runs(client, reservation_id: str, action: str, status: str = "SUCCESS") -> list[dict]:
    resp = await client.get(
        "/execution/runs",
        params={"reservation_id": reservation_id, "status": status, "limit": 200},
    )
    resp.raise_for_status()
    return [r for r in resp.json().get("items", []) if r["action"] == action]


async def _poll_runs(
    client, reservation_id: str, action: str, *, timeout: float = 30.0
) -> list[dict]:
    deadline = asyncio.get_event_loop().time() + timeout
    matched: list[dict] = []
    while asyncio.get_event_loop().time() < deadline:
        matched = await _runs(client, reservation_id, action)
        if matched:
            return matched
        await asyncio.sleep(0.5)
    return matched


@pytest.mark.timeout(90)
async def test_patch_add_wires_nothing_until_fork_save_and_remove_releases(
    admin_client, patch_l1_template, fresh_devices
):
    """Decision 6 end to end. ADD: a device-set PATCH add drives zero wiring; the
    subsequent fork save that draws the device's edge connects it. REMOVE: a
    device-set PATCH remove prunes the device's fork edges through the save
    reconcile, releasing its cross-connect (disconnect_ports) and freeing its port
    claims for another reservation's save."""
    suffix = uuid.uuid4().hex[:8]
    switch = await _create_device(admin_client, patch_l1_template["id"], f"mock-l1-d6-{suffix}")
    dut_a, dut_b, dut_c = await fresh_devices(3)
    reservations = []
    connections = []
    topology_ids = []
    try:
        connections.append(await _connect(admin_client, dut_a["id"], switch["id"], "p1"))
        connections.append(await _connect(admin_client, dut_b["id"], switch["id"], "p2"))
        connections.append(await _connect(admin_client, dut_c["id"], switch["id"], "p3"))

        # Book dut_a alone against an EDGELESS topology: the fork exists from
        # activation but its intended set is empty, so activation wires nothing.
        topo_a = await _create_topology(admin_client, _canvas([dut_a["id"]], []))
        topology_ids.append(topo_a)
        res_a = await _reserve(admin_client, [dut_a["id"]], topo_a)
        reservations.append(res_a)
        res_id = res_a["id"]
        assert await _poll_active(admin_client, res_id), "reservation never activated"

        # ADD half. Add dut_b via the device-set PATCH. Decision 6: this reserves the
        # device (dynamic/health-tier roles) but wires NOTHING.
        resp = await admin_client.patch(
            f"/reservations/{res_id}",
            json={"device_ids": [dut_a["id"], dut_b["id"]]},
        )
        assert resp.status_code == 200, resp.text
        assert sorted(resp.json()["device_ids"]) == sorted([dut_a["id"], dut_b["id"]])

        # Ordering anchor BEFORE the save (issue #1147): a PATCH that wrongly wired
        # the pair would leave it ACTIVE, the save would then skip it as already
        # built, and the one-connect count below would still hold. So book a later
        # wired reservation on the same switch, wait for its connect (the consumer
        # handles the stream in order, so the PATCH's reservation.updated has been
        # consumed), and read that this reservation has wired nothing yet.
        dut_d, dut_e = await fresh_devices(2)
        connections.append(await _connect(admin_client, dut_d["id"], switch["id"], "p4"))
        connections.append(await _connect(admin_client, dut_e["id"], switch["id"], "p5"))
        topo_anchor = await _create_topology(
            admin_client, _canvas([dut_d["id"], dut_e["id"]], [(dut_d["id"], dut_e["id"])])
        )
        topology_ids.append(topo_anchor)
        anchor = await _reserve(admin_client, [dut_d["id"], dut_e["id"]], topo_anchor)
        reservations.append(anchor)
        assert await _poll_runs(admin_client, anchor["id"], "connect_ports"), (
            "the ordering anchor never connected; cannot prove the PATCH was consumed"
        )
        assert await _runs(admin_client, res_id, "connect_ports") == [], (
            "the device-set PATCH must not wire an added device (ADR 0009 Decision 6)"
        )

        # Draw the added device's edge on the fork and save: THIS is what wires it.
        save = await admin_client.post(
            f"/reservations/{res_id}/fork/save",
            json={"canvas_data": _canvas([dut_a["id"], dut_b["id"]], [(dut_a["id"], dut_b["id"])])},
        )
        assert save.status_code == 200, save.text

        runs = await _poll_runs(admin_client, res_id, "connect_ports")
        assert runs, "the fork save never connected the added device"
        assert str(runs[0]["device_id"]) == switch["id"]
        kw = runs[0]["input_params"]["method_kwargs"]
        assert {kw["port_a"], kw["port_b"]} == {"p1", "p2"}

        # Ordering anchor (same reservation): the save's wiring_changed was staged
        # AFTER the PATCH's reservation.updated, and the consumer processes the
        # stream sequentially, so the PATCH event is provably consumed by now.
        # Exactly one connect_ports exists: the save's. The PATCH added none.
        assert len(await _runs(admin_client, res_id, "connect_ports")) == 1, (
            "the device-set PATCH must not wire an added device (ADR 0009 Decision 6)"
        )

        # REMOVE half. Remove dut_b: reservations prunes its fork edges through the
        # save reconcile and stages the released delta, so the pair disconnects.
        resp = await admin_client.patch(
            f"/reservations/{res_id}",
            json={"device_ids": [dut_a["id"]]},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["device_ids"] == [dut_a["id"]]

        disconnects = await _poll_runs(admin_client, res_id, "disconnect_ports")
        assert disconnects, "PATCH-remove never released the removed device's pair"
        assert str(disconnects[0]["device_id"]) == switch["id"]
        kw = disconnects[0]["input_params"]["method_kwargs"]
        assert {kw["port_a"], kw["port_b"]} == {"p1", "p2"}

        # The port claims are gone: a SECOND reservation can claim switch port p2
        # (previously held by res_a's fork) without the cross-reservation 409.
        # dut_b is AVAILABLE again after the PATCH released it.
        topo_b = await _create_topology(admin_client, _canvas([dut_b["id"], dut_c["id"]], []))
        topology_ids.append(topo_b)
        res_b = await _reserve(admin_client, [dut_b["id"], dut_c["id"]], topo_b)
        reservations.append(res_b)
        assert await _poll_active(admin_client, res_b["id"]), "reservation B never activated"
        save_b = await admin_client.post(
            f"/reservations/{res_b['id']}/fork/save",
            json={"canvas_data": _canvas([dut_b["id"], dut_c["id"]], [(dut_b["id"], dut_c["id"])])},
        )
        assert save_b.status_code == 200, (
            f"port claim was not released by the PATCH-remove prune: {save_b.text}"
        )
        runs_b = await _poll_runs(admin_client, res_b["id"], "connect_ports")
        assert runs_b, "reservation B's save never connected its pair"
        kw_b = runs_b[0]["input_params"]["method_kwargs"]
        assert {kw_b["port_a"], kw_b["port_b"]} == {"p2", "p3"}
    finally:
        await cancel_reservations_checked(
            admin_client, [reservation["id"] for reservation in reservations]
        )
        for topology_id in topology_ids:
            await delete_topology_checked(admin_client, topology_id)
        for connection in connections:
            await admin_client.delete(f"/cabling/connections/{connection['id']}")
        await delete_device_checked(admin_client, switch["id"])


@pytest.mark.timeout(90)
@pytest.mark.parametrize("saves_the_fork_first", [True, False], ids=["live_edit", "patch_alone"])
async def test_a_device_the_topology_names_can_leave_an_active_reservation(
    admin_client, patch_l1_template, fresh_devices, saves_the_fork_first
):
    """RES-PATCH-8 (issue #2240): once the reservation has its fork, the topology it was
    booked from no longer decides whether a device may leave. Book A and B on a topology
    that draws both with a line. `live_edit` sends what a Commit sends, the fork saved
    without B and then the device set; `patch_alone` sends what Edit Resources sends.
    Either way: 200, the pair is disconnected, B is AVAILABLE, the fork no longer names
    B, and the topology is as it was."""
    suffix = uuid.uuid4().hex[:8]
    switch = await _create_device(admin_client, patch_l1_template["id"], f"mock-l1-rm-{suffix}")
    dut_a, dut_b = await fresh_devices(2)
    connections = []
    topology_id = reservation_id = None
    try:
        connections.append(await _connect(admin_client, dut_a["id"], switch["id"], "p1"))
        connections.append(await _connect(admin_client, dut_b["id"], switch["id"], "p2"))
        topology_id = await _create_topology(
            admin_client, _canvas([dut_a["id"], dut_b["id"]], [(dut_a["id"], dut_b["id"])])
        )
        before = (await admin_client.get(f"/cabling/topologies/{topology_id}")).json()
        reservation = await _reserve(admin_client, [dut_a["id"], dut_b["id"]], topology_id)
        reservation_id = reservation["id"]
        assert await _poll_active(admin_client, reservation_id), "reservation never activated"
        assert await _poll_runs(admin_client, reservation_id, "connect_ports"), (
            "the booked line was never wired"
        )

        if saves_the_fork_first:
            save = await admin_client.post(
                f"/reservations/{reservation_id}/fork/save",
                json={"canvas_data": _canvas([dut_a["id"]], [])},
            )
            assert save.status_code == 200, save.text

        resp = await admin_client.patch(
            f"/reservations/{reservation_id}", json={"device_ids": [dut_a["id"]]}
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["device_ids"] == [dut_a["id"]]

        disconnects = await _poll_runs(admin_client, reservation_id, "disconnect_ports")
        assert disconnects, "the removed device's pair was never disconnected"
        kw = disconnects[0]["input_params"]["method_kwargs"]
        assert {kw["port_a"], kw["port_b"]} == {"p1", "p2"}

        device_b = await admin_client.get(f"/inventory/devices/{dut_b['id']}")
        assert device_b.json()["status"] == "AVAILABLE"

        fork = (await admin_client.get(f"/reservations/{reservation_id}/fork")).json()
        assert fork["connections"] == []
        assert [n["data"]["device"]["id"] for n in fork["canvas_data"]["nodes"]] == [dut_a["id"]]

        after = (await admin_client.get(f"/cabling/topologies/{topology_id}")).json()
        assert after["canvas_data"] == before["canvas_data"]
        assert after["revision"] == before["revision"]
    finally:
        if reservation_id is not None:
            await cancel_reservation_checked(admin_client, reservation_id)
        if topology_id is not None:
            await delete_topology_checked(admin_client, topology_id)
        for connection in connections:
            await admin_client.delete(f"/cabling/connections/{connection['id']}")
        await delete_device_checked(admin_client, switch["id"])


async def _live_pairs(client, reservation_id: str) -> list[tuple[str, str]]:
    """The switch port pairs the wiring status calls ACTIVE."""
    resp = await client.get(f"/reservations/{reservation_id}/wiring-status")
    resp.raise_for_status()
    return sorted(
        tuple(sorted((c["port_a"], c["port_b"])))
        for c in resp.json()["connections"]
        if c["layer"] == "l1" and c["status"] == "ACTIVE"
    )


def _pairs(runs: list[dict]) -> list[tuple[str, str]]:
    keywords = [r["input_params"]["method_kwargs"] for r in runs]
    return sorted(tuple(sorted((kw["port_a"], kw["port_b"]))) for kw in keywords)


@pytest.fixture
async def wired_line(admin_client, patch_l1_template, fresh_devices):
    """A, B, and C on p1, p2, and p3 of one switch, booked with a line A to B, the switch
    asked once for p1 to p2. Yields (reservation id, A, B, C)."""
    suffix = uuid.uuid4().hex[:8]
    switch = await _create_device(admin_client, patch_l1_template["id"], f"mock-l1-ln-{suffix}")
    duts = await fresh_devices(3)
    a, b, c = (d["id"] for d in duts)
    connections = []
    topology_id = reservation_id = None
    try:
        for device_id, port in ((a, "p1"), (b, "p2"), (c, "p3")):
            connections.append(await _connect(admin_client, device_id, switch["id"], port))
        topology_id = await _create_topology(admin_client, _canvas([a, b, c], [(a, b)]))
        reservation_id = (await _reserve(admin_client, [a, b, c], topology_id))["id"]
        assert await _poll_active(admin_client, reservation_id), "reservation never activated"
        assert _pairs(await _poll_runs(admin_client, reservation_id, "connect_ports")) == [
            ("p1", "p2")
        ]
        yield reservation_id, a, b, c
    finally:
        if reservation_id is not None:
            await cancel_reservation_checked(admin_client, reservation_id)
        if topology_id is not None:
            await delete_topology_checked(admin_client, topology_id)
        for connection in connections:
            await admin_client.delete(f"/cabling/connections/{connection['id']}")
        await delete_device_checked(admin_client, switch["id"])


async def _save(client, reservation_id: str, canvas: dict) -> dict:
    resp = await client.post(
        f"/reservations/{reservation_id}/fork/save", json={"canvas_data": canvas}
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.mark.timeout(90)
async def test_moving_the_far_end_of_a_line_in_one_save_rewires_the_switch(
    admin_client, wired_line
):
    """Issue #2283: A to B deleted and A to C drawn, saved once. A's cable is kept, so the
    save builds one cable and releases one, and the switch is asked for the whole change:
    p1 leaves p2 and joins p3, and the wiring status says so."""
    reservation_id, a, b, c = wired_line
    saved = await _save(
        admin_client, reservation_id, _canvas([a, b, c], [(a, c)], edge_ids=["moved"])
    )
    assert (len(saved["released"]), len(saved["built"]), saved["unchanged_count"]) == (1, 1, 1)

    assert _pairs(await _poll_runs(admin_client, reservation_id, "disconnect_ports")) == [
        ("p1", "p2")
    ]
    deadline = asyncio.get_event_loop().time() + 30
    while len(runs := await _runs(admin_client, reservation_id, "connect_ports")) < 2:
        assert asyncio.get_event_loop().time() < deadline, "the switch never got the new pair"
        await asyncio.sleep(0.5)
    assert _pairs(runs) == [("p1", "p2"), ("p1", "p3")]
    assert await _live_pairs(admin_client, reservation_id) == [("p1", "p3")]


@pytest.mark.timeout(90)
async def test_the_wires_of_a_line_drawn_again_are_released_whole(admin_client, wired_line):
    """The line A to B is deleted and drawn again, which gives it a new id and changes no
    cable, and saved. Taking B off then releases the whole line at that step."""
    reservation_id, a, b, c = wired_line
    saved = await _save(
        admin_client, reservation_id, _canvas([a, b, c], [(a, b)], edge_ids=["drawn-again"])
    )
    assert (saved["released"], saved["built"], saved["unchanged_count"]) == ([], [], 2)

    resp = await admin_client.patch(f"/reservations/{reservation_id}", json={"device_ids": [a, c]})
    assert resp.status_code == 200, resp.text
    runs = await _poll_runs(admin_client, reservation_id, "disconnect_ports")
    assert _pairs(runs) == [("p1", "p2")]
    fork = (await admin_client.get(f"/reservations/{reservation_id}/fork")).json()
    assert fork["connections"] == []
    assert await _live_pairs(admin_client, reservation_id) == []
    # The save in between asked the switch for nothing.
    assert _pairs(await _runs(admin_client, reservation_id, "connect_ports")) == [("p1", "p2")]


async def test_a_device_the_topology_names_cannot_leave_a_pending_reservation(
    admin_client, fresh_devices
):
    """RES-PATCH-8: a PENDING reservation has no fork yet, and activation will copy the
    topology, so the topology still judges its device set: 400 naming the device, and
    nothing changes."""
    dut_a, dut_b = await fresh_devices(2)
    start = datetime.now(timezone.utc) + timedelta(days=2)
    topology_id = reservation_id = None
    try:
        topology_id = await _create_topology(admin_client, _canvas([dut_a["id"], dut_b["id"]], []))
        created = await admin_client.post(
            "/reservations/",
            json={
                "device_ids": [dut_a["id"], dut_b["id"]],
                "topology_id": topology_id,
                "purpose": "a pending device set is judged by its topology",
                "start_time": start.isoformat(),
                "end_time": (start + timedelta(hours=1)).isoformat(),
            },
        )
        created.raise_for_status()
        reservation_id = created.json()["id"]

        resp = await admin_client.patch(
            f"/reservations/{reservation_id}", json={"device_ids": [dut_a["id"]]}
        )
        assert resp.status_code == 400, resp.text
        assert resp.json()["detail"] == {
            "error": "topology_device_not_member",
            "device_ids": [dut_b["id"]],
        }
        row = (await admin_client.get(f"/reservations/{reservation_id}")).json()
        assert sorted(row["device_ids"]) == sorted([dut_a["id"], dut_b["id"]])
    finally:
        if reservation_id is not None:
            await cancel_reservation_checked(admin_client, reservation_id)
        if topology_id is not None:
            await delete_topology_checked(admin_client, topology_id)


async def test_a_device_added_again_joined_after_the_version_that_draws_it(
    admin_client, fresh_devices
):
    """RES-VIEW-11 and TOPO-UIFORK-17 (issue #2320), across the two services: live edit
    compares the time a device joined, stored by reservations, with the time a fork
    version was saved, stored by cabling. A device booked before the fork joined before
    its version. One removed and added again, with no wire to release, joined after it,
    although that version, still the last one, draws the device and the draft does not."""
    dut_a, dut_b = (d["id"] for d in await fresh_devices(2))
    topology_id = reservation_id = None

    def when(value: str) -> datetime:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))

    async def read() -> tuple[dict, dict]:
        reservation = await admin_client.get(f"/reservations/{reservation_id}")
        fork = await admin_client.get(f"/reservations/{reservation_id}/fork")
        assert (reservation.status_code, fork.status_code) == (200, 200), fork.text
        joined = {d: when(at) for d, at in reservation.json()["device_added_at"].items()}
        return joined, fork.json()

    def drawn(canvas: dict) -> set[str]:
        return {n["data"]["device"]["id"] for n in canvas["nodes"]}

    try:
        topology_id = await _create_topology(admin_client, _canvas([dut_a, dut_b], []))
        reservation_id = (await _reserve(admin_client, [dut_a, dut_b], topology_id))["id"]
        assert await _poll_active(admin_client, reservation_id), "reservation never activated"
        joined, fork = await read()
        saved = fork["versions"][0]
        assert set(joined) == {dut_a, dut_b}
        assert max(joined.values()) <= when(saved["created_at"])

        for device_ids in ([dut_a], [dut_a, dut_b]):
            resp = await admin_client.patch(
                f"/reservations/{reservation_id}", json={"device_ids": device_ids}
            )
            assert resp.status_code == 200, resp.text

        again, fork = await read()
        assert [v["id"] for v in fork["versions"]] == [saved["id"]]
        version = await admin_client.get(
            f"/reservations/{reservation_id}/fork/versions/{saved['id']}"
        )
        assert drawn(version.json()["canvas_data"]) == {dut_a, dut_b}
        assert drawn(fork["canvas_data"]) == {dut_a}
        assert again[dut_a] == joined[dut_a]
        assert again[dut_b] > when(saved["created_at"])
    finally:
        if reservation_id is not None:
            await cancel_reservation_checked(admin_client, reservation_id)
        if topology_id is not None:
            await delete_topology_checked(admin_client, topology_id)


def _sql(statement: str) -> str:
    done = _psql(statement, tuples_only=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


@contextlib.contextmanager
def _a_version_without_the_device_is_refused(fork_id: str, device_id: str):
    """While this holds, cabling's database refuses any version of this ONE fork whose
    canvas does not draw the device: a prune of the device fails and stays owed, and a
    Commit that draws it is saved. Yields a call that ends it early."""
    name = f"int_refuse_prune_{uuid.uuid4().hex[:12]}"
    fork, device = uuid.UUID(fork_id), uuid.UUID(device_id)

    def end() -> None:
        _sql(
            f"DROP TRIGGER IF EXISTS {name} ON cabling.fork_versions;"
            f" DROP FUNCTION IF EXISTS cabling.{name}()"
        )

    _sql(
        f"CREATE FUNCTION cabling.{name}() RETURNS trigger LANGUAGE plpgsql AS"
        " $$ BEGIN RAISE EXCEPTION 'refused by an integration test'; END $$;"
        f" CREATE TRIGGER {name} BEFORE INSERT ON cabling.fork_versions FOR EACH ROW"
        f" WHEN (NEW.fork_id = '{fork}' AND NEW.canvas_data::text NOT LIKE '%{device}%')"
        f" EXECUTE FUNCTION cabling.{name}()"
    )
    try:
        yield end
    finally:
        end()


@pytest.mark.timeout(150)
async def test_a_device_added_again_keeps_its_line_and_its_place_when_its_prune_failed(
    admin_client, wired_line
):
    """RES-FORK-27 (issue #2379), the issue's steps. B and C are taken off while cabling
    cannot carry out the prune, and B is added again. B's line is never released, B stays
    on the stored draft, no version is saved without it, and it stays on the reservation,
    through a Commit, a later draft, and the sweep's retry of what is still owed for C."""
    reservation_id, a, b, c = wired_line

    async def fork() -> dict:
        resp = await admin_client.get(f"/reservations/{reservation_id}/fork")
        assert resp.status_code == 200, resp.text
        return resp.json()

    def owed() -> str:
        return _sql(
            "SELECT coalesce(pending_fork_prune_device_ids::text, 'nothing')"
            f" FROM reservations.reservations WHERE id = '{uuid.UUID(reservation_id)}'"
        )

    async def set_devices(device_ids: list[str]) -> None:
        resp = await admin_client.patch(
            f"/reservations/{reservation_id}", json={"device_ids": device_ids}
        )
        assert resp.status_code == 200, resp.text

    before = await fork()
    with _a_version_without_the_device_is_refused(before["id"], b) as prunes_work_again:
        await set_devices([a])
        assert b in owed() and c in owed(), "the prune did not fail, so nothing is proved"

        await set_devices([a, b])
        assert b not in owed(), "a booked device is still marked for a prune"

        # The tab still draws B: its Commit changes no wire of the line, then it stores
        # a moved device.
        committed = _canvas([a, b], [(a, b)])
        saved = await _save(admin_client, reservation_id, committed)
        assert (saved["released"], saved["built"], saved["unchanged_count"]) == ([], [], 2)
        moved = _canvas([a, b], [(a, b)])
        moved["nodes"][0]["position"] = {"x": 40, "y": 60}
        put = await admin_client.put(
            f"/reservations/{reservation_id}/fork/canvas", json={"canvas_data": moved}
        )
        assert put.status_code == 200, put.text

        prunes_work_again()
        deadline = asyncio.get_event_loop().time() + 90
        while owed() != "nothing":
            assert asyncio.get_event_loop().time() < deadline, "the sweep never settled the prune"
            await asyncio.sleep(1)

    after = await fork()
    assert {n["data"]["device"]["id"] for n in after["canvas_data"]["nodes"]} == {a, b}
    assert after["canvas_data"]["edges"] == moved["edges"]
    assert after["versions"][0]["version_number"] == saved["version_number"]
    assert len(after["connections"]) == len(before["connections"]) == 2
    held = (await admin_client.get(f"/reservations/{reservation_id}")).json()["device_ids"]
    assert sorted(held) == sorted([a, b])
    # Execution's record agrees: the line is ACTIVE and the switch was asked for it once.
    assert await _live_pairs(admin_client, reservation_id) == [("p1", "p2")]
    assert _pairs(await _runs(admin_client, reservation_id, "connect_ports")) == [("p1", "p2")]
    assert await _runs(admin_client, reservation_id, "disconnect_ports") == []
