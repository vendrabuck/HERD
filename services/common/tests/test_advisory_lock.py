"""Unit tests for the shared Postgres advisory-lock helpers (issue #513 item 5).

Covers both lock styles (session-scoped try-lock, transaction-scoped
blocking lock), the shared SQLite no-op gate, and a regression pin on
advisory_key_from_string's exact derivation formula: reservations'
_acquire_device_locks depends on this value staying byte-identical to the
inline sha256-truncated-hex formula it replaces, since two replicas
computing different keys for the same device during a rolling deploy would
silently stop serializing against each other.
"""

import hashlib
from unittest.mock import AsyncMock, MagicMock

import pytest
from herd_common import advisory_lock
from herd_common.advisory_lock import (
    advisory_key_from_string,
    is_postgres_dialect,
    session_lock,
    session_lock_held,
    session_try_lock,
    session_unlock,
    xact_lock,
    xact_locks,
)
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

# ---------------------------------------------------------------------------
# is_postgres_dialect: the shared SQLite no-op gate.
# ---------------------------------------------------------------------------


def test_is_postgres_dialect_true_for_postgresql():
    assert is_postgres_dialect("postgresql") is True


@pytest.mark.parametrize("name", ["sqlite", "mysql", "", None])
def test_is_postgres_dialect_false_otherwise(name):
    assert is_postgres_dialect(name) is False


# ---------------------------------------------------------------------------
# advisory_key_from_string: byte-identical to the formula it replaces
# (reservations._acquire_device_locks: int(sha256(s).hexdigest()[:15], 16)).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        "11111111-1111-1111-1111-111111111111",
        "some-device-id",
        "",
        "unicode-éè",
    ],
)
def test_advisory_key_from_string_matches_reference_formula(value):
    expected = int(hashlib.sha256(value.encode()).hexdigest()[:15], 16)
    assert advisory_key_from_string(value) == expected


def test_advisory_key_from_string_is_deterministic():
    assert advisory_key_from_string("device-1") == advisory_key_from_string("device-1")


def test_advisory_key_from_string_differs_across_inputs():
    assert advisory_key_from_string("device-1") != advisory_key_from_string("device-2")


def test_advisory_key_from_string_fits_signed_bigint():
    # 15 hex digits = 60 bits, comfortably inside signed int64's 63 usable
    # bits; Postgres's pg_advisory_xact_lock(bigint) must never overflow.
    key = advisory_key_from_string("some-arbitrarily-long-device-identifier-string")
    assert 0 <= key < 2**63


def test_advisory_key_from_string_respects_hex_digits_override():
    value = "device-1"
    default = advisory_key_from_string(value)
    shorter = advisory_key_from_string(value, hex_digits=8)
    assert shorter != default
    assert shorter == int(hashlib.sha256(value.encode()).hexdigest()[:8], 16)


# ---------------------------------------------------------------------------
# xact_lock: transaction-scoped, blocking, self-gated on dialect.
# ---------------------------------------------------------------------------


def _mock_session(dialect_name):
    session = MagicMock()
    session.bind = MagicMock()
    session.bind.dialect.name = dialect_name
    session.execute = AsyncMock()
    return session


@pytest.mark.asyncio
async def test_xact_lock_noop_on_sqlite():
    session = _mock_session("sqlite")
    await xact_lock(session, 12345)
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_xact_lock_noop_when_bind_is_none():
    session = MagicMock()
    session.bind = None
    session.execute = AsyncMock()
    await xact_lock(session, 12345)
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_xact_lock_issues_pg_advisory_xact_lock_on_postgres():
    session = _mock_session("postgresql")
    await xact_lock(session, 987654321)
    session.execute.assert_awaited_once()
    (stmt, params), _kwargs = session.execute.await_args
    assert "pg_advisory_xact_lock" in str(stmt)
    assert params == {"key": 987654321}


@pytest.mark.asyncio
async def test_xact_locks_takes_every_key_in_one_statement_in_the_order_given():
    session = _mock_session("postgresql")
    await xact_locks(session, [30, 10, 20])
    session.execute.assert_awaited_once()
    (stmt, params), _kwargs = session.execute.await_args
    assert "pg_advisory_xact_lock" in str(stmt)
    assert params == {"keys": [30, 10, 20]}


