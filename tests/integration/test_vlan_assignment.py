"""Integration tests for fabric-aware VLAN assignment via a mock L2 switch driver.

As of ADR 0009 phase 7 all wiring, initial provisioning included, is fork-driven: a
reservation books a WIRED parent topology, activation stages a reservation.wiring_changed
for the fork's initial version, and the execution consumer's layered reconcile derives L2
membership from the fork's recorded hops and drives add_to_vlan on the switch. No fork
save is needed; activation provisions the initial wiring directly. These tests upload the
checked-in mock L2 driver (drivers/mock_l2), wire a DUT to a Layer 2 Switch device on
both the physical connection graph and the topology canvas, reserve the DUT with that
topology, and assert the resulting add_to_vlan / remove_from_vlan operations on the
switch via GET /execution/runs.

The VLAN-definition lifecycle is HERD-owned as of issue #442 (Option B, decided
2026-08-01): the VLAN number stays a per-fabric DATABASE allocation
(find_or_assign_vlan), and the allocation transitions now drive the switch-side
definition too: create_vlan runs when the allocation first gains a built membership
(before the first add_to_vlan per switch in the transit-inclusive scope), and
delete_vlan runs on last-free per defined switch, supersession-guarded. These pins
deliberately FLIPPED from the phase 6/7 membership-only vocabulary when #442 landed.

There is no REST endpoint for VlanAssignment rows, so we assert the observable
downstream effect instead: the driver actually ran the definition and membership ops
with an HERD-assigned vlan_id. The run only exists after find_or_assign_vlan created
the ACTIVE allocation, so a SUCCESS add_to_vlan run carrying the assigned vlan_id is
end-to-end proof the allocation was made; SUCCESS remove_from_vlan and delete_vlan
runs on cancel are proof the membership was released and the definition undefined
(the allocation itself is still freed in-DB by the ledger teardown).

The suite self-seeds the mock L2 driver via a session fixture, so it no longer
depends on the HERD_VLAN_TEST_DRIVER_ID env gate.
"""

import asyncio
import io
import json
import tarfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from ._device_teardown import delete_device_checked, delete_devices_checked
from ._reservation_teardown import cancel_reservation_checked, cancel_reservations_checked
from ._topology_teardown import delete_topology_checked
from .conftest import _psql

pytestmark = pytest.mark.asyncio

_MOCK_L2_DIR = Path(__file__).resolve().parents[2] / "drivers" / "mock_l2"


