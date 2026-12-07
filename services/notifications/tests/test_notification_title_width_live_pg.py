"""Postgres-live proof that a device health notification fits `notifications.title` for
every device name inventory takes, and that a refusal of a value of the row is read as
permanent (issue #1822, INTEG-HEALTH-2, INTEG-NCONSUME-13).

The unit suites run on SQLite, which stores a string of any length in a `varchar(n)`,
so only PostgreSQL shows the refusal (SQLSTATE 22001):

- `notification_service.create` stores the longest title the renderer builds (a
  255-character device name, of one-byte and of four-byte characters, both wordings),
  while the title the renderer built before the fix for the same name, 272 characters,
  is refused with SQLSTATE 22001;
- `handle_event` with the real in-app dispatcher, for a health event naming a
  255-character device, stores one row per recipient with the cut title;
- `_dispatch` with the real in-app dispatcher and a title one character over the
  column returns True (refused) and logs SQLSTATE 22001: asyncpg's refusal, through
  SQLAlchemy, is read by `herd_common.db_refusal.sqlstate_of` as class 22;
- `handle_event` with the real in-app dispatcher and the consumer's own session factory
  shape, for one refused recipient followed by two good ones, raises
  `PermanentMessageError` and leaves both later recipients' rows committed;
- `notification_service.create` returns None for a second row of one (user, dedupe key)
  (SQLSTATE 23505 from asyncpg) and raises any other integrity refusal (a NULL
  `event_type`, 23502).

Used database (issue #819, docs/specs/TESTING.md): every row this suite writes belongs
to random user ids and is deleted in a finally; every other row of `notifications` is
compared before and after.

Env contract identical to the other live suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED, herd_common.pg_live_suite).
"""

from __future__ import annotations

import logging
import uuid
from unittest.mock import AsyncMock

import pytest
from app.models.notification import Notification
from app.schemas.preferences import NotificationPreferences
from app.services import event_router, nats_consumer, notification_service
from app.services.dispatchers.base import DispatchMessage
from app.services.dispatchers.in_app import InAppDispatcher
from app.services.preferences_client import PreferencesClient, set_preferences_client
from herd_common.db_refusal import sqlstate_of
from herd_common.jetstream import PermanentMessageError
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import delete, select
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")

NOTIFICATIONS_SCHEMA = "notifications"
# inventory's devices.name.
DEVICE_NAME_LIMIT = 255
_NAMES = ["n" * DEVICE_NAME_LIMIT, "\U0001f600" * DEVICE_NAME_LIMIT]
_KINDS = ["bad_news", "recovery"]


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


class _AllOn(PreferencesClient):
    async def get(self, user_id):
        return NotificationPreferences.with_defaults(None)

    def invalidate(self, user_id):
        pass


@pytest.fixture(autouse=True)
def _prefs():
    set_preferences_client(_AllOn())
    yield
    set_preferences_client(None)


@pytest.fixture
async def pg_engine():
    engine = create_async_engine(
        PG_DSN, connect_args={"server_settings": {"search_path": NOTIFICATIONS_SCHEMA}}
    )
    await assert_connected_schema(engine, NOTIFICATIONS_SCHEMA)
    yield engine
    await engine.dispose()


@pytest.fixture
def factory(pg_engine):
    return async_sessionmaker(pg_engine, expire_on_commit=False)


@pytest.fixture
async def own_users(factory):
    users: list[uuid.UUID] = [uuid.uuid4() for _ in range(3)]
    before = await _foreign(factory, users)
    yield users
    async with factory() as s:
        await s.execute(delete(Notification).where(Notification.user_id.in_(users)))
        await s.commit()
    assert await _foreign(factory, users) == before


async def _foreign(factory, users) -> list:
    async with factory() as s:
        rows = await s.execute(
            select(Notification.__table__)
            .where(Notification.user_id.not_in(users))
            .order_by(Notification.id)
        )
        return [tuple(r) for r in rows]


def _event(name: str, kind: str) -> dict:
    return {
        "event": "device.health_transition",
        "device_id": str(uuid.uuid4()),
        "device_name": name,
        "new_status": "UNREACHABLE" if kind == "bad_news" else "HEALTHY",
        "transition_kind": kind,
        "consecutive_failures": 2_147_483_647,
    }


