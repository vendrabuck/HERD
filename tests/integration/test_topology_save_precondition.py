"""Integration coverage for the topology save precondition (issue #1813, TOPO-EDIT-7).

`PUT /cabling/topologies/{id}` names the topology's `revision` as the caller read it
(`expected_revision`) and is written only while the stored row still holds it; the
compare and the write are one UPDATE. Through the gateway, against the stack's real
Postgres:

- two saves built from the same stale read: the first is taken, the second is
  refused with 409 `topology_changed` naming the current revision, and stores
  nothing; a save naming that revision is then taken;
- the same two saves sent at once: exactly one is taken and the other refused, and
  the topology holds the one taken, with one version appended;
- a restore from another tab moves the revision, so a save from the canvas read
  before it is refused;
- a canvas naming no revision over a stored canvas is refused with 428
  `revision_required`.

Requires a running HERD stack. Self-seeds through the session's conftest clients
(`user_client` signs in as the integration user); every topology is created by the
test and deleted in a finally through the checked teardown helper.
"""

import asyncio
import uuid

import pytest

from ._topology_teardown import delete_topology_checked

pytestmark = pytest.mark.asyncio

CANVAS_1 = {"nodes": [{"id": "n1", "position": {"x": 0, "y": 0}, "data": {}}], "edges": []}
CANVAS_A = {"nodes": [{"id": "from-a", "position": {"x": 0, "y": 0}, "data": {}}], "edges": []}
CANVAS_B = {"nodes": [{"id": "from-b", "position": {"x": 0, "y": 0}, "data": {}}], "edges": []}


async def _create_with_canvas(client) -> tuple[str, int]:
    """A new topology with CANVAS_1 saved once; (id, the revision a read answers)."""
    created = await client.post(
        "/cabling/topologies", json={"name": f"int-precondition-{uuid.uuid4().hex[:8]}"}
    )
    assert created.status_code == 201, created.text
    topology_id = created.json()["id"]
    first = await client.put(
        f"/cabling/topologies/{topology_id}",
        json={"canvas_data": CANVAS_1, "expected_revision": created.json()["revision"]},
    )
    assert first.status_code == 200, first.text
    read = await client.get(f"/cabling/topologies/{topology_id}")
    assert read.status_code == 200, read.text
    return topology_id, read.json()["revision"]


async def _versions(client, topology_id: str) -> list[dict]:
    resp = await client.get(f"/cabling/topologies/{topology_id}/versions")
    assert resp.status_code == 200, resp.text
    return resp.json()["items"]


async def test_two_saves_from_one_stale_read_store_the_first_and_refuse_the_second(user_client):
    topology_id, read_at = await _create_with_canvas(user_client)
    try:
        first = await user_client.put(
            f"/cabling/topologies/{topology_id}",
            json={"canvas_data": CANVAS_A, "expected_revision": read_at},
        )
        assert first.status_code == 200, first.text
        assert first.json()["revision"] == read_at + 1

        second = await user_client.put(
            f"/cabling/topologies/{topology_id}",
            json={"canvas_data": CANVAS_B, "expected_revision": read_at},
        )
        assert second.status_code == 409, second.text
        detail = second.json()["detail"]
        assert detail["error"] == "topology_changed"
        assert detail["current_revision"] == read_at + 1
        assert "canvas_data" not in detail

        stored = (await user_client.get(f"/cabling/topologies/{topology_id}")).json()
        assert (stored["revision"], stored["canvas_data"]) == (read_at + 1, CANVAS_A)
        assert len(await _versions(user_client, topology_id)) == 2

        # Naming the revision the refusal answered replaces the stored canvas.
        overwrite = await user_client.put(
            f"/cabling/topologies/{topology_id}",
            json={"canvas_data": CANVAS_B, "expected_revision": detail["current_revision"]},
        )
        assert overwrite.status_code == 200, overwrite.text
        assert overwrite.json()["canvas_data"] == CANVAS_B
        assert len(await _versions(user_client, topology_id)) == 3
    finally:
        await delete_topology_checked(user_client, topology_id)


async def test_two_saves_sent_at_once_from_one_read_take_exactly_one(user_client):
    topology_id, read_at = await _create_with_canvas(user_client)
    try:
        answers = await asyncio.gather(
            user_client.put(
                f"/cabling/topologies/{topology_id}",
                json={"canvas_data": CANVAS_A, "expected_revision": read_at},
            ),
            user_client.put(
                f"/cabling/topologies/{topology_id}",
                json={"canvas_data": CANVAS_B, "expected_revision": read_at},
            ),
        )
        statuses = sorted(a.status_code for a in answers)
        assert statuses == [200, 409], [(a.status_code, a.text) for a in answers]
        taken = next(a for a in answers if a.status_code == 200)
        refused = next(a for a in answers if a.status_code == 409)
        assert refused.json()["detail"]["error"] == "topology_changed"
        assert refused.json()["detail"]["current_revision"] == read_at + 1

        stored = (await user_client.get(f"/cabling/topologies/{topology_id}")).json()
        assert stored["revision"] == read_at + 1
        assert stored["canvas_data"] == taken.json()["canvas_data"]
        assert len(await _versions(user_client, topology_id)) == 2
    finally:
        await delete_topology_checked(user_client, topology_id)


async def test_a_restore_from_another_tab_refuses_a_save_built_before_it(user_client):
    topology_id, read_at = await _create_with_canvas(user_client)
    try:
        moved = await user_client.put(
            f"/cabling/topologies/{topology_id}",
            json={"canvas_data": CANVAS_A, "expected_revision": read_at},
        )
        assert moved.status_code == 200, moved.text
        editor_read_at = moved.json()["revision"]

        # Another tab restores version 1 (CANVAS_1).
        oldest = (await _versions(user_client, topology_id))[-1]
        restored = await user_client.post(
            f"/cabling/topologies/{topology_id}/versions/{oldest['id']}/restore", json={}
        )
        assert restored.status_code == 200, restored.text
        assert restored.json()["revision"] == editor_read_at + 1

        stale = await user_client.put(
            f"/cabling/topologies/{topology_id}",
            json={"canvas_data": CANVAS_B, "expected_revision": editor_read_at},
        )
        assert stale.status_code == 409, stale.text
        assert stale.json()["detail"]["current_revision"] == editor_read_at + 1
        stored = (await user_client.get(f"/cabling/topologies/{topology_id}")).json()
        assert stored["canvas_data"] == CANVAS_1
    finally:
        await delete_topology_checked(user_client, topology_id)


async def test_a_canvas_naming_no_revision_over_a_stored_canvas_is_428(user_client):
    topology_id, read_at = await _create_with_canvas(user_client)
    try:
        resp = await user_client.put(
            f"/cabling/topologies/{topology_id}", json={"canvas_data": CANVAS_A}
        )
        assert resp.status_code == 428, resp.text
        # The editor shows the `message` (TOPO-UI-42).
        assert resp.json()["detail"] == {
            "error": "revision_required",
            "message": (
                "This topology already has a canvas; send expected_revision, the revision "
                "the canvas was read at, to replace it"
            ),
        }
        stored = (await user_client.get(f"/cabling/topologies/{topology_id}")).json()
        assert (stored["revision"], stored["canvas_data"]) == (read_at, CANVAS_1)
    finally:
        await delete_topology_checked(user_client, topology_id)
