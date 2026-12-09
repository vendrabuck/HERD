"""What a stored secret row holds and who writes each of its columns (OPS-SECRET-1,
OPS-SECRET-11, OPS-SECRET-22, OPS-SECRET-26, OPS-SECRET-31).

- The two tables refuse SQL NULL in exactly the columns a secret and a key version
  cannot do without, and take it in every other column, each tried alone on a row
  that is otherwise complete (the complete row is stored first, beside it). The
  migration chain's nullability is held equal to the models' by the parity suite
  (OPS-SCHEMA-10).
- `created_by` and `updated_by` are the admin who created the secret; a PUT by another
  admin sets `updated_by` to that admin and leaves `created_by`, whichever fields its
  body gives: only a description, only a type, only data, or none. A secret a service
  creates through the internal route has neither, and is stored with its manager's
  type.
- `updated_at` is set when the row is created and set again by the service's ORM
  (`onupdate` in the model, not a database trigger) whenever a write through it
  changes a column of the row: a PUT by another admin moves it, whichever fields its
  body gives; a PUT with no field by the admin who last updated the secret changes no
  column and leaves it; a read (metadata or reveal) leaves it; `created_at` stays
  where it was.
- A PUT takes a description of up to 1024 characters, as the create does, and refuses
  a longer one with the shared 422 (pydantic's `too_long` item, worded for the
  `ColumnText` type it checks after) and keeps the stored one.

The rows are written on in-memory SQLite, the suite's database, which enforces NOT
NULL like Postgres; the column types and lengths themselves are compared with the
migration chain on Postgres by `services/common/tests/test_migration_model_parity_live_pg.py`.
"""

import uuid
from datetime import datetime

import jwt
import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models import KeyVersion, Secret
from app.services.keyring import bootstrap_keyring
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

INTERNAL = {"X-Internal-Token": "test-token"}  # conftest.py's INTERNAL_API_TOKEN
LONG_AGO = datetime(2001, 2, 3, 4, 5, 6)


def _auth(sub: str, role: str = "admin") -> dict:
    token = jwt.encode({"sub": sub, "role": role}, settings.secret_key, algorithm="HS256")
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def factory():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


# --- NULL, column by column ---

# Every column but the primary key, to whether the table refuses SQL NULL in it.
KEY_VERSION_COLUMNS = {"wrapped_dek": True, "created_at": True, "retired_at": False}
SECRET_COLUMNS = {
    "name": True,
    "type": True,
    "description": False,
    "managed_by": False,
    "ciphertext": True,
    "nonce": True,
    "key_version": True,
    "created_by": False,
    "updated_by": False,
    "created_at": True,
    "updated_at": True,
}


def test_the_tables_name_every_column():
    for table, expected in ((KeyVersion, KEY_VERSION_COLUMNS), (Secret, SECRET_COLUMNS)):
        columns = {c.name for c in table.__table__.columns if not c.primary_key}
        assert columns == set(expected), table.__tablename__


def _key_version(version: int) -> dict:
    return {"version": version, "wrapped_dek": b"wrapped", "created_at": LONG_AGO}


def _secret(name: str) -> dict:
    return {
        "id": uuid.uuid4(),
        "name": name,
        "type": "generic",
        "description": "d",
        "managed_by": "integration",
        "ciphertext": b"c",
        "nonce": b"n",
        "key_version": 1,
        "created_by": uuid.uuid4(),
        "updated_by": uuid.uuid4(),
        "created_at": LONG_AGO,
        "updated_at": LONG_AGO,
    }


async def _insert(factory, table, row: dict) -> bool:
    """Whether the table stores `row`."""
    async with factory() as session:
        try:
            await session.execute(table.__table__.insert().values(**row))
            await session.commit()
        except IntegrityError:
            await session.rollback()
            return False
    return True


@pytest.mark.parametrize(("column", "refused"), sorted(KEY_VERSION_COLUMNS.items()))
async def test_key_versions_refuses_null_exactly_where_it_must(factory, column, refused):
    assert await _insert(factory, KeyVersion, _key_version(1))
    assert await _insert(factory, KeyVersion, {**_key_version(2), column: None}) is not refused


@pytest.mark.parametrize(("column", "refused"), sorted(SECRET_COLUMNS.items()))
async def test_secrets_refuses_null_exactly_where_it_must(factory, column, refused):
    assert await _insert(factory, KeyVersion, _key_version(1))
    assert await _insert(factory, Secret, _secret("complete"))
    assert await _insert(factory, Secret, {**_secret("one-null"), column: None}) is not refused


# --- who writes the row, and when updated_at moves ---


@pytest.fixture
async def client(factory, monkeypatch):
    async def _override_get_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_get_db
    async with factory() as session:
        monkeypatch.setattr(
            app.state,
            "keyring",
            await bootstrap_keyring(session, kek_encoded=settings.secrets_kek),
            raising=False,
        )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            yield c
    finally:
        app.dependency_overrides.clear()


async def _set_written_long_ago(factory, secret_id: str) -> None:
    async with factory() as session:
        await session.execute(
            update(Secret)
            .where(Secret.id == uuid.UUID(secret_id))
            .values(created_at=LONG_AGO, updated_at=LONG_AGO)
        )
        await session.commit()


# Each body a PUT can carry, by the fields it gives.
PUT_BODIES = {
    "description": {"description": "edited"},
    "type": {"type": "token"},
    "data": {"data": {"k": "w"}},
    "none": {},
}