@pytest.mark.asyncio
async def test_xact_locks_sends_nothing_off_postgres_or_for_no_key():
    unbound = MagicMock(bind=None, execute=AsyncMock())
    for session, keys in ((_mock_session("sqlite"), [1]), (unbound, [1])):
        await xact_locks(session, keys)
        session.execute.assert_not_awaited()
    session = _mock_session("postgresql")
    await xact_locks(session, [])
    session.execute.assert_not_awaited()


# ---------------------------------------------------------------------------
# session_try_lock / session_unlock: session-scoped, non-blocking,
# hashtext()-keyed by a string, self-gated on dialect (issue #513 round-3
# item 5: symmetric with xact_lock's own internal gate).
# ---------------------------------------------------------------------------


def _mock_connection(scalar_result, dialect_name="postgresql"):
    conn = MagicMock()
    conn.dialect.name = dialect_name
    result = MagicMock()
    result.scalar_one.return_value = scalar_result
    conn.execute = AsyncMock(return_value=result)
    return conn


@pytest.mark.asyncio
async def test_session_try_lock_acquired_returns_true():
    conn = _mock_connection(True)
    acquired = await session_try_lock(conn, "herd_ldap_group_sync")
    assert acquired is True
    conn.execute.assert_awaited_once()
    (stmt, params), _kwargs = conn.execute.await_args
    assert "pg_try_advisory_lock" in str(stmt)
    assert "hashtext" in str(stmt)
    assert params == {"key": "herd_ldap_group_sync"}


@pytest.mark.asyncio
async def test_session_try_lock_busy_returns_false():
    conn = _mock_connection(False)
    acquired = await session_try_lock(conn, "herd_ldap_group_sync")
    assert acquired is False


@pytest.mark.asyncio
async def test_session_unlock_issues_pg_advisory_unlock():
    conn = MagicMock()
    conn.dialect.name = "postgresql"
    conn.execute = AsyncMock()
    await session_unlock(conn, "herd_ldap_group_sync")
    conn.execute.assert_awaited_once()
    (stmt, params), _kwargs = conn.execute.await_args
    assert "pg_advisory_unlock" in str(stmt)
    assert "hashtext" in str(stmt)
    assert params == {"key": "herd_ldap_group_sync"}


@pytest.mark.asyncio
async def test_session_try_lock_and_unlock_use_the_same_key_param_shape():
    # Both statements parameterize the SAME key string identically (a bound
    # parameter, not a literal), so hashtext() hashes the identical value on
    # both sides regardless of which connection issues it.
    conn = _mock_connection(True)
    await session_try_lock(conn, "herd_ldap_group_sync")
    await session_unlock(conn, "herd_ldap_group_sync")
    first_params = conn.execute.await_args_list[0].args[1]
    second_params = conn.execute.await_args_list[1].args[1]
    assert first_params == second_params == {"key": "herd_ldap_group_sync"}


# ---------------------------------------------------------------------------
# Round-3 item 5: session_try_lock/session_unlock self-gate on dialect,
# symmetric with xact_lock, so a caller cannot get a raw SQL error on
# SQLite by copying xact_lock's usage pattern.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_session_try_lock_noop_on_sqlite_returns_true_no_sql():
    conn = _mock_connection(True, dialect_name="sqlite")
    acquired = await session_try_lock(conn, "herd_ldap_group_sync")
    assert acquired is True
    conn.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_session_unlock_noop_on_sqlite_no_sql():
    conn = MagicMock()
    conn.dialect.name = "sqlite"
    conn.execute = AsyncMock()
    await session_unlock(conn, "herd_ldap_group_sync")
    conn.execute.assert_not_awaited()


# ---------------------------------------------------------------------------
# session_lock (issue #1349): the blocking acquire of the same hashtext() key.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_session_lock_issues_the_blocking_pg_advisory_lock_on_the_same_key():
    conn = MagicMock()
    conn.dialect.name = "postgresql"
    conn.execute = AsyncMock()
    await session_lock(conn, "herd-schema-upgrade:acl")
    conn.execute.assert_awaited_once()
    (stmt, params), _kwargs = conn.execute.await_args
    assert str(stmt) == "SELECT pg_advisory_lock(hashtext(:key))"
    assert params == {"key": "herd-schema-upgrade:acl"}


@pytest.mark.asyncio
async def test_session_lock_noop_on_sqlite_no_sql():
    conn = MagicMock()
    conn.dialect.name = "sqlite"
    conn.execute = AsyncMock()
    await session_lock(conn, "herd-schema-upgrade:acl")
    conn.execute.assert_not_awaited()


