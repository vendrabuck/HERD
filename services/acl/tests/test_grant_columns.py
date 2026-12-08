"""The grants table refuses a grant without a group, a resource type, a resource id, or
a permission, and takes one without `granted_by` (IAM-ACL-1).

The request schemas already refuse such a body with a 422, so no route can send one;
the table is the last line. Each case writes through `create_grant`, the one function
that stores a grant, a row that lacks exactly ONE column, next to a complete grant
stored first: the refused write raises `IntegrityError` naming that column, and the
complete grant is still the only row afterwards.
"""

import uuid

import pytest
from app.database import Base
from app.models.grant import ResourceGrant
from app.services.grant_service import create_grant
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

engine = create_async_engine("sqlite+aiosqlite:///:memory:")
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)

REQUIRED = ("group_id", "resource_type", "resource_id", "permission")


@pytest.fixture
async def db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with SessionLocal() as session:
        yield session
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


def _complete() -> dict:
    return {
        "group_id": uuid.uuid4(),
        "resource_type": "topology",
        "resource_id": uuid.uuid4(),
        "permission": "view",
        "granted_by": uuid.uuid4(),
    }


async def _ids(db) -> list[uuid.UUID]:
    return list((await db.execute(select(ResourceGrant.id))).scalars().all())


@pytest.mark.parametrize("column", REQUIRED)
async def test_a_grant_without_one_required_column_is_refused(db, column):
    kept_id = (await create_grant(db, **_complete())).id
    lacking = {**_complete(), column: None}
    with pytest.raises(IntegrityError) as refused:
        await create_grant(db, **lacking)
    assert f"NOT NULL constraint failed: resource_grants.{column}" in str(refused.value)
    assert await _ids(db) == [kept_id]


async def test_a_grant_without_granted_by_is_stored_with_its_time(db):
    """`granted_by` may be empty; `granted_at` is filled in by the database."""
    grant = await create_grant(db, **{**_complete(), "granted_by": None})
    stored = (
        await db.execute(
            select(ResourceGrant.granted_by, ResourceGrant.granted_at).where(
                ResourceGrant.id == grant.id
            )
        )
    ).one()
    assert stored.granted_by is None
    assert stored.granted_at is not None
    assert (await db.execute(select(func.count()).select_from(ResourceGrant))).scalar() == 1
