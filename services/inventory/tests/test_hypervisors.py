import io
import logging
import uuid
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.schemas.hypervisor import HypervisorCreate, HypervisorUpdate
from app.services.hypervisor_service import (
    SECRET_MANAGED_DETAIL,
    SECRETS_ANSWER_UNREADABLE_DETAIL,
    create_hypervisor,
    update_hypervisor,
)
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

TEST_DATABASE_URL = "sqlite+aiosqlite:///:memory:"

engine = create_async_engine(TEST_DATABASE_URL, echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

# Where the secret-existence HTTP call is made; patched per test to drive the
# 200 (exists) / 404 (missing) / transport-error / 5xx branches.
_SECRET_GET = "app.services.hypervisor_service.httpx.AsyncClient.get"


async def override_get_db():
    async with TestSessionLocal() as session:
        yield session


def override_auth_admin():
    return {"sub": "00000000-0000-0000-0000-000000000001", "username": "testadmin", "role": "admin"}


def override_auth_user():
    return {"sub": "00000000-0000-0000-0000-000000000002", "username": "testuser", "role": "user"}


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
async def client():
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user_payload] = override_auth_admin
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.fixture
async def user_client():
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user_payload] = override_auth_user
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


# The internal reveal's answer for a secret no service manages; only `managed_by`
# is read (issue #1650).
_UNMANAGED = {"id": str(uuid.uuid4()), "name": "pve-root", "data": {}, "managed_by": None}


def _secret_ok():
    """Patch the secret-existence call to report an unmanaged secret exists (200)."""
    return patch(_SECRET_GET, new=AsyncMock(return_value=httpx.Response(200, json=_UNMANAGED)))


def _hypervisor_payload(**overrides) -> dict:
    payload = {
        "name": "Proxmox A",
        "description": "Primary lab hypervisor",
        "endpoint": "https://pve.lab.example:8006",
        "hypervisor_type": "proxmox",
        "secret_id": str(uuid.uuid4()),
        "enabled": True,
    }
    payload.update(overrides)
    return payload


# --- CRUD happy paths ---


@pytest.mark.asyncio
async def test_create_hypervisor(client):
    with _secret_ok():
        resp = await client.post("/hypervisors", json=_hypervisor_payload())
    assert resp.status_code == 201
    data = resp.json()
    assert data["name"] == "Proxmox A"
    assert data["hypervisor_type"] == "proxmox"
    assert data["endpoint"] == "https://pve.lab.example:8006"
    assert data["enabled"] is True
    # The audit column is threaded from the acting admin.
    assert data["modified_by"] == "00000000-0000-0000-0000-000000000001"


@pytest.mark.asyncio
async def test_create_hypervisor_stores_every_field_it_is_given(client):
    """A create stores each field of its body, including the non-default ones: a
    disabled hypervisor bookable through a device group answers both on the create
    and on every read (INV-HYP-12)."""
    group = await client.post("/device-groups", json={"name": "Bookers"})
    assert group.status_code == 201
    group_id = group.json()["id"]
    body = _hypervisor_payload(enabled=False, device_group_id=group_id)
    with _secret_ok():
        create = await client.post("/hypervisors", json=body)
    assert create.status_code == 201, create.text
    hid = create.json()["id"]
    listed = (await client.get("/hypervisors")).json()["items"]
    for answer in (create.json(), (await client.get(f"/hypervisors/{hid}")).json(), listed[0]):
        assert answer["id"] == hid
        for key in ("name", "description", "endpoint", "hypervisor_type", "secret_id"):
            assert answer[key] == body[key], key
        assert answer["enabled"] is False
        assert answer["device_group_id"] == group_id


@pytest.mark.asyncio
async def test_list_and_get_hypervisor(client):
    with _secret_ok():
        create = await client.post("/hypervisors", json=_hypervisor_payload())
    hid = create.json()["id"]
    listing = await client.get("/hypervisors")
    assert listing.status_code == 200
    assert listing.json()["total"] == 1
    one = await client.get(f"/hypervisors/{hid}")
    assert one.status_code == 200
    assert one.json()["id"] == hid


