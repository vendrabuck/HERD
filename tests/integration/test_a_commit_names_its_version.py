"""Two people commit one reservation's wiring, on a running stack (issue #2387,
TOPO-ORDER-4).

The owner, a regular user, and an admin both read version 1, and each request goes through
reservations to cabling, and its wiring on to execution. The second Commit is refused with
what it would release, and nothing is released. Then the admin goes on in each of the two
ways the editor offers: Reload, which takes the owner's version, and Overwrite, which
releases the lines on the list and no other, in the fork and on the switch. Two Commits sent
at the same moment store one. A caller that names no version is stored as before.

The switch is the mock Layer 1 one, so the wiring is real to execution and to nothing else.

Teardown contract (docs/specs/TESTING.md): the reservation is cancelled, then its topology
and the cables go, then the groups, before the switch and the device fixtures.
"""

import asyncio
import uuid

import pytest

from ._device_teardown import delete_device_checked
from ._reservation_teardown import cancel_reservation_checked
from ._topology_teardown import delete_topology_checked
from .test_wiring_changed_reconcile import (  # noqa: F401  (two of them are fixtures)
    _canvas_edges,
    _connect,
    _create_switch,
    _create_topology,
    _poll_active,
    _poll_wiring_version,
    _reserve,
    _switch_runs,
    _wiring_status,
    l1_driver,
    l1_template,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(180)]


class Shared:
    """One ACTIVE reservation of four devices, each on a port of its own of one switch.
    Version 1 of its fork wires nothing."""

    def __init__(self, reservation_id: str, switch_id: str, devices: dict[str, str]) -> None:
        self.id, self.switch_id, self.device = reservation_id, switch_id, devices
        self.names = {device_id: name for name, device_id in devices.items()}

    def canvas(self, *lines: str) -> dict:
        canvas = _canvas_edges([(self.device[a], self.device[b]) for a, b in lines])
        drawn = {n["data"]["device"]["id"] for n in canvas["nodes"]}
        canvas["nodes"] += [
            {"id": f"alone-{name}", "data": {"device": {"id": device_id}}}
            for name, device_id in self.device.items()
            if device_id not in drawn
        ]
        return canvas

    async def commit(self, client, *lines: str, made_from: int | None, canvas: dict | None = None):
        origin = {} if made_from is None else {"made_from": {"version": made_from}}
        return await client.post(
            f"/reservations/{self.id}/fork/save",
            json={"canvas_data": canvas or self.canvas(*lines), **origin},
        )

    async def fork(self, client) -> dict:
        resp = await client.get(f"/reservations/{self.id}/fork")
        assert resp.status_code == 200, resp.text
        return resp.json()

    def lines(self, released: list[dict]) -> set[str]:
        """The lines of a refusal, by the names of their two devices."""
        return {
            "".join(sorted((self.names[r["device_a_id"]], self.names[r["device_b_id"]])))
            for r in released
        }

    async def on_the_switch(self, client, version: int) -> set[str]:
        """The pairs execution holds connected once it has applied `version`, each by the
        names of the two devices behind its ports (the device named x is on port px)."""
        assert await _poll_wiring_version(client, self.id, version), f"v{version} never applied"
        rows = (await _wiring_status(client, self.id))["connections"]
        active = [row for row in rows if row["status"] == "ACTIVE"]
        assert all(row["status"] in ("ACTIVE", "RELEASED") for row in rows), rows
        return {"".join(sorted(row[end][1] for end in ("port_a", "port_b"))) for row in active}


@pytest.fixture
async def shared(admin_client, user_client, l1_template, fresh_devices):  # noqa: F811
    switch = await _create_switch(admin_client, l1_template["id"])
    devices = dict(zip("abcd", (d["id"] for d in await fresh_devices(4))))
    connections: list[str] = []
    groups: list[str] = []
    topology_id = reservation_id = None

    async def group(path: str, **members: dict) -> str:
        """A group with these members, deleted at the end."""
        made = await admin_client.post(path, json={"name": f"int-2387-{uuid.uuid4().hex[:10]}"})
        assert made.status_code // 100 == 2, made.text
        groups.append(f"{path}/{made.json()['id']}")
        for kind, body in members.items():
            added = await admin_client.post(f"{groups[-1]}/{kind}/bulk", json=body)
            assert added.status_code // 100 == 2, added.text
        return made.json()["id"]

    try:
        for name, device_id in devices.items():
            made = await _connect(admin_client, device_id, switch["id"], f"p{name}")
            connections.append(made["id"])
        # After the cables: one between devices whose groups share none is refused.
        owner = (await user_client.get("/auth/me")).json()["id"]
        people = await group("/auth/groups", members={"user_ids": [owner]})
        await group(
            "/inventory/device-groups",
            devices={"device_ids": list(devices.values())},
            permissions={"user_group_ids": [people]},
        )
        topology_id = await _create_topology(user_client, {"nodes": [], "edges": []})
        reservation = await _reserve(
            user_client, list(devices.values()), topology_id, f"two editors {uuid.uuid4().hex[:8]}"
        )
        reservation_id = reservation["id"]
        assert await _poll_active(user_client, reservation_id), "reservation never activated"
        booking = Shared(reservation_id, switch["id"], devices)
        assert (await booking.fork(user_client))["draft_from_version"] == 1
        yield booking
    finally:
        if reservation_id:
            await cancel_reservation_checked(admin_client, reservation_id)
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
        for connection_id in connections:
            await admin_client.delete(f"/cabling/connections/{connection_id}")
        for path in reversed(groups):
            await admin_client.delete(path)
        await delete_device_checked(admin_client, switch["id"])


