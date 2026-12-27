"""An admin settles by hand a wiring row an ended reservation still holds, on a running
stack (issues #2177 and #2191, WIRE-RETRY-27 to WIRE-RETRY-30).

`POST /execution/reservations/{id}/wiring/{layer}/{row_id}/settle` through Traefik:

- the gate and the refusal of a reservation that has not ended, as the admin re-drive's
  file does (`test_wiring_pinned_release_redrive.py`);
- a reservation ends while its switch refuses `remove_from_vlan` (the mock driver's
  failure knob), so its membership row stays FAILED and its VLAN number held. An admin
  settles the row, and the number is assigned to the next reservation that prefers it;
- the same, with the switch then uncabled and deleted from inventory: the row and its
  number are settled though no switch is left to ask.

The pinned pending join of #2191 is covered by the unit and live-Postgres suites
(`services/execution/tests/test_admin_settles_a_wiring_row.py`): no stack helper breaks a
driver package that has already been loaded and accepted.

Requires a running stack with NATS reachable from the host.
"""

from __future__ import annotations

import uuid

import httpx
import pytest

from ._device_teardown import (
    delete_device_checked,
    delete_devices_checked,
    remove_device_connections,
)
from ._nats_helpers import probe_nats
from ._topology_teardown import delete_topology_checked
from ._wiring_retry import retire_failed_rows_from_the_tick
from .conftest import _psql
from .test_ledger_teardown import (
    _admin_session_client,
    _connect,
    _create_switch,
    _create_template,
    _upload_driver,
    _wiring_status,
)
from .test_vlan_assignment import (
    _canvas_edge,
    _create_reservation,
    _create_topology,
    _poll_active,
    _poll_success_runs,
    _vlan_of,
)

pytestmark = pytest.mark.asyncio

NOT_ENDED_DETAIL = (
    "Reservation wiring is not frozen; a wiring row is settled by hand only after the "
    "reservation has ended"
)
REASON = "integration test: the mock switch has no port in the VLAN"


def _path(reservation_id: str, row_id: str, layer: str = "l2") -> str:
    return f"/execution/reservations/{reservation_id}/wiring/{layer}/{row_id}/settle"


def _body(token: str = "0" * 64) -> dict:
    return {"reason": REASON, "settle_token": token}


async def test_an_admin_is_refused_with_409_for_a_reservation_that_has_not_ended(admin_client):
    resp = await admin_client.post(_path(str(uuid.uuid4()), str(uuid.uuid4())), json=_body())
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == NOT_ENDED_DETAIL


async def test_a_user_is_refused_with_403(user_client):
    resp = await user_client.post(_path(str(uuid.uuid4()), str(uuid.uuid4())), json=_body())
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == "Admin or superadmin role required"


async def test_no_token_is_refused_with_401(base_url):
    async with httpx.AsyncClient(base_url=base_url, verify=False, timeout=30.0) as client:
        resp = await client.post(_path(str(uuid.uuid4()), str(uuid.uuid4())), json=_body())
    assert resp.status_code == 401, resp.text


@pytest.fixture
async def l2_switch(base_url, admin_token):
    """A mock L2 switch whose driver can be told to fail an action. Not exclusive, as the
    seeded L2 switches are: one test books it into two overlapping reservations."""
    async with _admin_session_client(base_url, admin_token) as client:
        driver = await _upload_driver(client, "mock_l2", "Layer 2 Switch")
        template = await _create_template(client, driver["id"], "MockL2Settle", exclusive=False)
        switch = await _create_switch(client, template["id"], "l2settle", {"model": "t"})
        yield switch
        await delete_device_checked(client, switch["id"])
        await client.delete(f"/inventory/templates/{template['id']}")
        await client.delete(f"/inventory/drivers/{driver['id']}")


async def _fail(client, switch_id: str, actions: str) -> None:
    resp = await client.put(
        f"/inventory/devices/{switch_id}",
        json={"field_data": {"model": "t", "mock_fail_actions": actions}},
    )
    assert resp.status_code == 200, resp.text


async def _end_with_the_removal_refused(client, reservation_id: str, switch_id: str) -> None:
    """End the reservation while the switch refuses the removal, and push its row past the
    tick's attempts cap, so no pass holds the row when the admin settles it."""
    await _fail(client, switch_id, "remove_from_vlan")
    cancelled = await client.delete(f"/reservations/{reservation_id}")
    assert cancelled.status_code == 204, cancelled.text
    assert await retire_failed_rows_from_the_tick(client, reservation_id), (
        "the refused removal never passed the tick's attempts cap"
    )


