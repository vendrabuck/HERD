"""A preferences object user-profile stores is one it can answer back (issue #1842).

Every request field that takes a preferences object (the walk
`herd_common.json_depth.request_object_fields` names them) is guarded by the one
depth bound: a PUT or a PATCH whose object is nested one level past
`JSON_OBJECT_MAX_DEPTH` is a 422 `json_too_deep` naming the field and writes nothing,
and one at the bound is stored and answered back (OPS-PREF-9). A row stored past the
bound before the bound existed (seeded through the session) is answered by every
route without the top-level keys of that object that nest past the bound, every other
key as stored (a notifications opt-out beside a deep key is still read by the
internal route), with one warning naming the user and the object that carries no
content in its message or its extras, never a 500; a PUT or a DELETE replaces it
(OPS-PREF-10).
"""

import logging
import uuid
from typing import Any

import pytest
from app.database import Base, get_db
from app.main import app
from app.models.preferences import UserPreferences
from app.routers.preferences import get_current_user_payload
from app.schemas.preferences import PreferencesResponse
from herd_common.json_depth import (
    JSON_OBJECT_MAX_DEPTH,
    json_too_deep_refusal,
    request_object_fields,
)
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

USER_ID = uuid.uuid4()
OTHER_ID = uuid.uuid4()
_INTERNAL = {"X-Internal-Token": "test-internal-token"}
_FIELDS = ("saved_filters", "page_sizes", "extras")
# Written at the innermost level of every deep value: no answer and no log line may
# carry it.
_MARKER = "depth-marker-41ad"
_WITHHELD = "preferences_object_withheld"


def _object(levels: int) -> dict:
    """An object `levels` levels deep, objects and arrays alternating below it."""
    value: Any = _MARKER
    for level in range(levels - 1, 0, -1):
        value = {"k": value} if level % 2 else [value]
    return {"deep": value}


def test_every_request_object_field_is_guarded_by_the_depth_bound():
    assert request_object_fields(app) == {
        f"{model}.{field}": True
        for model in ("PreferencesReplaceRequest", "PreferencesPatchRequest")
        for field in _FIELDS
    } | {
        # Lists of field names by page: typed, so it cannot nest deeper, and not stored.
        "PreferencesPatchRequest.saved_filter_fields": False,
        # One boolean by name.
        "NotificationSwitches.channels": False,
        "NotificationSwitches.events": False,
    }


def test_the_response_serializes_an_object_at_the_bound():
    PreferencesResponse(
        user_id=USER_ID,
        saved_filters=_object(JSON_OBJECT_MAX_DEPTH),
        page_sizes={},
        extras=_object(JSON_OBJECT_MAX_DEPTH),
        updated_at="2026-01-01T00:00:00Z",
    ).model_dump_json()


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


async def _stored(session_factory, user_id: uuid.UUID) -> UserPreferences | None:
    async with session_factory() as session:
        return (
            await session.execute(select(UserPreferences).where(UserPreferences.user_id == user_id))
        ).scalar_one_or_none()


# saved_filters and extras take any object; page_sizes takes only integer sizes, so
# its depth refusal is reached with a nested value its own rule would refuse after.
@pytest.mark.parametrize("field", _FIELDS)
@pytest.mark.parametrize("method", ["PUT", "PATCH"])
async def test_an_object_one_level_past_the_bound_is_a_422_and_writes_nothing(
    client, session_factory, method, field
):
    resp = await client.request(
        method, "/preferences", json={field: _object(JSON_OBJECT_MAX_DEPTH + 1)}
    )
    assert (resp.status_code, resp.json()) == (422, json_too_deep_refusal("body", field))
    assert _MARKER not in resp.text
    assert await _stored(session_factory, USER_ID) is None


@pytest.mark.parametrize("field", ["saved_filters", "extras"])
@pytest.mark.parametrize("method", ["PUT", "PATCH"])
async def test_an_object_at_the_bound_is_stored_and_answered_back(
    client, session_factory, method, field
):
    at_bound = _object(JSON_OBJECT_MAX_DEPTH)
    resp = await client.request(method, "/preferences", json={field: at_bound})
    assert (resp.status_code, resp.json()[field]) == (200, at_bound)
    assert getattr(await _stored(session_factory, USER_ID), field) == at_bound
    read = await client.get("/preferences")
    assert (read.status_code, read.json()[field]) == (200, at_bound)


async def _seed(session_factory, user_id: uuid.UUID, levels: int) -> None:
    """A row stored before the bound existed: `extras` `levels` deep beside a
    shallow `sort:devices` key, and ordinary filters and page sizes."""
    async with session_factory() as session:
        session.add(
            UserPreferences(
                user_id=user_id,
                saved_filters={"devices": {"q": "a"}},
                page_sizes={"devices": 25},
                extras={"sort:devices": "name", **_object(levels)},
            )
        )
        await session.commit()


def _withheld(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if getattr(r, "action", None) == _WITHHELD]


def _assert_one_warning(caplog, user_id: uuid.UUID, preference: str = "extras") -> None:
    records = _withheld(caplog)
    assert [(r.levelno, r.user_id, r.preference) for r in records] == [
        (logging.WARNING, str(user_id), preference)
    ]
    for record in caplog.records:
        assert _MARKER not in record.getMessage()
        assert _MARKER not in repr(vars(record))
    caplog.clear()