@pytest.mark.parametrize("body", list(PUT_BODIES.values()), ids=list(PUT_BODIES))
async def test_create_records_its_admin_and_a_put_records_its_own(client, factory, body):
    creator, editor = str(uuid.uuid4()), str(uuid.uuid4())
    resp = await client.post(
        "/secrets", json={"name": "who-wrote-it", "data": {"k": "v"}}, headers=_auth(creator)
    )
    assert resp.status_code == 201, resp.text
    created = resp.json()
    assert (created["created_by"], created["updated_by"]) == (creator, creator)
    await _set_written_long_ago(factory, created["id"])

    resp = await client.put(f"/secrets/{created['id']}", json=body, headers=_auth(editor))
    assert resp.status_code == 200, resp.text
    for answer in (
        resp.json(),
        (await client.get(f"/secrets/{created['id']}", headers=_auth(creator))).json(),
    ):
        assert (answer["created_by"], answer["updated_by"]) == (creator, editor)
        assert answer["created_at"] == LONG_AGO.isoformat()
        assert datetime.fromisoformat(answer["updated_at"]).year >= 2026


@pytest.mark.parametrize("same_admin", [True, False], ids=["same-admin", "other-admin"])
async def test_a_put_with_no_field_moves_updated_at_only_for_another_admin(
    client, factory, same_admin
):
    """A PUT with no field changes no column when its admin is the last updater, so
    `updated_at` stays; by another admin it changes `updated_by`, so `updated_at`
    moves (OPS-SECRET-26, OPS-SECRET-31)."""
    creator, other = str(uuid.uuid4()), str(uuid.uuid4())
    editor = creator if same_admin else other
    resp = await client.post(
        "/secrets", json={"name": "no-field-put", "data": {"k": "v"}}, headers=_auth(creator)
    )
    assert resp.status_code == 201, resp.text
    secret_id = resp.json()["id"]
    await _set_written_long_ago(factory, secret_id)

    resp = await client.put(f"/secrets/{secret_id}", json={}, headers=_auth(editor))
    assert resp.status_code == 200, resp.text
    resp = await client.get(f"/secrets/{secret_id}", headers=_auth(creator))
    stored = resp.json()
    assert (stored["created_by"], stored["updated_by"]) == (creator, editor)
    assert stored["created_at"] == LONG_AGO.isoformat()
    if same_admin:
        assert stored["updated_at"] == LONG_AGO.isoformat()
    else:
        assert datetime.fromisoformat(stored["updated_at"]).year >= 2026


async def test_a_managed_secret_has_no_acting_user_and_its_managers_type(client):
    resp = await client.post(
        "/internal/secrets",
        json={
            "name": "webhook-signing-key-row",
            "type": "token",
            "data": {"hmac_key": "k"},
            "managed_by": "integration",
        },
        headers=INTERNAL,
    )
    assert resp.status_code == 201, resp.text
    created = resp.json()
    assert (created["type"], created["created_by"], created["updated_by"]) == ("token", None, None)
    resp = await client.get(f"/secrets/{created['id']}", headers=_auth(str(uuid.uuid4())))
    assert resp.status_code == 200
    stored = resp.json()
    assert (stored["type"], stored["managed_by"]) == ("token", "integration")


async def test_a_put_moves_updated_at_and_a_read_does_not(client, factory):
    admin = _auth(str(uuid.uuid4()))
    resp = await client.post(
        "/secrets", json={"name": "when-written", "data": {"k": "v"}}, headers=admin
    )
    secret_id = resp.json()["id"]
    await _set_written_long_ago(factory, secret_id)

    for path in (f"/secrets/{secret_id}", f"/secrets/{secret_id}/value"):
        assert (await client.get(path, headers=admin)).status_code == 200
    resp = await client.get(f"/secrets/{secret_id}", headers=admin)
    assert resp.json()["updated_at"] == LONG_AGO.isoformat()

    resp = await client.put(f"/secrets/{secret_id}", json={"description": "d"}, headers=admin)
    assert resp.status_code == 200, resp.text
    moved = datetime.fromisoformat(resp.json()["updated_at"])
    assert moved.year >= 2026
    assert resp.json()["created_at"] == LONG_AGO.isoformat()
    resp = await client.get(f"/secrets/{secret_id}", headers=admin)
    assert datetime.fromisoformat(resp.json()["updated_at"]) == moved


@pytest.mark.parametrize("length", [1, 1023, 1024])
async def test_a_put_stores_a_description_up_to_1024_characters(client, length):
    admin = _auth(str(uuid.uuid4()))
    resp = await client.post(
        "/secrets", json={"name": "described", "data": {"k": "v"}}, headers=admin
    )
    secret_id = resp.json()["id"]
    description = "d" * length
    resp = await client.put(
        f"/secrets/{secret_id}", json={"description": description}, headers=admin
    )
    assert resp.status_code == 200, resp.text
    resp = await client.get(f"/secrets/{secret_id}", headers=admin)
    assert resp.json()["description"] == description


@pytest.mark.parametrize("length", [1025, 1100])
async def test_a_put_refuses_a_description_past_1024_characters_and_keeps_the_old(client, length):
    admin = _auth(str(uuid.uuid4()))
    resp = await client.post(
        "/secrets",
        json={"name": "described", "description": "kept", "data": {"k": "v"}},
        headers=admin,
    )
    secret_id = resp.json()["id"]
    resp = await client.put(
        f"/secrets/{secret_id}", json={"description": "d" * length}, headers=admin
    )
    assert resp.status_code == 422
    assert resp.json() == {
        "detail": [
            {
                "type": "too_long",
                "loc": ["body", "description"],
                "msg": f"Value should have at most 1024 items after validation, not {length}",
            }
        ]
    }
    resp = await client.get(f"/secrets/{secret_id}", headers=admin)
    assert resp.json()["description"] == "kept"
