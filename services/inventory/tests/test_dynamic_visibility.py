"""Dynamic-template visibility and the instance-device grant (issues #1053, #1030).

- #1053: a non-admin sees (and so may book) a dynamic template only when one of
  their user groups holds a permission on the device group named by the
  template's hypervisor (`hypervisors.device_group_id`). A hidden template answers
  the same 404 as an unknown id; a hypervisor with no device group is admin-only.
- #2582: who may read the page of each device of one reservation, by viewer, status, and
  kind of device; the reservation dialog links a device exactly where this read answers.
- #1030 B(a): an instance device (a device carrying `request_id`) is visible to a
  non-admin whose own live reservation holds it, through every read gated by
  `_resolve_visible_device_ids`. Physical devices never gain visibility this way,
  and a reservations lookup that cannot be answered grants nothing.
"""

import logging
import uuid
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.device import Device, DeviceStatus
from app.models.device_group import DeviceGroup, DeviceGroupDevice, DeviceGroupPermission
from app.models.driver_package import DriverPackage
from app.models.hypervisor import Hypervisor
from app.models.template import DeviceTemplate
from herd_common.enums import TopologyType
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
Session = async_sessionmaker(engine, expire_on_commit=False)

USER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000aa")
USER_GROUP = uuid.uuid4()
GROUPS = "app.services.auth_groups.fetch_user_group_ids"
CALL = "app.services.device_visibility.call_service"
INTERNAL_TOKEN = "internal-test-token"


async def _override_get_db():
    async with Session() as session:
        yield session


def _user():
    return {"sub": str(USER_ID), "username": "u", "role": "user"}


def _admin():
    return {"sub": str(uuid.uuid4()), "username": "a", "role": "admin"}


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture(autouse=True)
def internal_token(monkeypatch):
    monkeypatch.setattr(
        "app.services.device_visibility.settings.internal_api_token", INTERNAL_TOKEN
    )


async def _client(payload):
    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user_payload] = payload
    return AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": "Bearer user-jwt"},
    )


@pytest.fixture
async def user_client():
    async with await _client(_user) as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.fixture
async def admin_client():
    async with await _client(_admin) as ac:
        yield ac
    app.dependency_overrides.clear()


async def _add(*rows):
    async with Session() as s:
        for row in rows:
            s.add(row)
            await s.flush()
        await s.commit()


async def _group(*, permitted: bool) -> uuid.UUID:
    gid = uuid.uuid4()
    rows = [DeviceGroup(id=gid, name=f"g-{gid.hex[:8]}")]
    if permitted:
        rows.append(DeviceGroupPermission(device_group_id=gid, user_group_id=USER_GROUP))
    await _add(*rows)
    return gid


async def _hypervisor(device_group_id=None) -> uuid.UUID:
    hid = uuid.uuid4()
    await _add(
        Hypervisor(
            id=hid,
            name=f"hv-{hid.hex[:8]}",
            endpoint="https://pve.example",
            hypervisor_type="proxmox",
            secret_id=uuid.uuid4(),
            device_group_id=device_group_id,
        )
    )
    return hid


async def _driver(connection_type: str) -> uuid.UUID:
    did = uuid.uuid4()
    await _add(
        DriverPackage(
            id=did,
            name=f"drv-{did.hex[:8]}",
            connection_type=connection_type,
            filename="driver.tar.gz",
            storage_key=f"{did.hex}.tar.gz",
            size_bytes=1,
            sha256="0" * 64,
            uploaded_by="a",
        )
    )
    return did


async def _template(template_type="dynamic", hypervisor_id=None, driver_id=None) -> uuid.UUID:
    tid = uuid.uuid4()
    await _add(
        DeviceTemplate(
            id=tid,
            name=f"t-{tid.hex[:8]}",
            template_type=template_type,
            hypervisor_id=hypervisor_id,
            driver_id=driver_id,
            sections=[],
        )
    )
    return tid


