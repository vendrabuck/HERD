"""Every predicate of the grant queries is necessary (issue #1849).

Each query in `app/services/grant_service.py` filters on a set of columns: the group,
the resource type, the resource id, the permission, or the grant id. A stored row that
differs from the request in exactly ONE of the columns a query's answer depends on must
never be returned by it and must never admit. A test that seeds only rows matching the
request in every column, or rows differing in several of those columns at once, passes
with any one predicate removed; so the tests here seed a foreign row that differs from
the request in exactly one of them, next to the matching row, and are parametrized over
those columns. Which columns that is, and which row factory each query's tests use, is
in `QUERY_ROW_FACTORIES`; `test_each_foreign_row_is_one_answer_column_away` checks
every pair.

The caller belongs to two groups: `GROUP`, which holds the matching row, and
`THIRD_GROUP`, which holds no row. Every check, batch check, and resource list is asked
with `GROUP` last and again with it first, so a query that reads only the first or
only the last group of the list fails.

The service functions are called directly first, then the same space is run through the
real routes (`POST /check`, `POST /check/batch`, `GET /resources`, `POST
/internal/check`, `GET /grants/{grant_id}`) with the service's test client.

Three cases are not a plain foreign-row check, and say why where they are:

- `batch_check` answers only the ids it was asked about, so a row for another resource
  id cannot change its answer, and its answer columns leave the resource id out. What
  it reads is pinned instead: `test_batch_check_query_reads_only_the_asked_for_resources`
  re-runs every statement the function sent and checks that the rows they read are
  the asked-for resources'. The foreign row of its "admits" test names an asked-for
  resource of its own, so it differs from the request in its resource id as well.
- `get_accessible_resources` takes no resource id, so its space is the group, the
  resource type, and the permission; each foreign row there names a resource of its
  own, since a foreign row naming the matching row's resource would be hidden by the
  query's `distinct`.
- `get_accessible_resources` counts a `manage` grant for a `view` list and for a
  `manage` list only. The function takes the permission as free text, so it is also
  asked for a permission no grant can hold; `GET /resources` refuses such a permission
  with 422 (issue #1852, `test_permission_and_type_values.py`), so the route is asked
  for the two it takes.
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
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

TEST_DATABASE_URL = "sqlite+aiosqlite:///:memory:"

engine = create_async_engine(TEST_DATABASE_URL, echo=False)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)

INTERNAL_TOKEN = "test-internal-token-1849"  # noqa: S105

USER_ID = uuid.UUID("00000000-0000-4000-8000-000000000001")
GROUP = uuid.UUID("00000000-0000-4000-8000-0000000000a1")
OTHER_GROUP = uuid.UUID("00000000-0000-4000-8000-0000000000a2")
# A group the caller belongs to that holds no row (see the module docstring).
THIRD_GROUP = uuid.UUID("00000000-0000-4000-8000-0000000000a3")
RESOURCE = uuid.UUID("00000000-0000-4000-8000-0000000000b1")
OTHER_RESOURCE = uuid.UUID("00000000-0000-4000-8000-0000000000b2")
# The resource a foreign row of get_accessible_resources names (see the module docstring).
FOREIGN_LIST_RESOURCE = uuid.UUID("00000000-0000-4000-8000-0000000000b3")
# A second asked-for resource of the batch check's read test, with a matching row.
SECOND_ASKED_RESOURCE = uuid.UUID("00000000-0000-4000-8000-0000000000b4")
# The asked-for resource the foreign row of the batch check's "admits" test names.
BATCH_FOREIGN_RESOURCE = uuid.UUID("00000000-0000-4000-8000-0000000000c1")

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

# The columns each query's answer depends on: the columns it filters on, except that
# batch_check's answer leaves out the resource id (see the module docstring).
CHECK_COLUMNS = ["group_id", "resource_type", "resource_id", "permission"]
LIST_RESOURCES_COLUMNS = ["group_id", "resource_type", "permission"]
BATCH_ANSWER_COLUMNS = ["group_id", "resource_type", "permission"]
LIST_FILTER_COLUMNS = ["group_id", "resource_type", "resource_id"]


def _row(**overrides) -> ResourceGrant:
    return ResourceGrant(**{**REQUEST, **overrides})


def _foreign_row(column: str, **overrides) -> ResourceGrant:
    """A row equal to the request in every column except `column` and `overrides`."""
    return _row(**{column: FOREIGN_VALUE[column], **overrides})


def _list_resources_foreign_row(column: str) -> ResourceGrant:
    return _foreign_row(column, resource_id=FOREIGN_LIST_RESOURCE)


def _batch_admits_foreign_row(column: str) -> ResourceGrant:
    return _foreign_row(column, resource_id=BATCH_FOREIGN_RESOURCE)


# For each query's tests: the columns its answer depends on, the factory those tests
# build foreign rows with, and the stored columns outside those that the factory also
# changes.
QUERY_ROW_FACTORIES = [
    ("check_permission", CHECK_COLUMNS, _foreign_row, set()),
    ("batch_check_refuses", BATCH_ANSWER_COLUMNS, _foreign_row, set()),
    ("batch_check_admits", BATCH_ANSWER_COLUMNS, _batch_admits_foreign_row, {"resource_id"}),
    (
        "get_accessible_resources",
        LIST_RESOURCES_COLUMNS,
        _list_resources_foreign_row,
        {"resource_id"},
    ),
    ("list_grants", LIST_FILTER_COLUMNS, _foreign_row, set()),
]


@pytest.fixture(
    params=[[THIRD_GROUP, GROUP], [GROUP, THIRD_GROUP]],
    ids=["matching-group-last", "matching-group-first"],
)
def groups(request) -> list[uuid.UUID]:
    """The caller's groups, in both orders (see the module docstring)."""
    return list(request.param)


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


