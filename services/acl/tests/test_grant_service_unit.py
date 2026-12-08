"""Direct unit tests for app.services.grant_service.

These bypass the FastAPI router so they exercise the service-layer logic
(filter combinations, manage-implies-view semantics, multi-group fan-out,
pagination ordering) without going through dependency overrides.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from app.database import Base
from app.models.grant import ResourceGrant
from app.services.grant_service import (
    batch_check,
    check_permission,
    create_grant,
    delete_grant,
    get_accessible_resources,
    get_grant,
    list_grants,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

TEST_DATABASE_URL = "sqlite+aiosqlite:///:memory:"

engine = create_async_engine(TEST_DATABASE_URL, echo=False)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture
async def db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with SessionLocal() as session:
        yield session
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


# --- create_grant ---


@pytest.mark.asyncio
async def test_create_grant_persists_granted_by(db):
    group_id = uuid.uuid4()
    device_id = uuid.uuid4()
    admin_id = uuid.uuid4()
    grant = await create_grant(
        db,
        group_id=group_id,
        resource_type="device",
        resource_id=device_id,
        permission="view",
        granted_by=admin_id,
    )
    assert grant.granted_by == admin_id
    assert grant.id is not None
    assert grant.granted_at is not None


@pytest.mark.asyncio
async def test_create_grant_allows_null_granted_by(db):
    """System-issued grants (e.g., automatic owner grants) may have no actor."""
    grant = await create_grant(
        db,
        group_id=uuid.uuid4(),
        resource_type="topology",
        resource_id=uuid.uuid4(),
        permission="manage",
        granted_by=None,
    )
    assert grant.granted_by is None


@pytest.mark.asyncio
async def test_create_grant_duplicate_raises_integrity_error(db):
    group_id = uuid.uuid4()
    resource_id = uuid.uuid4()
    await create_grant(
        db,
        group_id=group_id,
        resource_type="device",
        resource_id=resource_id,
        permission="view",
        granted_by=None,
    )
    with pytest.raises(IntegrityError):
        await create_grant(
            db,
            group_id=group_id,
            resource_type="device",
            resource_id=resource_id,
            permission="view",
            granted_by=None,
        )


@pytest.mark.asyncio
async def test_create_grant_leaves_the_session_usable_after_a_duplicate(db):
    """A refused duplicate rolls the session back, so the same session goes on to
    read and to store another grant (issue #1849). Without the rollback the session
    stays in its failed transaction and the next statement raises."""
    group_id = uuid.uuid4()
    resource_id = uuid.uuid4()
    first = await create_grant(
        db,
        group_id=group_id,
        resource_type="device",
        resource_id=resource_id,
        permission="view",
        granted_by=None,
    )
    with pytest.raises(IntegrityError):
        await create_grant(
            db,
            group_id=group_id,
            resource_type="device",
            resource_id=resource_id,
            permission="view",
            granted_by=None,
        )
    items, total = await list_grants(db)
    assert ([g.id for g in items], total) == ([first.id], 1)
    second = await create_grant(
        db,
        group_id=group_id,
        resource_type="device",
        resource_id=resource_id,
        permission="manage",
        granted_by=None,
    )
    items, total = await list_grants(db)
    assert ({g.id for g in items}, total) == ({first.id, second.id}, 2)


@pytest.mark.asyncio
async def test_create_grant_returns_the_stored_row_loaded_on_a_session_that_expires_on_commit():
    """create_grant reloads the grant after its commit, so the returned grant is read
    without further I/O whatever the session's `expire_on_commit` (issue #1849).

    The service's own sessions (`herd_common.database.make_database`) set
    `expire_on_commit=False`, and there SQLAlchemy already fetches the server-set
    `granted_at` through the INSERT's RETURNING; on a session that expires every
    attribute at commit, only the reload keeps the returned grant readable outside an
    awaited query (reading an expired attribute raises `MissingGreenlet`)."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        expiring = async_sessionmaker(engine, expire_on_commit=True)
        group_id = uuid.uuid4()
        resource_id = uuid.uuid4()
        async with expiring() as session:
            grant = await create_grant(
                session,
                group_id=group_id,
                resource_type="device",
                resource_id=resource_id,
                permission="view",
                granted_by=None,
            )
            assert grant.group_id == group_id
            assert grant.resource_id == resource_id
            assert grant.permission == "view"
            assert grant.granted_at is not None
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)


# --- list_grants ordering and pagination ---


