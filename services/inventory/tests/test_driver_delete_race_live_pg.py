"""Postgres-live proof that a driver delete refused by the template foreign key keeps the
driver's row and its archive (issue #1811, INV-DRV-13).

`device_templates.driver_id` is a plain foreign key to `driver_packages.id`, which
SQLite (the unit suites' engine) does not enforce. A template committed by another
connection after the delete's reference count and before its commit makes
PostgreSQL refuse the row delete at the commit. Through the real routes, with the
request session on Postgres and the real local storage backend in a temporary
directory, the template is committed at exactly that point (the delete's
`AsyncSession.delete` call, which comes after the count) and the test checks that:

- the delete answers the count check's 409 `Cannot delete driver: templates still
  reference it`, not a 500;
- the row is still committed, its archive is still stored with the bytes the row's
  SHA256 describes, and the driver still downloads;
- once the template is gone, the same delete answers 204 and removes the row and then
  the archive.

Env contract identical to the other live suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED). Used-ledger scoping (docs/specs/TESTING.md, issue #819): every
row this suite writes carries a random tag in its name; a foreign driver and a
template that references it are seeded; every driver and template it does not own is
snapshotted before and after and must be unchanged; its own and its seeded rows are
deleted in a finally.
"""

from __future__ import annotations

import hashlib
import io
import uuid
from unittest.mock import patch

import httpx
import pytest
from app import storage
from app.database import get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.driver_package import DriverPackage
from app.models.template import DeviceTemplate
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

# The unit-suite conftest sets DB_SCHEMA="", so the mapped tables carry no schema;
# the live database keeps them under "inventory".
_CONNECT_ARGS = {"server_settings": {"search_path": "inventory"}}
ADMIN = {"sub": "00000000-0000-0000-0000-00000000a003", "role": "admin", "username": "pg"}

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")

ARCHIVE = b"PK\x03\x04 a driver archive for the delete race"
IN_USE = {"detail": "Cannot delete driver: templates still reference it"}

_REAL_DELETE = AsyncSession.delete


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def session_factory():
    engine = create_async_engine(PG_DSN, connect_args=_CONNECT_ARGS)
    await assert_connected_schema(engine, "inventory")
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def tag() -> str:
    return uuid.uuid4().hex[:10]


@pytest.fixture
def local_root(tmp_path):
    storage._backend = "local"
    storage._local_path = tmp_path
    yield tmp_path
    storage._backend = "none"
    storage._client = None
    storage._local_path = None


@pytest.fixture
async def client(session_factory, local_root):
    async def pg_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = pg_db
    app.dependency_overrides[get_current_user_payload] = lambda: ADMIN
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


async def _foreign_snapshot(session_factory, tag: str) -> dict:
    async with session_factory() as s:
        drivers = await s.execute(
            select(
                DriverPackage.id,
                DriverPackage.name,
                DriverPackage.storage_key,
                DriverPackage.sha256,
                DriverPackage.updated_at,
            ).where(~DriverPackage.name.contains(tag))
        )
        templates = await s.execute(
            select(DeviceTemplate.id, DeviceTemplate.name, DeviceTemplate.driver_id).where(
                ~DeviceTemplate.name.contains(tag)
            )
        )
        return {
            "drivers": {r[0]: tuple(r[1:]) for r in drivers},
            "templates": {r[0]: tuple(r[1:]) for r in templates},
        }


async def _delete_named(session_factory, name_part: str) -> None:
    async with session_factory() as s:
        await s.execute(delete(DeviceTemplate).where(DeviceTemplate.name.contains(name_part)))
        await s.execute(delete(DriverPackage).where(DriverPackage.name.contains(name_part)))
        await s.commit()


@pytest.fixture
async def ledger(session_factory, tag):
    """A foreign driver and a template that uses it; every row not of this test is
    snapshotted, and this test's own rows and the seeded ones are deleted."""
    foreign_tag = uuid.uuid4().hex[:10]
    async with session_factory() as s:
        foreign = DriverPackage(
            name=f"pg-live-foreign-drv-{foreign_tag}",
            connection_type="Management",
            filename="f.zip",
            storage_key=f"pg-live-foreign-{foreign_tag}/f.zip",
            size_bytes=1,
            sha256="0" * 64,
            uploaded_by="pg",
        )
        s.add(foreign)
        await s.flush()
        s.add(
            DeviceTemplate(
                name=f"pg-live-foreign-tpl-{foreign_tag}", driver_id=foreign.id, sections=[]
            )
        )
        await s.commit()
    try:
        before = await _foreign_snapshot(session_factory, tag)
        assert before["drivers"] and before["templates"]
        try:
            yield
        finally:
            await _delete_named(session_factory, tag)
            assert await _foreign_snapshot(session_factory, tag) == before
    finally:
        await _delete_named(session_factory, foreign_tag)


def _files_under(root) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


async def test_a_template_committed_after_the_count_makes_the_delete_answer_409_and_keep_both(
    client, session_factory, local_root, ledger, tag
):
    created = await client.post(
        "/drivers",
        data={"name": f"pg-live-drv-{tag}", "connection_type": "Management"},
        files={"file": ("race.zip", io.BytesIO(ARCHIVE), "application/zip")},
    )
    assert created.status_code == 201, created.text
    driver_id = uuid.UUID(created.json()["id"])
    template_name = f"pg-live-tpl-{tag}"
    committed: list[str] = []

    async def delete_after_a_template_commits(self, instance):
        # Runs after delete_driver's reference count and before its commit.
        if isinstance(instance, DriverPackage) and instance.id == driver_id and not committed:
            async with session_factory() as other:
                other.add(DeviceTemplate(name=template_name, driver_id=driver_id, sections=[]))
                await other.commit()
            committed.append(template_name)
        await _REAL_DELETE(self, instance)

    with patch.object(AsyncSession, "delete", delete_after_a_template_commits):
        refused = await client.delete(f"/drivers/{driver_id}")

    assert committed == [template_name]
    assert refused.status_code == 409
    assert refused.json() == IN_USE
    async with session_factory() as s:
        row = await s.get(DriverPackage, driver_id)
    assert row is not None
    assert _files_under(local_root) == [row.storage_key]
    stored = (local_root / row.storage_key).read_bytes()
    assert stored == ARCHIVE
    assert row.sha256 == hashlib.sha256(stored).hexdigest()
    download = await client.get(f"/drivers/{driver_id}/download")
    assert download.status_code == 200
    assert download.content == ARCHIVE

    async with session_factory() as s:
        await s.execute(delete(DeviceTemplate).where(DeviceTemplate.name == template_name))
        await s.commit()

    retried = await client.delete(f"/drivers/{driver_id}")

    assert retried.status_code == 204
    async with session_factory() as s:
        assert await s.get(DriverPackage, driver_id) is None
    assert _files_under(local_root) == []
