"""Integration coverage for GET /api/cabling/topologies?id=... (issue #2140, TOPO-LIST-7).

The Reservations list reads the names of a page's topologies in one request through the
list route's repeated `id` filter. Against the running stack, through the gateway: a
regular user reads the names of topologies an admin created, by id, in one request; a
deleted topology is left out of the answer, so the list can say it is deleted; and the
route refuses a 101st id.
"""

from __future__ import annotations

import uuid

import httpx
import pytest

from ._topology_teardown import delete_topology_checked

pytestmark = pytest.mark.asyncio


async def test_a_regular_user_reads_names_by_id_and_a_deleted_topology_is_left_out(
    admin_client, base_url, user_token
):
    suffix = uuid.uuid4().hex[:8]
    created: list[str] = []
    try:
        for name in (f"int-names-a-{suffix}", f"int-names-b-{suffix}"):
            resp = await admin_client.post("/cabling/topologies", json={"name": name})
            assert resp.status_code == 201, resp.text
            created.append(resp.json()["id"])
        first, second = created
        async with httpx.AsyncClient(
            base_url=base_url,
            verify=False,
            headers={"Authorization": f"Bearer {user_token}"},
            timeout=30.0,
        ) as uclient:
            params = [("id", first), ("id", second), ("limit", "2")]
            both = await uclient.get("/cabling/topologies", params=params)
            assert both.status_code == 200, both.text
            assert {t["id"]: t["name"] for t in both.json()["items"]} == {
                first: f"int-names-a-{suffix}",
                second: f"int-names-b-{suffix}",
            }

            await delete_topology_checked(admin_client, second)
            created.remove(second)
            after = await uclient.get("/cabling/topologies", params=params)
            assert after.status_code == 200, after.text
            assert [t["id"] for t in after.json()["items"]] == [first]
            assert after.json()["total"] == 1

            too_many = [("id", str(uuid.uuid4())) for _ in range(101)]
            refused = await uclient.get("/cabling/topologies", params=too_many)
            assert refused.status_code == 422, refused.text
    finally:
        for topology_id in created:
            await delete_topology_checked(admin_client, topology_id)