@pytest.mark.asyncio
async def test_list_grants_defaults_to_skip_0_and_limit_50(db, monkeypatch):
    """Called with no `skip` or `limit`, list_grants hands the pager 0 and 50 and
    answers the 50 oldest of 51 grants (issue #1849). The pager is the real one,
    wrapped to record what it was handed: SQLite reads a negative OFFSET as 0, so the
    page alone cannot tell a default of -1 from 0 here (PostgreSQL refuses it)."""
    from app.services import grant_service

    base = datetime(2026, 3, 1, tzinfo=timezone.utc)
    for n in range(51):
        db.add(
            ResourceGrant(
                id=uuid.UUID(int=n + 1),
                group_id=uuid.uuid4(),
                resource_type="device",
                resource_id=uuid.uuid4(),
                permission="view",
                granted_at=base + timedelta(minutes=n),
            )
        )
    await db.commit()

    handed = []
    real_paginate = grant_service.paginate

    async def recording_paginate(session, stmt, *, skip, limit):
        handed.append((skip, limit))
        return await real_paginate(session, stmt, skip=skip, limit=limit)

    monkeypatch.setattr(grant_service, "paginate", recording_paginate)
    items, total = await list_grants(db)
    assert handed == [(0, 50)]
    assert total == 51
    assert [g.id for g in items] == [uuid.UUID(int=n + 1) for n in range(50)]


@pytest.mark.asyncio
async def test_list_grants_orders_by_granted_at_ascending(db):
    """list_grants sorts oldest-first. The router exposes this verbatim, so the
    ordering is part of the API contract.

    The ids and timestamps are fixed so the expected order, ids [2, 3, 1], matches
    neither the id order (1, 2, 3), nor the insertion order (3, 1, 2), nor either
    reverse: a query ordered by the id alone, by `granted_at` descending, or not at
    all fails on every run, not on the runs a random uuid happens to sort
    differently (issue #1589).
    """
    base = datetime(2026, 3, 1, tzinfo=timezone.utc)
    # (id number, hours after base): inserted in this order.
    for n, hours in ((3, 1), (1, 2), (2, 0)):
        db.add(
            ResourceGrant(
                id=uuid.UUID(int=n),
                group_id=uuid.uuid4(),
                resource_type="device",
                resource_id=uuid.uuid4(),
                permission="view",
                granted_at=base + timedelta(hours=hours),
            )
        )
    await db.commit()
    items, total = await list_grants(db, skip=0, limit=50)
    assert total == 3
    assert [item.id for item in items] == [uuid.UUID(int=n) for n in (2, 3, 1)]


@pytest.mark.asyncio
async def test_list_grants_pagination_preserves_total(db):
    for _ in range(5):
        await create_grant(
            db,
            group_id=uuid.uuid4(),
            resource_type="device",
            resource_id=uuid.uuid4(),
            permission="view",
            granted_by=None,
        )
    items, total = await list_grants(db, skip=2, limit=2)
    assert total == 5
    assert len(items) == 2


# --- check_permission edge cases ---


@pytest.mark.asyncio
async def test_check_permission_returns_grants_list_on_allow(db):
    """The router echoes the matching grants back to the caller; verify the
    service returns the full list rather than just a boolean."""
    group_id = uuid.uuid4()
    resource_id = uuid.uuid4()
    grant = await create_grant(
        db,
        group_id=group_id,
        resource_type="device",
        resource_id=resource_id,
        permission="view",
        granted_by=None,
    )
    allowed, grants = await check_permission(db, [group_id], "device", resource_id, "view")
    assert allowed is True
    assert len(grants) == 1
    assert grants[0].id == grant.id


@pytest.mark.asyncio
async def test_check_permission_manage_request_does_not_match_view_grant(db):
    """manage-implies-view is asymmetric. A user with only 'view' must not be
    promoted to 'manage'."""
    group_id = uuid.uuid4()
    resource_id = uuid.uuid4()
    await create_grant(
        db,
        group_id=group_id,
        resource_type="device",
        resource_id=resource_id,
        permission="view",
        granted_by=None,
    )
    allowed, grants = await check_permission(db, [group_id], "device", resource_id, "manage")
    assert allowed is False
    assert grants == []


@pytest.mark.asyncio
async def test_check_permission_aggregates_across_groups(db):
    """One grant under any of the user's groups should suffice."""
    group_a = uuid.uuid4()
    group_b = uuid.uuid4()
    resource_id = uuid.uuid4()
    await create_grant(
        db,
        group_id=group_b,
        resource_type="device",
        resource_id=resource_id,
        permission="view",
        granted_by=None,
    )
    allowed, _ = await check_permission(db, [group_a, group_b], "device", resource_id, "view")
    assert allowed is True


@pytest.mark.asyncio
async def test_check_permission_returns_multiple_grants_when_overlapping(db):
    """If both view and manage grants exist for the same resource under
    different groups the user belongs to, both rows surface."""
    group_a = uuid.uuid4()
    group_b = uuid.uuid4()
    resource_id = uuid.uuid4()
    await create_grant(
        db,
        group_id=group_a,
        resource_type="device",
        resource_id=resource_id,
        permission="view",
        granted_by=None,
    )
    await create_grant(
        db,
        group_id=group_b,
        resource_type="device",
        resource_id=resource_id,
        permission="manage",
        granted_by=None,
    )
    allowed, grants = await check_permission(db, [group_a, group_b], "device", resource_id, "view")
    assert allowed is True
    assert len(grants) == 2