@pytest.mark.asyncio
async def test_update_hypervisor_without_secret_change_skips_validation(client):
    with _secret_ok():
        create = await client.post("/hypervisors", json=_hypervisor_payload())
    hid = create.json()["id"]
    # No secret_id in the body: validation must not be invoked. Patch it to blow
    # up if called, proving the update path leaves the secret check untouched.
    with patch(_SECRET_GET, new=AsyncMock(side_effect=AssertionError("should not validate"))):
        resp = await client.put(f"/hypervisors/{hid}", json={"description": "Updated"})
    assert resp.status_code == 200
    assert resp.json()["description"] == "Updated"


@pytest.mark.asyncio
async def test_update_hypervisor_can_clear_description(client):
    """issue #1654: an explicit null clears the description, which the edit form
    sends for a blank field; an update that does not name it keeps it."""
    with _secret_ok():
        create = await client.post("/hypervisors", json=_hypervisor_payload())
    hid = create.json()["id"]
    # A changed endpoint validates the secret again (INV-HYP-6), so it is answered.
    with _secret_ok():
        kept = await client.put(f"/hypervisors/{hid}", json={"endpoint": "https://pve2:8006"})
    assert kept.status_code == 200
    assert kept.json()["description"] == "Primary lab hypervisor"
    cleared = await client.put(f"/hypervisors/{hid}", json={"description": None})
    assert cleared.status_code == 200
    assert cleared.json()["description"] is None
    assert (await client.get(f"/hypervisors/{hid}")).json()["description"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["name", "endpoint", "hypervisor_type", "secret_id", "enabled"])
async def test_update_hypervisor_explicit_null_on_not_null_field_is_422_and_changes_nothing(
    client, field
):
    """issue #1654: an explicit null on a NOT NULL column used to reach the commit
    and answer a false 409 name clash. It is refused by name before any database
    or secrets-service work."""
    with _secret_ok():
        create = await client.post("/hypervisors", json=_hypervisor_payload())
    hid = create.json()["id"]
    before = (await client.get(f"/hypervisors/{hid}")).json()
    with patch(_SECRET_GET, new=AsyncMock(side_effect=AssertionError("should not validate"))):
        resp = await client.put(f"/hypervisors/{hid}", json={field: None})
    assert resp.status_code == 422
    assert [(e["loc"], e["msg"]) for e in resp.json()["detail"]] == [
        (
            ["body", field],
            f"Value error, {field} cannot be null; omit the field to leave it unchanged",
        )
    ]
    assert (await client.get(f"/hypervisors/{hid}")).json() == before


@pytest.mark.asyncio
async def test_update_hypervisor_duplicate_name_409(client):
    """A real name clash on rename still answers the name-clash 409."""
    with _secret_ok():
        await client.post("/hypervisors", json=_hypervisor_payload(name="Taken"))
        create = await client.post("/hypervisors", json=_hypervisor_payload())
    hid = create.json()["id"]
    resp = await client.put(f"/hypervisors/{hid}", json={"name": "Taken"})
    assert resp.status_code == 409
    assert resp.json()["detail"] == "Hypervisor with name 'Taken' already exists"


class _PgOrig(Exception):
    """An asyncpg-shaped refusal: the class is its SQLSTATE, the text says nothing."""

    def __init__(self, sqlstate: str) -> None:
        super().__init__("refused")
        self.sqlstate = sqlstate


class _SqliteOrig(Exception):
    """A sqlite3-shaped refusal: the class is its extended error name."""

    def __init__(self, sqlite_errorname: str) -> None:
        super().__init__("refused")
        self.sqlite_errorname = sqlite_errorname


def _refusal(orig: Exception) -> IntegrityError:
    return IntegrityError("UPDATE hypervisors SET ...", {}, orig)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "orig",
    [
        _PgOrig("23503"),
        _PgOrig("23502"),
        _PgOrig("23514"),
        _SqliteOrig("SQLITE_CONSTRAINT_FOREIGNKEY"),
        _SqliteOrig("SQLITE_CONSTRAINT_NOTNULL"),
    ],
    ids=["pg-fk", "pg-notnull", "pg-check", "sqlite-fk", "sqlite-notnull"],
)
@pytest.mark.parametrize("write", ["create", "update"])
async def test_hypervisor_write_other_integrity_error_is_not_a_name_clash(orig, write):
    """issue #1654: only a unique violation is a taken name; any other refusal at
    commit (a device group deleted after the check, say) answers the generic 409,
    classified by SQLSTATE, never by the error's text."""
    async with TestSessionLocal() as db:
        with _secret_ok():
            existing = await create_hypervisor(db, HypervisorCreate(**_hypervisor_payload()))
            with patch.object(db, "commit", side_effect=_refusal(orig)):
                with pytest.raises(HTTPException) as exc:
                    if write == "create":
                        await create_hypervisor(
                            db, HypervisorCreate(**_hypervisor_payload(name="Second"))
                        )
                    else:
                        await update_hypervisor(db, existing.id, HypervisorUpdate(name="Second"))
    assert exc.value.status_code == 409
    assert exc.value.detail == "Hypervisor violates a database constraint"


