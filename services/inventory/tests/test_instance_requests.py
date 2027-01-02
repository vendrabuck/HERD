"""A dynamic request that is closed gets no device any more (INV-DYN-16, issue #2674),
through the real routes. What two transactions do to each other is
test_instance_requests_live_pg.py's."""

import uuid

import pytest
from app.models.device import Device
from app.models.device_group import DeviceGroupDevice
from app.models.instance_request import InstanceRequest
from app.services.device_group_service import get_no_pool_group
from app.services.instance_request import INSTANCE_REQUEST_CLOSED_DETAIL
from sqlalchemy import event, func, select

from tests.test_devices_internal import (  # noqa: F401 (fixtures)
    _TOKEN,
    TestSessionLocal,
    _create_dynamic_template,
    _mock_minio,
    client,
    engine,
    setup_db,
)


def _body(template_id, request_id, **fields):
    return {
        "template_id": template_id,
        "reservation_id": str(uuid.uuid4()),
        "request_id": request_id,
        "field_data": {"image": "ubuntu"},
        **fields,
    }


async def _create(client, template_id, request_id, **fields):  # noqa: F811
    return await client.post(
        "/devices/internal", headers=_TOKEN, json=_body(template_id, request_id, **fields)
    )


async def _close(client, request_id):  # noqa: F811
    resp = await client.post(f"/devices/internal/requests/{request_id}/close", headers=_TOKEN)
    assert resp.status_code == 200, resp.text
    assert resp.json().keys() == {"request_id", "device_id"}
    assert resp.json()["request_id"] == request_id
    return resp.json()["device_id"]


async def _count(model) -> int:
    async with TestSessionLocal() as db:
        return await db.scalar(select(func.count()).select_from(model))


@pytest.mark.parametrize("named", [False, True])
async def test_a_closed_request_gets_no_device_however_often_it_asks(client, named):  # noqa: F811
    template_id = await _create_dynamic_template(client)
    request_id = str(uuid.uuid4())
    assert await _close(client, request_id) is None
    for _ in range(2):
        resp = await _create(client, template_id, request_id, **({"name": "late"} if named else {}))
        assert (resp.status_code, resp.json()) == (410, {"detail": INSTANCE_REQUEST_CLOSED_DETAIL})
    assert await _count(Device) == await _count(DeviceGroupDevice) == 0


async def test_a_close_answers_the_device_and_leaves_it(client):  # noqa: F811
    template_id = await _create_dynamic_template(client)
    request_id, other = str(uuid.uuid4()), str(uuid.uuid4())
    device = (await _create(client, template_id, request_id)).json()
    beside = (await _create(client, template_id, other)).json()
    for _ in range(2):
        assert await _close(client, request_id) == device["id"]
    again = await _create(client, template_id, request_id)
    assert (again.status_code, again.json()["id"]) == (201, device["id"])
    assert await _count(Device) == 2

    resp = await client.delete(f"/devices/{device['id']}/internal", headers=_TOKEN)
    assert resp.status_code == 204
    assert await _close(client, request_id) is None
    assert (await _create(client, template_id, request_id)).status_code == 410
    assert await _close(client, other) == beside["id"]


async def test_the_internal_delete_closes_the_request_of_its_device(client):  # noqa: F811
    template_id = await _create_dynamic_template(client)
    request_id, other = str(uuid.uuid4()), str(uuid.uuid4())
    device = (await _create(client, template_id, request_id)).json()
    resp = await client.delete(f"/devices/{device['id']}/internal", headers=_TOKEN)
    assert resp.status_code == 204
    assert (await _create(client, template_id, request_id)).status_code == 410
    assert (await _create(client, template_id, other)).status_code == 201


async def test_an_admins_delete_closes_nothing(client, monkeypatch):  # noqa: F811
    """A create under way whose device an administrator deletes still gets one."""

    async def deletable(device_id):
        return None

    monkeypatch.setattr("app.routers.devices.assert_device_deletable", deletable)
    template_id = await _create_dynamic_template(client)
    request_id = str(uuid.uuid4())
    device = (await _create(client, template_id, request_id)).json()
    assert (await client.delete(f"/devices/{device['id']}")).status_code == 204
    again = await _create(client, template_id, request_id)
    assert again.status_code == 201
    assert again.json()["id"] != device["id"]


async def test_a_device_without_a_request_is_created_and_deleted_as_before(client):  # noqa: F811
    template_id = await _create_dynamic_template(client)
    device = (await _create(client, template_id, None)).json()
    resp = await client.delete(f"/devices/{device['id']}/internal", headers=_TOKEN)
    assert resp.status_code == 204
    assert await _count(InstanceRequest) == 0


async def test_a_request_is_closed_once(client):  # noqa: F811
    request_id = str(uuid.uuid4())
    times = []
    for _ in range(2):
        await _close(client, request_id)
        async with TestSessionLocal() as db:
            times.append(await db.scalar(select(InstanceRequest.closed_at)))
    assert times[0] is not None
    assert times[0] == times[1]


async def test_a_refused_create_stores_no_claim(client):  # noqa: F811
    """A create the rules refuse leaves its request as it was."""
    template_id = await _create_dynamic_template(client)
    request_id = str(uuid.uuid4())
    resp = await _create(client, template_id, request_id, field_data={})
    assert resp.status_code == 422
    assert await _count(InstanceRequest) == 0
    assert (await _create(client, template_id, request_id)).status_code == 201


@pytest.mark.parametrize("token", [None, "wrong"])
async def test_a_close_needs_the_internal_token(client, token):  # noqa: F811
    headers = {"X-Internal-Token": token} if token else {}
    resp = await client.post(f"/devices/internal/requests/{uuid.uuid4()}/close", headers=headers)
    assert resp.status_code == (403 if token else 422)
    assert await _count(InstanceRequest) == 0


async def test_a_create_and_a_delete_each_take_one_statement_for_the_request(
    client,  # noqa: F811
):
    """One more statement each than without a request id, whatever else they do."""
    template_id = await _create_dynamic_template(client)
    async with TestSessionLocal() as db:
        assert await get_no_pool_group(db) is not None
    seen: list[str] = []

    def count(conn, cursor, statement, *args):
        seen.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", count)
    try:
        device = (await _create(client, template_id, str(uuid.uuid4()))).json()
        assert sum("instance_requests" in s for s in seen) == 1
        seen.clear()
        await client.delete(f"/devices/{device['id']}/internal", headers=_TOKEN)
        assert sum("instance_requests" in s for s in seen) == 1
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", count)
