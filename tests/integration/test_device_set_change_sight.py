"""A regular user changes the devices of their reservation while a device they keep is
hidden from them, on a running stack (issue #2281, RES-PATCH-7).

The session's regular user books two cabled devices, and an admin then takes one out of
the device group that showed it to them. They still take the other off (as Edit
Resources does, and as a live-edit Commit does, the fork saved first), and add one they
can see. An added device they cannot see is refused in the words an id no device has
gets, and nothing changes.

Teardown contract (docs/specs/TESTING.md): the reservation is cancelled, then its
topology, the cable, and the groups go, before the device fixtures are torn down.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from ._topology_teardown import delete_topology_checked

pytestmark = pytest.mark.asyncio

NO_ACCESS = {"detail": "You do not have access to one or more requested devices"}


def _canvas(*device_ids: str) -> dict:
    """The devices, each joined to the next by a line."""
    return {
        "nodes": [
            {"id": f"n{i}", "data": {"device": {"id": device_id}}}
            for i, device_id in enumerate(device_ids)
        ],
        "edges": [
            {
                "id": f"e{i}",
                "source": f"n{i}",
                "target": f"n{i + 1}",
                "data": {"layer": "L1", "isProposal": False},
            }
            for i in range(len(device_ids) - 1)
        ],
    }


@pytest.fixture
async def hidden_after_booking(admin_client, user_client, fresh_devices):
    """An ACTIVE reservation, the regular user's, of `kept`, which they can no longer
    see, and `leaving`; beside it `visible`, which they can see, and `never`, which no
    device group showed them. Its fork wires the line between its two devices."""
    kept, leaving, visible, never = (d["id"] for d in await fresh_devices(4))
    user_id = (await user_client.get("/auth/me")).json()["id"]
    suffix = uuid.uuid4().hex[:8]
    undo: list[str] = []
    topology_id = reservation_id = None

    async def made(client, path: str, body: dict, delete_path: str | None = None) -> dict:
        resp = await client.post(path, json=body)
        assert resp.status_code // 100 == 2, f"{path}: {resp.status_code} {resp.text}"
        answer = resp.json() if resp.content else {}
        if delete_path:
            undo.append(f"{delete_path}/{answer['id']}")
        return answer

    try:
        # Before the groups: a cable between devices whose groups share none is refused
        # when it is made (TOPO-BOUND-1), and a new device shares the default group.
        await made(
            admin_client,
            "/cabling/connections",
            {
                "device_a_id": kept,
                "port_a": "eth0",
                "device_b_id": leaving,
                "port_b": "eth0",
                "connection_type": "L1",
            },
            "/cabling/connections",
        )
        user_group = (
            await made(
                admin_client, "/auth/groups", {"name": f"int-2281-ug-{suffix}"}, "/auth/groups"
            )
        )["id"]
        await made(admin_client, f"/auth/groups/{user_group}/members/bulk", {"user_ids": [user_id]})
        groups = "/inventory/device-groups"
        for name, devices in (("stays", [leaving, visible]), ("goes", [kept])):
            group = (
                await made(admin_client, groups, {"name": f"int-2281-{name}-{suffix}"}, groups)
            )["id"]
            await made(admin_client, f"{groups}/{group}/devices/bulk", {"device_ids": devices})
            await made(
                admin_client,
                f"{groups}/{group}/permissions/bulk",
                {"user_group_ids": [user_group]},
            )
        topology_id = (
            await made(user_client, "/cabling/topologies", {"name": f"int-2281-{suffix}"})
        )["id"]
        drawn = await user_client.put(
            f"/cabling/topologies/{topology_id}", json={"canvas_data": _canvas(kept, leaving)}
        )
        assert drawn.status_code == 200, drawn.text
        now = datetime.now(timezone.utc)
        reservation = await made(
            user_client,
            "/reservations/",
            {
                "device_ids": [kept, leaving],
                "topology_id": topology_id,
                "purpose": f"sight of a kept device {suffix}",
                "start_time": now.isoformat(),
                "end_time": (now + timedelta(hours=1)).isoformat(),
            },
        )
        reservation_id = reservation["id"]
        assert reservation["status"] == "ACTIVE", reservation
        fork = await user_client.get(f"/reservations/{reservation_id}/fork")
        assert len(fork.json()["connections"]) == 1, fork.text

        # The last group made is the one that shows `kept`.
        hidden = await admin_client.delete(f"{groups}/{group}")
        assert hidden.status_code == 204, hidden.text
        undo.remove(f"{groups}/{group}")
        read = await user_client.get(f"/inventory/devices/{kept}")
        assert read.status_code == 404, read.text
        yield reservation_id, kept, leaving, visible, never
    finally:
        if reservation_id is not None:
            await user_client.delete(f"/reservations/{reservation_id}")
        if topology_id is not None:
            await delete_topology_checked(user_client, topology_id)
        for path in reversed(undo):
            await admin_client.delete(path)


@pytest.mark.timeout(90)
@pytest.mark.parametrize("saves_the_fork_first", [False, True], ids=["edit_resources", "live_edit"])
async def test_a_device_leaves_while_the_one_kept_is_hidden(
    admin_client, user_client, hidden_after_booking, saves_the_fork_first
):
    rid, kept, leaving, _visible, _never = hidden_after_booking
    if saves_the_fork_first:
        saved = await user_client.post(
            f"/reservations/{rid}/fork/save", json={"canvas_data": _canvas(kept)}
        )
        assert saved.status_code == 200, saved.text
    resp = await user_client.patch(f"/reservations/{rid}", json={"device_ids": [kept]})
    assert resp.status_code == 200, resp.text
    assert resp.json()["device_ids"] == [kept]
    fork = (await user_client.get(f"/reservations/{rid}/fork")).json()
    assert fork["connections"] == []
    left = await admin_client.get(f"/inventory/devices/{leaving}")
    assert left.json()["status"] == "AVAILABLE", left.text
    # The device kept is still booked, and still hidden.
    held = await admin_client.get(f"/inventory/devices/{kept}")
    assert held.json()["status"] == "RESERVED", held.text
    assert (await user_client.get(f"/inventory/devices/{kept}")).status_code == 404


@pytest.mark.timeout(90)
async def test_only_a_device_that_is_added_must_be_visible(
    admin_client, user_client, hidden_after_booking
):
    rid, kept, leaving, visible, never = hidden_after_booking
    for added in (never, str(uuid.uuid4())):
        refused = await user_client.patch(
            f"/reservations/{rid}", json={"device_ids": [kept, leaving, added]}
        )
        assert (refused.status_code, refused.json()) == (403, NO_ACCESS)
    row = (await user_client.get(f"/reservations/{rid}")).json()
    assert set(row["device_ids"]) == {kept, leaving}
    untouched = await admin_client.get(f"/inventory/devices/{never}")
    assert untouched.json()["status"] == "AVAILABLE", untouched.text

    added = await user_client.patch(
        f"/reservations/{rid}", json={"device_ids": [kept, leaving, visible]}
    )
    assert added.status_code == 200, added.text
    assert set(added.json()["device_ids"]) == {kept, leaving, visible}


@pytest.mark.timeout(90)
async def test_a_commit_takes_a_device_off_while_one_the_canvas_does_not_draw_is_hidden(
    admin_client, user_client, hidden_after_booking
):
    """What a live-edit Commit sends when the kept, hidden device is booked and not on
    the canvas: the save of the canvas, then the PATCH that names it with the devices the
    canvas draws. First the canvas swaps it for one the owner can see, then `leaving` is
    taken off."""
    rid, kept, leaving, visible, _never = hidden_after_booking

    async def patch(*device_ids: str) -> None:
        resp = await user_client.patch(
            f"/reservations/{rid}", json={"device_ids": list(device_ids)}
        )
        assert resp.status_code == 200, resp.text
        assert set(resp.json()["device_ids"]) == set(device_ids)

    async def save(*device_ids: str) -> None:
        canvas = {**_canvas(*device_ids), "edges": []}
        resp = await user_client.post(
            f"/reservations/{rid}/fork/save", json={"canvas_data": canvas}
        )
        assert resp.status_code == 200, resp.text

    await patch(kept, leaving, visible)
    await save(leaving, visible)
    await save(visible)
    await patch(kept, visible)
    left = await admin_client.get(f"/inventory/devices/{leaving}")
    assert left.json()["status"] == "AVAILABLE", left.text
    held = await admin_client.get(f"/inventory/devices/{kept}")
    assert held.json()["status"] == "RESERVED", held.text