@pytest.mark.asyncio
async def test_update_hypervisor_refusal_without_a_name_reads_no_row_and_logs_the_sqlstate_only(
    caplog,
):
    """issue #1654: an update whose body does not name the hypervisor takes the
    conflict name before the commit, so the refusal never reads the row the
    rollback expired, and the log line names the SQLSTATE and nothing else."""
    caplog.set_level(logging.INFO)
    async with TestSessionLocal() as db:
        with _secret_ok():
            existing = await create_hypervisor(db, HypervisorCreate(**_hypervisor_payload()))
        with patch.object(db, "commit", side_effect=_refusal(_PgOrig("23503"))):
            with pytest.raises(HTTPException) as exc:
                await update_hypervisor(db, existing.id, HypervisorUpdate(description="o"))
    assert exc.value.status_code == 409
    assert exc.value.detail == "Hypervisor violates a database constraint"
    assert [
        r.getMessage() for r in caplog.records if r.name == "app.services.hypervisor_service"
    ] == ["hypervisor write refused by the database: sqlstate=23503"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "orig",
    [_PgOrig("23505"), _SqliteOrig("SQLITE_CONSTRAINT_UNIQUE")],
    ids=["pg-unique", "sqlite-unique"],
)
@pytest.mark.parametrize("write", ["create", "update"])
async def test_hypervisor_write_unique_violation_is_a_taken_name(orig, write):
    async with TestSessionLocal() as db:
        with _secret_ok():
            existing = await create_hypervisor(db, HypervisorCreate(**_hypervisor_payload()))
            with patch.object(db, "commit", side_effect=_refusal(orig)):
                with pytest.raises(HTTPException) as exc:
                    if write == "create":
                        await create_hypervisor(
                            db, HypervisorCreate(**_hypervisor_payload(name="Second"))
                        )
                    else:
                        await update_hypervisor(db, existing.id, HypervisorUpdate(name="Second"))
    assert exc.value.status_code == 409
    assert exc.value.detail == "Hypervisor with name 'Second' already exists"


@pytest.mark.asyncio
async def test_update_hypervisor_changed_secret_revalidates(client):
    with _secret_ok():
        create = await client.post("/hypervisors", json=_hypervisor_payload())
    hid = create.json()["id"]
    new_secret = str(uuid.uuid4())
    with _secret_ok():
        resp = await client.put(f"/hypervisors/{hid}", json={"secret_id": new_secret})
    assert resp.status_code == 200
    assert resp.json()["secret_id"] == new_secret


@pytest.mark.asyncio
async def test_delete_hypervisor(client):
    with _secret_ok():
        create = await client.post("/hypervisors", json=_hypervisor_payload())
    hid = create.json()["id"]
    resp = await client.delete(f"/hypervisors/{hid}")
    assert resp.status_code == 204
    assert (await client.get(f"/hypervisors/{hid}")).status_code == 404


# --- Secret-existence validation ---


@pytest.mark.asyncio
async def test_create_hypervisor_missing_secret_422(client):
    with patch(_SECRET_GET, new=AsyncMock(return_value=httpx.Response(404))):
        resp = await client.post("/hypervisors", json=_hypervisor_payload())
    assert resp.status_code == 422
    assert resp.json()["detail"] == "Secret does not exist"


@pytest.mark.asyncio
async def test_create_hypervisor_with_an_unreadable_secret_is_422_not_503(client):
    """OPS-SECRET-19: the secrets service answers 409 for a secret whose stored data
    cannot be read until an admin replaces it. That is a fix the caller can make,
    not an outage, so it is not the 503 every other non-200 answer gets."""
    with patch(_SECRET_GET, new=AsyncMock(return_value=httpx.Response(409))):
        resp = await client.post("/hypervisors", json=_hypervisor_payload())
    assert resp.status_code == 422
    assert resp.json()["detail"] == (
        "Secret data cannot be read; an admin must replace it in the secrets service"
    )


