"""Postgres-live proof that writes of one user's preferences at the same moment take
turns (issues #2271 and #2385, OPS-PREF-3, OPS-PREF-17).

A PATCH stores what it read plus what it was sent. Without a row lock two of them read
the same row and the later commit drops the earlier one's change; SQLite, which the unit
suites run on, has no row lock to show it with. Here every request has a session of its
own on PostgreSQL, and the order is forced, not hoped for: a transaction of the test
holds the row, each request is sent once `pg_stat_activity` shows the one before it
waiting for a lock, and the row is let go when all of them wait. PostgreSQL then serves
them in that order. For a user with no row yet, the transaction inserts one it never
commits: each request finds no row, its own insert waits, and all go on at once, in no
order of the test's choosing.

Env contract identical to the other live suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED). Each test writes one row, under a random user id, and deletes it
in a finally.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from app.database import get_db
from app.main import app
from app.models.preferences import UserPreferences
from app.routers.preferences import get_current_user_payload
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

# The waiting requests are counted by this name, so another suite's are not. The
# unit-suite conftest sets DB_SCHEMA="", so the mapped tables carry no schema; the live
# database keeps them under "user_profile".
_APPLICATION = f"prefs-concurrent-{uuid.uuid4().hex[:8]}"
_CONNECT_ARGS = {
    "server_settings": {"search_path": "user_profile", "application_name": _APPLICATION}
}

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def live():
    """The ASGI client, each request with a session of its own on PostgreSQL, for a new
    user; `live.stored()` reads the row and `live.queued(...)` sends requests that all
    meet the row locked, and are served in the order given."""
    engine = create_async_engine(PG_DSN, connect_args=_CONNECT_ARGS, pool_size=8)
    await assert_connected_schema(engine, "user_profile")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    user_id = uuid.uuid4()
    own_row = UserPreferences.user_id == user_id

    async def _override_get_db():
        async with factory() as session:
            yield session

    async def _waiting() -> int:
        async with factory() as session:
            return await session.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE application_name = :name AND wait_event_type = 'Lock'"
                ),
                {"name": _APPLICATION},
            )

    async def queued(*requests: tuple[str, dict]):
        async with factory() as holder:
            held = await holder.scalar(select(UserPreferences).where(own_row).with_for_update())
            if held is None:
                # No row yet: one not committed makes each request's insert wait for it.
                holder.add(UserPreferences(user_id=user_id))
                await holder.flush()
            sent = []
            for method, body in requests:
                sent.append(asyncio.create_task(c.request(method, "/preferences", json=body)))
                async with asyncio.timeout(30):
                    while await _waiting() < len(sent):
                        await asyncio.sleep(0.01)
            await holder.rollback()
        return await asyncio.gather(*sent)

    async def stored() -> UserPreferences:
        async with factory() as session:
            return (await session.execute(select(UserPreferences).where(own_row))).scalar_one()

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": str(user_id),
        "role": "user",
    }
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            c.queued = queued
            c.stored = stored
            yield c
    finally:
        app.dependency_overrides.clear()
        async with factory() as session:
            await session.execute(delete(UserPreferences).where(own_row))
            await session.commit()
        await engine.dispose()


def _change(field: str, value: str) -> tuple[str, dict]:
    """What a tab sends that shows only its own change of the Inventory list's filters."""
    return "PATCH", {
        "saved_filters": {"inventory": {"search": "", field: value}},
        "saved_filter_fields": {"inventory": [field]},
    }


def _switch(group: str, name: str, value: bool) -> tuple[str, dict]:
    """What notifications sends for a save of one switch, every default beside it."""
    defaults = {"channels": {"in_app": True, "email": False}, "events": {"a": True, "b": True}}
    changed = {group: {name: value}}
    return "PATCH", {"notification_switches": {"changed": changed, "defaults": defaults}}


async def test_patches_at_once_each_keep_what_the_others_changed(live):
    await live.put("/preferences", json={"saved_filters": {"inventory": {"search": "r"}}})
    answers = await live.queued(
        _change("status", "OFFLINE"),
        _change("topology_type", "CLOUD"),
        ("PATCH", {"page_sizes": {"inventory": 25}}),
        ("PATCH", {"page_sizes": {"topologies": 100}}),
    )
    assert [answer.status_code for answer in answers] == [200] * 4
    row = await live.stored()
    assert row.saved_filters == {
        "inventory": {"search": "r", "status": "OFFLINE", "topology_type": "CLOUD"}
    }
    assert row.page_sizes == {"inventory": 25, "topologies": 100}


# What the later write sets is, for one object each, what it read before the PATCH was
# stored: written from that read, the PATCH's value would stay in that object.
@pytest.mark.parametrize(
    ("method", "body", "after"),
    [
        (
            "PUT",
            {"page_sizes": {"inventory": 25}, "extras": {"b": 1}},
            ({"inventory": 25}, {"b": 1}),
        ),
        ("DELETE", {}, ({}, {})),
    ],
)
async def test_a_put_or_a_delete_queued_behind_a_patch_stands_whole(live, method, body, after):
    await live.put("/preferences", json={"page_sizes": {"inventory": 25}})
    answers = await live.queued(
        ("PATCH", {"page_sizes": {"topologies": 100}, "extras": {"a": 1}}), (method, body)
    )
    assert [answer.status_code for answer in answers] == [200, 200]
    row = await live.stored()
    assert (row.page_sizes, row.extras) == after


async def test_first_writes_at_once_converge_on_one_row(live):
    answers = await live.queued(*(("PATCH", {"page_sizes": {f"p{n}": 10}}) for n in range(6)))
    assert [answer.status_code for answer in answers] == [200] * 6
    assert (await live.stored()).page_sizes == {f"p{n}": 10 for n in range(6)}


@pytest.mark.parametrize("stored", [False, True], ids=["first-saves", "over-a-row"])
async def test_saves_of_notification_switches_at_once_all_land(live, stored):
    """Two channels and two events, each saved alone; over a row, each back to its default."""
    if stored:
        off = {"channels": {"in_app": False, "email": True}, "events": {"a": False, "b": False}}
        await live.put("/preferences", json={"extras": {"notifications": off, "other": 1}})
    answers = await live.queued(
        _switch("channels", "in_app", stored),
        _switch("channels", "email", not stored),
        _switch("events", "a", stored),
        _switch("events", "b", stored),
    )
    assert [answer.status_code for answer in answers] == [200] * 4
    assert (await live.stored()).extras == {
        "notifications": {
            "channels": {"in_app": stored, "email": not stored},
            "events": {"a": stored, "b": stored},
        },
        **({"other": 1} if stored else {}),
    }


async def test_of_two_saves_of_one_switch_at_once_the_later_stands(live):
    await live.put("/preferences", json={"extras": {"other": 1}})
    answers = await live.queued(_switch("events", "a", False), _switch("events", "a", True))
    assert [answer.status_code for answer in answers] == [200, 200]
    assert (await live.stored()).extras["notifications"]["events"] == {"a": True, "b": True}
