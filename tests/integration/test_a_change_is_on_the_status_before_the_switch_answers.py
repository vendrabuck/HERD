"""The wiring status of a port pair while its switch is being asked (WIRE-STEP-1, WIRE-STATUS-4),
on the running stack. The Layer 2 join: test_l2_reconcile.py.

The mock Layer 1 switch takes seconds for each call. The pair is listed, in progress, before the
switch has answered its connect, and again before it has answered its disconnect; neither reads
as an attempt that failed. A pair that is put back while it is being disconnected is connected
in the end.
"""

import asyncio

import pytest

from ._device_teardown import delete_device_checked
from ._nats_helpers import probe_nats
from ._reservation_teardown import cancel_reservation_checked
from ._topology_teardown import delete_topology_checked
from .test_wiring_changed_reconcile import (
    _canvas_edge,
    _connect,
    _create_switch_fd,
    _create_topology,
    _poll_active,
    _reserve,
    _wiring_status,
    l1_driver,  # noqa: F401 - the template fixture's own fixture
    l1_template,  # noqa: F401 - a fixture
)

pytestmark = pytest.mark.asyncio

SLOW = {"model": "test", "mock_sleep_ms": "3000"}


async def _save(client, reservation_id: str, canvas: dict) -> int:
    saved = await client.post(
        f"/reservations/{reservation_id}/fork/save", json={"canvas_data": canvas}
    )
    assert saved.status_code == 200, saved.text
    return saved.json()["version_number"]


async def _until(client, reservation_id: str, holds, timeout: float = 90.0) -> dict:
    """The first answer whose rows `holds`; every row seen on the way is no failed attempt."""
    deadline = asyncio.get_event_loop().time() + timeout
    while True:
        status = await _wiring_status(client, reservation_id)
        rows = status["connections"]
        for row in rows:
            assert row["attempts"] == 0, row
            assert row["status"] != "FAILED" or row["in_progress"], row
        if holds(rows):
            return status
        assert asyncio.get_event_loop().time() < deadline, rows
        await asyncio.sleep(0.2)


def _being_driven(intended: str):
    return lambda rows: any(r["in_progress"] and r["intended"] == intended for r in rows)


def _live(rows) -> list[str]:
    return [r["status"] for r in rows if r["status"] != "RELEASED"]


@pytest.mark.timeout(300)
async def test_a_pair_is_listed_while_its_switch_is_being_asked(
    admin_client,
    l1_template,  # noqa: F811
    fresh_devices,
):
    nats_err = await probe_nats()
    if nats_err:
        pytest.skip(nats_err)
    switch = await _create_switch_fd(admin_client, l1_template["id"], SLOW)
    duts = await fresh_devices(2)
    connections, reservation_id, topology_id = [], None, None
    empty = {"nodes": [], "edges": []}
    try:
        for dut, port in zip(duts, ("p1", "p2"), strict=True):
            connections.append(await _connect(admin_client, dut["id"], switch["id"], port))
        topology_id = await _create_topology(admin_client, empty)
        reservation = await _reserve(admin_client, [d["id"] for d in duts], topology_id)
        reservation_id = reservation["id"]
        assert await _poll_active(admin_client, reservation_id), "reservation never activated"
        wired = _canvas_edge(duts[0]["id"], duts[1]["id"])

        await _save(admin_client, reservation_id, wired)
        status = await _until(admin_client, reservation_id, _being_driven("ACTIVE"))
        (row,) = status["connections"]
        assert {row["port_a"], row["port_b"]} == {"p1", "p2"} and row["retryable"] is True
        await _until(admin_client, reservation_id, lambda rows: _live(rows) == ["ACTIVE"])

        await _save(admin_client, reservation_id, empty)
        status = await _until(admin_client, reservation_id, _being_driven("RELEASED"))
        assert [r["id"] for r in status["connections"]] == [row["id"]]

        # Put back while the switch is being asked to take it apart.
        version = await _save(admin_client, reservation_id, wired)
        status = await _until(
            admin_client,
            reservation_id,
            lambda rows: _live(rows) == ["ACTIVE"] and len(rows) == 2,
            timeout=180.0,
        )
        assert status["last_applied_fork_version"] in (version - 1, version)
    finally:
        await admin_client.put(
            f"/inventory/devices/{switch['id']}", json={"field_data": {"model": "test"}}
        )
        if reservation_id:
            await cancel_reservation_checked(admin_client, reservation_id)
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
        for conn in connections:
            await admin_client.delete(f"/cabling/connections/{conn['id']}")
        await delete_device_checked(admin_client, switch["id"])