@pytest.mark.parametrize(
    ("columns", "factory", "outside", "column"),
    [
        pytest.param(columns, factory, outside, column, id=f"{query}-{column}")
        for query, columns, factory, outside in QUERY_ROW_FACTORIES
        for column in columns
    ],
)
def test_each_foreign_row_is_one_answer_column_away(columns, factory, outside, column):
    """The premise of every test below: the foreign row a query's tests store differs
    from the request in `column` and, of the columns that query's answer depends on,
    in no other; any other stored column it changes lies outside them."""
    foreign = factory(column)
    differing = {c for c in REQUEST if getattr(foreign, c) != REQUEST[c]}
    assert differing == {column, *outside}
    assert differing & set(columns) == {column}


# --- check_permission ---


@pytest.mark.asyncio
@pytest.mark.parametrize("column", CHECK_COLUMNS)
async def test_check_permission_refuses_a_row_one_column_away(db, groups, column):
    await _store(db, _foreign_row(column))
    allowed, grants = await check_permission(
        db,
        groups,
        REQUEST["resource_type"],
        REQUEST["resource_id"],
        REQUEST["permission"],
    )
    assert (allowed, grants) == (False, [])


@pytest.mark.asyncio
@pytest.mark.parametrize("column", CHECK_COLUMNS)
async def test_check_permission_returns_only_the_matching_row(db, groups, column):
    own, _foreign = await _store(db, _row(), _foreign_row(column))
    allowed, grants = await check_permission(
        db,
        groups,
        REQUEST["resource_type"],
        REQUEST["resource_id"],
        REQUEST["permission"],
    )
    assert allowed is True
    assert [g.id for g in grants] == [own.id]


# --- get_accessible_resources ---


@pytest.mark.asyncio
@pytest.mark.parametrize("column", LIST_RESOURCES_COLUMNS)
async def test_accessible_resources_leave_out_a_row_one_column_away(db, groups, column):
    await _store(db, _row(), _list_resources_foreign_row(column))
    resources = await get_accessible_resources(
        db, groups, REQUEST["resource_type"], REQUEST["permission"]
    )
    assert resources == [RESOURCE]


# For each asked permission, what a list answers with one `manage` grant stored: the
# resource for `view` and `manage`, nothing for `edit`, a permission no grant can hold
# (see the module docstring).
MANAGE_GRANT_LISTED = [("view", [RESOURCE]), ("manage", [RESOURCE]), ("edit", [])]


