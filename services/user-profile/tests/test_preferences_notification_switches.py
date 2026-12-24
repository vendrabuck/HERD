"""A PATCH that names notification switches changes those in `extras.notifications` and no
others (issue #2385, OPS-PREF-17).

Notifications sends what a save changed, with the default of every switch beside it, and
this service merges both into the row it has locked. That two such writes at once both
land is `test_preferences_concurrent_live_pg.py`: SQLite has no row lock.
"""

import uuid

import pytest
from app.database import Base, get_db
from app.main import app
from app.models.preferences import UserPreferences
from app.routers.preferences import get_current_user_payload
from herd_common.column_text import nul_text_refusal
from herd_common.json_depth import JSON_OBJECT_MAX_DEPTH
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

USER_ID = uuid.uuid4()
# Two of each group, one default on and one off, so a default never hides a wrong merge.
DEFAULTS = {"channels": {"a": True, "b": False}, "events": {"a": True, "b": False}}
OPPOSITE = {"channels": {"a": False, "b": True}, "events": {"a": False, "b": True}}
SWITCHES = [(group, name) for group in DEFAULTS for name in DEFAULTS[group]]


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


async def _store(session_factory, extras: dict) -> None:
    async with session_factory() as session:
        session.add(UserPreferences(user_id=USER_ID, extras=extras))
        await session.commit()


async def _patch(client, changed: dict, **body) -> dict:
    """The `extras` the PATCH answers, which are also what a read answers."""
    switches = {"changed": changed, "defaults": DEFAULTS}
    resp = await client.patch("/preferences", json={"notification_switches": switches, **body})
    assert resp.status_code == 200, resp.text
    extras = resp.json()["extras"]
    assert (await client.get("/preferences")).json()["extras"] == extras
    return extras


def _with(base: dict, group: str, name: str, value: bool) -> dict:
    return {**base, group: {**base[group], name: value}}


# Every switch, set to each value, on no row, on an empty one, on one that holds the
# opposite of every default, and on one that lacks only this switch.
@pytest.mark.parametrize("value", [True, False])
@pytest.mark.parametrize(("group", "name"), SWITCHES)
@pytest.mark.parametrize("row", ["none", "empty", "filled", "lacks-it"])
async def test_only_the_switch_named_changes(client, session_factory, row, group, name, value):
    held = {g: dict(OPPOSITE[g]) for g in OPPOSITE}
    if row == "lacks-it":
        del held[group][name]
    if row != "none":
        await _store(session_factory, {} if row == "empty" else {"notifications": held})
    before = DEFAULTS if row in ("none", "empty") else OPPOSITE
    extras = await _patch(client, {group: {name: value}})
    assert extras == {"notifications": _with(before, group, name, value)}


async def test_a_switch_neither_stored_nor_named_takes_its_default(client, session_factory):
    await _store(session_factory, {"notifications": {"channels": {"b": True}}})
    extras = await _patch(client, {"events": {"b": True}})
    assert extras == {
        "notifications": {"channels": {"a": True, "b": True}, "events": {"a": True, "b": True}}
    }


async def test_a_switch_with_no_default_is_stored_and_kept(client):
    await _patch(client, {"events": {"new": False}})
    extras = await _patch(client, {"channels": {"b": True}})
    assert extras["notifications"]["events"] == {**DEFAULTS["events"], "new": False}


@pytest.mark.parametrize("switches", [None, {}, {"changed": {}}], ids=["null", "empty", "none"])
async def test_a_patch_that_names_no_switch_changes_none(client, session_factory, switches):
    await _store(session_factory, {"notifications": OPPOSITE, "other": 1})
    resp = await client.patch("/preferences", json={"notification_switches": switches})
    assert resp.status_code == 200, resp.text
    assert resp.json()["extras"] == {"notifications": OPPOSITE, "other": 1}


async def test_the_rest_of_the_row_stays_and_extras_beside_it_is_merged_first(
    client, session_factory
):
    await _store(session_factory, {"notifications": OPPOSITE, "other": 1})
    extras = await _patch(client, {"channels": {"a": True}}, extras={"third": 3})
    wanted = _with(OPPOSITE, "channels", "a", True)
    assert extras == {"notifications": wanted, "other": 1, "third": 3}
    # `extras` still replaces the whole object it names; the switches go over it.
    extras = await _patch(client, {"events": {"a": False}}, extras={"notifications": {}})
    assert extras["notifications"] == _with(DEFAULTS, "events", "a", False)


def _deep(levels: int) -> object:
    value: object = "text"
    for _ in range(levels):
        value = {"k": value}
    return value