def _mock_l2_tarball() -> bytes:
    """Package the checked-in drivers/mock_l2 package into a .tar.gz for upload."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name in ("driver.py", "driver_metadata.json"):
            tf.add(_MOCK_L2_DIR / name, arcname=name)
    return buf.getvalue()


@pytest.fixture(scope="session")
async def l2_driver(base_url, admin_token):
    """Upload the mock Layer 2 Switch driver once per session."""
    async with httpx.AsyncClient(
        base_url=base_url,
        verify=False,
        timeout=30.0,
        headers={"Authorization": f"Bearer {admin_token}"},
    ) as client:
        files = {"file": ("mock_l2.tar.gz", _mock_l2_tarball(), "application/gzip")}
        data = {
            "name": f"mock-l2-{uuid.uuid4().hex[:8]}",
            "connection_type": "Layer 2 Switch",
            "description": "integration mock L2 switch driver",
        }
        resp = await client.post("/inventory/drivers", files=files, data=data)
        resp.raise_for_status()
        driver = resp.json()
        assert driver["connection_type"] == "Layer 2 Switch"
        yield driver
        await client.delete(f"/inventory/drivers/{driver['id']}")


@pytest.fixture(scope="session")
async def l2_template(base_url, admin_token, l2_driver):
    """A device template wired to the mock L2 driver.

    non-exclusive, mirroring the real seeded L2 switch templates (shared
    infrastructure, the seedtools package): the canvas now names the switch as
    a real endpoint device so every reservation booking it must include it
    (issue #701 phase 2's membership check), and
    test_vlan_ids_are_unique_within_same_fabric below books the SAME switch
    into two overlapping reservations, which a still-exclusive switch would
    409 as a time conflict.
    """
    async with httpx.AsyncClient(
        base_url=base_url,
        verify=False,
        timeout=30.0,
        headers={"Authorization": f"Bearer {admin_token}"},
    ) as client:
        payload = {
            "name": f"mock-l2-tmpl-{uuid.uuid4().hex[:8]}",
            "template_type": "device",
            "driver_id": l2_driver["id"],
            "exclusive": False,
            "vendor": "IntegrationVendor",
            "model": "MockL2Switch",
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


async def _create_connection(client, dut_id: str, switch_id: str, switch_port: str) -> dict:
    # The cabling connection_type field is irrelevant to L2 membership: the L2 reconcile
    # derives membership from the fork's recorded hops (option C), keying on the far-end
    # device's driver connection_type ("Layer 2 Switch"), not on this field.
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


def _canvas_edge(a_id: str, b_id: str) -> dict:
    """A committed one-edge canvas wiring device a to device b (React Flow shape)."""
    return {
        "nodes": [
            {"id": "nA", "data": {"device": {"id": a_id}}},
            {"id": "nB", "data": {"device": {"id": b_id}}},
        ],
        "edges": [
            {
                "id": "e1",
                "source": "nA",
                "target": "nB",
                "data": {"layer": "L1", "isProposal": False},
            }
        ],
    }


async def _create_topology(client, canvas: dict) -> str:
    resp = await client.post(
        "/cabling/topologies", json={"name": f"int-vlan-{uuid.uuid4().hex[:8]}"}
    )
    resp.raise_for_status()
    topology_id = resp.json()["id"]
    put = await client.put(f"/cabling/topologies/{topology_id}", json={"canvas_data": canvas})
    put.raise_for_status()
    return topology_id


async def _create_reservation(
    client, device_ids: list[str], topology_id: str, *, start_offset_s: float = 0.0
) -> dict:
    """Book now (activates in the request) or, with start_offset_s, a PENDING
    row the expiration sweep activates once its start time passes."""
    now = datetime.now(timezone.utc) + timedelta(seconds=start_offset_s)
    resp = await client.post(
        "/reservations/",
        json={
            "device_ids": device_ids,
            "topology_id": topology_id,
            "purpose": "vlan assignment integration test",
            "start_time": now.isoformat(),
            "end_time": (now + timedelta(hours=1)).isoformat(),
        },
    )
    resp.raise_for_status()
    return resp.json()


async def _poll_active(client, reservation_id: str, *, timeout: float = 20.0) -> bool:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        resp = await client.get(f"/reservations/{reservation_id}")
        if resp.status_code == 200 and resp.json().get("status") == "ACTIVE":
            return True
        await asyncio.sleep(0.5)
    return False


def _vlan_of(run: dict) -> int:
    """Read the HERD-assigned vlan_id from a VLAN membership or definition run.

    create_execution_run nests the driver method kwargs under
    input_params["method_kwargs"] for queryability (execution_service.py:44-47).
    """
    return run["input_params"]["method_kwargs"]["vlan_id"]


async def _poll_success_runs(
    client, reservation_id: str, action: str, *, timeout: float = 30.0, interval: float = 0.5
) -> list[dict]:
    """Poll GET /execution/runs until a SUCCESS run with `action` appears.

    Returns the list of matching SUCCESS runs (empty on timeout). Provisioning is
    asynchronous (NATS event -> consumer -> driver subprocess), so the test waits
    rather than asserting immediately after the reservation POST returns.
    """
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        resp = await client.get(
            "/execution/runs",
            params={"reservation_id": reservation_id, "status": "SUCCESS", "limit": 200},
        )
        if resp.status_code == 200:
            matched = [r for r in resp.json().get("items", []) if r["action"] == action]
            if matched:
                return matched
        await asyncio.sleep(interval)
    return []


async def test_vlan_assigned_on_reservation_create_with_l2_switch(
    admin_client, l2_template, fresh_device
):
    """Reserving a DUT wired to an L2 switch in the topology drives create_vlan then
    add_to_vlan on the switch with an HERD-assigned vlan_id at activation (ADR 0009
    phase 7: the activation-staged wiring_changed reconcile provisions the initial L2
    membership off the fork, no fork save needed; issue #442: the allocation's first
    built membership defines the VLAN on the switch before the membership joins)."""
    suffix = uuid.uuid4().hex[:8]
    switch = await _create_device(admin_client, l2_template["id"], f"mock-l2-sw-{suffix}")
    reservation = None
    connection = None
    topology_id = None
    try:
        connection = await _create_connection(
            admin_client, fresh_device["id"], switch["id"], "eth1"
        )
        topology_id = await _create_topology(
            admin_client, _canvas_edge(fresh_device["id"], switch["id"])
        )
        reservation = await _create_reservation(
            admin_client, [fresh_device["id"], switch["id"]], topology_id
        )
        assert await _poll_active(admin_client, reservation["id"]), "reservation never activated"

        add_runs = await _poll_success_runs(admin_client, reservation["id"], "add_to_vlan")
        assert add_runs, "no SUCCESS add_to_vlan run was recorded for the L2 switch"
        run = add_runs[0]
        assert str(run["device_id"]) == switch["id"]
        vlan_id = _vlan_of(run)
        assert 2 <= vlan_id <= 4094, f"vlan_id {vlan_id} out of the valid 2..4094 range"
        # The port joined is the fork hop's switch-side port.
        assert run["input_params"]["method_kwargs"]["port"] == "eth1"
        # Define on allocation (issue #442): the first built membership drove a SUCCESS
        # create_vlan on the switch, naming the same allocated VLAN number.
        create_runs = await _poll_success_runs(admin_client, reservation["id"], "create_vlan")
        assert create_runs, (
            "no SUCCESS create_vlan run was recorded: issue #442 defines the VLAN on "
            "the allocation's first built membership"
        )
        assert str(create_runs[0]["device_id"]) == switch["id"]
        assert _vlan_of(create_runs[0]) == vlan_id, "definition and membership share the VLAN id"
    finally:
        if reservation:
            await cancel_reservation_checked(admin_client, reservation["id"])
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
        if connection:
            await admin_client.delete(f"/cabling/connections/{connection['id']}")
        await delete_device_checked(admin_client, switch["id"])


async def test_vlan_released_on_reservation_cancel(admin_client, l2_template, fresh_device):
    """Cancelling an L2 reservation drives remove_from_vlan then delete_vlan on the
    switch (proof the membership was released and the definition undefined).

    The terminal teardown is ledger-driven (ADR 0009 phase 6): it removes the stored
    l2_port_assignments membership via remove_from_vlan and frees the vlan_assignments
    allocation in the database. As of issue #442 the last-free also undefines the VLAN:
    a SUCCESS delete_vlan run on the switch is the observable definition cleanup."""
    suffix = uuid.uuid4().hex[:8]
    switch = await _create_device(admin_client, l2_template["id"], f"mock-l2-sw-{suffix}")
    connection = None
    topology_id = None
    reservation = None
    try:
        connection = await _create_connection(
            admin_client, fresh_device["id"], switch["id"], "eth1"
        )
        topology_id = await _create_topology(
            admin_client, _canvas_edge(fresh_device["id"], switch["id"])
        )
        reservation = await _create_reservation(
            admin_client, [fresh_device["id"], switch["id"]], topology_id
        )
        assert await _poll_active(admin_client, reservation["id"]), "reservation never activated"

        # Provision first (activation-staged reconcile), so there is something to release.
        assert await _poll_success_runs(admin_client, reservation["id"], "add_to_vlan"), (
            "reservation never provisioned the L2 membership, cannot test release"
        )

        resp = await admin_client.delete(f"/reservations/{reservation['id']}")
        assert resp.status_code == 204, resp.text

        remove_runs = await _poll_success_runs(admin_client, reservation["id"], "remove_from_vlan")
        assert remove_runs, "no SUCCESS remove_from_vlan run was recorded after cancel"
        assert str(remove_runs[0]["device_id"]) == switch["id"]
        # Undefine on last-free (issue #442): the freed allocation drives delete_vlan on
        # the switch it was defined on, with the same VLAN number.
        delete_runs = await _poll_success_runs(admin_client, reservation["id"], "delete_vlan")
        assert delete_runs, (
            "no SUCCESS delete_vlan run was recorded after cancel: issue #442 undefines "
            "the VLAN on last-free"
        )
        assert str(delete_runs[0]["device_id"]) == switch["id"]
        assert _vlan_of(delete_runs[0]) == _vlan_of(remove_runs[0])
    finally:
        if reservation:
            await cancel_reservation_checked(admin_client, reservation["id"])
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
        if connection:
            await admin_client.delete(f"/cabling/connections/{connection['id']}")
        await delete_device_checked(admin_client, switch["id"])


@pytest.mark.timeout(90)
async def test_vlan_ids_are_unique_within_same_fabric(admin_client, l2_template, fresh_devices):
    """Two overlapping reservations whose DUTs share one L2 switch (one fabric)
    receive different VLAN ids (the per-fabric uniqueness invariant).

    The collision is FORCED (issue #1147): each reservation's preferred number is
    derived from its server-chosen id (vlan_service._derive_vlan_id), so two
    random ids collide about once in 4093 runs and a plain "the two differ" check
    passes with the uniqueness rule removed. So B is booked PENDING, its id is
    known, A's stored ACTIVE allocation is moved onto B's preferred number, and
    only then is B activated. B must be given another number. Unit pin:
    test_vlan_service.py test_assign_vlan_forced_conflict.

    B is booked beyond RESERVATION_START_GRACE_SECONDS (300 by default), because a
    start inside the grace is treated as "start now" and activates in the create
    request. Its start_time is then moved to now in Postgres so the expiration
    sweep (EXPIRATION_INTERVAL_SECONDS=5 on this stack) claims it on its next
    tick, the same activation path a scheduled booking takes.
    """
    suffix = uuid.uuid4().hex[:8]
    switch = await _create_device(admin_client, l2_template["id"], f"mock-l2-sw-{suffix}")
    dut_a, dut_b = await fresh_devices(2)
    reservations = []
    connections = []
    topology_ids = []
    try:
        connections.append(
            await _create_connection(admin_client, dut_a["id"], switch["id"], "eth1")
        )
        connections.append(
            await _create_connection(admin_client, dut_b["id"], switch["id"], "eth2")
        )

        # Each reservation books its own wired topology (its DUT to the shared switch),
        # so activation stages each one's initial L2 membership reconcile independently.
        topo_a = await _create_topology(admin_client, _canvas_edge(dut_a["id"], switch["id"]))
        topology_ids.append(topo_a)
        topo_b = await _create_topology(admin_client, _canvas_edge(dut_b["id"], switch["id"]))
        topology_ids.append(topo_b)

        res_a = await _create_reservation(admin_client, [dut_a["id"], switch["id"]], topo_a)
        reservations.append(res_a)
        assert await _poll_active(admin_client, res_a["id"]), "reservation A never activated"
        runs_a = await _poll_success_runs(admin_client, res_a["id"], "add_to_vlan")
        assert runs_a, "reservation A never joined its VLAN on the shared switch"

        res_b = await _create_reservation(
            admin_client, [dut_b["id"], switch["id"]], topo_b, start_offset_s=900.0
        )
        reservations.append(res_b)
        assert res_b["status"] == "PENDING", res_b
        preferred_b = (uuid.UUID(res_b["id"]).int % 4093) + 2
        moved = _psql(
            f"UPDATE execution.vlan_assignments SET vlan_id = {preferred_b} "
            f"WHERE reservation_id = '{res_a['id']}' AND status = 'ACTIVE'"
        )
        assert moved.returncode == 0 and "UPDATE 1" in moved.stdout, (
            moved.stdout,
            moved.stderr,
        )
        # Make B due now; the sweep's claim (_due_pending_stmt) activates it.
        due = _psql(
            "UPDATE reservations.reservations SET start_time = now() "
            f"WHERE id = '{res_b['id']}' AND status = 'PENDING'"
        )
        assert due.returncode == 0 and "UPDATE 1" in due.stdout, (due.stdout, due.stderr)

        assert await _poll_active(admin_client, res_b["id"], timeout=15.0), (
            "reservation B never activated"
        )
        runs_b = await _poll_success_runs(admin_client, res_b["id"], "add_to_vlan")
        assert runs_b, "reservation B never joined a VLAN on the shared switch"

        vlan_b = _vlan_of(runs_b[0])
        assert 2 <= vlan_b <= 4094
        assert vlan_b != preferred_b, (
            f"reservation B took its preferred vlan_id {preferred_b}, which A holds "
            "in the same fabric"
        )
    finally:
        await cancel_reservations_checked(admin_client, [res["id"] for res in reservations])
        for tid in topology_ids:
            await delete_topology_checked(admin_client, tid)
        for conn in connections:
            await admin_client.delete(f"/cabling/connections/{conn['id']}")
        await delete_device_checked(admin_client, switch["id"])


async def _create_trunk(client, switch_a_id: str, switch_b_id: str, port: str) -> dict:
    """An admin cable between two L2 switches: joins their cabling components."""
    resp = await client.post(
        "/cabling/connections",
        json={
            "device_a_id": switch_a_id,
            "port_a": port,
            "device_b_id": switch_b_id,
            "port_b": port,
            "connection_type": "L1",
        },
    )
    resp.raise_for_status()
    return resp.json()


def _stored_fabric_id(reservation_id: str) -> str:
    """The fabric id stored on the reservation's one ACTIVE VLAN allocation.

    There is no REST endpoint for vlan_assignments rows, so this reads Postgres
    through the conftest `_psql` helper, as the forced collisions here do.
    """
    uuid.UUID(reservation_id)  # only ever interpolate a well-formed uuid
    result = _psql(
        "SELECT fabric_id FROM execution.vlan_assignments "
        f"WHERE reservation_id = '{reservation_id}' AND status = 'ACTIVE'",
        tuples_only=True,
    )
    assert result.returncode == 0, result.stderr
    rows = result.stdout.split()
    assert len(rows) == 1, f"expected one ACTIVE allocation for {reservation_id}: {rows}"
    return rows[0]


@pytest.mark.timeout(90)
async def test_vlan_ids_stay_distinct_across_a_cable_change_between_joins(
    admin_client, l2_template, fresh_devices
):
    """Issue #1003: the uniqueness scope is reachability on the CURRENT cabling graph.

    Reservation A joins switch S1 while S1 and S2 are separate components. An admin
    then cables S1 to S2, which re-keys the component (cabling's fabric id is a hash of
    the member set). Reservation B then joins S2. B's switch can now reach S1, where
    A's VLAN is defined, so B must get a different number even though A's allocation
    was stored under the old fabric id.

    The collision is FORCED (issue #1158), the arrangement
    test_vlan_ids_are_unique_within_same_fabric uses: each reservation's preferred
    number is derived from its server-chosen id, so two random ids collide about
    once in 4093 runs and "the two differ" passes on the pre-fix code. So B is
    booked PENDING (beyond RESERVATION_START_GRACE_SECONDS), its id and so its
    preferred number are known, A's stored ACTIVE allocation is moved onto that
    number, the cable is added, and only then is B made due for the sweep. A rule
    that compares STORED fabric ids finds nothing in B's component, hands B its
    preferred number, and fails the last assertion; the two stored ids are read
    back to show they really differ, so the same-fabric rule the sibling pins
    cannot be what kept B off the number. Unit pins for the same sequence:
    test_vlan_service.py (test_cable_change_between_joins_keeps_numbers_distinct)
    and test_nats_consumer_l2_reconcile.py
    (test_cable_change_between_two_reservations_joins_keeps_numbers_distinct).
    """
    suffix = uuid.uuid4().hex[:8]
    s1 = await _create_device(admin_client, l2_template["id"], f"mock-l2-s1-{suffix}")
    s2 = await _create_device(admin_client, l2_template["id"], f"mock-l2-s2-{suffix}")
    dut_a, dut_b = await fresh_devices(2)
    reservations = []
    connections = []
    topology_ids = []
    try:
        connections.append(await _create_connection(admin_client, dut_a["id"], s1["id"], "eth1"))
        connections.append(await _create_connection(admin_client, dut_b["id"], s2["id"], "eth1"))

        topo_a = await _create_topology(admin_client, _canvas_edge(dut_a["id"], s1["id"]))
        topology_ids.append(topo_a)
        res_a = await _create_reservation(admin_client, [dut_a["id"], s1["id"]], topo_a)
        reservations.append(res_a)
        assert await _poll_active(admin_client, res_a["id"]), "reservation A never activated"
        runs_a = await _poll_success_runs(admin_client, res_a["id"], "add_to_vlan")
        assert runs_a, "reservation A never joined its VLAN on S1"
        assert str(runs_a[0]["device_id"]) == s1["id"]
        fabric_a = _stored_fabric_id(res_a["id"])

        # B is booked PENDING while S1 and S2 are still separate, so its id (and its
        # preferred number) is known before it joins anything.
        topo_b = await _create_topology(admin_client, _canvas_edge(dut_b["id"], s2["id"]))
        topology_ids.append(topo_b)
        res_b = await _create_reservation(
            admin_client, [dut_b["id"], s2["id"]], topo_b, start_offset_s=900.0
        )
        reservations.append(res_b)
        assert res_b["status"] == "PENDING", res_b
        preferred_b = (uuid.UUID(res_b["id"]).int % 4093) + 2
        moved = _psql(
            f"UPDATE execution.vlan_assignments SET vlan_id = {preferred_b} "
            f"WHERE reservation_id = '{res_a['id']}' AND status = 'ACTIVE'"
        )
        assert moved.returncode == 0 and "UPDATE 1" in moved.stdout, (
            moved.stdout,
            moved.stderr,
        )

        # The admin cable change between the two joins: S1 and S2 become one component.
        connections.append(await _create_trunk(admin_client, s1["id"], s2["id"], "eth9"))

        # Make B due now; the sweep's claim (_due_pending_stmt) activates it.
        due = _psql(
            "UPDATE reservations.reservations SET start_time = now() "
            f"WHERE id = '{res_b['id']}' AND status = 'PENDING'"
        )
        assert due.returncode == 0 and "UPDATE 1" in due.stdout, (due.stdout, due.stderr)

        assert await _poll_active(admin_client, res_b["id"], timeout=15.0), (
            "reservation B never activated"
        )
        runs_b = await _poll_success_runs(admin_client, res_b["id"], "add_to_vlan")
        assert runs_b, "reservation B never joined its VLAN on S2"
        assert str(runs_b[0]["device_id"]) == s2["id"]

        # The arrangement held: A's allocation still sits under the fabric id it was
        # stored with before the cable, and B's was stored under another one, so only
        # reachability on the current graph could connect the two.
        assert _stored_fabric_id(res_a["id"]) == fabric_a
        assert _stored_fabric_id(res_b["id"]) != fabric_a, (
            "the cable change did not re-key the component; the stored-id rule and the "
            "reachability rule cannot be told apart here"
        )

        vlan_b = _vlan_of(runs_b[0])
        assert 2 <= vlan_b <= 4094
        assert vlan_b != preferred_b, (
            f"reservation B took its preferred vlan_id {preferred_b}, which A holds on S1, "
            "reachable from S2 since the cable change"
        )
    finally:
        await cancel_reservations_checked(admin_client, [res["id"] for res in reservations])
        for tid in topology_ids:
            await delete_topology_checked(admin_client, tid)
        for conn in connections:
            await admin_client.delete(f"/cabling/connections/{conn['id']}")
        await delete_devices_checked(admin_client, [s1["id"], s2["id"]])


@pytest.mark.timeout(120)
async def test_a_joined_port_whose_cable_is_removed_keeps_its_number_counted(
    admin_client, l2_template, fresh_devices
):
    """A port that is joined keeps its VLAN number counted on its own switch, whatever its
    allocation's list of switches says (WIRE-VLAN-2).

    One reservation joins a port on S1 and one on S2, a cable between them, so one allocation.
    The cable is removed, and the allocation is written to list S2 alone, as the unit tests
    stage it (`services/execution/tests/_joined_number_stage.py`). The number is FORCED, the
    arrangement test_vlan_ids_are_unique_within_same_fabric uses: the allocation is moved onto
    the preferred number of a booking that is still PENDING. When that booking activates and
    joins its own port of S1, the number it is assigned is another one, and the first port is
    still joined.
    """
    suffix = uuid.uuid4().hex[:8]
    s1 = await _create_device(admin_client, l2_template["id"], f"mock-l2-s1-{suffix}")
    s2 = await _create_device(admin_client, l2_template["id"], f"mock-l2-s2-{suffix}")
    dut_1, dut_2, dut_3 = await fresh_devices(3)
    reservations = []
    connections = []
    topology_ids = []
    try:
        for dut, switch, port in ((dut_1, s1, "eth1"), (dut_2, s2, "eth1"), (dut_3, s1, "eth2")):
            connections.append(
                await _create_connection(admin_client, dut["id"], switch["id"], port)
            )
        between = await _create_trunk(admin_client, s1["id"], s2["id"], "eth9")
        connections.append(between)

        both = _canvas_edge(dut_1["id"], s1["id"])
        both["nodes"] += [
            {"id": "nC", "data": {"device": {"id": dut_2["id"]}}},
            {"id": "nD", "data": {"device": {"id": s2["id"]}}},
        ]
        both["edges"].append({**both["edges"][0], "id": "e2", "source": "nC", "target": "nD"})
        topology_ids.append(await _create_topology(admin_client, both))
        joined = await _create_reservation(
            admin_client,
            [dut_1["id"], dut_2["id"], s1["id"], s2["id"]],
            topology_ids[-1],
        )
        reservations.append(joined)
        assert await _poll_active(admin_client, joined["id"]), "reservation never activated"
        for switch in (s1, s2):
            assert await _poll_device_success_runs(
                admin_client, joined["id"], switch["id"], "add_to_vlan"
            ), f"no port was joined on {switch['name']}"
        _stored_fabric_id(joined["id"])  # one ACTIVE allocation, or it fails

        topology_ids.append(
            await _create_topology(admin_client, _canvas_edge(dut_3["id"], s1["id"]))
        )
        later = await _create_reservation(
            admin_client, [dut_3["id"], s1["id"]], topology_ids[-1], start_offset_s=900.0
        )
        reservations.append(later)
        assert later["status"] == "PENDING", later
        number = (uuid.UUID(later["id"]).int % 4093) + 2
        listed = f"""'["{s2["id"]}"]'"""
        written = _psql(
            f"UPDATE execution.vlan_assignments SET vlan_id = {number}, "
            f"switch_device_ids = {listed}, defined_switch_ids = {listed}, "
            f"created_switch_ids = {listed} "
            f"WHERE reservation_id = '{joined['id']}' AND status = 'ACTIVE'"
        )
        assert written.returncode == 0 and "UPDATE 1" in written.stdout, (
            written.stdout,
            written.stderr,
        )
        removed = await admin_client.delete(f"/cabling/connections/{between['id']}")
        assert removed.status_code in (200, 204), removed.text
        connections.remove(between)

        due = _psql(
            "UPDATE reservations.reservations SET start_time = now() "
            f"WHERE id = '{later['id']}' AND status = 'PENDING'"
        )
        assert due.returncode == 0 and "UPDATE 1" in due.stdout, (due.stdout, due.stderr)
        assert await _poll_active(admin_client, later["id"], timeout=15.0), (
            "the later reservation never activated"
        )
        runs = await _poll_success_runs(admin_client, later["id"], "add_to_vlan")
        assert runs, "the later reservation never joined its port"
        assert str(runs[0]["device_id"]) == s1["id"]
        assert _vlan_of(runs[0]) != number, f"{number} was not counted as in use on its switch"

        rows = _psql(
            "SELECT status FROM execution.l2_port_assignments "
            f"WHERE reservation_id = '{joined['id']}' AND switch_device_id = '{s1['id']}'",
            tuples_only=True,
        )
        assert rows.returncode == 0 and rows.stdout.split() == ["ACTIVE"], (
            rows.stdout,
            rows.stderr,
        )
    finally:
        await cancel_reservations_checked(admin_client, [res["id"] for res in reservations])
        for tid in topology_ids:
            await delete_topology_checked(admin_client, tid)
        for conn in connections:
            await admin_client.delete(f"/cabling/connections/{conn['id']}")
        await delete_devices_checked(admin_client, [s1["id"], s2["id"]])


# --- a VLAN that was on the switch before HERD defined it stays (issue #1769) ---


@pytest.fixture(scope="session")
async def l2_present_template(base_url, admin_token, l2_driver):
    """A non-exclusive template on the mock L2 driver that declares the
    mock_present_vlans knob, so a switch can be told every VLAN is already on it:
    its create_vlan then answers created false."""
    async with httpx.AsyncClient(
        base_url=base_url,
        verify=False,
        timeout=30.0,
        headers={"Authorization": f"Bearer {admin_token}"},
    ) as client:
        payload = {
            "name": f"mock-l2-present-tmpl-{uuid.uuid4().hex[:8]}",
            "template_type": "device",
            "driver_id": l2_driver["id"],
            "exclusive": False,
            "vendor": "IntegrationVendor",
            "model": "MockL2Switch",
            "sections": [
                {
                    "name": "General",
                    "fields": [
                        {"key": "model", "label": "Model", "type": "string"},
                        {
                            "key": "mock_present_vlans",
                            "label": "Mock present VLANs",
                            "type": "string",
                        },
                    ],
                }
            ],
        }
        resp = await client.post("/inventory/templates", json=payload)
        resp.raise_for_status()
        template = resp.json()
        yield template
        await client.delete(f"/inventory/templates/{template['id']}")


def _allocation_rows(reservation_id: str) -> list[tuple[str, list, list]]:
    """(status, defined_switch_ids, created_switch_ids) of every VLAN allocation of the
    reservation, read through the conftest `_psql` helper (no REST endpoint)."""
    uuid.UUID(reservation_id)  # only ever interpolate a well-formed uuid
    result = _psql(
        "SELECT status, defined_switch_ids::text, created_switch_ids::text "
        f"FROM execution.vlan_assignments WHERE reservation_id = '{reservation_id}'",
        tuples_only=True,
    )
    assert result.returncode == 0, result.stderr
    rows = []
    for line in result.stdout.splitlines():
        if line.strip():
            status, defined, created = line.split("|")
            rows.append((status, json.loads(defined), json.loads(created)))
    return rows


async def _poll_device_success_runs(
    client, reservation_id: str, device_id: str, action: str, *, timeout: float = 30.0
) -> list[dict]:
    """Poll GET /execution/runs, filtered by reservation and device, until a SUCCESS run
    with `action` appears; the matching runs, or an empty list on timeout."""
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        resp = await client.get(
            "/execution/runs",
            params={
                "reservation_id": reservation_id,
                "device_id": device_id,
                "status": "SUCCESS",
                "limit": 200,
            },
        )
        if resp.status_code == 200:
            matched = [r for r in resp.json().get("items", []) if r["action"] == action]
            if matched:
                return matched
        await asyncio.sleep(0.5)
    return []


async def _poll_allocation_trimmed(reservation_id: str, *, timeout: float = 30.0) -> list:
    """Poll until the reservation's allocations are RELEASED with created_switch_ids
    empty. The release pass trims a deleted switch from both lists only after its
    whole loop of deletes (WIRE-VLAN-11), so a trimmed row means every delete_vlan of
    that pass has been driven."""
    deadline = asyncio.get_event_loop().time() + timeout
    rows: list = []
    while asyncio.get_event_loop().time() < deadline:
        rows = _allocation_rows(reservation_id)
        if rows and all(status == "RELEASED" and created == [] for status, _d, created in rows):
            return rows
        await asyncio.sleep(0.5)
    raise AssertionError(f"the allocation was never released and trimmed: {rows}")


@pytest.mark.timeout(120)
async def test_a_cancel_deletes_the_vlan_only_on_the_switch_herd_created_it_on(
    admin_client, l2_template, l2_present_template, fresh_devices
):
    """A two-switch chain, DUT A to switch P, trunk P to C, switch C to DUT B, booked as
    one reservation, so one allocation is defined on both switches. P answers every
    create_vlan with created false (the VLAN was already there, the mock knob), C with
    created true. The record is written at define time: both defined, only C created.
    On cancel HERD removes both of its memberships, deletes the VLAN on C, and never
    asks P to delete it (issue #1769, WIRE-VLAN-11). The check is positive: it waits for
    C's SUCCESS delete_vlan and then for the pass's trim, which follows every delete of
    the pass, before it asserts that P got none."""
    suffix = uuid.uuid4().hex[:8]
    dut_a, dut_b = await fresh_devices(2)
    resp = await admin_client.post(
        "/inventory/devices",
        json={
            "name": f"mock-l2-present-sw-{suffix}",
            "template_id": l2_present_template["id"],
            "topology_type": "PHYSICAL",
            "status": "AVAILABLE",
            "field_data": {"model": "test", "mock_present_vlans": "*"},
        },
    )
    resp.raise_for_status()
    present = resp.json()
    created = await _create_device(admin_client, l2_template["id"], f"mock-l2-created-sw-{suffix}")
    connections = []
    topology_id = None
    reservation = None
    try:
        connections.append(
            await _create_connection(admin_client, dut_a["id"], present["id"], "eth1")
        )
        connections.append(await _create_trunk(admin_client, present["id"], created["id"], "eth9"))
        connections.append(
            await _create_connection(admin_client, dut_b["id"], created["id"], "eth1")
        )
        topology_id = await _create_topology(admin_client, _canvas_edge(dut_a["id"], dut_b["id"]))
        reservation = await _create_reservation(
            admin_client, [dut_a["id"], dut_b["id"], present["id"], created["id"]], topology_id
        )
        rid = reservation["id"]
        assert await _poll_active(admin_client, rid), "reservation never activated"
        for switch in (present, created):
            assert await _poll_device_success_runs(
                admin_client, rid, switch["id"], "add_to_vlan"
            ), f"switch {switch['id']} never joined the VLAN, cannot test release"
        # The record is written at define time: one allocation, defined on both
        # switches, created on C only.
        assert _allocation_rows(rid) == [
            ("ACTIVE", sorted([present["id"], created["id"]]), [created["id"]])
        ]

        resp = await admin_client.delete(f"/reservations/{rid}")
        assert resp.status_code == 204, resp.text

        for switch in (present, created):
            assert await _poll_device_success_runs(
                admin_client, rid, switch["id"], "remove_from_vlan"
            ), f"HERD's membership on switch {switch['id']} was never removed"
        deleted = await _poll_device_success_runs(admin_client, rid, created["id"], "delete_vlan")
        assert deleted, "no SUCCESS delete_vlan on the switch HERD created the VLAN on"
        rows = await _poll_allocation_trimmed(rid)
        assert rows == [("RELEASED", [present["id"]], [])], "P stays listed as defined"
        assert _vlan_of(deleted[0]) == _vlan_of(
            (await _poll_device_success_runs(admin_client, rid, present["id"], "create_vlan"))[0]
        ), "one allocation: both switches carry the same VLAN number"

        runs = await admin_client.get(
            "/execution/runs",
            params={"reservation_id": rid, "device_id": present["id"], "limit": 200},
        )
        assert runs.status_code == 200, runs.text
        assert [r for r in runs.json().get("items", []) if r["action"] == "delete_vlan"] == [], (
            "the switch where the VLAN was already there was asked to delete it"
        )
    finally:
        if reservation:
            await cancel_reservation_checked(admin_client, reservation["id"])
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
        for conn in connections:
            await admin_client.delete(f"/cabling/connections/{conn['id']}")
        await delete_devices_checked(admin_client, [present["id"], created["id"]])
