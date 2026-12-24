"""Every request string the user-profile service takes is classified, and each one
bound for a jsonb column refuses a NUL character at any depth (issue #1764,
OPS-PREF-8).

PostgreSQL refuses a NUL in a jsonb value (SQLSTATE 22P05); SQLite stores one, so these
unit tests pin the refusal at the schema, and `test_request_text_nul_live_pg.py` ties it
to the database's own refusal. `CLASSIFICATION` is the space: the walk over the app's
routes (`herd_common.column_text.request_text_fields`) must find exactly these leaves,
and each leaf classified as bound for a text or jsonb column must carry the refusal.
"""

import uuid

import pytest
from app.database import Base, get_db
from app.main import app
from app.models.preferences import UserPreferences
from app.routers.preferences import get_current_user_payload
from herd_common.column_text import (
    JSONB_COLUMN,
    NOT_STORED,
    classification_problems,
    column_coverage_problems,
    nul_text_refusal,
    request_text_fields,
)
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

CLASSIFICATION = (
    {
        f"{model}.{field}": (JSONB_COLUMN, f"user_preferences.{field}")
        for model in ("PreferencesReplaceRequest", "PreferencesPatchRequest")
        for field in ("saved_filters", "page_sizes", "extras")
    }
    | {
        # Page and field names, only compared with the keys of saved_filters.
        f"PreferencesPatchRequest.saved_filter_fields{leaf}": (NOT_STORED, "names what changes")
        for leaf in ("{key}", "{value}[]")
    }
    | {
        f"NotificationSwitches.{group}{{key}}": (JSONB_COLUMN, "keys of extras.notifications")
        for group in ("channels", "events")
    }
)


# The `String(n)` columns no request string is written to, each with the reason
# (issue #1803). The models have none today; a new one is named here or written_to.
COLUMN_EXEMPTIONS: dict[str, str] = {}


def test_every_request_string_is_classified_and_column_bound_text_refuses_a_nul():
    assert classification_problems(request_text_fields(app), CLASSIFICATION) == []


def test_every_string_column_is_written_by_a_classified_leaf_or_exempt():
    assert column_coverage_problems(Base.metadata, CLASSIFICATION, COLUMN_EXEMPTIONS) == []


USER_ID = uuid.uuid4()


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


NUL_VALUES = [
    ("saved_filters", {"devices": "a\x00"}),
    ("saved_filters", {"a\x00": "x"}),
    ("extras", {"notifications": {"events": {"reservation.created\x00": True}}}),
    ("extras", {"list": [1, {"deep": ["ok", "\x00"]}]}),
    ("page_sizes", {"devices\x00": 50}),
]
IDS = ["value", "key", "nested-key", "nested-list", "page-size-key"]


@pytest.mark.parametrize(("field", "value"), NUL_VALUES, ids=IDS)
@pytest.mark.parametrize("method", ["put", "patch"])
async def test_a_preference_holding_a_nul_is_a_422_and_stores_nothing(
    client, session_factory, method, field, value
):
    resp = await getattr(client, method)("/preferences", json={field: value})
    assert (resp.status_code, resp.json()) == (422, nul_text_refusal("body", field))
    async with session_factory() as session:
        assert (await session.execute(select(UserPreferences))).scalars().all() == []


async def test_a_preference_with_tabs_and_newlines_is_stored(client):
    resp = await client.put("/preferences", json={"extras": {"note": "a\tb\nc"}})
    assert resp.status_code == 200, resp.text
    assert resp.json()["extras"] == {"note": "a\tb\nc"}