async def _refused_after_the_owner(shared: Shared, user_client, admin_client) -> dict:
    """The owner commits ab as version 2; the admin, who read version 1, commits cd."""
    first = await shared.commit(user_client, "ab", made_from=1)
    assert (first.status_code, first.json()["version_number"]) == (200, 2), first.text
    assert await shared.on_the_switch(admin_client, 2) == {"ab"}
    second = await shared.commit(admin_client, "cd", made_from=1)
    assert second.status_code == 409, second.text
    detail = second.json()["detail"]
    assert (detail["error"], detail["current_version"]) == ("fork_version_changed", 2)
    assert shared.lines(detail["released_lines"]) == {"ab"}
    fork = await shared.fork(admin_client)
    assert [v["version_number"] for v in fork["versions"]] == [2, 1]
    assert detail["current_version_id"] == fork["versions"][0]["id"]
    assert await shared.on_the_switch(admin_client, 2) == {"ab"}
    assert await _switch_runs(admin_client, shared.id, shared.switch_id, "disconnect_ports") == []
    return detail


async def test_after_reload_nothing_of_the_first_commit_was_released(
    shared, user_client, admin_client
):
    detail = await _refused_after_the_owner(shared, user_client, admin_client)
    restored = await admin_client.post(
        f"/reservations/{shared.id}/fork/versions/{detail['current_version_id']}/restore",
        json={"made_from": {"version": 1}},
    )
    assert restored.status_code == 200, restored.text
    draft = await shared.fork(admin_client)
    assert draft["draft_from_version"] == 2
    taken = await shared.commit(admin_client, made_from=2, canvas=draft["canvas_data"])
    assert taken.status_code == 200, taken.text
    assert (taken.json()["released"], taken.json()["built"]) == ([], [])
    assert await shared.on_the_switch(admin_client, 3) == {"ab"}
    assert await _switch_runs(admin_client, shared.id, shared.switch_id, "disconnect_ports") == []


async def test_overwrite_releases_the_lines_that_were_listed_and_execution_follows(
    shared, user_client, admin_client
):
    detail = await _refused_after_the_owner(shared, user_client, admin_client)
    taken = await shared.commit(admin_client, "cd", made_from=detail["current_version"])
    assert taken.status_code == 200, taken.text
    released = taken.json()["released"]
    # The two cables of ab, one from each device to the switch.
    ends = {wire[end] for wire in released for end in ("device_a_id", "device_b_id")}
    assert ends == {shared.device["a"], shared.device["b"], shared.switch_id}, released
    assert await shared.on_the_switch(admin_client, 3) == {"cd"}
    runs = await _switch_runs(admin_client, shared.id, shared.switch_id, "disconnect_ports")
    assert len(runs) == 1, runs
    # The owner's page still shows version 2, and is told in its turn.
    owner = await shared.commit(user_client, "ab", made_from=2)
    assert owner.status_code == 409, owner.text
    assert shared.lines(owner.json()["detail"]["released_lines"]) == {"cd"}


async def test_of_two_commits_sent_at_once_from_one_version_one_is_stored(
    shared, user_client, admin_client
):
    mine, theirs = await asyncio.gather(
        shared.commit(user_client, "ab", made_from=1),
        shared.commit(admin_client, "cd", made_from=1),
    )
    assert sorted((mine.status_code, theirs.status_code)) == [200, 409], (mine.text, theirs.text)
    stored = "ab" if mine.status_code == 200 else "cd"
    assert await shared.on_the_switch(admin_client, 2) == {stored}


async def test_a_commit_that_names_no_version_is_stored_whatever_came_before(
    shared, user_client, admin_client
):
    assert (await shared.commit(user_client, "ab", made_from=1)).status_code == 200
    taken = await shared.commit(admin_client, "cd", made_from=None)
    assert (taken.status_code, taken.json()["version_number"]) == (200, 3), taken.text
    assert await shared.on_the_switch(admin_client, 3) == {"cd"}


async def test_a_lone_editor_gives_a_device_up_with_edit_resources_and_commits_on(
    shared, user_client
):
    """The release appends a version, which the open page does not know of."""
    assert (await shared.commit(user_client, "ab", "cd", made_from=1)).status_code == 200
    kept = [device_id for name, device_id in shared.device.items() if name != "d"]
    edited = await user_client.patch(f"/reservations/{shared.id}", json={"device_ids": kept})
    assert edited.status_code == 200, edited.text
    deadline = asyncio.get_running_loop().time() + 60
    while len((await shared.fork(user_client))["versions"]) < 3:
        assert asyncio.get_running_loop().time() < deadline, "the release stored no version"
        await asyncio.sleep(0.5)
    canvas = shared.canvas("ab")
    canvas["nodes"] = [
        n for n in canvas["nodes"] if n["data"]["device"]["id"] != shared.device["d"]
    ]
    taken = await shared.commit(user_client, made_from=2, canvas=canvas)
    assert taken.status_code == 200, taken.text
