"""The wiring retry tick settles what an ended reservation holds and owes nothing for, on a
running stack (issues #2563 and #2527, WIRE-RETRY-33).

A pass that is cut off between the last port's removal and the release of the VLAN number
cannot be staged from outside, so the test ends a reservation in the ordinary way and then
puts back in Postgres what such a cut leaves: the allocation `ACTIVE`, with its VLAN created on
the switch, and no row that names it. Beside it goes a pending join that names no allocation,
as the upgrade to migration 0036 may leave one. The tick of the running execution service,
which nothing here calls, releases the first, deletes its VLAN, and settles the second.

An allocation of a reservation that has not ended is put beside them and stays.

Requires a running stack with NATS reachable from the host; it waits for one tick
(`WIRING_RETRY_INTERVAL_SECONDS`, 60 by default).
"""

from __future__ import annotations

import asyncio
import uuid

import pytest

from ._nats_helpers import probe_nats
from ._reservation_teardown import cancel_reservation_checked
from ._topology_teardown import delete_topology_checked
from .conftest import _psql
from .test_admin_settles_a_wiring_row import l2_switch  # noqa: F401  (a fixture)
from .test_ledger_teardown import _connect, _wiring_status
from .test_vlan_assignment import (
    _canvas_edge,
    _create_reservation,
    _create_topology,
    _poll_active,
    _poll_success_runs,
    _vlan_of,
)

pytestmark = pytest.mark.asyncio

NIL = uuid.UUID(int=0)


def _sql(statement: str) -> str:
    answer = _psql(statement, tuples_only=True)
    assert answer.returncode == 0, (answer.stdout, answer.stderr)
    return answer.stdout.strip()


def _allocation(reservation_id: str) -> str:
    """The reservation's allocation as "status|defined switches"."""
    return _sql(
        "SELECT status, defined_switch_ids FROM execution.vlan_assignments "
        f"WHERE reservation_id = '{reservation_id}'"
    )


async def _until(read, wanted, *, timeout: float):
    deadline = asyncio.get_event_loop().time() + timeout
    while (seen := read()) != wanted and asyncio.get_event_loop().time() < deadline:
        await asyncio.sleep(1)
    return seen


@pytest.mark.timeout(240)
async def test_the_tick_settles_what_a_cut_off_pass_left_of_an_ended_reservation(
    admin_client,
    l2_switch,  # noqa: F811
    fresh_devices,
):
    nats_err = await probe_nats()
    if nats_err:
        pytest.skip(nats_err)
    switch_id, (dut,) = l2_switch["id"], await fresh_devices(1)
    rid = topology_id = None
    live, join = str(uuid.uuid4()), str(uuid.uuid4())
    try:
        await _connect(admin_client, dut["id"], "eth0", switch_id, "1")
        topology_id = await _create_topology(admin_client, _canvas_edge(dut["id"], switch_id))
        booked = await _create_reservation(admin_client, [dut["id"], switch_id], topology_id)
        rid = booked["id"]
        assert await _poll_active(admin_client, rid), "the reservation never activated"
        joined = await _poll_success_runs(admin_client, rid, "add_to_vlan")
        assert joined, "it never joined"
        await cancel_reservation_checked(admin_client, rid)
        deleted = await _poll_success_runs(admin_client, rid, "delete_vlan")
        assert len(deleted) == 1, "the teardown never deleted the VLAN"
        released = await _until(lambda: _allocation(rid), "RELEASED|[]", timeout=20)
        assert released == "RELEASED|[]"

        # Read by the statement that writes it: a tick may come right after.
        left = _sql(
            "INSERT INTO execution.vlan_assignments (id, reservation_id, fabric_id, vlan_id, "
            "switch_device_ids, defined_switch_ids, created_switch_ids, status) VALUES "
            f"('{uuid.uuid4()}', '{live}', '{uuid.uuid4()}', 4000, '[]', '[]', '[]', 'ACTIVE'); "
            "INSERT INTO execution.l2_port_assignments (id, reservation_id, switch_device_id, "
            "port, vlan_assignment_id, status, intended, attempts, last_error) VALUES "
            f"('{join}', '{rid}', '{switch_id}', '2', '{NIL}', 'FAILED', 'ACTIVE', 1, 'boom'); "
            "UPDATE execution.vlan_assignments SET status = 'ACTIVE', released_at = NULL, "
            f"defined_switch_ids = '[\"{switch_id}\"]', created_switch_ids = '[\"{switch_id}\"]' "
            f"WHERE reservation_id = '{rid}' RETURNING status, defined_switch_ids"
        )
        assert f'ACTIVE|["{switch_id}"]' in left.splitlines()

        settled = await _until(lambda: _allocation(rid), "RELEASED|[]", timeout=150)

        assert settled == "RELEASED|[]", "no tick released the number"
        assert _allocation(live) == "ACTIVE|[]"
        deleted = await _poll_success_runs(admin_client, rid, "delete_vlan")
        assert [_vlan_of(run) for run in deleted] == [_vlan_of(joined[0])] * 2
        assert len(await _poll_success_runs(admin_client, rid, "add_to_vlan")) == 1
        rows = (await _wiring_status(admin_client, rid))["connections"]
        (row,) = [row for row in rows if row["id"] == join]
        assert (row["status"], row["settled_by_hand"]) == ("RELEASED", False)
        assert row["last_error"].endswith("the reservation has ended; it was: boom")
    finally:
        _sql(f"DELETE FROM execution.vlan_assignments WHERE reservation_id = '{live}'")
        if rid:
            await cancel_reservation_checked(admin_client, rid)
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