async def _device(template_id, *, instance: bool, group_id=None) -> uuid.UUID:
    did = uuid.uuid4()
    rows = [
        Device(
            id=did,
            name=f"d-{did.hex[:8]}",
            template_id=template_id,
            topology_type=TopologyType.CLOUD if instance else TopologyType.PHYSICAL,
            status=DeviceStatus.RESERVED,
            field_data={},
            request_id=uuid.uuid4() if instance else None,
        )
    ]
    if group_id is not None:
        rows.append(DeviceGroupDevice(device_group_id=group_id, device_id=did))
    await _add(*rows)
    return did


# --- issue #1053: dynamic templates are gated by the hypervisor's device group ---


async def test_dynamic_template_visible_through_its_hypervisors_device_group(user_client):
    tid = await _template(hypervisor_id=await _hypervisor(await _group(permitted=True)))
    with patch(GROUPS, new=AsyncMock(return_value=[USER_GROUP])):
        resp = await user_client.get(f"/templates/{tid}")
    assert resp.status_code == 200
    assert resp.json()["id"] == str(tid)


@pytest.mark.parametrize("assigned", ["unpermitted_group", "no_group"])
async def test_hidden_dynamic_template_answers_like_an_unknown_id(user_client, assigned):
    group = await _group(permitted=False) if assigned == "unpermitted_group" else None
    tid = await _template(hypervisor_id=await _hypervisor(group))
    with patch(GROUPS, new=AsyncMock(return_value=[USER_GROUP])):
        hidden = await user_client.get(f"/templates/{tid}")
        unknown = await user_client.get(f"/templates/{uuid.uuid4()}")
    assert hidden.status_code == unknown.status_code == 404
    assert hidden.json() == unknown.json() == {"detail": "Template not found"}


async def test_admin_sees_every_dynamic_template_without_a_group_lookup(admin_client):
    tid = await _template(hypervisor_id=await _hypervisor(None))
    lookup = AsyncMock(side_effect=AssertionError("admins are not filtered"))
    with patch(GROUPS, new=lookup):
        resp = await admin_client.get(f"/templates/{tid}")
        listing = await admin_client.get("/templates")
    assert resp.status_code == 200
    assert [t["id"] for t in listing.json()["items"]] == [str(tid)]


async def test_physical_template_read_needs_no_group_lookup(user_client):
    tid = await _template(template_type="device")
    with patch(GROUPS, new=AsyncMock(side_effect=AssertionError("not a dynamic template"))):
        resp = await user_client.get(f"/templates/{tid}")
    assert resp.status_code == 200


async def test_dynamic_template_read_fails_closed_when_auth_cannot_answer(user_client):
    from fastapi import HTTPException

    tid = await _template(hypervisor_id=await _hypervisor(await _group(permitted=True)))
    outage = AsyncMock(side_effect=HTTPException(status_code=503, detail="auth down"))
    with patch(GROUPS, new=outage):
        resp = await user_client.get(f"/templates/{tid}")
    assert resp.status_code == 503


async def test_template_list_hides_invisible_dynamic_templates_and_counts_what_it_shows(
    user_client,
):
    physical = await _template(template_type="device")
    visible = await _template(hypervisor_id=await _hypervisor(await _group(permitted=True)))
    await _template(hypervisor_id=await _hypervisor(await _group(permitted=False)))
    await _template(hypervisor_id=await _hypervisor(None))
    with patch(GROUPS, new=AsyncMock(return_value=[USER_GROUP])):
        everything = await user_client.get("/templates")
        dynamic = await user_client.get("/templates", params={"template_type": "dynamic"})
    assert {t["id"] for t in everything.json()["items"]} == {str(physical), str(visible)}
    assert everything.json()["total"] == 2
    assert [t["id"] for t in dynamic.json()["items"]] == [str(visible)]
    assert dynamic.json()["total"] == 1


