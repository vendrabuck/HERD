"""Postgres-live proof of migration 0019 (issue #1543): stored purpose suggestions that
are not a usable suggestion are reset, on the real `json` column.

The SQLite suite (`test_purpose_suggestion_unusable_reset_migration.py`) pins the
rule; this one proves the part SQLite cannot: on Postgres, every operator that looks
inside a `json` value (`->`, `->>`, `json_each`) de-escapes it and fails on text such as
`"\\u0000"`, which the `json` type stores, so the migration reads each stored value back
as text and judges it in Python. Here rows holding `\\u0000` and unpaired surrogates (in
values, keys, and `top_category`; all of them reset since the #1543 review, because
those same operators made the review list fail on them), rows nested 32, 33, and 300
levels, and rows a reader accepts sit together, and the upgrade, schema-qualified as
the stack runs it, does not abort, resets exactly the unusable ones, leaves every other
row byte for byte, and is a no-op the second time.

A second test proves RES-PURPOSE-17 (issue #1904) on the same column: a suggestion
stored 2000 levels deep, which no route and no migrated row can hold but a row written
outside both can, is answered by the review list, the owner's detail, and an accept
without the key that nests past the bound, flagged and logged once per answer, beside
a shallow suggestion answered as stored; the accept writes the stored `top_category`
and the stored suggestion is unchanged. Its routes run with their session on the
test's own connection (savepoints inside the one transaction), so it too commits
nothing and compares every foreign row before and after.

Env contract identical to test_reservation_status_cas_live_pg.py:
    HERD_TEST_PG_DSN        SQLAlchemy asyncpg DSN of the database to use. Unset or
                            empty, the suite is skipped and connects to nothing; a
                            named database that does not answer skips it too.
    HERD_TEST_PG_REQUIRED   "1" (or any value not in ("", "0")) turns either skip
                            into an error at setup (herd_common.pg_live_suite).

Gate-ledger scoping (issue #819). The gate runs this suite against its ALREADY-USED
database while its reservations service's purpose sweep runs. The test works inside ONE
transaction on one connection, at REPEATABLE READ (a fixed snapshot), and rolls it
back: its own rows (a random user_id) are never committed. Inside the transaction every
foreign row is compared exactly before and after: the upgrade must reset exactly the
foreign rows the same rule calls unusable (a database built by this code holds none; a
database written before it may) and leave every other one as it was. The upgrade's
UPDATE holds row locks on those rows until the rollback, a few milliseconds.

The engine pins search_path to the reservations schema: the models are mapped
schema-less by the SQLite-oriented conftest.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import math
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.database import get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.reservation import Reservation, ReservationStatus, TopologyType
from app.routers.reservations import bearer_scheme
from fastapi.security import HTTPAuthorizationCredentials
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

_CONNECT_ARGS = {"server_settings": {"search_path": "reservations"}}

_MIGRATION_PATH = (
    Path(__file__).resolve().parent.parent
    / "migrations"
    / "versions"
    / "0019_purpose_suggestion_unusable_reset.py"
)
_spec = importlib.util.spec_from_file_location("purpose_suggestion_unusable_reset", _MIGRATION_PATH)
_migration = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_migration)


def _make_engine():
    return create_async_engine(PG_DSN, connect_args=_CONNECT_ARGS)


pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def pg_engine():
    engine = _make_engine()
    await assert_connected_schema(engine, "reservations")
    yield engine
    await engine.dispose()


def _strings_and_keys(value: object, depth: int = 1) -> tuple[list[str], int, bool]:
    """Every string and key in `value`, its nesting depth, and whether it holds a number
    that is not finite (recursive: the values here are a few levels deep or a few
    hundred at most)."""
    if isinstance(value, dict):
        found, deepest, bad = list(value), depth, False
        children = value.values()
    elif isinstance(value, list):
        found, deepest, bad = [], depth, False
        children = value
    else:
        if isinstance(value, str):
            return [value], depth - 1, False
        return [], depth - 1, isinstance(value, float) and not math.isfinite(value)
    for child in children:
        more, child_depth, child_bad = _strings_and_keys(child, depth + 1)
        found += more
        deepest = max(deepest, child_depth)
        bad = bad or child_bad
    return found, deepest, bad


def _usable(stored: str) -> bool:
    """RES-PURPOSE-7's rule, restated here so the test does not take its expectation
    from the migration under test: a JSON object with a string `top_category`, nested
    no deeper than 32 levels, with no number that is not finite, and no string or key
    holding a NUL or an unpaired surrogate (one that cannot be encoded as UTF-8)."""
    try:
        value = json.loads(stored)
    except (ValueError, RecursionError):
        return False
    if not isinstance(value, dict) or not isinstance(value.get("top_category"), str):
        return False
    texts, depth, non_finite = _strings_and_keys(value)
    if depth > 32 or non_finite:
        return False
    for string in texts:
        if "\x00" in string:
            return False
        try:
            string.encode("utf-8")
        except UnicodeEncodeError:
            return False
    return True


def _after(state: tuple) -> tuple:
    """The state the upgrade must leave: (suggestion text, suggested_at set, dismissed_at
    set, stamp, attempts). A usable suggestion, or SQL NULL with neither time, is kept;
    anything else loses its suggestion and both times."""
    stored, at, dismissed, requested, attempts = state
    if stored is not None and _usable(stored):
        return state
    return (None, False, False, requested, attempts)


async def _states(conn, user_id: uuid.UUID, *, own: bool) -> dict[uuid.UUID, tuple]:
    op = "=" if own else "<>"
    rows = await conn.execute(
        text(
            "SELECT id, purpose_suggestion::text AS s,"
            " purpose_suggested_at IS NOT NULL AS at,"
            " purpose_suggestion_dismissed_at IS NOT NULL AS dis,"
            " purpose_classify_requested_at AS req, purpose_classify_attempts AS att"
            f" FROM reservations WHERE user_id {op} :u"
        ),
        {"u": user_id},
    )
    return {r.id: (r.s, r.at, r.dis, r.req, r.att) for r in rows}


# Stored text, as Postgres `json` keeps it.
_OWN_ROWS = [
    "[1, 2]",
    '"just a string"',
    "7",
    "true",
    "null",
    "{}",
    '{"top_category": 7}',
    '{"top_category": null}',
    '{"r": "\\u0000"}',
    '["\\u0000"]',
    '{"top_category": "training"}',
    # A NUL or an unpaired surrogate in a value, a key, or top_category: reset (they
    # were kept before the #1543 review; Postgres's `->` and `->>` refuse both).
    '{"top_category": "training", "r": "\\u0000"}',
    '{"top_category": "training", "\\u0000": 1}',
    '{"top_category": "\\u0000"}',
    '{"top_category": "\\ud800"}',
    '{"top_category": "training", "d": [{"\\udc00": 1}]}',
    # Kept: a surrogate pair, a noncharacter, and another control character.
    '{"top_category": "training", "\\ud83d\\ude00": "\\uffff\\u0001"}',
    # Depth: 32 levels kept, 33 reset, 300 reset (the response models refuse it).
    '{"top_category": "t", "x": ' + "[" * 31 + "]" * 31 + "}",
    '{"top_category": "t", "x": ' + "[" * 32 + "]" * 32 + "}",
    '{"top_category": "t", "x": ' + "[" * 299 + "]" * 299 + "}",
    '{ "top_category" : "qa_regression" }',
    None,
]


async def _insert_raw(conn, user_id: uuid.UUID, stored: str | None, index: int) -> uuid.UUID:
    rid = uuid.uuid4()
    now = datetime.now(timezone.utc)
    await conn.execute(
        text(
            "INSERT INTO reservations (id, user_id, topology_type, start_time, end_time,"
            " status, purpose_suggestion, purpose_suggested_at,"
            " purpose_suggestion_dismissed_at, purpose_classify_requested_at,"
            " purpose_classify_attempts) VALUES (:id, :u, 'PHYSICAL', :s, :e,"
            " CAST('COMPLETED' AS reservationstatus), CAST(:v AS json), :at, :dis, :req, 2)"
        ),
        {
            "id": rid,
            "u": user_id,
            "s": now - timedelta(hours=3),
            "e": now - timedelta(hours=2),
            "v": stored,
            "at": now,
            "dis": now if index % 2 == 0 else None,
            "req": now - timedelta(hours=1),
        },
    )
    return rid


def _upgrade(sync_conn) -> None:
    with Operations.context(MigrationContext.configure(sync_conn)):
        _migration.upgrade()


async def test_migration_0019_resets_exactly_the_unusable_suggestions_on_postgres(
    pg_engine, monkeypatch
):
    # Qualified the way the stack runs it (DB_SCHEMA=reservations).
    monkeypatch.setattr(_migration, "_schema", "reservations")
    user_id = uuid.uuid4()

    async with pg_engine.connect() as conn:
        await conn.execution_options(isolation_level="REPEATABLE READ")
        trans = await conn.begin()
        try:
            foreign_before = await _states(conn, user_id, own=False)
            for index, stored in enumerate(_OWN_ROWS):
                await _insert_raw(conn, user_id, stored, index)
            own_before = await _states(conn, user_id, own=True)
            assert sorted(s for s, *_ in own_before.values() if s is not None) == sorted(
                s for s in _OWN_ROWS if s is not None
            )
            own_expected = {rid: _after(state) for rid, state in own_before.items()}
            foreign_expected = {rid: _after(state) for rid, state in foreign_before.items()}
            # Both outcomes are present among this test's own rows.
            assert any(own_expected[rid] == own_before[rid] for rid in own_before)
            assert any(own_expected[rid] != own_before[rid] for rid in own_before)

            await conn.run_sync(_upgrade)
            assert await _states(conn, user_id, own=True) == own_expected
            assert await _states(conn, user_id, own=False) == foreign_expected

            await conn.run_sync(_upgrade)
            assert await _states(conn, user_id, own=True) == own_expected
            assert await _states(conn, user_id, own=False) == foreign_expected
        finally:
            await trans.rollback()

    async with pg_engine.connect() as conn:
        assert await _states(conn, user_id, own=True) == {}


# --- RES-PURPOSE-17 (issue #1904): a suggestion stored past the depth bound is read -----


def _deep_value(levels: int, marker: str) -> object:
    """A value `levels` levels deep, objects and arrays alternating, `marker` innermost."""
    value: object = marker
    for level in range(levels, 0, -1):
        value = {"k": value} if level % 2 else [value]
    return value


async def test_a_suggestion_stored_2000_levels_deep_reads_withheld_beside_a_shallow_one(
    pg_engine, caplog
):
    """RES-PURPOSE-17 on the real `json` column, through the real routes with their
    session on this test's connection: a suggestion stored 2000 levels deep, past the
    interpreter's recursion limit, as only a row written outside RES-PURPOSE-7 and
    migration 0019 can be, is answered by the review list and the owner's detail
    without the key that nests past the bound, the flag true and one warning per
    answer, beside a shallow suggestion answered as stored; an accept with a null body
    writes the stored `top_category` and leaves the suggestion as stored. Both rows are
    this test's (a random owner), inside one transaction that is rolled back; every
    other row is compared before and after."""
    caplog.set_level(logging.INFO)
    owner, admin = uuid.uuid4(), uuid.uuid4()
    marker = f"depth-{uuid.uuid4().hex}"
    shallow_keys = {"top_category": "qa_regression", "rationale": "r", "pass": "end"}
    deep = {**shallow_keys, "signals_used": _deep_value(1999, marker)}
    neighbour = {"top_category": "training", "distribution": [], "rationale": "n"}
    # Newer than any other row's suggestion, so this test's rows head the queue.
    now = datetime.now(timezone.utc) + timedelta(days=1)
    who = {"payload": {}}

    async with pg_engine.connect() as conn:
        await conn.execution_options(isolation_level="REPEATABLE READ")
        trans = await conn.begin()
        sessions = async_sessionmaker(
            bind=conn, expire_on_commit=False, join_transaction_mode="create_savepoint"
        )

        async def _db():
            async with sessions() as session:
                yield session

        app.dependency_overrides[get_db] = _db
        app.dependency_overrides[get_current_user_payload] = lambda: who["payload"]
        app.dependency_overrides[bearer_scheme] = lambda: HTTPAuthorizationCredentials(
            scheme="Bearer", credentials="t"
        )
        try:
            foreign_before = await _states(conn, owner, own=False)
            rows = [
                Reservation(
                    id=uuid.uuid4(),
                    user_id=owner,
                    owner_name="owner",
                    device_ids=[str(uuid.uuid4())],
                    topology_type=TopologyType.PHYSICAL,
                    purpose="live depth",
                    start_time=now - timedelta(days=2),
                    end_time=now - timedelta(days=1, hours=23),
                    status=ReservationStatus.COMPLETED,
                    purpose_suggestion=suggestion,
                    purpose_suggested_at=now - timedelta(minutes=index),
                    purpose_classify_requested_at=now - timedelta(days=1),
                )
                for index, suggestion in enumerate((deep, neighbour))
            ]
            async with sessions() as session:
                session.add_all(rows)
                await session.commit()
            deep_id, shallow_id = (str(row.id) for row in rows)

            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                who["payload"] = {"sub": str(admin), "username": "a", "role": "admin"}
                answers, skip = {}, 0
                while True:
                    page = await ac.get(
                        "/admin/purpose-review", params={"skip": skip, "limit": 200}
                    )
                    assert page.status_code == 200, page.text
                    assert marker not in page.text
                    for item in page.json()["items"]:
                        answers[item["reservation_id"]] = (
                            item["purpose_suggestion"],
                            item["purpose_suggestion_withheld"],
                        )
                    skip += 200
                    if skip >= page.json()["total"]:
                        break
                assert answers[deep_id] == (shallow_keys, True)
                assert answers[shallow_id] == (neighbour, False)

                who["payload"] = {"sub": str(owner), "username": "o", "role": "user"}
                detail = await ac.get(f"/{deep_id}")
                assert detail.status_code == 200, detail.text
                assert (
                    detail.json()["purpose_suggestion"],
                    detail.json()["purpose_suggestion_withheld"],
                ) == (shallow_keys, True)
                assert marker not in detail.text

                who["payload"] = {"sub": str(admin), "username": "a", "role": "admin"}
                accepted = await ac.post(
                    f"/admin/purpose-review/{deep_id}/accept", json={"purpose_category": None}
                )
                assert accepted.status_code == 200, accepted.text
                assert accepted.json()["purpose_category"] == "qa_regression"
                assert accepted.json()["purpose_suggestion_withheld"] is True

            warnings = [
                (r.levelno, r.reservation_id)
                for r in caplog.records
                if getattr(r, "action", None) == "purpose_suggestion_withheld"
                and r.reservation_id in (deep_id, shallow_id)
            ]
            assert warnings == [(logging.WARNING, deep_id)] * 3
            for record in caplog.records:
                assert marker not in repr(vars(record))
            stored = await conn.execute(
                text("SELECT purpose_suggestion::text FROM reservations WHERE id = :i"),
                {"i": uuid.UUID(deep_id)},
            )
            assert json.loads(stored.scalar_one()) == deep
            assert await _states(conn, owner, own=False) == foreign_before
        finally:
            app.dependency_overrides.clear()
            await trans.rollback()

    async with pg_engine.connect() as conn:
        assert await _states(conn, owner, own=True) == {}