@pytest.mark.asyncio
@pytest.mark.parametrize(("permission", "listed"), MANAGE_GRANT_LISTED)
async def test_accessible_resources_count_a_manage_grant_for_view_and_manage_only(
    db, groups, permission, listed
):
    await _store(db, _row())
    resources = await get_accessible_resources(db, groups, REQUEST["resource_type"], permission)
    assert resources == listed


# --- batch_check ---


@pytest.mark.asyncio
@pytest.mark.parametrize("column", BATCH_ANSWER_COLUMNS)
async def test_batch_check_refuses_a_row_one_column_away(db, groups, column):
    await _store(db, _foreign_row(column))
    result = await batch_check(
        db, groups, REQUEST["resource_type"], [RESOURCE], REQUEST["permission"]
    )
    assert result == {str(RESOURCE): False}


@pytest.mark.asyncio
@pytest.mark.parametrize("column", BATCH_ANSWER_COLUMNS)
async def test_batch_check_admits_only_through_the_matching_row(db, groups, column):
    """The matching row admits its own id; the foreign row admits nothing, so an id
    asked about with only a foreign row behind it stays refused."""
    await _store(db, _row(), _batch_admits_foreign_row(column))
    result = await batch_check(
        db,
        groups,
        REQUEST["resource_type"],
        [RESOURCE, BATCH_FOREIGN_RESOURCE],
        REQUEST["permission"],
    )
    assert result == {str(RESOURCE): True, str(BATCH_FOREIGN_RESOURCE): False}


@pytest.mark.asyncio
async def test_batch_check_query_reads_only_the_asked_for_resources(db, groups):
    """The answer is keyed by the asked-for ids alone, so a row for another resource
    cannot change it; what is pinned is that the batch check reads the grants of the
    asked-for ids only. Every statement it sends through the session is recorded and
    run again here, and the resource ids of the rows they read (the grant's
    `resource_id` when a row holds a whole grant, else the row's first column) are
    exactly the asked-for ids. This holds whatever the statements' shape: one query
    for all ids, one per id, or one per chunk."""
    await _store(
        db,
        _row(),
        _row(resource_id=SECOND_ASKED_RESOURCE),
        _foreign_row("resource_id"),
    )
    asked = [RESOURCE, SECOND_ASKED_RESOURCE]
    sent = []

    def record(state):
        sent.append((state.statement, state.parameters))

    event.listen(db.sync_session, "do_orm_execute", record)
    try:
        result = await batch_check(
            db, groups, REQUEST["resource_type"], asked, REQUEST["permission"]
        )
    finally:
        event.remove(db.sync_session, "do_orm_execute", record)
    assert result == {str(RESOURCE): True, str(SECOND_ASKED_RESOURCE): True}
    assert sent
    read = set()
    for statement, parameters in sent:
        for value in (await db.execute(statement, parameters)).scalars().all():
            read.add(getattr(value, "resource_id", value))
    assert read == set(asked)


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
async def client(monkeypatch, groups):
    """The real app with the caller's groups resolved to `groups` on both group routes."""

    async def resolve_groups(*_args, **_kwargs):
        return list(groups)

    monkeypatch.setattr("app.routers.grants.fetch_user_groups", resolve_groups)
    monkeypatch.setattr("app.routers.internal.fetch_user_groups_internal", resolve_groups)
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
    await _store(db, _row(), _list_resources_foreign_row(column))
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


# The same through `GET /resources`, for the two permissions it takes; it refuses
# `edit` with 422 (issue #1852).
MANAGE_GRANT_LISTED_BY_ROUTE = [("view", [RESOURCE]), ("manage", [RESOURCE])]


@pytest.mark.asyncio
@pytest.mark.parametrize(("permission", "listed"), MANAGE_GRANT_LISTED_BY_ROUTE)
async def test_resources_route_counts_a_manage_grant_for_view_and_manage_only(
    db, client, permission, listed
):
    await _store(db, _row())
    resp = await client.get(
        "/resources",
        params={
            "user_id": str(USER_ID),
            "resource_type": REQUEST["resource_type"],
            "permission": permission,
        },
    )
    assert resp.status_code == 200
    assert resp.json() == [{"resource_type": "device", "resource_id": str(r)} for r in listed]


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