@pytest.mark.parametrize("kind", _KINDS)
@pytest.mark.parametrize("name", _NAMES, ids=["ascii", "4-byte"])
async def test_the_longest_title_is_stored_and_the_uncut_one_is_refused(
    factory, own_users, name, kind
):
    title, body = event_router._render_health_transition(_event(name, kind))
    assert len(title) == event_router.TITLE_MAX_LENGTH == 256
    async with factory() as s:
        row = await notification_service.create(
            s,
            user_id=own_users[0],
            event_type="device.health_transition",
            title=title,
            body=body,
            dedupe_key=f"t-{uuid.uuid4()}",
        )
    assert row is not None and row.title == title and row.body == body

    verb = "unhealthy" if kind == "bad_news" else "recovered"
    uncut = f"Device {name} {verb}"
    assert len(uncut) == 272
    async with factory() as s:
        with pytest.raises(DBAPIError) as caught:
            await notification_service.create(
                s,
                user_id=own_users[1],
                event_type="device.health_transition",
                title=uncut,
                body=body,
            )
    assert sqlstate_of(caught.value) == "22001"


async def test_handle_event_stores_every_recipients_row_for_the_longest_name(
    factory, own_users, monkeypatch
):
    monkeypatch.setattr(
        event_router, "resolve_health_recipients", AsyncMock(return_value=own_users)
    )
    name = "\U0001f600" * DEVICE_NAME_LIMIT
    await nats_consumer.handle_event(
        _event(name, "bad_news"), factory, f"k-{uuid.uuid4()}", dispatchers=[InAppDispatcher()]
    )
    async with factory() as s:
        rows = (
            await s.execute(
                select(Notification.user_id, Notification.title).where(
                    Notification.user_id.in_(own_users)
                )
            )
        ).all()
    assert sorted(u for u, _ in rows) == sorted(own_users)
    assert {t for _, t in rows} == {f"Device {chr(0x1F600) * 236}... unhealthy"}


async def test_a_refused_in_app_row_is_read_as_a_data_exception(factory, own_users, caplog):
    message = DispatchMessage(
        user_id=own_users[0],
        event_type="device.health_transition",
        title="t" * 257,
        body="b",
        dedupe_key=f"k-{uuid.uuid4()}",
    )
    with caplog.at_level(logging.ERROR, logger=nats_consumer.logger.name):
        refused = await nats_consumer._dispatch([InAppDispatcher()], factory, message)
    assert refused is True
    [record] = [r for r in caplog.records if r.name == nats_consumer.logger.name]
    assert (record.action, record.sqlstate) == ("notification_refused_by_database", "22001")


def _consumer_session_factory(factory):
    """The session factory in the shape `start_nats_consumer` hands `handle_event`
    (`_get_db_session`): a fresh session per call, closed on exit."""

    def _get_db_session():
        class _SessionCtx:
            async def __aenter__(self):
                self._session = factory()
                return self._session

            async def __aexit__(self, *args):
                await self._session.close()

        return _SessionCtx()

    return _get_db_session


async def test_a_refused_recipient_leaves_the_next_recipients_rows_committed(
    factory, own_users, monkeypatch
):
    """The first recipient's row is refused by PostgreSQL (a title one character over
    the column, SQLSTATE 22001); the two recipients after it still get their rows
    committed, in their own sessions, and the message is then raised permanent."""
    refused, *later = own_users
    messages = [
        DispatchMessage(refused, "device.health_transition", "t" * 257, "b"),
        *(DispatchMessage(user, "device.health_transition", "fits", "b") for user in later),
    ]
    monkeypatch.setattr(event_router, "build_messages", AsyncMock(return_value=messages))
    with pytest.raises(PermanentMessageError):
        await nats_consumer.handle_event(
            {"event": "device.health_transition"},
            _consumer_session_factory(factory),
            f"k-{uuid.uuid4()}",
            dispatchers=[InAppDispatcher()],
        )
    async with factory() as s:
        rows = (
            await s.execute(
                select(Notification.user_id, Notification.title).where(
                    Notification.user_id.in_(own_users)
                )
            )
        ).all()
    assert sorted(rows) == sorted((user, "fits") for user in later)


async def test_only_a_unique_violation_is_a_duplicate_on_postgres(factory, own_users):
    """asyncpg's unique violation (23505) is a duplicate, None; a NULL event type
    (23502) is raised, not read as one (issue #1822)."""
    key = f"d-{uuid.uuid4()}"

    async def _create(event_type, dedupe_key):
        async with factory() as s:
            return await notification_service.create(
                s,
                user_id=own_users[0],
                event_type=event_type,
                title="t",
                body="b",
                dedupe_key=dedupe_key,
            )

    assert await _create("device.health_transition", key) is not None
    assert await _create("device.health_transition", key) is None
    with pytest.raises(IntegrityError) as caught:
        await _create(None, f"d-{uuid.uuid4()}")
    assert sqlstate_of(caught.value) == "23502"