async def _settle(client, reservation_id: str) -> tuple[dict, dict]:
    """Settle the reservation's one FAILED row; (the answer, the row's status after)."""
    rows = (await _wiring_status(client, reservation_id))["connections"]
    (failed,) = [row for row in rows if row["status"] == "FAILED"]
    assert (failed["layer"], failed["intended"]) == ("l2", "RELEASED"), failed
    resp = await client.post(
        _path(reservation_id, failed["id"]), json=_body(failed["settle_token"]), timeout=60.0
    )
    assert resp.status_code == 200, resp.text
    after = (await _wiring_status(client, reservation_id))["connections"]
    (row,) = [row for row in after if row["id"] == failed["id"]]
    return resp.json(), row


@pytest.mark.timeout(150)
async def test_a_settled_row_s_number_is_assigned_to_the_next_reservation_that_prefers_it(
    admin_client, l2_switch, fresh_devices
):
    """A holds the number B prefers (moved onto it in Postgres, as test_vlan_assignment.py
    does). A ends with its removal refused; once the row is settled B is assigned the
    number."""
    nats_err = await probe_nats()
    if nats_err:
        pytest.skip(nats_err)
    switch_id = l2_switch["id"]
    dut_a, dut_b = await fresh_devices(2)
    reservations, topologies = [], []
    try:
        await _connect(admin_client, dut_a["id"], "eth0", switch_id, "1")
        await _connect(admin_client, dut_b["id"], "eth0", switch_id, "2")
        for dut in (dut_a, dut_b):
            topologies.append(
                await _create_topology(admin_client, _canvas_edge(dut["id"], switch_id))
            )
        a = await _create_reservation(admin_client, [dut_a["id"], switch_id], topologies[0])
        reservations.append(a["id"])
        assert await _poll_active(admin_client, a["id"]), "A never activated"
        assert await _poll_success_runs(admin_client, a["id"], "add_to_vlan"), "A never joined"
        b = await _create_reservation(
            admin_client, [dut_b["id"], switch_id], topologies[1], start_offset_s=900.0
        )
        reservations.append(b["id"])
        preferred = (uuid.UUID(b["id"]).int % 4093) + 2
        moved = _psql(
            f"UPDATE execution.vlan_assignments SET vlan_id = {preferred} "
            f"WHERE reservation_id = '{a['id']}' AND status = 'ACTIVE'"
        )
        assert moved.returncode == 0 and "UPDATE 1" in moved.stdout, (moved.stdout, moved.stderr)

        await _end_with_the_removal_refused(admin_client, a["id"], switch_id)
        answer, row = await _settle(admin_client, a["id"])

        assert (answer["outcome"], answer["allocation_check"]) == ("settled", "done")
        (allocation,) = answer["allocations"]
        assert (allocation["vlan_id"], allocation["released"]) == (preferred, True)
        assert allocation["defined_on"] == []
        assert (row["status"], row["settled_by_hand"]) == ("RELEASED", True)
        assert REASON in row["last_error"]

        await _fail(admin_client, switch_id, "")
        due = _psql(
            "UPDATE reservations.reservations SET start_time = now() "
            f"WHERE id = '{b['id']}' AND status = 'PENDING'"
        )
        assert due.returncode == 0 and "UPDATE 1" in due.stdout, (due.stdout, due.stderr)
        assert await _poll_active(admin_client, b["id"]), "B never activated"
        joined = await _poll_success_runs(admin_client, b["id"], "add_to_vlan")
        assert joined, "B never joined a VLAN"
        assert _vlan_of(joined[0]) == preferred
    finally:
        await _fail(admin_client, switch_id, "")
        for rid in reservations:
            await admin_client.delete(f"/reservations/{rid}")
        for topology_id in topologies:
            await delete_topology_checked(admin_client, topology_id)


@pytest.mark.timeout(120)
async def test_a_row_whose_switch_was_deleted_is_settled(admin_client, l2_switch, fresh_devices):
    """The teardown contract's order: cables first, then the switch. The VLAN definition is
    reported as left on the switch, since nothing could delete it."""
    nats_err = await probe_nats()
    if nats_err:
        pytest.skip(nats_err)
    switch_id = l2_switch["id"]
    (dut,) = await fresh_devices(1)
    rid = topology_id = None
    try:
        await _connect(admin_client, dut["id"], "eth0", switch_id, "1")
        topology_id = await _create_topology(admin_client, _canvas_edge(dut["id"], switch_id))
        booked = await _create_reservation(admin_client, [dut["id"], switch_id], topology_id)
        rid = booked["id"]
        assert await _poll_active(admin_client, rid), "the reservation never activated"
        assert await _poll_success_runs(admin_client, rid, "add_to_vlan"), "it never joined"
        await _end_with_the_removal_refused(admin_client, rid, switch_id)
        await remove_device_connections(admin_client, switch_id)
        await delete_devices_checked(admin_client, [switch_id])

        answer, row = await _settle(admin_client, rid)

        (allocation,) = answer["allocations"]
        assert (allocation["released"], allocation["defined_on"]) == (True, [switch_id])
        assert (row["status"], row["settled_by_hand"]) == ("RELEASED", True)
    finally:
        if rid:
            await admin_client.delete(f"/reservations/{rid}")
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