# --- get_accessible_resources ---


@pytest.mark.asyncio
async def test_get_accessible_resources_deduplicates(db):
    """If a resource is granted to two of the user's groups, it should appear
    once, not twice."""
    group_a = uuid.uuid4()
    group_b = uuid.uuid4()
    resource_id = uuid.uuid4()
    await create_grant(
        db,
        group_id=group_a,
        resource_type="device",
        resource_id=resource_id,
        permission="view",
        granted_by=None,
    )
    await create_grant(
        db,
        group_id=group_b,
        resource_type="device",
        resource_id=resource_id,
        permission="view",
        granted_by=None,
    )
    resources = await get_accessible_resources(db, [group_a, group_b], "device", "view")
    assert len(resources) == 1
    assert resources[0] == resource_id


@pytest.mark.asyncio
async def test_get_accessible_resources_empty_groups_short_circuits(db):
    """No groups means no access, even if grants exist."""
    await create_grant(
        db,
        group_id=uuid.uuid4(),
        resource_type="device",
        resource_id=uuid.uuid4(),
        permission="view",
        granted_by=None,
    )
    resources = await get_accessible_resources(db, [], "device", "view")
    assert resources == []


@pytest.mark.asyncio
async def test_get_accessible_resources_filters_by_resource_type(db):
    group_id = uuid.uuid4()
    device_id = uuid.uuid4()
    topology_id = uuid.uuid4()
    await create_grant(
        db,
        group_id=group_id,
        resource_type="device",
        resource_id=device_id,
        permission="view",
        granted_by=None,
    )
    await create_grant(
        db,
        group_id=group_id,
        resource_type="topology",
        resource_id=topology_id,
        permission="view",
        granted_by=None,
    )
    resources = await get_accessible_resources(db, [group_id], "topology", "view")
    assert resources == [topology_id]


# --- batch_check ---


@pytest.mark.asyncio
async def test_batch_check_empty_resource_ids_returns_empty_dict(db):
    result = await batch_check(db, [uuid.uuid4()], "device", [], "view")
    assert result == {}


@pytest.mark.asyncio
async def test_batch_check_no_groups_returns_all_false_keyed_by_str(db):
    """Even with empty group list, every input resource id must appear in the
    output dict with value False so the caller can iterate without KeyError."""
    rid_a = uuid.uuid4()
    rid_b = uuid.uuid4()
    result = await batch_check(db, [], "device", [rid_a, rid_b], "view")
    assert result == {str(rid_a): False, str(rid_b): False}


@pytest.mark.asyncio
async def test_batch_check_preserves_input_ordering(db):
    """The router relies on stable iteration; the dict must contain every
    requested id."""
    group_id = uuid.uuid4()
    rid_a = uuid.uuid4()
    rid_b = uuid.uuid4()
    rid_c = uuid.uuid4()
    await create_grant(
        db,
        group_id=group_id,
        resource_type="device",
        resource_id=rid_b,
        permission="view",
        granted_by=None,
    )
    result = await batch_check(db, [group_id], "device", [rid_a, rid_b, rid_c], "view")
    assert set(result.keys()) == {str(rid_a), str(rid_b), str(rid_c)}
    assert result[str(rid_a)] is False
    assert result[str(rid_b)] is True
    assert result[str(rid_c)] is False


# --- get_grant / delete_grant ---


@pytest.mark.asyncio
async def test_get_grant_nonexistent_returns_none(db):
    result = await get_grant(db, uuid.uuid4())
    assert result is None


@pytest.mark.asyncio
async def test_delete_grant_removes_row(db):
    grant = await create_grant(
        db,
        group_id=uuid.uuid4(),
        resource_type="device",
        resource_id=uuid.uuid4(),
        permission="view",
        granted_by=None,
    )
    await delete_grant(db, grant)
    assert await get_grant(db, grant.id) is None


@pytest.mark.asyncio
async def test_delete_one_grant_does_not_affect_siblings(db):
    """A common router-layer concern: deleting one grant must not touch other
    grants for the same group or the same resource."""
    group_id = uuid.uuid4()
    rid_a = uuid.uuid4()
    rid_b = uuid.uuid4()
    g_a = await create_grant(
        db,
        group_id=group_id,
        resource_type="device",
        resource_id=rid_a,
        permission="view",
        granted_by=None,
    )
    g_b = await create_grant(
        db,
        group_id=group_id,
        resource_type="device",
        resource_id=rid_b,
        permission="view",
        granted_by=None,
    )
    await delete_grant(db, g_a)
    surviving = await get_grant(db, g_b.id)
    assert surviving is not None
    assert isinstance(surviving, ResourceGrant)
    assert surviving.resource_id == rid_b