async def test_template_list_of_another_type_skips_the_group_lookup(user_client):
    await _template(hypervisor_id=await _hypervisor(None))
    physical = await _template(template_type="device")
    with patch(GROUPS, new=AsyncMock(side_effect=AssertionError("no dynamic in this listing"))):
        resp = await user_client.get("/templates", params={"template_type": "device"})
    assert [t["id"] for t in resp.json()["items"]] == [str(physical)]


async def test_user_with_no_groups_sees_no_dynamic_template(user_client):
    tid = await _template(hypervisor_id=await _hypervisor(await _group(permitted=True)))
    with patch(GROUPS, new=AsyncMock(return_value=[])):
        resp = await user_client.get(f"/templates/{tid}")
    assert resp.status_code == 404


# --- issue #1053: the hypervisor's device group is set and validated by admins ---


async def test_hypervisor_device_group_is_stored_validated_and_cleared(admin_client):
    group = await _group(permitted=False)
    hid = await _hypervisor(None)
    ok = await admin_client.put(f"/hypervisors/{hid}", json={"device_group_id": str(group)})
    assert ok.status_code == 200
    assert ok.json()["device_group_id"] == str(group)

    bad = await admin_client.put(f"/hypervisors/{hid}", json={"device_group_id": str(uuid.uuid4())})
    assert bad.status_code == 422
    assert bad.json()["detail"] == "Device group does not exist"

    cleared = await admin_client.put(f"/hypervisors/{hid}", json={"device_group_id": None})
    assert cleared.status_code == 200
    assert cleared.json()["device_group_id"] is None


async def test_hypervisor_create_refuses_an_unknown_device_group(admin_client):
    with patch(
        "app.services.hypervisor_service.validate_secret_exists", new=AsyncMock(return_value=None)
    ):
        resp = await admin_client.post(
            "/hypervisors",
            json={
                "name": "pve",
                "endpoint": "https://pve.example",
                "hypervisor_type": "proxmox",
                "secret_id": str(uuid.uuid4()),
                "device_group_id": str(uuid.uuid4()),
            },
        )
    assert resp.status_code == 422
    assert resp.json()["detail"] == "Device group does not exist"


# --- issue #1030 B(a): the owner sees their own instance device ---


def _held(*device_ids):
    return httpx.Response(200, json={"device_ids": [str(d) for d in device_ids]})


def _reservations(answer):
    """Stand in for the reservations lookup behind the grant."""
    if isinstance(answer, Exception):
        return AsyncMock(side_effect=answer)
    return AsyncMock(return_value=answer)


async def test_owner_sees_the_instance_device_their_live_reservation_holds(user_client):
    instance = await _device(await _template(), instance=True)
    route = _reservations(_held(instance))
    with patch(GROUPS, new=AsyncMock(return_value=[USER_GROUP])), patch(CALL, new=route):
        one = await user_client.get(f"/devices/{instance}")
        batch = await user_client.post("/devices/batch", json={"device_ids": [str(instance)]})
        visible = await user_client.get(
            "/device-groups/visible-devices", params={"user_id": str(USER_ID)}
        )
    assert one.status_code == 200
    assert [d["id"] for d in batch.json()["items"]] == [str(instance)]
    assert str(instance) in visible.json()["device_ids"]
    args, kwargs = route.call_args
    assert args == ("http://reservations:8000", "GET", "/internal/held-devices")
    assert kwargs["params"] == {"user_id": str(USER_ID)}
    assert kwargs["auth"].token == INTERNAL_TOKEN


async def test_the_owners_listing_leaves_out_the_instance_device_the_batch_read_names(
    user_client,
):
    """Issue #2075: the reservation dialog names an instance device through the
    batch read because the listing, which forces `dut_only` for a non-admin,
    leaves it out. Both halves are pinned: a change to either rule shows here."""
    instance = await _device(await _template(), instance=True)
    with (
        patch(GROUPS, new=AsyncMock(return_value=[USER_GROUP])),
        patch(CALL, new=_reservations(_held(instance))),
    ):
        listing = await user_client.get("/devices", params={"limit": 500})
        batch = await user_client.post("/devices/batch", json={"device_ids": [str(instance)]})
    assert listing.status_code == 200
    assert str(instance) not in [d["id"] for d in listing.json()["items"]]
    assert [(d["id"], d["name"]) for d in batch.json()["items"]] == [
        (str(instance), f"d-{instance.hex[:8]}")
    ]


