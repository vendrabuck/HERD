"""A PATCH that names fields of a page's saved filters changes those and no others
(issue #2271, OPS-PREF-14).

A browser tab sends a page's whole filter object, as it shows it, and names in
`saved_filter_fields` the fields the person changed; every other field keeps the value
the row holds, which another tab may have saved since. A page that is not named is
replaced whole, as every page was before the field existed, so a tab opened before an
upgrade saves as it did. That two such writes at once both land is
`test_preferences_concurrent_live_pg.py`: SQLite has no row lock.
"""

import uuid

import pytest
from app.database import Base, get_db
from app.main import app
from app.models.preferences import UserPreferences
from app.routers.preferences import get_current_user_payload
from herd_common.json_depth import JSON_OBJECT_MAX_DEPTH
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

USER_ID = uuid.uuid4()
STORED = {
    "inventory": {"search": "r", "status": "OFFLINE", "template_id": "t-1"},
    "topologies": {"search": "lab"},
}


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


async def _store(session_factory, saved_filters: dict) -> None:
    async with session_factory() as session:
        session.add(UserPreferences(user_id=USER_ID, saved_filters=saved_filters))
        await session.commit()


async def _patch(client, saved_filters, fields):
    return await client.patch(
        "/preferences",
        json={"saved_filters": saved_filters, "saved_filter_fields": fields},
    )


# What a tab that read before the other one's change sends for its own change of the
# topology, and what the row's inventory object is then.
@pytest.mark.parametrize(
    ("sent", "names", "kept"),
    [
        (
            {"search": "old", "topology_type": "CLOUD"},
            ["topology_type"],
            {**STORED["inventory"], "topology_type": "CLOUD"},
        ),
        ({"search": "old"}, ["status"], {"search": "r", "template_id": "t-1"}),
        (
            {"search": "x", "status": "RESERVED"},
            ["search", "status", "search"],
            {"search": "x", "status": "RESERVED", "template_id": "t-1"},
        ),
        ({"search": "", "status": None}, ["status"], {**STORED["inventory"], "status": None}),
        ({"search": "old"}, ["never_stored"], STORED["inventory"]),
    ],
    ids=["set", "removed", "two-named-twice", "null-is-a-value", "removed-but-absent"],
)
async def test_only_the_named_fields_of_a_page_change(client, session_factory, sent, names, kept):
    await _store(session_factory, STORED)
    resp = await _patch(client, {"inventory": sent}, {"inventory": names})
    assert resp.status_code == 200, resp.text
    assert resp.json()["saved_filters"] == {**STORED, "inventory": kept}
    assert (await client.get("/preferences")).json()["saved_filters"] == {
        **STORED,
        "inventory": kept,
    }


@pytest.mark.parametrize(
    "fields", [{}, None, {"topologies": ["search"]}], ids=["empty", "null", "another-page"]
)
async def test_a_page_not_named_is_replaced_whole(client, session_factory, fields):
    await _store(session_factory, STORED)
    sent = {"inventory": {"search": "x"}, "topologies": {"search": "y"}}
    resp = await _patch(client, sent, fields)
    assert resp.status_code == 200, resp.text
    assert resp.json()["saved_filters"] == sent


# A stored value that is no object, or one no read answers (OPS-PREF-10), would
# otherwise keep the page from ever saving again.
@pytest.mark.parametrize(
    "levels", [None, 1, JSON_OBJECT_MAX_DEPTH + 1], ids=["none", "text", "deep"]
)
async def test_a_page_with_no_usable_stored_object_takes_the_named_fields(
    client, session_factory, levels
):
    value: object = "text"
    for _ in range((levels or 1) - 1):
        value = {"k": value}
    await _store(session_factory, {} if levels is None else {"inventory": value})
    resp = await _patch(client, {"inventory": {"search": "", "status": "OFFLINE"}}, NAMED)
    assert resp.status_code == 200, resp.text
    assert resp.json()["saved_filters"] == {"inventory": {"status": "OFFLINE"}}


NAMED = {"inventory": ["status"]}


@pytest.mark.parametrize(
    "body",
    [
        {"saved_filter_fields": NAMED},
        {"saved_filters": None, "saved_filter_fields": NAMED},
        {"saved_filters": {"topologies": {}}, "saved_filter_fields": NAMED},
        {"saved_filters": {"inventory": ["status"]}, "saved_filter_fields": NAMED},
        {"saved_filters": {"inventory": None}, "saved_filter_fields": NAMED},
    ],
    ids=["no-filters", "null-filters", "page-missing", "page-a-list", "page-null"],
)
async def test_a_named_page_without_an_object_is_a_422_and_changes_nothing(
    client, session_factory, body
):
    await _store(session_factory, STORED)
    resp = await client.patch("/preferences", json={**body, "extras": {"a": 1}})
    assert resp.status_code == 422
    (item,) = resp.json()["detail"]
    assert (item["type"], item["loc"], item["msg"]) == (
        "value_error",
        ["body", "saved_filter_fields"],
        "Value error, every page named must hold an object in saved_filters",
    )
    stored = (await client.get("/preferences")).json()
    assert (stored["saved_filters"], stored["extras"]) == (STORED, {})


async def test_a_page_named_with_no_field_is_a_422(client):
    resp = await _patch(client, {"inventory": {}}, {"inventory": []})
    assert resp.status_code == 422
    (item,) = resp.json()["detail"]
    assert item["loc"] == ["body", "saved_filter_fields", "inventory"]


async def test_a_refused_saved_filters_is_the_only_item(client):
    resp = await _patch(client, {"inventory": {"search": "\x00"}}, NAMED)
    assert resp.status_code == 422
    assert [item["loc"] for item in resp.json()["detail"]] == [["body", "saved_filters"]]


async def test_named_fields_that_grow_the_row_past_its_cap_are_refused(client, session_factory):
    stored = {"inventory": {"search": "a" * 40_000}}
    await _store(session_factory, stored)
    resp = await _patch(client, {"inventory": {"status": "b" * 40_000}}, NAMED)
    assert resp.status_code == 422
    assert resp.json()["detail"].startswith("merged saved_filters is too large")
    assert (await client.get("/preferences")).json()["saved_filters"] == stored