# ---------------------------------------------------------------------------
# session_lock_held (issue #2115): whether this backend still holds the key.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [True, False])
async def test_session_lock_held_reads_pg_locks_for_this_backend_and_the_same_key(answer):
    conn = _mock_connection(answer)
    assert await session_lock_held(conn, "herd-execution-wiring-pass:r") is answer
    conn.execute.assert_awaited_once()
    (stmt, params), _kwargs = conn.execute.await_args
    sql = str(stmt)
    for part in ("pg_locks", "pg_backend_pid()", "hashtext(:key)", "l.granted"):
        assert part in sql
    assert params == {"key": "herd-execution-wiring-pass:r"}


@pytest.mark.asyncio
async def test_session_lock_held_noop_on_sqlite_returns_true_no_sql():
    conn = _mock_connection(False, dialect_name="sqlite")
    assert await session_lock_held(conn, "k") is True
    conn.execute.assert_not_awaited()


# ---------------------------------------------------------------------------
# dedicated_connection (issue #2115): a NullPool engine on the service engine's URL.
# ---------------------------------------------------------------------------


def test_the_dedicated_engine_is_a_nullpool_autocommit_engine_on_the_same_url():
    service = create_async_engine(
        "postgresql+asyncpg://u:pw@db.example:5432/herd?ssl=require", pool_size=2, max_overflow=0
    )
    dedicated = advisory_lock._dedicated_engine(service)
    assert dedicated is not service
    assert isinstance(dedicated.pool, NullPool)
    assert dedicated.url == service.url, "same database, credentials, and URL query (TLS)"
    assert dedicated.url.query == {"ssl": "require"}
    assert dedicated.sync_engine.hide_parameters is True
    assert advisory_lock._dedicated_engine(service) is dedicated, "one per service engine"
    other = create_async_engine("postgresql+asyncpg://u:pw@db.example:5432/herd")
    assert advisory_lock._dedicated_engine(other) is not dedicated


# What `_dedicated_engine` does with each keyword make_database passes to
# create_async_engine for a Postgres URL: the lock engine is built from the service
# engine's URL alone, so every other keyword is either carried by hand or does not
# apply to a NullPool connection.
_SERVICE_ENGINE_OPTIONS_THE_LOCK_ENGINE_HANDLES = {
    "echo": "make_database sets False; the lock engine leaves it unset, so it logs no SQL either",
    "hide_parameters": "carried: the lock engine sets it True too",
    "pool_pre_ping": "pool only: a NullPool connection is opened new for each use",
    "pool_size": "pool only: the lock engine keeps no pool",
    "max_overflow": "pool only: the lock engine keeps no pool",
}


def test_every_option_of_the_service_engine_is_one_the_lock_engine_handles(monkeypatch):
    """make_database passes create_async_engine exactly the keywords in the table above
    (issue #2115). When this fails, make_database has gained an option, or lost one, that
    `advisory_lock._dedicated_engine` was not built for: a `connect_args` (a TLS context,
    `server_settings`, a connect timeout), a statement cache size, an execution option.
    The lock connection does not get it, since `_dedicated_engine` copies only the URL.
    Decide whether the lock connection needs it (anything about how a connection is made
    or what it may do does), teach `_dedicated_engine` to carry it if so, and then add
    the keyword to the table with the reason. Limits: it sees the keywords and their
    values here, not an event listener make_database might attach to the engine."""
    from herd_common import database

    calls = []
    real = database.create_async_engine

    def _recording(url, **kwargs):
        calls.append((url, kwargs))
        return real(url, **kwargs)

    monkeypatch.setattr(database, "create_async_engine", _recording)
    url = "postgresql+asyncpg://u:pw@db.example:5432/herd?ssl=require"
    engine = database.make_database(url, pool_size=2, max_overflow=1)[0]
    [(passed_url, kwargs)] = calls
    assert passed_url == url, "the URL reaches the service engine unchanged"
    assert set(kwargs) == set(_SERVICE_ENGINE_OPTIONS_THE_LOCK_ENGINE_HANDLES), (
        sorted(kwargs),
        "see this test's docstring",
    )
    assert kwargs["echo"] is False and kwargs["hide_parameters"] is True
    lock_engine = advisory_lock._dedicated_engine(engine)
    assert lock_engine.url == engine.url
    assert not lock_engine.echo and lock_engine.sync_engine.hide_parameters is True