async def test_instance_device_not_held_by_the_caller_stays_hidden(user_client):
    instance = await _device(await _template(), instance=True)
    with (
        patch(GROUPS, new=AsyncMock(return_value=[USER_GROUP])),
        patch(CALL, new=_reservations(_held())),
    ):
        resp = await user_client.get(f"/devices/{instance}")
    assert resp.status_code == 404
    assert resp.json() == {"detail": "Device not found"}


async def test_physical_device_is_never_granted_through_a_reservation(user_client):
    physical = await _device(await _template(template_type="device"), instance=False)
    await _device(await _template(), instance=True)
    with (
        patch(GROUPS, new=AsyncMock(return_value=[USER_GROUP])),
        patch(CALL, new=_reservations(_held(physical))),
    ):
        resp = await user_client.get(f"/devices/{physical}")
    assert resp.status_code == 404


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(500),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"device_ids": ["not-a-uuid"]}),
        httpx.Response(200, json=["no", "wrapper"]),
        httpx.ConnectError("refused"),
    ],
    ids=["5xx", "unparseable", "bad-id", "misshapen", "transport"],
)
async def test_unanswerable_grant_lookup_grants_nothing_and_logs(user_client, caplog, answer):
    instance = await _device(await _template(), instance=True)
    with (
        patch(GROUPS, new=AsyncMock(return_value=[USER_GROUP])),
        patch(CALL, new=_reservations(answer)),
        caplog.at_level(logging.WARNING),
    ):
        resp = await user_client.get(f"/devices/{instance}")
    assert resp.status_code == 404
    actions = [getattr(r, "action", None) for r in caplog.records]
    assert "instance_device_grant_unavailable" in actions


async def test_grant_lookup_without_an_internal_token_grants_nothing(user_client, monkeypatch):
    monkeypatch.setattr("app.services.device_visibility.settings.internal_api_token", "")
    instance = await _device(await _template(), instance=True)
    route = _reservations(_held(instance))
    with patch(GROUPS, new=AsyncMock(return_value=[USER_GROUP])), patch(CALL, new=route):
        resp = await user_client.get(f"/devices/{instance}")
    assert resp.status_code == 404
    assert route.call_count == 0


async def test_reservations_is_not_asked_when_no_instance_device_is_hidden(user_client):
    group = await _group(permitted=True)
    instance = await _device(await _template(), instance=True, group_id=group)
    physical = await _device(await _template(template_type="device"), instance=False)
    route = _reservations(_held())
    with patch(GROUPS, new=AsyncMock(return_value=[USER_GROUP])), patch(CALL, new=route):
        seen = await user_client.get(f"/devices/{instance}")
        hidden = await user_client.get(f"/devices/{physical}")
    assert seen.status_code == 200
    assert hidden.status_code == 404
    assert route.call_count == 0


# --- issue #2582: the read behind a device's page, for each device of one reservation ---

OTHER_USER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000bb")
VIEWERS = {
    "holder": {"sub": str(USER_ID), "username": "u", "role": "user"},
    "another user": {"sub": str(OTHER_USER_ID), "username": "o", "role": "user"},
    "admin": {"sub": str(OTHER_USER_ID), "username": "a", "role": "admin"},
    "superadmin": {"sub": str(OTHER_USER_ID), "username": "s", "role": "superadmin"},
}
# The statuses in which reservations' held-devices answers a row, pinned there by
# test_held_devices_lists_a_row_by_its_own_status_alone.
HOLDING = {"PENDING_PROVISION", "ACTIVE"}
STATUSES = ("PENDING", "PENDING_PROVISION", "ACTIVE", "COMPLETED", "CANCELLED", "FAILED")


