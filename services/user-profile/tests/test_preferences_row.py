"""The stored preferences row (OPS-PREF-11).

- A row created with nothing but its user id holds three empty objects, and the table
  refuses a row whose `saved_filters`, `page_sizes`, or `extras` is SQL NULL.
- `updated_at` is written by the database: when the row is created, and again by each
  PUT, PATCH, or DELETE that changes a stored object. A read, through `GET
  /preferences` or the internal read, leaves it as it was.

The row is set to a fixed past `updated_at` before each write, since SQLite's clock
reads whole seconds: a write in the same second as the create would otherwise show
no change.
"""

import uuid
from datetime import UTC, datetime

import pytest
from app.database import Base, get_db
from app.main import app
from app.models.preferences import UserPreferences
from app.routers.preferences import get_current_user_payload
from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert, null, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

USER_ID = uuid.uuid4()
_FIELDS = ("saved_filters", "page_sizes", "extras")
_PAST = datetime(2020, 1, 1)
_INTERNAL = {"X-Internal-Token": "test-internal-token"}


@pytest.fixture
async def session_factory():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def client(session_factory):
    async def _override_get_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": str(USER_ID),
        "role": "user",
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()


async def _row(session_factory, user_id=USER_ID) -> UserPreferences:
    async with session_factory() as session:
        return (
            await session.execute(select(UserPreferences).where(UserPreferences.user_id == user_id))
        ).scalar_one()


# --- the objects of a new row ---


async def test_a_row_created_with_only_its_user_id_holds_three_empty_objects(session_factory):
    other = uuid.uuid4()
    async with session_factory() as session:
        session.add(UserPreferences(user_id=USER_ID))
        session.add(UserPreferences(user_id=other, extras={"theme": "dark"}))
        await session.commit()
    row = await _row(session_factory)
    assert {name: getattr(row, name) for name in _FIELDS} == {name: {} for name in _FIELDS}
    row = await _row(session_factory, other)
    assert {name: getattr(row, name) for name in _FIELDS} == {
        "saved_filters": {},
        "page_sizes": {},
        "extras": {"theme": "dark"},
    }


@pytest.mark.parametrize("field", _FIELDS)
async def test_the_table_refuses_a_row_whose_object_is_sql_null(session_factory, field):
    values = {"user_id": USER_ID, **{name: {} for name in _FIELDS}, field: null()}
    async with session_factory() as session:
        with pytest.raises(IntegrityError) as refused:
            await session.execute(insert(UserPreferences).values(**values))
        await session.rollback()
    assert str(refused.value.orig) == f"NOT NULL constraint failed: user_preferences.{field}"
    async with session_factory() as session:
        assert (await session.execute(select(UserPreferences))).scalars().all() == []


# --- updated_at ---


def _now() -> datetime:
    """The database clock's reading: UTC, whole seconds, no zone (SQLite)."""
    return datetime.now(UTC).replace(tzinfo=None, microsecond=0)


async def _set_past(session_factory) -> None:
    async with session_factory() as session:
        await session.execute(update(UserPreferences).values(updated_at=_PAST))
        await session.commit()


async def test_the_create_stamps_updated_at(client, session_factory):
    before = _now()
    resp = await client.get("/preferences")
    after = _now()
    assert resp.status_code == 200, resp.text
    answered = datetime.fromisoformat(resp.json()["updated_at"])
    assert before <= answered <= after
    assert (await _row(session_factory)).updated_at == answered


# Each write changes the seeded row: the PUT and the DELETE all three objects, each
# PATCH the one object it names.
WRITES = [
    pytest.param("PUT", {"saved_filters": {"devices": {"q": "a"}}}, id="put"),
    *(pytest.param("PATCH", {field: {"devices": 50}}, id=f"patch-{field}") for field in _FIELDS),
    pytest.param("DELETE", None, id="delete"),
]


@pytest.mark.parametrize(("method", "body"), WRITES)
async def test_a_write_that_changes_the_row_sets_updated_at_to_its_time(
    client, session_factory, method, body
):
    seeded = await client.put(
        "/preferences",
        json={
            "saved_filters": {"devices": {"q": "a"}, "x": 1},
            "page_sizes": {"devices": 25},
            "extras": {"devices": 25},
        },
    )
    assert seeded.status_code == 200, seeded.text
    await _set_past(session_factory)
    before = _now()
    resp = await client.request(method, "/preferences", json=body)
    after = _now()
    assert resp.status_code == 200, resp.text
    answered = datetime.fromisoformat(resp.json()["updated_at"])
    assert before <= answered <= after
    assert (await _row(session_factory)).updated_at == answered


async def test_a_read_leaves_updated_at_as_it_was(client, session_factory):
    assert (await client.put("/preferences", json={"extras": {"a": 1}})).status_code == 200
    await _set_past(session_factory)
    reads = [
        await client.get("/preferences"),
        await client.get(
            "/preferences/internal", params={"user_id": str(USER_ID)}, headers=_INTERNAL
        ),
    ]
    assert [(r.status_code, r.json()["updated_at"]) for r in reads] == [
        (200, _PAST.isoformat()),
        (200, _PAST.isoformat()),
    ]
    assert (await _row(session_factory)).updated_at == _PAST
