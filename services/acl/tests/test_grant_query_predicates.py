"""Every predicate of the grant queries is necessary (issue #1849).

Each query in `app/services/grant_service.py` filters on a set of columns: the group,
the resource type, the resource id, the permission, or the grant id. A stored row that
differs from the request in exactly ONE of those columns must never be returned and
must never admit. A test that seeds only rows matching the request in every column, or
rows differing in several at once, passes with any one predicate removed; so every test
here seeds a foreign row that differs in exactly one column, next to the matching row,
and the tests are parametrized over the columns each query filters on.

The service functions are called directly first, then the same space is run through the
real routes (`POST /check`, `POST /check/batch`, `GET /resources`, `POST
/internal/check`, `GET /grants/{grant_id}`) with the service's test client.

Two cases are not a plain foreign-row check, and say why where they are:

- `batch_check` answers only the ids it was asked about, so a row for another resource
  id cannot change its answer. Its resource-id predicate bounds what the query reads;
  `test_batch_check_query_reads_only_the_asked_for_resources` re-runs the query the
  function sent and checks the rows it reads.
- `get_accessible_resources` takes no resource id, so its space is the group, the
  resource type, and the permission; each foreign row there names a resource of its
  own, since a foreign row naming the matching row's resource would be hidden by the
  query's `distinct`.
"""

import uuid

import pytest
from app.database import Base, get_db
from app.main import app
from app.models.grant import ResourceGrant
from app.routers.grants import bearer_scheme, get_current_user_payload
from app.services.grant_service import (
    batch_check,
    check_permission,
    get_accessible_resources,
    get_grant,
    list_grants,
)
from fastapi.security import HTTPAuthorizationCredentials
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

TEST_DATABASE_URL = "sqlite+aiosqlite:///:memory:"

engine = create_async_engine(TEST_DATABASE_URL, echo=False)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)

INTERNAL_TOKEN = "test-internal-token-1849"  # noqa: S105

USER_ID = uuid.UUID("00000000-0000-4000-8000-000000000001")
GROUP = uuid.UUID("00000000-0000-4000-8000-0000000000a1")
OTHER_GROUP = uuid.UUID("00000000-0000-4000-8000-0000000000a2")
RESOURCE = uuid.UUID("00000000-0000-4000-8000-0000000000b1")
OTHER_RESOURCE = uuid.UUID("00000000-0000-4000-8000-0000000000b2")
# The resource a foreign row of get_accessible_resources names (see the module docstring).
FOREIGN_LIST_RESOURCE = uuid.UUID("00000000-0000-4000-8000-0000000000b3")

# The request every query below answers: group GROUP asks for `manage` on device
# RESOURCE. `manage` is asked, not `view`, because a `view` request also accepts
# `manage` (IAM-ACL-7), which leaves no valid permission that differs from the request
# and is refused; a `manage` request refuses a `view` row.
REQUEST = {
    "group_id": GROUP,
    "resource_type": "device",
    "resource_id": RESOURCE,
    "permission": "manage",
}

# For each column, the value a foreign row holds instead of the request's.
FOREIGN_VALUE = {
    "group_id": OTHER_GROUP,
    "resource_type": "topology",
    "resource_id": OTHER_RESOURCE,
    "permission": "view",
}

# The columns each query filters on.
CHECK_COLUMNS = ["group_id", "resource_type", "resource_id", "permission"]
LIST_RESOURCES_COLUMNS = ["group_id", "resource_type", "permission"]
BATCH_ANSWER_COLUMNS = ["group_id", "resource_type", "permission"]
LIST_FILTER_COLUMNS = ["group_id", "resource_type", "resource_id"]


def _row(**overrides) -> ResourceGrant:
    return ResourceGrant(**{**REQUEST, **overrides})


def _foreign_row(column: str, **overrides) -> ResourceGrant:
    """A row equal to the request in every column except `column`."""
    return _row(**{column: FOREIGN_VALUE[column], **overrides})


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
async def db():
    async with SessionLocal() as session:
        yield session


async def _store(db, *rows: ResourceGrant) -> list[ResourceGrant]:
    db.add_all(rows)
    await db.commit()
    return list(rows)