async def _one_reservations_devices() -> dict[str, uuid.UUID]:
    """A device under test and an instance, each once in a group both users may see and
    once outside every such group."""
    shown = await _group(permitted=True)
    unshown = await _group(permitted=False)
    dut = await _template(template_type="device", driver_id=await _driver("Management"))
    vm = await _template(driver_id=await _driver("Hypervisor"))
    return {
        "granted device": await _device(dut, instance=False, group_id=shown),
        "ungranted device": await _device(dut, instance=False, group_id=unshown),
        "granted instance": await _device(vm, instance=True, group_id=shown),
        "ungranted instance": await _device(vm, instance=True, group_id=unshown),
    }


def _readable_kinds(viewer: str, status: str) -> set[str]:
    if viewer in ("admin", "superadmin"):
        return {"granted device", "ungranted device", "granted instance", "ungranted instance"}
    kinds = {"granted device", "granted instance"}
    if viewer == "holder" and status in HOLDING:
        kinds.add("ungranted instance")
    return kinds


@pytest.mark.parametrize("status", STATUSES)
@pytest.mark.parametrize("viewer", VIEWERS)
async def test_who_may_read_the_page_of_each_device_of_a_reservation(viewer, status):
    """The device's own read answers 200 or the 404 of an unknown id, the batch read the
    dialog makes answers exactly the same devices, and a regular user's device list holds
    the device under test alone, also while their reservation holds the instances."""
    devices = await _one_reservations_devices()

    async def held_devices(*_args, params, **_kwargs):
        mine = params["user_id"] == str(USER_ID) and status in HOLDING
        return _held(*devices.values()) if mine else _held()

    async with await _client(lambda: VIEWERS[viewer]) as client:
        with (
            patch(GROUPS, new=AsyncMock(return_value=[USER_GROUP])),
            patch(CALL, new=held_devices),
        ):
            reads = {k: await client.get(f"/devices/{d}") for k, d in devices.items()}
            unknown = await client.get(f"/devices/{uuid.uuid4()}")
            batch = await client.post(
                "/devices/batch", json={"device_ids": [str(d) for d in devices.values()]}
            )
            listing = await client.get("/devices", params={"limit": 500})
    app.dependency_overrides.clear()

    readable = _readable_kinds(viewer, status)
    assert {k for k, r in reads.items() if r.status_code == 200} == readable
    for kind in devices.keys() - readable:
        assert (reads[kind].status_code, reads[kind].json()) == (404, unknown.json())
    answered = {d["id"]: d for d in batch.json()["items"]}
    assert set(answered) == {str(devices[k]) for k in readable}
    for kind in readable:
        is_instance = answered[str(devices[kind])]["request_id"] is not None
        assert is_instance == kind.endswith("instance")
    listed = {d["id"] for d in listing.json()["items"]}
    regular = viewer in ("holder", "another user")
    expected = {"granted device"} if regular else set(devices)
    assert listed == {str(devices[k]) for k in expected}


@pytest.mark.parametrize("viewer", VIEWERS)
async def test_a_destroyed_instance_has_no_page_for_anyone(viewer):
    devices = await _one_reservations_devices()
    async with Session() as s:
        for kind in ("granted instance", "ungranted instance"):
            await s.delete(await s.get(Device, devices[kind]))
        await s.commit()
    async with await _client(lambda: VIEWERS[viewer]) as client:
        with (
            patch(GROUPS, new=AsyncMock(return_value=[USER_GROUP])),
            patch(CALL, new=_reservations(_held())),
        ):
            reads = [
                await client.get(f"/devices/{devices[kind]}")
                for kind in ("granted instance", "ungranted instance")
            ]
    app.dependency_overrides.clear()
    assert [r.status_code for r in reads] == [404, 404]
