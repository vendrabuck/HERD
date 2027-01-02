"""Integration coverage for the L2 layered membership reconcile (ADR 0009 phase 4, #416).

End-to-end over a running HERD stack with the checked-in mock L2 driver. L2 membership
is now derived from the fork's recorded hops (option C) and reconciled on
reservation.wiring_changed, split from the per-fabric VLAN-number allocation:

- Provision then release: activate two DUTs cabled through an L2 switch against an empty
  fork, save a canvas that wires them (each DUT's switch-side port joins the VLAN, an
  add_to_vlan per port), then save an emptied canvas (both ports leave, a remove_from_vlan
  per port). Asserted through GET /execution/runs, the observable proxy for the
  l2_port_assignments flip (the L2 wiring-status surface is ADR 0009 phase 8).
- Move a port (ADR 0007 open risk 5, the case this phase closes): re-wire a DUT to a
  different switch port and assert the old port leaves and the new joins on the SAME VLAN
  (the fabric keeps its allocation across a port move). The same-VLAN invariant is also
  pinned at the unit level (test_nats_consumer_l2_reconcile.test_reconcile_move_a_port_*).
- Result gating and manual retry (issue #393 / #369 for L2): a fork-save join forced to
  fail via HERD_mock_fail_actions=add_to_vlan lands a FAILED membership row, surfaced as a
  layer "l2" outcome through POST /reservations/{id}/wiring/retry; clearing the knob and
  retrying converges it ACTIVE ("reconnected").
- Release-direction retry: a fork-save leave forced to fail via
  HERD_mock_fail_actions=remove_from_vlan lands a FAILED row intended RELEASED; clearing
  the knob and retrying converges it RELEASED ("released").
- An owed removal keeps its row (issue #2132) and its allocation (WIRE-VLAN-4): a leave
  that failed keeps its row on its allocation, which stays assigned, so a save that
  puts the port back joins on that allocation and records the same row ACTIVE again.
- A number stays assigned while a removal is owed (WIRE-VLAN-4), with two reservations
  in one cabling component: reservation A's failed leave keeps its allocation (no
  delete_vlan of its number) while reservation B joins on a switch cabled to A's, and
  once the knob is cleared the manual retry removes A's port, releases its row, and
  the release then deletes A's VLAN.
- A failed re-add keeps the allocation (WIRE-VLAN-4), with one reservation on two cabled
  switches: the port whose removal is owed is put back while its switch still refuses
  every call, so its row is a pending join on the same allocation; the other switch's
  port then leaves with success, and the allocation stays assigned (no delete_vlan)
  until the switch answers and the port joins on it again.
- A removal stays owed when the join moves (WIRE-LEDGER-3), with one reservation on two
  switches in two cabling components, so it holds two allocations: a port of the younger
  one fails to leave and fails to join again, a cable then joins the components, and the
  save after it resolves the older allocation. The port's row on the younger one owes the
  removal beside the new join's row, and the retry drives that removal once the switch
  answers.
- A refused number stops only its own joins (WIRE-VLAN-3), with one reservation on two
  switches in two cabling components: every number of one component is assigned in the
  database, and one save leaves the other component and joins this one. The save is
  applied, the refused ports are on the status with their reason and no driver call, and
  the retry joins them once the numbers are free.
- Every row of a port (WIRE-L2-2): a second ACTIVE row of a joined port, on another
  allocation of the reservation, is written in the database; one save without the port
  drives a removal from each number and leaves no row of the port ACTIVE.
- A pending join beside an ACTIVE row (WIRE-L2-8): a pending join of a joined port, on
  another allocation, is written in the database; the retry settles it without driving
  its add, removes the port from its number, and that allocation is released.
- A VLAN that was not created on a switch the traffic only crosses (WIRE-VLAN-15), with two
  devices on two switches and a third between them: the one between refuses create_vlan, and the
  wiring status names it while both ports are joined; the retry tick creates the VLAN once the
  switch answers, and the manual retry does too, without a save.
- A pending join whose allocation does not reach its switch any more (WIRE-RETRY-32), with one
  reservation on two cabled switches: the cable is removed while one switch refuses the
  joins, and the retry joins its ports on an allocation of the switch's own component.

Requires a running stack with NATS reachable from the host; without either it skips or
errors at connect time, which is expected. Live-gated at review.
"""

import asyncio
import io
import tarfile
import uuid
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from ._device_teardown import delete_device_checked
from ._nats_helpers import probe_nats
from ._reservation_teardown import cancel_reservation_checked
from ._topology_teardown import delete_topology_checked
from ._wiring_retry import poll_wiring_retry
from .conftest import _psql

pytestmark = pytest.mark.asyncio

_MOCK_L2_DIR = Path(__file__).resolve().parents[2] / "drivers" / "mock_l2"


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


@pytest.fixture(scope="session")
async def l2_driver(base_url, admin_token):
    async with _admin_session_client(base_url, admin_token) as client:
        files = {"file": ("mock_l2.tar.gz", _tarball(_MOCK_L2_DIR), "application/gzip")}
        data = {
            "name": f"mock-l2-recon-{uuid.uuid4().hex[:8]}",
            "connection_type": "Layer 2 Switch",
            "description": "L2 reconcile integration mock L2 switch driver",
        }
        resp = await client.post("/inventory/drivers", files=files, data=data)
        resp.raise_for_status()
        driver = resp.json()
        yield driver
        await client.delete(f"/inventory/drivers/{driver['id']}")


@pytest.fixture(scope="session")
async def l2_switch_template(base_url, admin_token, l2_driver):
    async with _admin_session_client(base_url, admin_token) as client:
        payload = {
            "name": f"mock-l2-recon-tmpl-{uuid.uuid4().hex[:8]}",
            "template_type": "device",
            "driver_id": l2_driver["id"],
            "vendor": "IntegrationVendor",
            "model": "MockL2SwitchReconcile",
            "sections": [
                {
                    "name": "General",
                    "fields": [
                        {"key": "model", "label": "Model", "type": "string"},
                        {"key": "mock_fail_actions", "label": "Mock fail", "type": "string"},
                        {"key": "mock_sleep_ms", "label": "Mock sleep ms", "type": "string"},
                    ],
                }
            ],
        }
        resp = await client.post("/inventory/templates", json=payload)
        resp.raise_for_status()
        template = resp.json()
        yield template
        await client.delete(f"/inventory/templates/{template['id']}")