@pytest.mark.parametrize("levels", [JSON_OBJECT_MAX_DEPTH + 1, 300], ids=["one-past", "300"])
async def test_every_route_answers_a_row_stored_past_the_bound_without_its_deep_keys(
    client, session_factory, caplog, levels
):
    """300 levels is past what the response can serialize (each answer was a 500
    before the rule); one past the bound serializes and is withheld the same way."""
    await _seed(session_factory, USER_ID, levels)
    await _seed(session_factory, OTHER_ID, JSON_OBJECT_MAX_DEPTH)
    caplog.set_level(logging.INFO)
    expected = {"saved_filters": {"devices": {"q": "a"}}, "page_sizes": {"devices": 25}}

    read = await client.get("/preferences")
    assert read.status_code == 200, read.text
    assert {**expected, "extras": {"sort:devices": "name"}}.items() <= read.json().items()
    assert _MARKER not in read.text
    _assert_one_warning(caplog, USER_ID)

    internal = await client.get(
        "/preferences/internal", params={"user_id": str(USER_ID)}, headers=_INTERNAL
    )
    assert (internal.status_code, internal.json()["extras"]) == (200, {"sort:devices": "name"})
    _assert_one_warning(caplog, USER_ID)

    # Another user's row, at the bound, is answered in full.
    other = await client.get(
        "/preferences/internal", params={"user_id": str(OTHER_ID)}, headers=_INTERNAL
    )
    assert (other.status_code, other.json()["extras"]) == (
        200,
        {"sort:devices": "name", **_object(JSON_OBJECT_MAX_DEPTH)},
    )
    assert _withheld(caplog) == []

    # A PATCH merges into the stored object one level deep (OPS-PREF-3), so the deep
    # key stays; the answer withholds it again.
    patched = await client.patch("/preferences", json={"extras": {"sort:devices": "status"}})
    assert (patched.status_code, patched.json()["extras"]) == (200, {"sort:devices": "status"})
    _assert_one_warning(caplog, USER_ID)
    stored = await _stored(session_factory, USER_ID)
    assert stored.extras == {"sort:devices": "status", **_object(levels)}

    # A PATCH of another object answers that object and withholds extras.
    patched = await client.patch("/preferences", json={"page_sizes": {"devices": 50}})
    assert patched.status_code == 200, patched.text
    assert (patched.json()["page_sizes"], patched.json()["extras"]) == (
        {"devices": 50},
        {"sort:devices": "status"},
    )
    _assert_one_warning(caplog, USER_ID)


async def test_a_put_or_a_delete_replaces_a_stored_object_past_the_bound(
    client, session_factory, caplog
):
    caplog.set_level(logging.WARNING)
    await _seed(session_factory, USER_ID, 300)
    put = await client.put("/preferences", json={"extras": {"sort:devices": "name"}})
    assert (put.status_code, put.json()["extras"]) == (200, {"sort:devices": "name"})
    assert (await _stored(session_factory, USER_ID)).extras == {"sort:devices": "name"}

    async with session_factory() as session:
        row = (
            await session.execute(select(UserPreferences).where(UserPreferences.user_id == USER_ID))
        ).scalar_one()
        row.saved_filters = _object(300)
        await session.commit()
    deleted = await client.delete("/preferences")
    assert deleted.status_code == 200, deleted.text
    assert {k: deleted.json()[k] for k in _FIELDS} == {k: {} for k in _FIELDS}
    assert _withheld(caplog) == []
    read = await client.get("/preferences")
    assert (read.status_code, read.json()["saved_filters"]) == (200, {})
    assert _withheld(caplog) == []


_OPT_OUT = {"email": {"enabled": False}}


@pytest.mark.parametrize("field", _FIELDS)
async def test_only_the_keys_that_nest_past_the_bound_are_left_out_of_each_object(
    client, session_factory, caplog, field
):
    """Each object is judged on its own, key by key: a key whose value keeps the object
    within the bound (a shallow one, and one exactly at the bound) is answered as
    stored, a deeper one is left out; the other two objects are answered in full. The
    stored row is not changed."""
    edge = _object(JSON_OBJECT_MAX_DEPTH - 1)
    stored = {"keep": 1, "edge": edge, **_object(300)}
    others = {
        "saved_filters": {"devices": {"q": "a"}},
        "page_sizes": {"devices": 25},
        "extras": {"sort:devices": "name"},
    }
    async with session_factory() as session:
        session.add(UserPreferences(user_id=USER_ID, **{**others, field: stored}))
        await session.commit()
    caplog.set_level(logging.INFO)
    read = await client.get("/preferences")
    assert read.status_code == 200, read.text
    assert {name: read.json()[name] for name in _FIELDS} == {
        **others,
        field: {"keep": 1, "edge": edge},
    }
    _assert_one_warning(caplog, USER_ID, field)
    assert getattr(await _stored(session_factory, USER_ID), field) == stored


async def test_a_stored_notifications_opt_out_beside_a_deep_key_is_still_read(
    client, session_factory, caplog
):
    """The internal read notifications uses (OPS-PREF-7) answers the opt-out it stores
    in `extras.notifications`, so a deep key beside it no longer turns it off."""
    async with session_factory() as session:
        session.add(
            UserPreferences(
                user_id=USER_ID,
                saved_filters={},
                page_sizes={},
                extras={"notifications": _OPT_OUT, "junk": _object(300)},
            )
        )
        await session.commit()
    caplog.set_level(logging.INFO)
    internal = await client.get(
        "/preferences/internal", params={"user_id": str(USER_ID)}, headers=_INTERNAL
    )
    assert (internal.status_code, internal.json()["extras"]) == (
        200,
        {"notifications": _OPT_OUT},
    )
    _assert_one_warning(caplog, USER_ID)