def test_each_foreign_row_differs_from_the_request_in_exactly_one_column():
    """The premise of every test below: a foreign row is one column away."""
    for column in CHECK_COLUMNS:
        foreign = _foreign_row(column)
        differing = [c for c in REQUEST if getattr(foreign, c) != REQUEST[c]]
        assert differing == [column]


# --- check_permission ---


@pytest.mark.asyncio
@pytest.mark.parametrize("column", CHECK_COLUMNS)
async def test_check_permission_refuses_a_row_one_column_away(db, column):
    await _store(db, _foreign_row(column))
    allowed, grants = await check_permission(
        db,
        [GROUP],
        REQUEST["resource_type"],
        REQUEST["resource_id"],
        REQUEST["permission"],
    )
    assert (allowed, grants) == (False, [])


@pytest.mark.asyncio
@pytest.mark.parametrize("column", CHECK_COLUMNS)
async def test_check_permission_returns_only_the_matching_row(db, column):
    own, _foreign = await _store(db, _row(), _foreign_row(column))
    allowed, grants = await check_permission(
        db,
        [GROUP],
        REQUEST["resource_type"],
        REQUEST["resource_id"],
        REQUEST["permission"],
    )
    assert allowed is True
    assert [g.id for g in grants] == [own.id]


# --- get_accessible_resources ---


@pytest.mark.asyncio
@pytest.mark.parametrize("column", LIST_RESOURCES_COLUMNS)
async def test_accessible_resources_leave_out_a_row_one_column_away(db, column):
    await _store(db, _row(), _foreign_row(column, resource_id=FOREIGN_LIST_RESOURCE))
    resources = await get_accessible_resources(
        db, [GROUP], REQUEST["resource_type"], REQUEST["permission"]
    )
    assert resources == [RESOURCE]


# --- batch_check ---


@pytest.mark.asyncio
@pytest.mark.parametrize("column", BATCH_ANSWER_COLUMNS)
async def test_batch_check_refuses_a_row_one_column_away(db, column):
    await _store(db, _foreign_row(column))
    result = await batch_check(
        db, [GROUP], REQUEST["resource_type"], [RESOURCE], REQUEST["permission"]
    )
    assert result == {str(RESOURCE): False}


@pytest.mark.asyncio
@pytest.mark.parametrize("column", BATCH_ANSWER_COLUMNS)
async def test_batch_check_admits_only_through_the_matching_row(db, column):
    """The matching row admits its own id; the foreign row admits nothing, so an id
    asked about with only a foreign row behind it stays refused."""
    foreign_resource = uuid.UUID("00000000-0000-4000-8000-0000000000c1")
    await _store(db, _row(), _foreign_row(column, resource_id=foreign_resource))
    result = await batch_check(
        db,
        [GROUP],
        REQUEST["resource_type"],
        [RESOURCE, foreign_resource],
        REQUEST["permission"],
    )
    assert result == {str(RESOURCE): True, str(foreign_resource): False}


@pytest.mark.asyncio
async def test_batch_check_query_reads_only_the_asked_for_resources(db):
    """The answer is keyed by the asked-for ids alone, so a row for another resource
    cannot change it; the resource-id predicate bounds what the query reads. The
    statement the function sends is recorded on its way to the real session and run
    again here: it reads the asked-for resource and not the other one."""
    await _store(db, _row(), _foreign_row("resource_id"))
    sent = []
    real_execute = db.execute

    async def recording_execute(statement, *args, **kwargs):
        sent.append(statement)
        return await real_execute(statement, *args, **kwargs)

    db.execute = recording_execute
    try:
        result = await batch_check(
            db, [GROUP], REQUEST["resource_type"], [RESOURCE], REQUEST["permission"]
        )
    finally:
        del db.execute
    assert result == {str(RESOURCE): True}
    [statement] = sent
    read = set((await db.execute(statement)).scalars().all())
    assert read == {RESOURCE}


# --- get_grant ---


@pytest.mark.asyncio
async def test_get_grant_does_not_return_another_grant(db):
    """The grant-id column: a stored grant with another id is not the asked-for one."""
    await _store(db, _row())
    assert await get_grant(db, uuid.UUID("00000000-0000-4000-8000-0000000000d1")) is None