@pytest.mark.asyncio
async def test_create_hypervisor_secrets_transport_error_503(client):
    with patch(_SECRET_GET, new=AsyncMock(side_effect=httpx.ConnectError("refused"))):
        resp = await client.post("/hypervisors", json=_hypervisor_payload())
    assert resp.status_code == 503
    assert resp.json()["detail"] == "secrets service unreachable while validating secret"


@pytest.mark.asyncio
async def test_create_hypervisor_secrets_5xx_503(client):
    with patch(_SECRET_GET, new=AsyncMock(return_value=httpx.Response(500))):
        resp = await client.post("/hypervisors", json=_hypervisor_payload())
    assert resp.status_code == 503
    assert resp.json()["detail"] == "secrets service returned 500 while validating secret"


# --- Issue #1650: a secret a service manages is never a hypervisor credential ---


def _secret_answer(body=None, raw=None):
    if raw is not None:
        return patch(_SECRET_GET, new=AsyncMock(return_value=httpx.Response(200, content=raw)))
    return patch(_SECRET_GET, new=AsyncMock(return_value=httpx.Response(200, json=body)))


# Every non-null manager refuses, the ones the secrets service does not list too.
_MANAGERS = ["integration", "another-service", ""]

# A 200 that cannot say whether the secret is managed: fail closed.
_UNREADABLE_ANSWERS = [
    (None, b""),
    (None, b"<html>proxy</html>"),
    ([_UNMANAGED], None),
    ({"id": "x", "name": "pve-root", "data": {}}, None),
    ("managed_by", None),
]
_UNREADABLE_IDS = ["empty", "not-json", "list", "no-managed-by", "string"]


async def _create_with_unmanaged_secret(client) -> dict:
    with _secret_ok():
        create = await client.post("/hypervisors", json=_hypervisor_payload())
    assert create.status_code == 201
    return create.json()


