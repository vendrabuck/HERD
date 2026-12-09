"""Shared, importable pieces for the in-memory-DB test files (issue #511).

Six test files (test_api_tokens.py, test_internal.py, test_groups.py,
test_ldap_sync.py, test_auth.py, test_routers_direct.py) each carried a
byte-identical block: an in-memory sqlite engine, a TestSessionLocal
sessionmaker, an override_get_db dependency, and a copy of a mock-user
builder that had drifted into five slightly different shapes across the six
files. This module is the single source for the importable pieces
(TEST_DATABASE_URL, engine, TestSessionLocal, override_get_db, mock_user);
the setup_db fixture and the make_client fixture live in conftest.py instead.

That split is deliberate, not arbitrary: importing a fixture from conftest.py
into a test module is a pytest anti-pattern (conftest fixtures are meant to
be discovered by pytest's fixture machinery via the directory tree, not
imported as regular symbols), so anything that needs `import` rather than
autouse/dependency-injection has to live in a plain module. tests/ is a
package (tests/__init__.py exists), so `from tests._harness import ...`
resolves under `uv run pytest` from the service directory; this was verified
directly rather than assumed.
"""

import uuid

import sqlalchemy as sa
from app.models.user import Role, User
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

TEST_DATABASE_URL = "sqlite+aiosqlite:///:memory:"

engine = create_async_engine(TEST_DATABASE_URL, echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)


async def override_get_db():
    async with TestSessionLocal() as session:
        yield session


def mock_user(
    role: Role = Role.USER,
    *,
    user_id: uuid.UUID | None = None,
    username: str = "mock",
    email: str | None = None,
) -> User:
    """Build an unsaved User for dependency-override auth in HTTP tests.

    Mirrors the five drifted per-file helpers this replaces (_make_mock_user
    in test_groups/test_auth/test_ldap_sync, _mock_user in
    test_api_tokens/test_routers_direct): a fixed id when the caller cares
    about it (test_groups, test_auth), a generated one otherwise, and an
    email that defaults from the username unless the caller needs a specific
    one (test_routers_direct's "mock@test.com").
    """
    return User(
        id=user_id or uuid.uuid4(),
        email=email or f"{username}@test.com",
        username=username,
        # Unsaved, so the insert-time full_name default never runs; set it
        # here so a UserResponse built from this mock validates (#1252).
        full_name=username,
        hashed_password="fake",
        is_active=True,
        role=role,
    )


# Every engine sync_sqlite_engine() built that the running test has not yet had
# disposed; conftest.py's autouse dispose_sync_sqlite_engines empties it after each test.
SYNC_SQLITE_ENGINES: list[sa.Engine] = []


def sync_sqlite_engine() -> sa.Engine:
    """A sync in-memory SQLite engine that is disposed when the test ends (issue #1807).

    The migration tests (test_user_profile_migration.py, test_oidc_sso_migration.py,
    test_relink_candidates_migration.py) run Alembic's Operations on a sync engine. An
    in-memory SQLite engine keeps its one connection open in its pool until the engine
    is disposed; on Python 3.13 and later the sqlite3 module warns (ResourceWarning) when
    such a connection is collected unclosed, and filterwarnings = ["error"] fails
    whichever test the collection lands in. Disposing closes the connection.

    Seen on uv's CPython 3.14.0 with the dispose taken out of conftest.py: the three
    migration files run alone (`pytest tests/test_user_profile_migration.py
    tests/test_oidc_sso_migration.py tests/test_relink_candidates_migration.py`) failed
    with PytestUnraisableExceptionWarning on `unclosed database in <sqlite3.Connection>`;
    with the dispose they pass. The whole suite passed there without it once: where the
    collection lands decides whether a test sees the warning. On 3.12 the module does
    not warn, so CI cannot see this.
    """
    engine = sa.create_engine("sqlite://")
    SYNC_SQLITE_ENGINES.append(engine)
    return engine