@pytest.mark.asyncio
async def test_get_grant_returns_the_asked_for_grant_among_others(db):
    own, _other = await _store(db, _row(), _foreign_row("resource_id"))
    found = await get_grant(db, own.id)
    assert found is not None
    assert found.id == own.id


# --- list_grants ---


@pytest.mark.asyncio
@pytest.mark.parametrize("column", LIST_FILTER_COLUMNS)
async def test_list_grants_filter_leaves_out_a_row_one_column_away(db, column):
    own, _foreign = await _store(db, _row(), _foreign_row(column))
    items, total = await list_grants(db, **{column: REQUEST[column]})
    assert [g.id for g in items] == [own.id]
    assert total == 1


# --- through the routes ---


def _user_payload():
    return {"sub": str(USER_ID), "role": "user"}


def _credentials():
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials="test-token")


async def _override_get_db():
    async with SessionLocal() as session:
        yield session


@pytest.fixture
async def client(monkeypatch):
    """The real app with the caller's groups resolved to [GROUP] on both group routes."""

    async def groups(*_args, **_kwargs):
        return [GROUP]

    monkeypatch.setattr("app.routers.grants.fetch_user_groups", groups)
    monkeypatch.setattr("app.routers.internal.fetch_user_groups_internal", groups)
    monkeypatch.setattr("app.routers.internal.settings.internal_api_token", INTERNAL_TOKEN)
    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user_payload] = _user_payload
    app.dependency_overrides[bearer_scheme] = _credentials
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


def _check_body() -> dict:
    return {
        "user_id": str(USER_ID),
        "resource_type": REQUEST["resource_type"],
        "resource_id": str(RESOURCE),
        "permission": REQUEST["permission"],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/check", "/internal/check"])
@pytest.mark.parametrize("column", CHECK_COLUMNS)
async def test_check_routes_refuse_a_row_one_column_away(db, client, path, column):
    await _store(db, _foreign_row(column))
    resp = await client.post(path, json=_check_body(), headers={"X-Internal-Token": INTERNAL_TOKEN})
    assert resp.status_code == 200
    assert resp.json() == {"allowed": False, "grants": []}


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/check", "/internal/check"])
@pytest.mark.parametrize("column", CHECK_COLUMNS)
async def test_check_routes_answer_only_the_matching_row(db, client, path, column):
    own, _foreign = await _store(db, _row(), _foreign_row(column))
    resp = await client.post(path, json=_check_body(), headers={"X-Internal-Token": INTERNAL_TOKEN})
    assert resp.status_code == 200
    data = resp.json()
    assert data["allowed"] is True
    assert [g["id"] for g in data["grants"]] == [str(own.id)]


@pytest.mark.asyncio
@pytest.mark.parametrize("column", BATCH_ANSWER_COLUMNS)
async def test_batch_route_refuses_a_row_one_column_away(db, client, column):
    await _store(db, _foreign_row(column))
    body = _check_body()
    del body["resource_id"]
    body["resource_ids"] = [str(RESOURCE)]
    resp = await client.post("/check/batch", json=body)
    assert resp.status_code == 200
    assert resp.json() == {"results": {str(RESOURCE): False}}


@pytest.mark.asyncio
@pytest.mark.parametrize("column", LIST_RESOURCES_COLUMNS)
async def test_resources_route_leaves_out_a_row_one_column_away(db, client, column):
    await _store(db, _row(), _foreign_row(column, resource_id=FOREIGN_LIST_RESOURCE))
    resp = await client.get(
        "/resources",
        params={
            "user_id": str(USER_ID),
            "resource_type": REQUEST["resource_type"],
            "permission": REQUEST["permission"],
        },
    )
    assert resp.status_code == 200
    assert resp.json() == [{"resource_type": "device", "resource_id": str(RESOURCE)}]


@pytest.mark.asyncio
async def test_get_grant_route_answers_404_with_only_another_grant_stored(db, client):
    await _store(db, _row())
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": str(USER_ID),
        "role": "admin",
    }
    resp = await client.get("/grants/00000000-0000-4000-8000-0000000000d1")
    assert resp.status_code == 404
    assert resp.json() == {"detail": "Grant not found"}