@pytest.mark.asyncio
@pytest.mark.parametrize("managed_by", _MANAGERS)
async def test_create_hypervisor_with_a_managed_secret_is_422_and_stores_nothing(
    client, managed_by
):
    with _secret_answer({**_UNMANAGED, "managed_by": managed_by}):
        resp = await client.post("/hypervisors", json=_hypervisor_payload())
    assert resp.status_code == 422
    assert resp.json()["detail"] == SECRET_MANAGED_DETAIL
    assert (await client.get("/hypervisors")).json()["total"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("managed_by", _MANAGERS)
async def test_update_pointing_a_hypervisor_at_a_managed_secret_is_422_and_changes_nothing(
    client, managed_by
):
    created = await _create_with_unmanaged_secret(client)
    with _secret_answer({**_UNMANAGED, "managed_by": managed_by}):
        resp = await client.put(
            f"/hypervisors/{created['id']}",
            json={"secret_id": str(uuid.uuid4()), "description": "changed"},
        )
    assert resp.status_code == 422
    assert resp.json()["detail"] == SECRET_MANAGED_DETAIL
    assert (await client.get(f"/hypervisors/{created['id']}")).json() == created


@pytest.mark.asyncio
async def test_a_hypervisor_already_pointing_at_a_managed_secret_can_still_be_edited(client):
    """A reference made before the secret was marked managed is kept: an update
    that changes neither `secret_id` nor a field that decides where it is sent asks
    the secrets service nothing (INV-HYP-5), so the hypervisor's other fields stay
    editable and it keeps working."""
    created = await _create_with_unmanaged_secret(client)
    managed = AsyncMock(return_value=httpx.Response(200, json={**_UNMANAGED, "managed_by": "x"}))
    with patch(_SECRET_GET, new=managed):
        resp = await client.put(
            f"/hypervisors/{created['id']}",
            json={"secret_id": created["secret_id"], "description": "changed"},
        )
    assert resp.status_code == 200
    assert resp.json()["description"] == "changed"
    assert managed.await_count == 0


# The fields that decide where the credential is sent, each with a changed value.
_DESTINATION_CHANGES = [
    {"endpoint": "https://elsewhere.example:8006"},
    {"hypervisor_type": "vsphere"},
]
_DESTINATION_IDS = ["endpoint", "hypervisor_type"]


async def _row_as_stored(client, hypervisor_id: str) -> dict:
    return (await client.get(f"/hypervisors/{hypervisor_id}")).json()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", _DESTINATION_CHANGES, ids=_DESTINATION_IDS)
@pytest.mark.parametrize("managed_by", _MANAGERS)
async def test_moving_a_hypervisor_that_points_at_a_managed_secret_is_422_and_changes_nothing(
    client, change, managed_by
):
    """A reference made before the secret was marked managed is kept only while the
    credential goes where it went: changing the endpoint or the type validates the
    stored secret again, and a managed one is refused."""
    created = await _create_with_unmanaged_secret(client)
    managed = AsyncMock(
        return_value=httpx.Response(200, json={**_UNMANAGED, "managed_by": managed_by})
    )
    with patch(_SECRET_GET, new=managed):
        resp = await client.put(
            f"/hypervisors/{created['id']}", json={**change, "description": "moved"}
        )
    assert resp.status_code == 422
    assert resp.json()["detail"] == SECRET_MANAGED_DETAIL
    assert await _row_as_stored(client, created["id"]) == created
    [call] = managed.await_args_list
    assert call.args[0].endswith(f"/internal/secrets/{created['secret_id']}/value")


@pytest.mark.asyncio
@pytest.mark.parametrize("change", _DESTINATION_CHANGES, ids=_DESTINATION_IDS)
async def test_moving_a_hypervisor_validates_its_unmanaged_secret_and_passes(client, change):
    created = await _create_with_unmanaged_secret(client)
    unmanaged = AsyncMock(return_value=httpx.Response(200, json=_UNMANAGED))
    with patch(_SECRET_GET, new=unmanaged):
        resp = await client.put(f"/hypervisors/{created['id']}", json=change)
    assert resp.status_code == 200
    [(field, value)] = change.items()
    assert resp.json()[field] == value
    [call] = unmanaged.await_args_list
    assert call.args[0].endswith(f"/internal/secrets/{created['secret_id']}/value")


@pytest.mark.asyncio
async def test_moving_a_hypervisor_and_choosing_another_secret_validates_the_new_one(client):
    created = await _create_with_unmanaged_secret(client)
    new_secret = str(uuid.uuid4())
    unmanaged = AsyncMock(return_value=httpx.Response(200, json=_UNMANAGED))
    with patch(_SECRET_GET, new=unmanaged):
        resp = await client.put(
            f"/hypervisors/{created['id']}",
            json={"endpoint": "https://elsewhere.example:8006", "secret_id": new_secret},
        )
    assert resp.status_code == 200
    [call] = unmanaged.await_args_list
    assert call.args[0].endswith(f"/internal/secrets/{new_secret}/value")


@pytest.mark.asyncio
async def test_an_update_sending_every_field_as_stored_asks_the_secrets_service_nothing(client):
    """The edit form sends every field; an endpoint, type, and secret equal to the
    stored ones are not a change, so a hypervisor pointing at a managed secret can
    still have its description edited."""
    created = await _create_with_unmanaged_secret(client)
    never = AsyncMock(side_effect=AssertionError("should not validate"))
    with patch(_SECRET_GET, new=never):
        resp = await client.put(
            f"/hypervisors/{created['id']}",
            json={
                "name": created["name"],
                "endpoint": created["endpoint"],
                "hypervisor_type": created["hypervisor_type"],
                "secret_id": created["secret_id"],
                "enabled": created["enabled"],
                "description": "edited",
            },
        )
    assert resp.status_code == 200
    assert resp.json()["description"] == "edited"
    assert never.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("change", _DESTINATION_CHANGES, ids=_DESTINATION_IDS)
@pytest.mark.parametrize(("body", "raw"), _UNREADABLE_ANSWERS, ids=_UNREADABLE_IDS)
async def test_moving_a_hypervisor_fails_closed_on_an_answer_without_managed_by(
    client, change, body, raw
):
    created = await _create_with_unmanaged_secret(client)
    with _secret_answer(body, raw):
        resp = await client.put(f"/hypervisors/{created['id']}", json=change)
    assert resp.status_code == 503
    assert resp.json()["detail"] == SECRETS_ANSWER_UNREADABLE_DETAIL
    assert await _row_as_stored(client, created["id"]) == created


@pytest.mark.asyncio
@pytest.mark.parametrize(("body", "raw"), _UNREADABLE_ANSWERS, ids=_UNREADABLE_IDS)
async def test_create_hypervisor_fails_closed_on_an_answer_without_managed_by(
    client, caplog, body, raw
):
    caplog.set_level(logging.ERROR, logger="app.services.hypervisor_service")
    with _secret_answer(body, raw):
        resp = await client.post("/hypervisors", json=_hypervisor_payload())
    assert resp.status_code == 503
    assert resp.json()["detail"] == SECRETS_ANSWER_UNREADABLE_DETAIL
    assert (await client.get("/hypervisors")).json()["total"] == 0
    assert "proxy" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(("body", "raw"), _UNREADABLE_ANSWERS, ids=_UNREADABLE_IDS)
async def test_update_to_a_new_secret_fails_closed_on_an_answer_without_managed_by(
    client, body, raw
):
    created = await _create_with_unmanaged_secret(client)
    with _secret_answer(body, raw):
        resp = await client.put(
            f"/hypervisors/{created['id']}", json={"secret_id": str(uuid.uuid4())}
        )
    assert resp.status_code == 503
    assert resp.json()["detail"] == SECRETS_ANSWER_UNREADABLE_DETAIL
    assert (await client.get(f"/hypervisors/{created['id']}")).json() == created


# --- Delete-block when a template references the hypervisor ---


async def _create_hypervisor_driver(client, name: str) -> str:
    content = b"PK\x03\x04test"
    resp = await client.post(
        "/drivers",
        data={"name": name, "connection_type": "Hypervisor"},
        files={"file": ("driver.zip", io.BytesIO(content), "application/zip")},
    )
    assert resp.status_code == 201
    return resp.json()["id"]


_DYNAMIC_SECTIONS = [
    {
        "name": "Instance",
        "fields": [
            {"key": "image", "label": "Image", "type": "string", "required": True},
            {"key": "cpu", "label": "CPU", "type": "number", "default": 2},
        ],
    }
]


@pytest.mark.asyncio
@patch("app.services.driver_service.upload_object", side_effect=lambda *a, **k: None)
async def test_delete_hypervisor_blocked_by_template(mock_up, client):
    with _secret_ok():
        hv = await client.post("/hypervisors", json=_hypervisor_payload())
    hid = hv.json()["id"]
    driver_id = await _create_hypervisor_driver(client, "Recipe Driver")
    tmpl = await client.post(
        "/templates",
        json={
            "name": "Linux VM",
            "template_type": "dynamic",
            "driver_id": driver_id,
            "hypervisor_id": hid,
            "sections": _DYNAMIC_SECTIONS,
        },
    )
    assert tmpl.status_code == 201
    resp = await client.delete(f"/hypervisors/{hid}")
    assert resp.status_code == 409
    assert resp.json()["detail"] == "Cannot delete hypervisor: templates still reference it"

    # INV-HYP-7 counts this hypervisor's templates only: another hypervisor, which no
    # template names, deletes while this one's template remains.
    with _secret_ok():
        free = await client.post("/hypervisors", json=_hypervisor_payload(name="Proxmox B"))
    free_id = free.json()["id"]
    assert (await client.delete(f"/hypervisors/{free_id}")).status_code == 204
    assert (await client.get(f"/hypervisors/{free_id}")).status_code == 404
    assert (await client.get(f"/hypervisors/{hid}")).status_code == 200


# --- Not found and duplicate ---


@pytest.mark.asyncio
async def test_get_hypervisor_not_found(client):
    """An unknown id is 404 while other hypervisors exist, and each known id
    answers its own row: the read is by the path's id."""
    ids = {}
    for name in ("Proxmox A", "Proxmox B"):
        with _secret_ok():
            ids[name] = (
                await client.post("/hypervisors", json=_hypervisor_payload(name=name))
            ).json()["id"]
    for name, hid in ids.items():
        one = await client.get(f"/hypervisors/{hid}")
        assert (one.status_code, one.json()["name"]) == (200, name)
    resp = await client.get(f"/hypervisors/{uuid.uuid4()}")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_delete_hypervisor_not_found(client):
    resp = await client.delete(f"/hypervisors/{uuid.uuid4()}")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_create_hypervisor_duplicate_name_409(client):
    with _secret_ok():
        await client.post("/hypervisors", json=_hypervisor_payload())
    with _secret_ok():
        resp = await client.post("/hypervisors", json=_hypervisor_payload())
    assert resp.status_code == 409
    assert "already exists" in resp.json()["detail"]


# --- Permissions ---


@pytest.mark.asyncio
async def test_user_cannot_create_hypervisor(user_client):
    with _secret_ok():
        resp = await user_client.post("/hypervisors", json=_hypervisor_payload())
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_user_cannot_list_hypervisors(user_client):
    resp = await user_client.get("/hypervisors")
    assert resp.status_code == 403


# --- Internal endpoint ---


@pytest.mark.asyncio
async def test_internal_get_hypervisor(client):
    with _secret_ok():
        create = await client.post("/hypervisors", json=_hypervisor_payload())
    hid = create.json()["id"]
    resp = await client.get(
        f"/hypervisors/{hid}/internal", headers={"X-Internal-Token": "test-token"}
    )
    assert resp.status_code == 200
    data = resp.json()
    # Exactly the field set ADR 0004 pinned, and ADR 0021's switch device.
    assert set(data.keys()) == {
        "id",
        "name",
        "endpoint",
        "hypervisor_type",
        "secret_id",
        "enabled",
        "switch_device_id",
    }
    assert data["switch_device_id"] is None
    assert data["id"] == hid


@pytest.mark.asyncio
async def test_internal_get_hypervisor_bad_token_403(client):
    with _secret_ok():
        create = await client.post("/hypervisors", json=_hypervisor_payload())
    hid = create.json()["id"]
    resp = await client.get(f"/hypervisors/{hid}/internal", headers={"X-Internal-Token": "wrong"})
    assert resp.status_code == 403
    assert resp.json()["detail"] == "Invalid internal token"


@pytest.mark.asyncio
async def test_internal_get_hypervisor_not_found(client):
    resp = await client.get(
        f"/hypervisors/{uuid.uuid4()}/internal", headers={"X-Internal-Token": "test-token"}
    )
    assert resp.status_code == 404


# --- by-secret reverse lookup (issue #456) -----------------------------------


@pytest.mark.asyncio
async def test_by_secret_internal_lists_referencing_hypervisors(client):
    """The lookup returns exactly the referencing hypervisors, name-ordered."""
    secret_id = str(uuid.uuid4())
    with _secret_ok():
        r1 = await client.post(
            "/hypervisors", json=_hypervisor_payload(name="B HV", secret_id=secret_id)
        )
        r2 = await client.post(
            "/hypervisors", json=_hypervisor_payload(name="A HV", secret_id=secret_id)
        )
        r3 = await client.post("/hypervisors", json=_hypervisor_payload(name="Other HV"))
    assert r1.status_code == 201 and r2.status_code == 201 and r3.status_code == 201

    resp = await client.get(
        f"/hypervisors/by-secret/{secret_id}/internal",
        headers={"X-Internal-Token": "test-token"},
    )
    assert resp.status_code == 200
    items = resp.json()
    assert [i["name"] for i in items] == ["A HV", "B HV"]
    assert {i["id"] for i in items} == {r1.json()["id"], r2.json()["id"]}
    # The pinned minimal pair: the secrets guard needs nothing else.
    assert all(set(i.keys()) == {"id", "name"} for i in items)


@pytest.mark.asyncio
async def test_by_secret_internal_unknown_secret_returns_empty(client):
    """An unreferenced (or nonexistent) secret is not an error: 200 []."""
    resp = await client.get(
        f"/hypervisors/by-secret/{uuid.uuid4()}/internal",
        headers={"X-Internal-Token": "test-token"},
    )
    assert resp.status_code == 200
    assert resp.json() == []


@pytest.mark.asyncio
async def test_by_secret_internal_bad_token_403(client):
    resp = await client.get(
        f"/hypervisors/by-secret/{uuid.uuid4()}/internal",
        headers={"X-Internal-Token": "wrong"},
    )
    assert resp.status_code == 403
    assert resp.json()["detail"] == "Invalid internal token"
