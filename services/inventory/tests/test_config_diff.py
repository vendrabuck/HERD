"""The config diff text is exact (CFG-VER-8), and only a unique violation is retried
when a version number is allocated (CFG-VER-5).

CFG-VER-8: the diff of two versions is the unified diff of each config written as JSON
with sorted keys and a two-space indent, headed ``--- v<from>`` and ``+++ v<to>``, its
lines joined by one newline each, and empty for two equal configs. Every assertion
compares the whole string: a test of ``"-" in diff`` passes for any indent, any key
order, and any line ending.

The route-level cases live here rather than in ``test_device_configs.py`` so this
file is the one home of the diff wording.
"""

import io
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.device_config_version import DeviceConfigVersion
from app.routers.device_configs import _commit_new_version
from app.services.config_diff import render_unified_diff
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

TEST_DATABASE_URL = "sqlite+aiosqlite:///:memory:"
engine = create_async_engine(TEST_DATABASE_URL, echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

ADMIN = {"sub": "00000000-0000-0000-0000-000000000001", "username": "admin", "role": "admin"}


async def override_get_db():
    async with TestSessionLocal() as session:
        yield session


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture(autouse=True)
def _mock_minio():
    with (
        patch("app.services.driver_service.upload_object"),
        patch("app.services.driver_service.delete_object"),
    ):
        yield


@pytest.fixture
async def client():
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user_payload] = lambda: ADMIN
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


# --- the pure function ---------------------------------------------------------------

# Keys deliberately out of order, nested two levels, so the sort and the indent both
# show in the text.
_NESTED_A = {
    "vlan": 10,
    "hostname": "core-1",
    "ports": {"eth1": {"mtu": 1500}, "eth0": {"mtu": 9000}},
}
_NESTED_B = {
    "ports": {"eth0": {"mtu": 9000}, "eth1": {"mtu": 9216}},
    "hostname": "core-1",
    "vlan": 10,
}

_NESTED_DIFF = "\n".join(
    [
        "--- v3",
        "+++ v7",
        "@@ -5,7 +5,7 @@",
        '       "mtu": 9000',
        "     },",
        '     "eth1": {',
        '-      "mtu": 1500',
        '+      "mtu": 9216',
        "     }",
        "   },",
        '   "vlan": 10',
    ]
)


def test_the_diff_is_the_unified_diff_of_sorted_two_space_json():
    assert render_unified_diff(_NESTED_A, _NESTED_B, label_a="v3", label_b="v7") == _NESTED_DIFF


def test_the_labels_head_the_diff_in_order():
    reverse = render_unified_diff(_NESTED_B, _NESTED_A, label_a="v7", label_b="v3")
    assert reverse.splitlines()[:2] == ["--- v7", "+++ v3"]
    assert reverse.splitlines()[3:] == [
        '       "mtu": 9000',
        "     },",
        '     "eth1": {',
        '-      "mtu": 9216',
        '+      "mtu": 1500',
        "     }",
        "   },",
        '   "vlan": 10',
    ]


def test_configs_that_differ_only_in_key_order_have_an_empty_diff():
    reordered = {
        "ports": {"eth0": {"mtu": 9000}, "eth1": {"mtu": 1500}},
        "hostname": "core-1",
        "vlan": 10,
    }
    assert render_unified_diff(_NESTED_A, reordered) == ""
    assert render_unified_diff({"b": 1, "a": 2}, {"a": 2, "b": 1}) == ""


def test_no_line_of_the_diff_carries_its_own_line_ending():
    diff = render_unified_diff({"a": 1}, {"a": 2}, label_a="v1", label_b="v2")
    assert diff == "\n".join(
        ["--- v1", "+++ v2", "@@ -1,3 +1,3 @@", " {", '-  "a": 1', '+  "a": 2', " }"]
    )
    assert "\n\n" not in diff
    assert not diff.endswith("\n")


# --- through the route ---------------------------------------------------------------


async def _device_with_versions(client, *configs: dict) -> tuple[str, list[str]]:
    driver = await client.post(
        "/drivers",
        data={"name": "Drv", "connection_type": "Management"},
        files={"file": ("d.zip", io.BytesIO(b"PK\x03\x04"), "application/zip")},
    )
    assert driver.status_code == 201, driver.text
    template = await client.post(
        "/templates",
        json={
            "name": "Tpl",
            "vendor": "V",
            "model": "M",
            "driver_id": driver.json()["id"],
            "sections": [{"name": "S", "fields": [{"key": "k", "label": "K", "type": "string"}]}],
        },
    )
    assert template.status_code == 201, template.text
    device = await client.post(
        "/devices",
        json={"name": "d1", "template_id": template.json()["id"], "topology_type": "PHYSICAL"},
    )
    assert device.status_code == 201, device.text
    device_id = device.json()["id"]
    version_ids = []
    for config in configs:
        resp = await client.post(f"/devices/{device_id}/config-versions", json={"config": config})
        assert resp.status_code == 201, resp.text
        version_ids.append(resp.json()["id"])
    return device_id, version_ids