async def _create_switch(client, template_id: str, field_data: dict) -> dict:
    resp = await client.post(
        "/inventory/devices",
        json={
            "name": f"mock-l2-sw-{uuid.uuid4().hex[:8]}",
            "template_id": template_id,
            "topology_type": "PHYSICAL",
            "status": "AVAILABLE",
            "field_data": field_data,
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


def _canvas_edge(a_id: str, b_id: str) -> dict:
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
    resp = await client.post("/cabling/topologies", json={"name": f"int-l2-{uuid.uuid4().hex[:8]}"})
    resp.raise_for_status()
    topology_id = resp.json()["id"]
    put = await client.put(f"/cabling/topologies/{topology_id}", json={"canvas_data": canvas})
    put.raise_for_status()
    return topology_id


async def _reserve(client, device_ids: list[str], topology_id: str | None = None) -> dict:
    now = datetime.now(timezone.utc)
    body: dict = {
        "device_ids": device_ids,
        "purpose": "L2 reconcile integration test",
        "start_time": now.isoformat(),
        "end_time": (now + timedelta(hours=1)).isoformat(),
    }
    if topology_id is not None:
        body["topology_id"] = topology_id
    resp = await client.post("/reservations/", json=body)
    resp.raise_for_status()
    return resp.json()


async def _runs(client, reservation_id: str, action: str, status: str = "SUCCESS") -> list[dict]:
    resp = await client.get(
        "/execution/runs",
        params={"reservation_id": reservation_id, "status": status, "limit": 300},
    )
    if resp.status_code != 200:
        return []
    return [r for r in resp.json().get("items", []) if r["action"] == action]


async def _poll_run(client, reservation_id, action, port, *, status="SUCCESS", timeout=25.0):
    """Poll for a run of `action` on switch `port` (port_a), returning it or None."""
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        for r in await _runs(client, reservation_id, action, status):
            if r.get("port_a") == port:
                return r
        await asyncio.sleep(0.5)
    return None


async def _poll_active(client, reservation_id: str, *, timeout: float = 15.0) -> bool:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        resp = await client.get(f"/reservations/{reservation_id}")
        if resp.status_code == 200 and resp.json().get("status") == "ACTIVE":
            return True
        await asyncio.sleep(0.5)
    return False


async def _poll_retry_l2(
    client, reservation_id, port, outcome, *, failed_row_id=None, timeout=25.0
):
    """Poll POST wiring/retry until a layer-l2 outcome for `port` matches `outcome`.

    None unless the wanted outcome was seen. With `failed_row_id` (the id of the row
    already seen FAILED) a row the background retry tick converged first, which the
    retry answer no longer names, is accepted from wiring-status by that id; see
    _wiring_retry.poll_wiring_retry (issue #1158)."""
    return await poll_wiring_retry(
        client,
        reservation_id,
        lambda row: row.get("layer") == "l2" and row.get("port") == port,
        outcome,
        failed_row_id=failed_row_id,
        timeout=timeout,
    )


async def _save_fork(client, reservation_id, canvas):
    return await client.post(
        f"/reservations/{reservation_id}/fork/save", json={"canvas_data": canvas}
    )


async def test_l2_membership_provisions_then_releases_on_fork_save(
    base_url, admin_token, admin_client, fresh_devices, l2_switch_template
):
    nats_err = await probe_nats()
    if nats_err:
        pytest.skip(nats_err)
    dut_a, dut_b = await fresh_devices(2)
    switch = await _create_switch(admin_client, l2_switch_template["id"], {"model": "test"})
    connections = []
    rid = None
    topology_id = None
    try:
        connections.append(await _connect(admin_client, dut_a["id"], "eth0", switch["id"], "1"))
        connections.append(await _connect(admin_client, dut_b["id"], "eth0", switch["id"], "2"))
        topology_id = await _create_topology(admin_client, {"nodes": [], "edges": []})
        res = await _reserve(admin_client, [dut_a["id"], dut_b["id"], switch["id"]], topology_id)
        rid = res["id"]
        assert await _poll_active(admin_client, rid), "reservation never activated"

        # Save the wired canvas: the reconcile joins each DUT's switch port to the VLAN.
        saved = await _save_fork(admin_client, rid, _canvas_edge(dut_a["id"], dut_b["id"]))
        assert saved.status_code == 200, saved.text
        assert await _poll_run(admin_client, rid, "add_to_vlan", "1"), "port 1 never joined"
        assert await _poll_run(admin_client, rid, "add_to_vlan", "2"), "port 2 never joined"

        # Save an emptied canvas: the full reconcile leaves both ports.
        emptied = await _save_fork(admin_client, rid, {"nodes": [], "edges": []})
        assert emptied.status_code == 200, emptied.text
        assert await _poll_run(admin_client, rid, "remove_from_vlan", "1"), "port 1 never left"
        assert await _poll_run(admin_client, rid, "remove_from_vlan", "2"), "port 2 never left"
    finally:
        if rid:
            await cancel_reservation_checked(admin_client, rid)
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
        for conn in connections:
            await admin_client.delete(f"/cabling/connections/{conn['id']}")
        await delete_device_checked(admin_client, switch["id"])


async def test_l2_membership_moves_to_new_port_same_vlan(
    base_url, admin_token, admin_client, fresh_devices, l2_switch_template
):
    nats_err = await probe_nats()
    if nats_err:
        pytest.skip(nats_err)
    dut_a, dut_b = await fresh_devices(2)
    switch = await _create_switch(admin_client, l2_switch_template["id"], {"model": "test"})
    connections = []
    rid = None
    topology_id = None
    try:
        connections.append(await _connect(admin_client, dut_a["id"], "eth0", switch["id"], "1"))
        conn_b = await _connect(admin_client, dut_b["id"], "eth0", switch["id"], "2")
        topology_id = await _create_topology(admin_client, {"nodes": [], "edges": []})
        res = await _reserve(admin_client, [dut_a["id"], dut_b["id"], switch["id"]], topology_id)
        rid = res["id"]
        assert await _poll_active(admin_client, rid), "reservation never activated"

        saved = await _save_fork(admin_client, rid, _canvas_edge(dut_a["id"], dut_b["id"]))
        assert saved.status_code == 200, saved.text
        add2 = await _poll_run(admin_client, rid, "add_to_vlan", "2")
        assert add2 is not None, "port 2 never joined"
        vlan_before = ((add2.get("input_params") or {}).get("method_kwargs") or {}).get("vlan_id")

        # Move DUT-b from switch port 2 to port 3, then re-save: the reconcile removes the
        # old port and adds the new one on the same fabric VLAN.
        await admin_client.delete(f"/cabling/connections/{conn_b['id']}")
        connections.append(await _connect(admin_client, dut_b["id"], "eth0", switch["id"], "3"))
        resaved = await _save_fork(admin_client, rid, _canvas_edge(dut_a["id"], dut_b["id"]))
        assert resaved.status_code == 200, resaved.text

        assert await _poll_run(admin_client, rid, "remove_from_vlan", "2"), "old port never left"
        add3 = await _poll_run(admin_client, rid, "add_to_vlan", "3")
        assert add3 is not None, "new port never joined"
        vlan_after = ((add3.get("input_params") or {}).get("method_kwargs") or {}).get("vlan_id")
        assert vlan_before is not None and vlan_after == vlan_before, "membership kept the VLAN"
    finally:
        if rid:
            await cancel_reservation_checked(admin_client, rid)
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
        for conn in connections:
            await admin_client.delete(f"/cabling/connections/{conn['id']}")
        await delete_device_checked(admin_client, switch["id"])


async def test_l2_failed_add_surfaces_and_manual_retry_recovers(
    base_url, admin_token, admin_client, fresh_devices, l2_switch_template
):
    nats_err = await probe_nats()
    if nats_err:
        pytest.skip(nats_err)
    dut_a, dut_b = await fresh_devices(2)
    switch = await _create_switch(
        admin_client,
        l2_switch_template["id"],
        {"model": "test", "mock_fail_actions": "add_to_vlan"},
    )
    connections = []
    rid = None
    topology_id = None
    try:
        connections.append(await _connect(admin_client, dut_a["id"], "eth0", switch["id"], "1"))
        connections.append(await _connect(admin_client, dut_b["id"], "eth0", switch["id"], "2"))
        topology_id = await _create_topology(admin_client, {"nodes": [], "edges": []})
        res = await _reserve(admin_client, [dut_a["id"], dut_b["id"], switch["id"]], topology_id)
        rid = res["id"]
        assert await _poll_active(admin_client, rid), "reservation never activated"

        saved = await _save_fork(admin_client, rid, _canvas_edge(dut_a["id"], dut_b["id"]))
        assert saved.status_code == 200, saved.text

        # The failed join surfaces as a layer-l2 FAILED outcome (still_failed on retry
        # while the knob is armed).
        failed = await _poll_retry_l2(admin_client, rid, "1", "still_failed")
        assert failed is not None and failed["outcome"] == "still_failed", (
            "no FAILED L2 membership surfaced as still_failed while the knob was armed"
        )

        # The run of the failed join is not repeated on its own (CFG-RUN-13).
        runs = await _runs(admin_client, rid, "add_to_vlan", "FAILED")
        assert runs, "the failed join left no run"
        repeated = await admin_client.post(f"/execution/runs/{runs[0]['id']}/retry")
        assert repeated.status_code == 409, repeated.text
        assert "cannot be retried as a run" in repeated.json()["detail"]

        # Clear the knob and retry: the join converges ACTIVE.
        cleared = await admin_client.put(
            f"/inventory/devices/{switch['id']}",
            json={"field_data": {"model": "test", "mock_fail_actions": ""}},
        )
        assert cleared.status_code == 200, cleared.text
        # Either the manual retry reports "reconnected", or the background retry tick
        # converged the row first and it reads back ACTIVE by id (issue #1158).
        recovered = await _poll_retry_l2(
            admin_client, rid, "1", "reconnected", failed_row_id=failed["id"]
        )
        assert recovered is not None, "the membership never converged ACTIVE after retry"
        assert recovered["status"] == "ACTIVE", recovered
    finally:
        if rid:
            await cancel_reservation_checked(admin_client, rid)
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
        for conn in connections:
            await admin_client.delete(f"/cabling/connections/{conn['id']}")
        await delete_device_checked(admin_client, switch["id"])


async def test_l2_release_failure_retry_converges_released(
    base_url, admin_token, admin_client, fresh_devices, l2_switch_template
):
    nats_err = await probe_nats()
    if nats_err:
        pytest.skip(nats_err)
    dut_a, dut_b = await fresh_devices(2)
    switch = await _create_switch(admin_client, l2_switch_template["id"], {"model": "test"})
    connections = []
    rid = None
    topology_id = None
    try:
        connections.append(await _connect(admin_client, dut_a["id"], "eth0", switch["id"], "1"))
        connections.append(await _connect(admin_client, dut_b["id"], "eth0", switch["id"], "2"))
        topology_id = await _create_topology(admin_client, {"nodes": [], "edges": []})
        res = await _reserve(admin_client, [dut_a["id"], dut_b["id"], switch["id"]], topology_id)
        rid = res["id"]
        assert await _poll_active(admin_client, rid), "reservation never activated"

        saved = await _save_fork(admin_client, rid, _canvas_edge(dut_a["id"], dut_b["id"]))
        assert saved.status_code == 200, saved.text
        assert await _poll_run(admin_client, rid, "add_to_vlan", "1"), "port 1 never joined"

        # Arm the remove knob, then save an emptied canvas so the leave is forced to fail.
        armed = await admin_client.put(
            f"/inventory/devices/{switch['id']}",
            json={"field_data": {"model": "test", "mock_fail_actions": "remove_from_vlan"}},
        )
        assert armed.status_code == 200, armed.text
        emptied = await _save_fork(admin_client, rid, {"nodes": [], "edges": []})
        assert emptied.status_code == 200, emptied.text

        failed = await _poll_retry_l2(admin_client, rid, "1", "still_failed")
        assert failed is not None and failed["outcome"] == "still_failed", (
            "no FAILED release membership surfaced as still_failed while the knob was armed"
        )

        # Clear the knob and retry: the leave converges RELEASED, through the manual
        # retry or through the background retry tick getting there first (issue #1158).
        cleared = await admin_client.put(
            f"/inventory/devices/{switch['id']}",
            json={"field_data": {"model": "test", "mock_fail_actions": ""}},
        )
        assert cleared.status_code == 200, cleared.text
        released = await _poll_retry_l2(
            admin_client, rid, "1", "released", failed_row_id=failed["id"]
        )
        assert released is not None, "the membership never converged RELEASED after retry"
        assert released["status"] == "RELEASED", released
        # RELEASED by id does not say the driver ran: the supersession guard settles a
        # release with no driver call. The shared apply records the run SUCCESS before
        # it flips the row, on either channel, and no remove on this port could succeed
        # while the knob was armed, so this run is the cleared retry's own.
        assert await _poll_run(admin_client, rid, "remove_from_vlan", "1"), (
            "the membership read RELEASED but no remove_from_vlan succeeded on port 1"
        )
    finally:
        if rid:
            await cancel_reservation_checked(admin_client, rid)
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
        for conn in connections:
            await admin_client.delete(f"/cabling/connections/{conn['id']}")
        await delete_device_checked(admin_client, switch["id"])


async def _l2_rows(client, reservation_id: str, port: str) -> list[dict]:
    resp = await client.get(f"/reservations/{reservation_id}/wiring-status")
    if resp.status_code != 200:
        return []
    return [
        c
        for c in resp.json().get("connections", [])
        if c.get("layer") == "l2" and c.get("port") == port
    ]


async def _poll_l2_rows(client, reservation_id, port, predicate, what, *, timeout=30.0):
    """Poll the port's L2 rows from the wiring status until `predicate(rows)` holds and
    return those rows; on timeout fail the test, naming `what` and the last rows seen."""
    deadline = asyncio.get_event_loop().time() + timeout
    rows: list[dict] = []
    while asyncio.get_event_loop().time() < deadline:
        rows = await _l2_rows(client, reservation_id, port)
        if predicate(rows):
            return rows
        await asyncio.sleep(0.5)
    pytest.fail(f"{what} within {timeout:.0f} s; last L2 rows of port {port}: {rows}")


async def _set_refused_actions(client, switch_id: str, actions: str) -> None:
    """Set the mock driver's knob on a switch: the comma-separated driver actions it
    refuses, none for an empty string."""
    resp = await client.put(
        f"/inventory/devices/{switch_id}",
        json={"field_data": {"model": "test", "mock_fail_actions": actions}},
    )
    assert resp.status_code == 200, resp.text


async def _end_with_switches_answering(client, reservations, switches) -> None:
    """The first teardown step of a test that armed the knob: clear it on every switch,
    also when the test failed while it was armed, then cancel the reservations and wait
    (at most 30 s each) until their L2 rows are RELEASED, so no switch is deleted while a
    row still needs it. Reports nothing: the test's own failure is the one to read."""
    for switch in switches:
        await client.put(
            f"/inventory/devices/{switch['id']}",
            json={"field_data": {"model": "test", "mock_fail_actions": ""}},
        )
    for rid in reservations:
        await client.delete(f"/reservations/{rid}")
        for _ in range(60):
            resp = await client.get(f"/reservations/{rid}/wiring-status")
            rows = resp.json().get("connections", []) if resp.status_code == 200 else []
            if resp.status_code == 200 and all(
                r["status"] == "RELEASED" for r in rows if r.get("layer") == "l2"
            ):
                break
            await asyncio.sleep(0.5)


# Three fork saves, each polled to its row state: past the suite's 30 s default on a
# loaded host.
@pytest.mark.timeout(180)
async def test_l2_failed_leave_keeps_its_row_and_allocation_when_the_port_joins_again(
    base_url, admin_token, admin_client, fresh_devices, l2_switch_template
):
    """Issue #2132 with the allocation held while a removal is owed (WIRE-VLAN-4), on a
    running stack. Save 1 drops the ports and their removal fails (the switch's knob
    refuses remove_from_vlan): port 1's row keeps its id and its allocation, FAILED
    intended RELEASED, and the allocation stays assigned, since a row still owes a
    removal from its number. Save 2 puts the ports back: the reservation's allocation is
    that same one, so the join lands on it and records port 1's own row ACTIVE again,
    with no second row for the port."""
    nats_err = await probe_nats()
    if nats_err:
        pytest.skip(nats_err)
    dut_a, dut_b = await fresh_devices(2)
    switch = await _create_switch(admin_client, l2_switch_template["id"], {"model": "test"})
    connections = []
    rid = None
    topology_id = None
    try:
        connections.append(await _connect(admin_client, dut_a["id"], "eth0", switch["id"], "1"))
        connections.append(await _connect(admin_client, dut_b["id"], "eth0", switch["id"], "2"))
        topology_id = await _create_topology(admin_client, {"nodes": [], "edges": []})
        res = await _reserve(admin_client, [dut_a["id"], dut_b["id"], switch["id"]], topology_id)
        rid = res["id"]
        assert await _poll_active(admin_client, rid), "reservation never activated"

        wired = _canvas_edge(dut_a["id"], dut_b["id"])
        saved = await _save_fork(admin_client, rid, wired)
        assert saved.status_code == 200, saved.text
        joined = await _poll_l2_rows(
            admin_client,
            rid,
            "1",
            lambda rows: any(r["status"] == "ACTIVE" for r in rows),
            "port 1 never joined on the first save",
        )
        (first,) = [r for r in joined if r["status"] == "ACTIVE"]

        await _set_refused_actions(admin_client, switch["id"], "remove_from_vlan")
        emptied = await _save_fork(admin_client, rid, {"nodes": [], "edges": []})
        assert emptied.status_code == 200, emptied.text
        owed = await _poll_l2_rows(
            admin_client,
            rid,
            "1",
            lambda rows: any(r["id"] == first["id"] and r["status"] == "FAILED" for r in rows),
            "the failed leave of port 1 never left its row FAILED",
        )
        (owed_row,) = [r for r in owed if r["id"] == first["id"]]
        assert owed_row["intended"] == "RELEASED", owed_row
        assert owed_row["vlan_assignment_id"] == first["vlan_assignment_id"], owed_row

        again = await _save_fork(admin_client, rid, wired)
        assert again.status_code == 200, again.text
        back = await _poll_l2_rows(
            admin_client,
            rid,
            "1",
            lambda rows: any(r["id"] == first["id"] and r["status"] == "ACTIVE" for r in rows),
            "the second save never recorded port 1's own row ACTIVE again",
        )
        live = [r for r in back if r["status"] != "RELEASED"]
        assert [r["id"] for r in live] == [first["id"]], f"port 1 holds a second row: {back}"
        assert live[0]["vlan_assignment_id"] == first["vlan_assignment_id"], live[0]
        assert live[0]["vlan"] == first["vlan"], live[0]
    finally:
        await _end_with_switches_answering(admin_client, [rid] if rid else [], [switch])
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
        for conn in connections:
            await admin_client.delete(f"/cabling/connections/{conn['id']}")
        await delete_device_checked(admin_client, switch["id"])


async def _poll_applied(client, reservation_id: str, version: int, *, timeout=30.0) -> None:
    """Wait until execution applied fork `version`. handle_wiring_changed stamps
    last_applied_fork_version only after the whole pass, its allocation checks included,
    so what that save's reconcile did, or did not do, is decided once this returns."""
    deadline = asyncio.get_event_loop().time() + timeout
    applied = None
    while asyncio.get_event_loop().time() < deadline:
        resp = await client.get(f"/reservations/{reservation_id}/wiring-status")
        if resp.status_code == 200:
            applied = resp.json().get("last_applied_fork_version")
            if applied is not None and applied >= version:
                return
        await asyncio.sleep(0.5)
    pytest.fail(f"execution never applied fork version {version} (last applied {applied})")


def _vlan_of(run: dict):
    return ((run.get("input_params") or {}).get("method_kwargs") or {}).get("vlan_id")


async def _delete_vlan_runs(client, reservation_id: str) -> list[dict]:
    runs = []
    for status in ("SUCCESS", "FAILED"):
        runs.extend(await _runs(client, reservation_id, "delete_vlan", status))
    return runs


# Two reservations, three saves, a retry poll: past the suite's 30 s default.
@pytest.mark.timeout(240)
async def test_l2_failed_leave_holds_its_number_until_the_retry_removes_it(
    base_url, admin_token, admin_client, fresh_devices, l2_switch_template
):
    """Reservation A's ports leave and the removal fails: A's row of port 1 is listed
    FAILED intended RELEASED on its allocation, and the allocation stays assigned (no
    delete_vlan of its number, after the reconcile's checks have run). Reservation B,
    on a second switch cabled to A's (one component), joins on a number of its own
    meanwhile. With the knob cleared, the manual retry removes A's port, releases the
    row, and the release then deletes A's VLAN, its allocation no longer held."""
    nats_err = await probe_nats()
    if nats_err:
        pytest.skip(nats_err)
    a1, a2, b1, b2 = await fresh_devices(4)
    sw_a = await _create_switch(admin_client, l2_switch_template["id"], {"model": "test"})
    sw_b = await _create_switch(admin_client, l2_switch_template["id"], {"model": "test"})
    connections = []
    reservations: list[str] = []
    topologies: list[str] = []
    try:
        connections.append(await _connect(admin_client, a1["id"], "eth0", sw_a["id"], "1"))
        connections.append(await _connect(admin_client, a2["id"], "eth0", sw_a["id"], "2"))
        connections.append(await _connect(admin_client, b1["id"], "eth0", sw_b["id"], "1"))
        connections.append(await _connect(admin_client, b2["id"], "eth0", sw_b["id"], "2"))
        # The inter-switch cable puts both switches in one cabling component.
        connections.append(await _connect(admin_client, sw_a["id"], "48", sw_b["id"], "48"))
        for _ in range(2):
            topologies.append(await _create_topology(admin_client, {"nodes": [], "edges": []}))
        res_a = await _reserve(admin_client, [a1["id"], a2["id"], sw_a["id"]], topologies[0])
        reservations.append(res_a["id"])
        res_b = await _reserve(admin_client, [b1["id"], b2["id"], sw_b["id"]], topologies[1])
        reservations.append(res_b["id"])
        rid_a, rid_b = res_a["id"], res_b["id"]
        assert await _poll_active(admin_client, rid_a), "reservation A never activated"
        assert await _poll_active(admin_client, rid_b), "reservation B never activated"

        saved = await _save_fork(admin_client, rid_a, _canvas_edge(a1["id"], a2["id"]))
        assert saved.status_code == 200, saved.text
        joined = await _poll_l2_rows(
            admin_client,
            rid_a,
            "1",
            lambda rows: any(r["status"] == "ACTIVE" for r in rows),
            "A's port 1 never joined",
        )
        (first,) = [r for r in joined if r["status"] == "ACTIVE"]
        held_vlan = first["vlan"]
        assert held_vlan is not None, first

        await _set_refused_actions(admin_client, sw_a["id"], "remove_from_vlan")
        emptied = await _save_fork(admin_client, rid_a, {"nodes": [], "edges": []})
        assert emptied.status_code == 200, emptied.text
        await _poll_applied(admin_client, rid_a, emptied.json()["version_number"])
        owed = await _l2_rows(admin_client, rid_a, "1")
        (owed_row,) = [r for r in owed if r["id"] == first["id"]]
        assert (owed_row["status"], owed_row["intended"]) == ("FAILED", "RELEASED"), owed_row
        assert owed_row["vlan_assignment_id"] == first["vlan_assignment_id"], owed_row
        assert owed_row["vlan"] == held_vlan, owed_row
        assert await _delete_vlan_runs(admin_client, rid_a) == [], (
            "A's allocation was released while its row still owes a removal"
        )

        saved_b = await _save_fork(admin_client, rid_b, _canvas_edge(b1["id"], b2["id"]))
        assert saved_b.status_code == 200, saved_b.text
        b_join = await _poll_l2_rows(
            admin_client,
            rid_b,
            "1",
            lambda rows: any(r["status"] == "ACTIVE" for r in rows),
            "B's port 1 never joined",
        )
        (b_row,) = [r for r in b_join if r["status"] == "ACTIVE"]
        assert b_row["vlan"] not in (None, held_vlan), (b_row, held_vlan)
        assert await _delete_vlan_runs(admin_client, rid_a) == []

        await _set_refused_actions(admin_client, sw_a["id"], "")
        released = await _poll_retry_l2(
            admin_client, rid_a, "1", "released", failed_row_id=first["id"]
        )
        assert released is not None and released["status"] == "RELEASED", released
        deadline = asyncio.get_event_loop().time() + 30.0
        deleted: list[dict] = []
        while asyncio.get_event_loop().time() < deadline:
            deleted = [
                r
                for r in await _runs(admin_client, rid_a, "delete_vlan")
                if _vlan_of(r) == held_vlan
            ]
            if deleted:
                break
            await admin_client.post(f"/reservations/{rid_a}/wiring/retry")
            await asyncio.sleep(1.0)
        assert deleted, f"A's VLAN {held_vlan} was never deleted after its removal succeeded"
        assert (await _l2_rows(admin_client, rid_b, "1"))[0]["status"] == "ACTIVE"
    finally:
        await _end_with_switches_answering(admin_client, reservations, [sw_a, sw_b])
        for topology_id in topologies:
            await delete_topology_checked(admin_client, topology_id)
        for conn in connections:
            await admin_client.delete(f"/cabling/connections/{conn['id']}")
        await delete_device_checked(admin_client, sw_a["id"])
        await delete_device_checked(admin_client, sw_b["id"])


# Every driver call of the switch takes four seconds.
@pytest.mark.timeout(240)
async def test_l2_join_is_on_the_status_before_the_switch_answers_and_keeps_its_vlan(
    base_url, admin_token, admin_client, fresh_devices, l2_switch_template
):
    """The switch takes seconds to answer. While it is being asked to join port 1, the wiring
    status lists the membership with its VLAN, in progress (WIRE-L2-9, WIRE-STATUS-1). The
    reservation is cancelled in that moment: the row owes the removal, and the VLAN is deleted
    only after the last removal of a port from it succeeded."""
    nats_err = await probe_nats()
    if nats_err:
        pytest.skip(nats_err)
    dut_a, dut_b = await fresh_devices(2)
    switch = await _create_switch(
        admin_client, l2_switch_template["id"], {"model": "test", "mock_sleep_ms": "4000"}
    )
    connections = []
    rid = topology_id = None
    try:
        connections.append(await _connect(admin_client, dut_a["id"], "eth0", switch["id"], "1"))
        connections.append(await _connect(admin_client, dut_b["id"], "eth0", switch["id"], "2"))
        topology_id = await _create_topology(admin_client, {"nodes": [], "edges": []})
        res = await _reserve(admin_client, [dut_a["id"], dut_b["id"], switch["id"]], topology_id)
        rid = res["id"]
        assert await _poll_active(admin_client, rid), "reservation never activated"
        saved = await _save_fork(admin_client, rid, _canvas_edge(dut_a["id"], dut_b["id"]))
        assert saved.status_code == 200, saved.text

        def _joining(rows):
            return any(r["in_progress"] for r in rows)

        started = []
        deadline = asyncio.get_event_loop().time() + 90.0
        while not started and asyncio.get_event_loop().time() < deadline:
            for port in ("1", "2"):
                started += [r for r in await _l2_rows(admin_client, rid, port) if _joining([r])]
            await asyncio.sleep(0.2)
        assert started, "no membership was listed while its join was on the wire"
        row = started[0]
        assert (row["status"], row["intended"]) == ("FAILED", "ACTIVE"), row
        assert row["vlan"] is not None and row["retryable"] is True, row

        cancelled = await admin_client.delete(f"/reservations/{rid}")
        assert cancelled.status_code in (200, 204), cancelled.text
        fast = await admin_client.put(
            f"/inventory/devices/{switch['id']}", json={"field_data": {"model": "test"}}
        )
        assert fast.status_code == 200, fast.text
        await _poll_l2_rows(
            admin_client,
            rid,
            row["port"],
            lambda rows: rows and all(r["status"] == "RELEASED" for r in rows),
            "the port was never released",
            timeout=150.0,
        )
        deleted = []
        for _ in range(60):
            deleted = [
                r
                for r in await _runs(admin_client, rid, "delete_vlan")
                if _vlan_of(r) == row["vlan"]
            ]
            if deleted:
                break
            await asyncio.sleep(0.5)
        assert deleted, "the VLAN was never deleted"
        removals = await _runs(admin_client, rid, "remove_from_vlan")
        assert removals, "no removal was driven"
        assert max(r["created_at"] for r in removals) < min(r["created_at"] for r in deleted)
    finally:
        await _end_with_switches_answering(admin_client, [rid] if rid else [], [switch])
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
        for conn in connections:
            await admin_client.delete(f"/cabling/connections/{conn['id']}")
        await delete_device_checked(admin_client, switch["id"])


# One reservation, four saves, a retry poll: past the suite's 30 s default.
@pytest.mark.timeout(240)
async def test_l2_failed_re_add_keeps_the_allocation_until_the_port_joins_again(
    base_url, admin_token, admin_client, fresh_devices, l2_switch_template
):
    """One reservation, DUTs 1 and 3 on switch A and DUT 2 on switch B, A cabled to B.
    Switch A starts refusing both membership actions after the first save joined ports on
    both. Save 2 drops the wiring: A's port 1 owes its removal. Save 3 puts it back: port
    1's join fails, so its row is a pending join on the same allocation, and B's port
    joins. Save 4 wires DUT 1 to DUT 3 instead: B's port leaves with success, and the
    reconcile's checks keep the allocation, which port 1's row still names (no
    delete_vlan). With the knob cleared, port 1 joins on that allocation again."""
    nats_err = await probe_nats()
    if nats_err:
        pytest.skip(nats_err)
    d1, d2, d3 = await fresh_devices(3)
    sw_a = await _create_switch(admin_client, l2_switch_template["id"], {"model": "test"})
    sw_b = await _create_switch(admin_client, l2_switch_template["id"], {"model": "test"})
    connections = []
    rid = None
    topology_id = None
    try:
        connections.append(await _connect(admin_client, d1["id"], "eth0", sw_a["id"], "1"))
        connections.append(await _connect(admin_client, d3["id"], "eth0", sw_a["id"], "3"))
        connections.append(await _connect(admin_client, d2["id"], "eth0", sw_b["id"], "2"))
        connections.append(await _connect(admin_client, sw_a["id"], "48", sw_b["id"], "48"))
        topology_id = await _create_topology(admin_client, {"nodes": [], "edges": []})
        devices = [d["id"] for d in (d1, d2, d3, sw_a, sw_b)]
        rid = (await _reserve(admin_client, devices, topology_id))["id"]
        assert await _poll_active(admin_client, rid), "reservation never activated"

        async def save(canvas) -> None:
            saved = await _save_fork(admin_client, rid, canvas)
            assert saved.status_code == 200, saved.text
            await _poll_applied(admin_client, rid, saved.json()["version_number"])

        async def live_row(port: str) -> dict:
            rows = await _l2_rows(admin_client, rid, port)
            (row,) = [r for r in rows if r["status"] != "RELEASED"]
            return row

        across = _canvas_edge(d1["id"], d2["id"])
        await save(across)
        first = await live_row("1")
        assert first["status"] == "ACTIVE", first
        assert (await live_row("2"))["vlan_assignment_id"] == first["vlan_assignment_id"]

        await _set_refused_actions(admin_client, sw_a["id"], "add_to_vlan,remove_from_vlan")
        await save({"nodes": [], "edges": []})
        owed = await live_row("1")
        assert (owed["id"], owed["status"], owed["intended"]) == (first["id"], "FAILED", "RELEASED")

        await save(across)
        pending = await live_row("1")
        assert (pending["id"], pending["status"], pending["intended"]) == (
            first["id"],
            "FAILED",
            "ACTIVE",
        )
        assert pending["vlan_assignment_id"] == first["vlan_assignment_id"], pending
        assert (await live_row("2"))["status"] == "ACTIVE"

        await save(_canvas_edge(d1["id"], d3["id"]))
        left = await _l2_rows(admin_client, rid, "2")
        assert left and all(r["status"] == "RELEASED" for r in left), left
        kept = await live_row("1")
        assert (kept["id"], kept["status"]) == (first["id"], "FAILED"), kept
        assert kept["vlan_assignment_id"] == first["vlan_assignment_id"], kept
        assert await _delete_vlan_runs(admin_client, rid) == [], (
            "the allocation was released while a FAILED row names it"
        )

        await _set_refused_actions(admin_client, sw_a["id"], "")
        await _poll_retry_l2(admin_client, rid, "1", "reconnected", failed_row_id=first["id"])
        joined = await live_row("1")
        assert (joined["id"], joined["status"]) == (first["id"], "ACTIVE"), joined
        assert joined["vlan_assignment_id"] == first["vlan_assignment_id"], joined
        assert joined["vlan"] == first["vlan"], joined
        assert await _delete_vlan_runs(admin_client, rid) == []
    finally:
        await _end_with_switches_answering(admin_client, [rid] if rid else [], [sw_a, sw_b])
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
        for conn in connections:
            await admin_client.delete(f"/cabling/connections/{conn['id']}")
        await delete_device_checked(admin_client, sw_a["id"])
        await delete_device_checked(admin_client, sw_b["id"])


def _canvas_edges(*pairs: tuple[str, str]) -> dict:
    nodes, edges = [], []
    for i, (a_id, b_id) in enumerate(pairs):
        one = _canvas_edge(a_id, b_id)
        for node in one["nodes"]:
            nodes.append({**node, "id": f"{node['id']}{i}"})
        edge = one["edges"][0]
        edges.append(
            {
                **edge,
                "id": f"e{i}",
                "source": f"{edge['source']}{i}",
                "target": f"{edge['target']}{i}",
            }
        )
    return {"nodes": nodes, "edges": edges}


# One reservation, five saves, a retry poll: past the suite's 30 s default.
@pytest.mark.timeout(240)
async def test_l2_owed_removal_is_driven_after_a_cable_moves_the_ports_join(
    base_url, admin_token, admin_client, fresh_devices, l2_switch_template
):
    """One reservation, DUTs 1 and 3 on switch A and DUTs 2 and 4 on switch B, no cable
    between A and B. Save 1 wires B's pair and save 2 A's too, so the reservation holds
    two allocations, B's the older. Switch A then refuses both membership actions: save 3
    drops A's pair (port 1 owes its removal) and save 4 puts it back (port 1's row is a
    pending join on A's allocation). A cable joins A to B, and save 5 keeps the wiring:
    port 1's join resolves B's allocation and gets a row of its own, and its row on A's
    allocation owes the removal. With the knob cleared the retry drives that removal and
    joins the port on B's allocation."""
    nats_err = await probe_nats()
    if nats_err:
        pytest.skip(nats_err)
    d1, d2, d3, d4 = await fresh_devices(4)
    sw_a = await _create_switch(admin_client, l2_switch_template["id"], {"model": "test"})
    sw_b = await _create_switch(admin_client, l2_switch_template["id"], {"model": "test"})
    connections = []
    rid = None
    topology_id = None
    try:
        for dut, switch, port in (
            (d1, sw_a, "1"),
            (d3, sw_a, "3"),
            (d2, sw_b, "2"),
            (d4, sw_b, "4"),
        ):
            connections.append(await _connect(admin_client, dut["id"], "eth0", switch["id"], port))
        topology_id = await _create_topology(admin_client, {"nodes": [], "edges": []})
        devices = [d["id"] for d in (d1, d2, d3, d4, sw_a, sw_b)]
        rid = (await _reserve(admin_client, devices, topology_id))["id"]
        assert await _poll_active(admin_client, rid), "reservation never activated"

        async def save(*pairs) -> None:
            saved = await _save_fork(admin_client, rid, _canvas_edges(*pairs))
            assert saved.status_code == 200, saved.text
            await _poll_applied(admin_client, rid, saved.json()["version_number"])

        async def live_rows(port: str) -> dict[str, dict]:
            rows = await _l2_rows(admin_client, rid, port)
            return {r["vlan_assignment_id"]: r for r in rows if r["status"] != "RELEASED"}

        on_a, on_b = (d1["id"], d3["id"]), (d2["id"], d4["id"])
        await save(on_b)
        await save(on_b, on_a)
        (older,) = await live_rows("2")
        ((younger, joined),) = (await live_rows("1")).items()
        assert older != younger, "one allocation for two components"
        assert joined["status"] == "ACTIVE", joined

        await _set_refused_actions(admin_client, sw_a["id"], "add_to_vlan,remove_from_vlan")
        await save(on_b)
        await save(on_b, on_a)
        ((pending_on, pending),) = (await live_rows("1")).items()
        assert (pending_on, pending["id"]) == (younger, joined["id"]), pending
        assert (pending["status"], pending["intended"]) == ("FAILED", "ACTIVE"), pending

        connections.append(await _connect(admin_client, sw_a["id"], "48", sw_b["id"], "48"))
        await save(on_a, on_b)
        rows = await live_rows("1")
        assert {va: (r["status"], r["intended"]) for va, r in rows.items()} == {
            younger: ("FAILED", "RELEASED"),
            older: ("FAILED", "ACTIVE"),
        }, rows
        assert rows[younger]["id"] == joined["id"], rows
        assert not [
            r for r in await _runs(admin_client, rid, "remove_from_vlan") if r["port_a"] == "1"
        ]

        await _set_refused_actions(admin_client, sw_a["id"], "")
        await _poll_retry_l2(admin_client, rid, "1", "released", failed_row_id=joined["id"])
        removal = await _poll_run(admin_client, rid, "remove_from_vlan", "1")
        assert removal is not None, "the owed removal was never driven"
        assert _vlan_of(removal) == joined["vlan"], removal
        await _poll_l2_rows(
            admin_client,
            rid,
            "1",
            lambda found: (
                sorted((r["vlan_assignment_id"], r["status"]) for r in found)
                == sorted([(younger, "RELEASED"), (older, "ACTIVE")])
            ),
            "port 1 released from the younger allocation and ACTIVE on the older",
        )
    finally:
        await _end_with_switches_answering(admin_client, [rid] if rid else [], [sw_a, sw_b])
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
        for conn in connections:
            await admin_client.delete(f"/cabling/connections/{conn['id']}")
        await delete_device_checked(admin_client, sw_a["id"])
        await delete_device_checked(admin_client, sw_b["id"])


def _written(result, what: str) -> None:
    assert result.returncode == 0, f"{what}: {result.stderr}"


def _seed_row_on_a_second_allocation(
    reservation_id: str, switch_id: str, port: str, *, vlan: int, status: str
) -> tuple[str, str]:
    """Write in the database what no API call leaves on purpose: a second live row of the
    port, `status` in the join direction, on another allocation of the reservation that
    holds `vlan` and has no other member. Answers (allocation id, row id)."""
    allocation, row = str(uuid.uuid4()), str(uuid.uuid4())
    switches = f'["{switch_id}"]'
    _written(
        _psql(
            "INSERT INTO execution.vlan_assignments (id, reservation_id, fabric_id, vlan_id, "
            "switch_device_ids, defined_switch_ids, created_switch_ids, status, created_at) "
            f"VALUES ('{allocation}', '{reservation_id}', '{uuid.uuid4()}', {vlan}, "
            f"'{switches}', '{switches}', '[]', 'ACTIVE', now())"
        ),
        "seeding the second allocation",
    )
    error = "NULL" if status == "ACTIVE" else "'add_to_vlan failed: seeded'"
    _written(
        _psql(
            "INSERT INTO execution.l2_port_assignments (id, reservation_id, "
            "vlan_assignment_id, switch_device_id, port, status, intended, attempts, "
            f"last_error, created_at) VALUES ('{row}', '{reservation_id}', '{allocation}', "
            f"'{switch_id}', '{port}', '{status}', 'ACTIVE', 0, {error}, now())"
        ),
        "seeding the port's second row",
    )
    return allocation, row


async def _poll_allocation_released(allocation_id: str, *, timeout=30.0) -> None:
    deadline = asyncio.get_event_loop().time() + timeout
    status = None
    while asyncio.get_event_loop().time() < deadline:
        read = _psql(
            f"SELECT status FROM execution.vlan_assignments WHERE id = '{allocation_id}'",
            tuples_only=True,
        )
        _written(read, "reading the allocation")
        status = read.stdout.strip()
        if status == "RELEASED":
            return
        await asyncio.sleep(0.5)
    pytest.fail(f"allocation {allocation_id} was not released (last status {status})")


@asynccontextmanager
async def _one_port_joined(admin_client, fresh_devices, template_id: str):
    """One reservation of two DUTs on one switch, wired and saved: port 1 is ACTIVE. Yields
    (reservation id, switch id, port 1's row, the save function)."""
    d1, d2 = await fresh_devices(2)
    switch = await _create_switch(admin_client, template_id, {"model": "test"})
    connections = []
    rid = None
    topology_id = None
    try:
        connections.append(await _connect(admin_client, d1["id"], "eth0", switch["id"], "1"))
        connections.append(await _connect(admin_client, d2["id"], "eth0", switch["id"], "2"))
        topology_id = await _create_topology(admin_client, {"nodes": [], "edges": []})
        rid = (await _reserve(admin_client, [d1["id"], d2["id"], switch["id"]], topology_id))["id"]
        assert await _poll_active(admin_client, rid), "reservation never activated"

        async def save(*, wired: bool) -> None:
            canvas = _canvas_edge(d1["id"], d2["id"]) if wired else {"nodes": [], "edges": []}
            saved = await _save_fork(admin_client, rid, canvas)
            assert saved.status_code == 200, saved.text
            await _poll_applied(admin_client, rid, saved.json()["version_number"])

        await save(wired=True)
        (joined,) = await _l2_rows(admin_client, rid, "1")
        assert joined["status"] == "ACTIVE", joined
        yield rid, switch["id"], joined, save
    finally:
        await _end_with_switches_answering(admin_client, [rid] if rid else [], [switch])
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
        for conn in connections:
            await admin_client.delete(f"/cabling/connections/{conn['id']}")
        await delete_device_checked(admin_client, switch["id"])


async def _on_the_switch(client, reservation_id: str) -> tuple[set[int], set[tuple[str, int]]]:
    """What the calls that succeeded leave on the switch: its VLANs, and each (port, VLAN)."""
    vlans: set[int] = set()
    members: set[tuple[str, int]] = set()
    calls = []
    for action in ("create_vlan", "add_to_vlan", "remove_from_vlan", "delete_vlan"):
        calls += await _runs(client, reservation_id, action)
    for run in sorted(calls, key=lambda r: r["created_at"]):
        number, port = _vlan_of(run), run.get("port_a")
        if run["action"] == "create_vlan":
            vlans.add(number)
        elif run["action"] == "delete_vlan":
            vlans.discard(number)
        elif run["action"] == "add_to_vlan":
            members.add((port, number))
        else:
            members.discard((port, number))
    return vlans, members


# A wired save, an empty one, a wired one, and the end: past the suite's 30 s default.
@pytest.mark.timeout(240)
async def test_a_released_number_is_assigned_again_after_its_delete(
    base_url, admin_token, admin_client, fresh_devices, l2_switch_template
):
    """One reservation (WIRE-VLAN-14): a save without its ports releases its number and deletes
    the VLAN, and the next save with them is assigned the same number, creates the VLAN again, and
    joins them. At rest after each, the switch has the VLANs the allocations list and the
    ports the wiring status shows, and no number is held."""
    nats_err = await probe_nats()
    if nats_err:
        pytest.skip(nats_err)

    def _allocations() -> list[list[str]]:
        found = _psql(
            "SELECT status, vlan_id, json_array_length(defined_switch_ids), "
            "number_held_until IS NULL FROM execution.vlan_assignments "
            f"WHERE reservation_id = '{uuid.UUID(rid)}' ORDER BY created_at",
            tuples_only=True,
        )
        assert found.returncode == 0, found.stderr
        return [
            [cell.strip() for cell in line.split("|")]
            for line in found.stdout.splitlines()
            if line.strip()
        ]

    async with _one_port_joined(admin_client, fresh_devices, l2_switch_template["id"]) as stage:
        rid, _switch_id, joined, save = stage
        number = joined["vlan"]
        wired = ({number}, {("1", number), ("2", number)})
        released = ["RELEASED", str(number), "0", "t"]
        active = ["ACTIVE", str(number), "1", "t"]
        assert await _on_the_switch(admin_client, rid) == wired
        assert _allocations() == [active]

        await save(wired=False)
        assert await _on_the_switch(admin_client, rid) == (set(), set())
        assert _allocations() == [released]

        await save(wired=True)
        assert await _on_the_switch(admin_client, rid) == wired
        assert _allocations() == [released, active]
        for port in ("1", "2"):
            rows = [r for r in await _l2_rows(admin_client, rid, port) if r["status"] == "ACTIVE"]
            assert [r["vlan"] for r in rows] == [number], rows

        await cancel_reservation_checked(admin_client, rid)
        deadline = asyncio.get_event_loop().time() + 60
        while _allocations() != [released, released]:
            assert asyncio.get_event_loop().time() < deadline, _allocations()
            await asyncio.sleep(0.5)
        assert await _on_the_switch(admin_client, rid) == (set(), set())


@asynccontextmanager
async def _across_a_switch_that_refuses(admin_client, fresh_devices, template_id: str):
    """One reservation of two DUTs, each on a switch of its own, and a third switch between the
    two that refuses create_vlan: saved and applied, both ports ACTIVE. Yields (reservation id,
    the switch between)."""
    d1, d2 = await fresh_devices(2)
    switches = []
    connections = []
    rid = None
    topology_id = None
    try:
        for refused in ("", "create_vlan", ""):
            field_data = {"model": "test", "mock_fail_actions": refused}
            switches.append(await _create_switch(admin_client, template_id, field_data))
        near, between, far = (switch["id"] for switch in switches)
        for cable in (
            (d1["id"], "eth0", near, "1"),
            (near, "2", between, "1"),
            (between, "2", far, "2"),
            (d2["id"], "eth0", far, "1"),
        ):
            connections.append(await _connect(admin_client, *cable))
        topology_id = await _create_topology(admin_client, {"nodes": [], "edges": []})
        rid = (await _reserve(admin_client, [d1["id"], d2["id"]], topology_id))["id"]
        assert await _poll_active(admin_client, rid), "reservation never activated"
        saved = await _save_fork(admin_client, rid, _canvas_edge(d1["id"], d2["id"]))
        assert saved.status_code == 200, saved.text
        await _poll_applied(admin_client, rid, saved.json()["version_number"])
        ports = await _l2_rows(admin_client, rid, "1")
        assert [r["status"] for r in ports] == ["ACTIVE", "ACTIVE"], ports
        yield rid, switches[1]
    finally:
        await _end_with_switches_answering(admin_client, [rid] if rid else [], switches)
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
        for conn in connections:
            await admin_client.delete(f"/cabling/connections/{conn['id']}")
        for switch in switches:
            await delete_device_checked(admin_client, switch["id"])


# The retry tick runs once a minute, and the test waits for up to two of them.
@pytest.mark.timeout(300)
@pytest.mark.parametrize("channel", ["the_tick", "the_manual_retry"])
async def test_l2_vlan_refused_on_a_switch_between_is_created_without_a_save(
    base_url, admin_token, admin_client, fresh_devices, l2_switch_template, channel
):
    """WIRE-VLAN-15 and WIRE-STATUS-15, on a switch that refuses the VLAN once, and then again."""
    nats_err = await probe_nats()
    if nats_err:
        pytest.skip(nats_err)

    async def _created_there() -> list[dict]:
        runs = await _runs(admin_client, rid, "create_vlan")
        return [run for run in runs if run["device_id"] == between["id"]]

    async with _across_a_switch_that_refuses(
        admin_client, fresh_devices, l2_switch_template["id"]
    ) as (rid, between):
        # A row with no port is about the switch.
        (owed,) = await _l2_rows(admin_client, rid, None)
        assert (owed["switch_device_id"], owed["switch_name"]) == (between["id"], between["name"])
        assert (owed["status"], owed["retryable"]) == ("FAILED", True), owed
        assert owed["last_error"] == "create_vlan failed: the driver reported a failure"
        assert owed["attempts"] >= 3 and await _created_there() == []

        if channel == "the_manual_retry":
            # It goes on refusing: the retry asks the switch, and the row stays.
            again = await _poll_retry_l2(admin_client, rid, None, "still_failed")
            assert again is not None and again["attempts"] > owed["attempts"], again
        await _set_refused_actions(admin_client, between["id"], "")
        if channel == "the_manual_retry":
            resp = await admin_client.post(f"/reservations/{rid}/wiring/retry")
            assert resp.status_code == 200, resp.text
        gone = f"the VLAN was not created by {channel}"
        await _poll_l2_rows(admin_client, rid, None, lambda rows: rows == [], gone, timeout=150)
        (run,) = await _created_there()
        assert _vlan_of(run) == owed["vlan"]
        assert [r["status"] for r in await _l2_rows(admin_client, rid, "1")] == ["ACTIVE"] * 2

        # The end deletes what the retry created, as what the save did.
        await cancel_reservation_checked(admin_client, rid)
        deadline = asyncio.get_event_loop().time() + 60
        while len(deleted := await _delete_vlan_runs(admin_client, rid)) < 3:
            assert asyncio.get_event_loop().time() < deadline, deleted
            await asyncio.sleep(0.5)
        assert between["id"] in {run["device_id"] for run in deleted}


def _another_number(vlan: int) -> int:
    return vlan + 1 if vlan < 4000 else vlan - 1


# Two fork saves and a seeded row: past the suite's 30 s default on a loaded host.
@pytest.mark.timeout(180)
async def test_l2_one_save_removes_a_port_from_both_of_its_allocations(
    base_url, admin_token, admin_client, fresh_devices, l2_switch_template
):
    """Port 1 has an ACTIVE row on each of two allocations (issue #2203, WIRE-L2-2). One
    save without the port drives a removal from each number, and no row stays ACTIVE."""
    nats_err = await probe_nats()
    if nats_err:
        pytest.skip(nats_err)
    async with _one_port_joined(admin_client, fresh_devices, l2_switch_template["id"]) as stage:
        rid, switch_id, joined, save = stage
        second = _another_number(joined["vlan"])
        allocation, _row = _seed_row_on_a_second_allocation(
            rid, switch_id, "1", vlan=second, status="ACTIVE"
        )
        await save(wired=False)
        rows = await _l2_rows(admin_client, rid, "1")
        assert [r["status"] for r in rows] == ["RELEASED", "RELEASED"], rows
        removals = [
            r for r in await _runs(admin_client, rid, "remove_from_vlan") if r["port_a"] == "1"
        ]
        assert sorted(map(_vlan_of, removals)) == sorted([joined["vlan"], second]), removals
        await _poll_allocation_released(allocation)


# A fork save, a seeded row, and two retry polls: past the suite's 30 s default.
@pytest.mark.timeout(180)
async def test_l2_pending_join_beside_an_active_row_is_settled_by_the_retry(
    base_url, admin_token, admin_client, fresh_devices, l2_switch_template
):
    """Port 1 is ACTIVE on one allocation and has a pending join on another (issue #2176,
    WIRE-L2-8). The retry, manual or the background tick, settles the pending join and
    never drives its add, a later one removes the port from its number, and the spare
    allocation is released. The ACTIVE row is untouched throughout."""
    nats_err = await probe_nats()
    if nats_err:
        pytest.skip(nats_err)
    async with _one_port_joined(admin_client, fresh_devices, l2_switch_template["id"]) as stage:
        rid, switch_id, joined, save = stage
        second = _another_number(joined["vlan"])
        allocation, row = _seed_row_on_a_second_allocation(
            rid, switch_id, "1", vlan=second, status="FAILED"
        )
        await _poll_retry_l2(admin_client, rid, "1", "released", failed_row_id=row)
        rows = await _l2_rows(admin_client, rid, "1")
        assert {r["id"]: r["status"] for r in rows} == {joined["id"]: "ACTIVE", row: "RELEASED"}
        await _poll_allocation_released(allocation)

        def of_the_second(runs: list[dict]) -> list[dict]:
            return [r for r in runs if r["port_a"] == "1" and _vlan_of(r) == second]

        assert len(of_the_second(await _runs(admin_client, rid, "remove_from_vlan"))) == 1
        for status in ("SUCCESS", "FAILED"):
            assert not of_the_second(await _runs(admin_client, rid, "add_to_vlan", status))
        # The next full reconcile finds nothing left to settle.
        await save(wired=True)
        live = [r for r in await _l2_rows(admin_client, rid, "1") if r["status"] != "RELEASED"]
        assert [(r["id"], r["status"]) for r in live] == [(joined["id"], "ACTIVE")], live
        assert len(of_the_second(await _runs(admin_client, rid, "remove_from_vlan"))) == 1


# Two pairs on two switches, a cable removed, and two retry polls: past the suite's 30 s
# default.
@pytest.mark.timeout(240)
async def test_l2_pending_join_moves_to_the_allocation_that_reaches_its_switch(
    base_url, admin_token, admin_client, fresh_devices, l2_switch_template
):
    """One reservation, DUTs 1 and 3 on switch A and DUTs 2 and 4 on switch B, a cable between
    A and B, so one allocation (WIRE-RETRY-32). A refuses the joins, so ports 1 and 3 are
    pending on it. The cable is removed, and the allocation is written to list B alone, as the
    unit tests stage it. With the knob cleared the retry joins A's ports on an allocation of
    A's own component, on the rows they had, and settles the rows that owe the removal from
    the first one. B's ports stay where they are."""
    nats_err = await probe_nats()
    if nats_err:
        pytest.skip(nats_err)
    d1, d2, d3, d4 = await fresh_devices(4)
    sw_a = await _create_switch(
        admin_client,
        l2_switch_template["id"],
        {"model": "test", "mock_fail_actions": "add_to_vlan"},
    )
    sw_b = await _create_switch(admin_client, l2_switch_template["id"], {"model": "test"})
    connections = []
    rid = None
    topology_id = None
    try:
        for dut, switch, port in (
            (d1, sw_a, "1"),
            (d3, sw_a, "3"),
            (d2, sw_b, "2"),
            (d4, sw_b, "4"),
        ):
            connections.append(await _connect(admin_client, dut["id"], "eth0", switch["id"], port))
        between = await _connect(admin_client, sw_a["id"], "48", sw_b["id"], "48")
        connections.append(between)
        topology_id = await _create_topology(admin_client, {"nodes": [], "edges": []})
        devices = [d["id"] for d in (d1, d2, d3, d4, sw_a, sw_b)]
        rid = (await _reserve(admin_client, devices, topology_id))["id"]
        assert await _poll_active(admin_client, rid), "reservation never activated"
        saved = await _save_fork(
            admin_client, rid, _canvas_edges((d1["id"], d3["id"]), (d2["id"], d4["id"]))
        )
        assert saved.status_code == 200, saved.text
        await _poll_applied(admin_client, rid, saved.json()["version_number"])

        pending = {port: (await _l2_rows(admin_client, rid, port))[0] for port in ("1", "3")}
        (member,) = await _l2_rows(admin_client, rid, "2")
        first = member["vlan_assignment_id"]
        assert member["status"] == "ACTIVE", member
        for row in pending.values():
            assert (row["status"], row["intended"]) == ("FAILED", "ACTIVE"), row
            assert row["vlan_assignment_id"] == first, "two allocations in one component"

        listed = f"""'["{sw_b["id"]}"]'"""
        _written(
            _psql(
                f"UPDATE execution.vlan_assignments SET switch_device_ids = {listed}, "
                f"defined_switch_ids = {listed}, created_switch_ids = {listed} "
                f"WHERE id = '{first}'"
            ),
            "listing switch B alone",
        )
        removed = await admin_client.delete(f"/cabling/connections/{between['id']}")
        assert removed.status_code in (200, 204), removed.text
        connections.remove(between)

        await _set_refused_actions(admin_client, sw_a["id"], "")
        for port, row in pending.items():
            joined = await _poll_retry_l2(
                admin_client, rid, port, "reconnected", failed_row_id=row["id"]
            )
            assert joined is not None and joined["status"] == "ACTIVE", joined
            # The pass after the one that moved the join settles the removal it left owed.
            await admin_client.post(f"/reservations/{rid}/wiring/retry")
            rows = await _poll_l2_rows(
                admin_client,
                rid,
                port,
                lambda found: sorted(r["status"] for r in found) == ["ACTIVE", "RELEASED"],
                f"port {port} ACTIVE on one row and its removal settled on another",
            )
            (now,) = [r for r in rows if r["status"] == "ACTIVE"]
            (left,) = [r for r in rows if r["status"] == "RELEASED"]
            assert now["id"] == row["id"] and now["vlan_assignment_id"] != first, rows
            assert left["vlan_assignment_id"] == first, rows
        (still,) = await _l2_rows(admin_client, rid, "2")
        assert (still["id"], still["status"]) == (member["id"], "ACTIVE"), still
        assert still["vlan_assignment_id"] == first, still
    finally:
        await _end_with_switches_answering(admin_client, [rid] if rid else [], [sw_a, sw_b])
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
        for conn in connections:
            await admin_client.delete(f"/cabling/connections/{conn['id']}")
        await delete_device_checked(admin_client, sw_a["id"])
        await delete_device_checked(admin_client, sw_b["id"])


@contextmanager
def _every_number_assigned(switch_id: str):
    """Every VLAN number of the switch's component is assigned inside the block: one ACTIVE
    allocation on each, all of one reservation id that exists nowhere else, written and
    removed in one statement each. The removal runs however the block ends."""
    filler = uuid.uuid4()
    try:
        _written(
            _psql(
                "INSERT INTO execution.vlan_assignments (id, reservation_id, fabric_id, vlan_id, "
                "switch_device_ids, defined_switch_ids, created_switch_ids, status, created_at) "
                f"SELECT gen_random_uuid(), '{filler}', '{uuid.uuid4()}', n, "
                f"'[\"{switch_id}\"]', '[]', '[]', 'ACTIVE', now() "
                "FROM generate_series(2, 4094) AS n"
            ),
            "assigning every number",
        )
        yield
    finally:
        _written(
            _psql(f"DELETE FROM execution.vlan_assignments WHERE reservation_id = '{filler}'"),
            "removing the assigned numbers",
        )


@pytest.mark.timeout(180)
async def test_l2_save_refused_a_number_applies_the_rest_and_the_retry_joins_later(
    base_url, admin_token, admin_client, fresh_devices, l2_switch_template
):
    """DUTs 1 and 3 on switch A, DUTs 2 and 4 on switch B, no cable between A and B. Save 1
    wires B's pair. With no number free in A's component, save 2 drops B's pair and wires
    A's."""
    nats_err = await probe_nats()
    if nats_err:
        pytest.skip(nats_err)
    d1, d2, d3, d4 = await fresh_devices(4)
    sw_a = await _create_switch(admin_client, l2_switch_template["id"], {"model": "test"})
    sw_b = await _create_switch(admin_client, l2_switch_template["id"], {"model": "test"})
    connections = []
    rid = None
    topology_id = None
    try:
        for dut, switch, port in (
            (d1, sw_a, "1"),
            (d3, sw_a, "3"),
            (d2, sw_b, "2"),
            (d4, sw_b, "4"),
        ):
            connections.append(await _connect(admin_client, dut["id"], "eth0", switch["id"], port))
        topology_id = await _create_topology(admin_client, {"nodes": [], "edges": []})
        devices = [d["id"] for d in (d1, d2, d3, d4, sw_a, sw_b)]
        rid = (await _reserve(admin_client, devices, topology_id))["id"]
        assert await _poll_active(admin_client, rid), "reservation never activated"

        async def save(pair) -> None:
            saved = await _save_fork(admin_client, rid, _canvas_edges(pair))
            assert saved.status_code == 200, saved.text
            await _poll_applied(admin_client, rid, saved.json()["version_number"])

        await save((d2["id"], d4["id"]))
        (on_b,) = await _l2_rows(admin_client, rid, "2")
        assert on_b["status"] == "ACTIVE", on_b
        with _every_number_assigned(sw_a["id"]):
            await save((d1["id"], d3["id"]))

            for port in ("2", "4"):
                (left,) = await _l2_rows(admin_client, rid, port)
                assert left["status"] == "RELEASED", left
            refused = {}
            for port in ("1", "3"):
                (refused[port],) = await _l2_rows(admin_client, rid, port)
                row = refused[port]
                assert (row["status"], row["intended"], row["vlan"]) == (
                    "FAILED",
                    "ACTIVE",
                    None,
                ), row
                assert row["last_error"] == "no free VLAN number in the switch's cabling component"
            assert {r["port_a"] for r in await _runs(admin_client, rid, "add_to_vlan")} == {
                "2",
                "4",
            }

        for port, row in refused.items():
            joined = await _poll_retry_l2(
                admin_client, rid, port, "reconnected", failed_row_id=row["id"]
            )
            assert joined is not None, f"port {port} was not joined once a number was free"
    finally:
        if rid:
            await cancel_reservation_checked(admin_client, rid)
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
        for conn in connections:
            await admin_client.delete(f"/cabling/connections/{conn['id']}")
        await delete_device_checked(admin_client, sw_a["id"])
        await delete_device_checked(admin_client, sw_b["id"])