async def test_a_key_beside_the_switches_that_no_read_answers_stays_stored(client, session_factory):
    """Only the answer leaves it out (OPS-PREF-10), so the merge must not start from it."""
    deep = _deep(JSON_OBJECT_MAX_DEPTH)
    await _store(session_factory, {"notifications": OPPOSITE, "deep": deep})
    wanted = _with(OPPOSITE, "events", "a", True)
    assert await _patch(client, {"events": {"a": True}}) == {"notifications": wanted}
    async with session_factory() as session:
        stored = await session.get(UserPreferences, USER_ID)
        assert stored.extras == {"notifications": wanted, "deep": deep}


async def test_a_patch_that_names_no_switch_stores_the_missing_defaults(client, session_factory):
    await _store(session_factory, {"notifications": {"channels": {"b": True}}})
    extras = await _patch(client, {})
    assert extras == {"notifications": _with(DEFAULTS, "channels", "b", True)}


# A value notifications cannot read makes it answer the defaults for all of them
# (INTEG-PREFS-2): kept, it would do so after this save too. What it can read stays.
@pytest.mark.parametrize(
    ("stored", "kept"),
    [
        ("text", {}),
        (None, {}),
        (_deep(JSON_OBJECT_MAX_DEPTH), {}),
        ({**OPPOSITE, "channels": "text"}, {"events": OPPOSITE["events"]}),
        ({**OPPOSITE, "events": None}, {"channels": OPPOSITE["channels"]}),
        (
            {"channels": {"a": None, "b": True}, "events": {"a": "text", "b": [True]}},
            {"channels": {"b": True}},
        ),
        (
            {"channels": {"a": "off", "b": 1}, "events": {"a": 0, "b": "true"}},
            OPPOSITE,
        ),
    ],
    ids=["text", "null", "deep", "group-text", "group-null", "switch", "read-as-boolean"],
)
async def test_a_stored_value_no_read_takes_counts_as_not_stored(
    client, session_factory, stored, kept
):
    await _store(session_factory, {"notifications": stored, "other": 1})
    extras = await _patch(client, {"events": {"a": False}})
    wanted = {group: {**DEFAULTS[group], **kept.get(group, {})} for group in DEFAULTS}
    assert extras == {"notifications": _with(wanted, "events", "a", False), "other": 1}


@pytest.mark.parametrize("part", ["changed", "defaults"])
@pytest.mark.parametrize("group", ["channels", "events"])
async def test_a_switch_that_is_no_boolean_or_holds_a_nul_is_a_422(
    client, session_factory, part, group
):
    await _store(session_factory, {"notifications": OPPOSITE})
    at = ("body", "notification_switches", part, group)
    for switches, loc in (({"a": "text"}, [*at, "a"]), ({"a": None}, [*at, "a"])):
        body = {"notification_switches": {part: {group: switches}}, "page_sizes": {"p": 10}}
        resp = await client.patch("/preferences", json=body)
        assert resp.status_code == 422
        assert [item["loc"] for item in resp.json()["detail"]] == [loc]
    body = {"notification_switches": {part: {group: {"a\x00": True}}}}
    resp = await client.patch("/preferences", json=body)
    assert (resp.status_code, resp.json()) == (422, nul_text_refusal(*at, "a\x00", "[key]"))
    stored = (await client.get("/preferences")).json()
    assert (stored["extras"], stored["page_sizes"]) == ({"notifications": OPPOSITE}, {})


async def test_switches_that_grow_the_row_past_its_cap_are_refused(client, session_factory):
    held = {"notifications": OPPOSITE, "other": "x" * 60_000}
    await _store(session_factory, held)
    body = {"notification_switches": {"changed": {"events": {"e" * 6_000: True}}}}
    resp = await client.patch("/preferences", json={**body, "page_sizes": {"p": 10}})
    assert resp.status_code == 422
    assert resp.json()["detail"].startswith("merged extras is too large")
    stored = (await client.get("/preferences")).json()
    assert (stored["extras"], stored["page_sizes"]) == (held, {})


async def test_what_else_the_notifications_object_holds_stays(client, session_factory):
    await _store(session_factory, {"notifications": {**OPPOSITE, "newer": {"k": [1]}}})
    extras = await _patch(client, {"channels": {"a": True}})
    assert extras["notifications"].pop("newer") == {"k": [1]}
    assert extras == {"notifications": _with(OPPOSITE, "channels", "a", True)}


async def test_a_patch_without_switches_still_replaces_the_object_whole(client, session_factory):
    await _store(session_factory, {"notifications": OPPOSITE})
    sent = {"notifications": {"channels": {"a": True}}}
    resp = await client.patch("/preferences", json={"extras": sent})
    assert resp.json()["extras"] == sent