async def _diff(client, device_id: str, a: str, b: str) -> dict:
    resp = await client.get(
        f"/devices/{device_id}/config-versions/diff", params={"from": a, "to": b}
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.mark.asyncio
async def test_the_route_labels_each_side_with_its_version_number(client):
    device_id, (v1, v2) = await _device_with_versions(
        client,
        {"vlan": 10, "hostname": "h1"},
        {"hostname": "h2", "vlan": 10, "ip": "10.0.0.1"},
    )
    forward = await _diff(client, device_id, v1, v2)
    assert forward == {
        "version_a": v1,
        "version_b": v2,
        "diff": "\n".join(
            [
                "--- v1",
                "+++ v2",
                "@@ -1,4 +1,5 @@",
                " {",
                '-  "hostname": "h1",',
                '+  "hostname": "h2",',
                '+  "ip": "10.0.0.1",',
                '   "vlan": 10',
                " }",
            ]
        ),
    }
    backward = await _diff(client, device_id, v2, v1)
    assert (backward["version_a"], backward["version_b"]) == (v2, v1)
    assert backward["diff"].splitlines()[:2] == ["--- v2", "+++ v1"]


@pytest.mark.asyncio
async def test_the_route_answers_an_empty_diff_for_versions_that_differ_in_key_order(client):
    device_id, (v1, v2) = await _device_with_versions(
        client, {"vlan": 10, "hostname": "h1"}, {"hostname": "h1", "vlan": 10}
    )
    assert (await _diff(client, device_id, v1, v2))["diff"] == ""


# --- version-number allocation: only a unique violation is retried (CFG-VER-5) -------


class _Orig(Exception):
    pass


def _integrity_error(sqlstate: str) -> IntegrityError:
    orig = _Orig("refused")
    orig.sqlstate = sqlstate
    return IntegrityError("INSERT INTO device_config_versions ...", {}, orig)


@pytest.mark.asyncio
@pytest.mark.parametrize("sqlstate", ["23502", "23514"], ids=["not-null", "check"])
async def test_a_refusal_that_is_not_a_unique_violation_propagates_without_a_retry(sqlstate):
    """A NOT NULL or CHECK refusal is not a number collision: it is raised as it
    came, after one attempt, never retried into the 409. (A foreign-key refusal is
    the device deleted under the write: the test below.)"""
    failure = _integrity_error(sqlstate)
    async with TestSessionLocal() as db:
        version = DeviceConfigVersion(
            device_id=uuid.uuid4(),
            connection_type="Management",
            config={},
            created_by=uuid.uuid4(),
        )
        commit = AsyncMock(side_effect=failure)
        with patch.object(db, "commit", new=commit), pytest.raises(IntegrityError) as caught:
            await _commit_new_version(db, version.device_id, version)
    assert caught.value is failure
    assert commit.await_count == 1


@pytest.mark.asyncio
async def test_a_foreign_key_refusal_answers_the_unknown_device_404_without_a_retry():
    """A foreign-key refusal means the device was deleted after the route read it
    (issue #1829): after one attempt, never retried, it answers the route's own 404
    `Device not found`."""
    from fastapi import HTTPException

    failure = _integrity_error("23503")
    async with TestSessionLocal() as db:
        version = DeviceConfigVersion(
            device_id=uuid.uuid4(),
            connection_type="Management",
            config={},
            created_by=uuid.uuid4(),
        )
        commit = AsyncMock(side_effect=failure)
        with patch.object(db, "commit", new=commit), pytest.raises(HTTPException) as caught:
            await _commit_new_version(db, version.device_id, version)
    assert (caught.value.status_code, caught.value.detail) == (404, "Device not found")
    assert caught.value.__cause__ is failure
    assert commit.await_count == 1


@pytest.mark.asyncio
async def test_a_unique_violation_is_retried():
    """The other side of the rule: the same call with a unique violation retries
    (five attempts) and ends in the allocation 409, so the test above is about the
    class of the refusal, not about the patched commit."""
    from fastapi import HTTPException

    async with TestSessionLocal() as db:
        version = DeviceConfigVersion(
            device_id=uuid.uuid4(),
            connection_type="Management",
            config={},
            created_by=uuid.uuid4(),
        )
        commit = AsyncMock(side_effect=_integrity_error("23505"))
        with patch.object(db, "commit", new=commit), pytest.raises(HTTPException) as caught:
            await _commit_new_version(db, version.device_id, version)
    assert caught.value.status_code == 409
    assert commit.await_count == 5
