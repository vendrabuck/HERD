"""Postgres-live proof that racing driver writes keep every driver row on its own
archive (issue #1811, INV-DRV-12, INV-DRV-13, INV-DRV-20).

SQLite (the unit suites' engine) enforces no foreign key and shares one connection
between sessions, so neither the foreign-key refusal nor two transactions that really
overlap happen there. Through the real routes, with each request's session on its own
Postgres connection and the real local storage backend in a temporary directory, each
race is sequenced at a fixed point (a gate in front of a request's archive upload, or
in front of its row DELETE statement) and the test checks that:

- a template committed by another connection after a delete's reference count makes
  the foreign key refuse the row delete: the delete answers the count check's 409
  `Cannot delete driver: templates still reference it`, the row and its archive stay
  and the driver still downloads, and the delete retried once the template is gone
  answers 204 and removes both;
- two overlapping replaces never mix in one row: the one that read the row first and
  commits second answers 409 and stores nothing, and the row keeps the other's
  archive with that archive's hash, size, file name, and capability flags;
- a replace that read the row before a delete committed answers 404 and stores
  nothing;
- a delete that read the row before a replace committed removes the archive the row
  named when it was deleted, the replacement's, so no archive is left behind.

Env contract identical to the other live suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED). Used-ledger scoping (docs/specs/TESTING.md, issue #819): every
row this suite writes carries a random tag in its name; a foreign driver and a
template that references it are seeded; every driver and template it does not own is
snapshotted before and after each test and must be unchanged; its own and its seeded
rows are deleted in a finally.
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import io
import json
import uuid
import zipfile
from contextlib import contextmanager
from unittest.mock import patch

import httpx
import pytest
from app import storage
from app.database import get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.driver_package import DriverPackage
from app.models.template import DeviceTemplate
from app.services import driver_service
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.sql.dml import Delete

_PG = pg_live_target()
PG_DSN = _PG.dsn

# The unit-suite conftest sets DB_SCHEMA="", so the mapped tables carry no schema;
# the live database keeps them under "inventory".
_CONNECT_ARGS = {"server_settings": {"search_path": "inventory"}}
ADMIN = {"sub": "00000000-0000-0000-0000-00000000a003", "role": "admin", "username": "pg"}

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")

IN_USE = {"detail": "Cannot delete driver: templates still reference it"}
CHANGED = {
    "detail": (
        "Driver file was replaced by another request during this upload; "
        "this file was not applied, upload it again"
    )
}
NOT_FOUND = {"detail": "Driver package not found"}

_REAL_EXECUTE = AsyncSession.execute

# Which request a step belongs to, for the gates. A context variable set in the task
# that sends the request reaches every task the app starts for it.
_ROLE: contextvars.ContextVar[str] = contextvars.ContextVar("role", default="")


def _driver_zip(meta: dict, body: str = "") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("driver.py", f"class Driver:\n    pass\n{body}")
        zf.writestr("driver_metadata.json", json.dumps(meta))
    return buf.getvalue()


PLAIN = _driver_zip({})
FLAGGED = _driver_zip({"supports_dry_run": True, "supports_vrf": True}, body="# flagged\n")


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


async def _upload(client, tag: str, filename: str, data: bytes) -> uuid.UUID:
    created = await client.post(
        "/drivers",
        data={"name": f"pg-live-drv-{tag}", "connection_type": "Management"},
        files={"file": (filename, io.BytesIO(data), "application/zip")},
    )
    assert created.status_code == 201, created.text
    return uuid.UUID(created.json()["id"])


async def _replace(client, driver_id: uuid.UUID, filename: str, data: bytes):
    return await client.put(
        f"/drivers/{driver_id}/file",
        files={"file": (filename, io.BytesIO(data), "application/zip")},
    )


async def _row(session_factory, driver_id: uuid.UUID) -> DriverPackage | None:
    async with session_factory() as s:
        return await s.get(DriverPackage, driver_id)


async def _assert_row_on_its_archive(session_factory, root, driver_id, data) -> DriverPackage:
    """The committed row names a stored archive holding `data`, and records that
    archive's SHA256, size, file name, and both declared capability flags."""
    row = await _row(session_factory, driver_id)
    assert row is not None
    stored = (root / row.storage_key).read_bytes()
    assert stored == data
    assert row.sha256 == hashlib.sha256(stored).hexdigest()
    assert row.size_bytes == len(stored)
    assert row.storage_key.rsplit("/", 1)[1] == row.filename
    meta = driver_service._parse_driver_metadata(row.filename, stored)
    assert row.supports_dry_run is bool(meta.get("supports_dry_run", False))
    assert row.supports_vrf is bool(meta.get("supports_vrf", False))
    return row


@contextmanager
def _upload_gate(role: str, gate: asyncio.Event, reached: asyncio.Event):
    """The request sent under `role` waits, after it has read the row and before it
    stores its archive, until `gate` is set."""
    real = driver_service.run_on_storage_thread

    async def gated(fn, *args):
        if fn is driver_service.upload_object and _ROLE.get() == role:
            reached.set()
            await gate.wait()
        return await real(fn, *args)

    with patch.object(driver_service, "run_on_storage_thread", gated):
        yield


@contextmanager
def _before_row_delete(role: str, step):
    """The request sent under `role` awaits `step()` once, after it has read the row
    and counted the templates and before its row DELETE statement."""
    done: list[bool] = []

    async def execute(self, statement, *args, **kwargs):
        if isinstance(statement, Delete) and _ROLE.get() == role and not done:
            done.append(True)
            await step()
        return await _REAL_EXECUTE(self, statement, *args, **kwargs)

    with patch.object(AsyncSession, "execute", execute):
        yield done


async def _as(role: str, request):
    _ROLE.set(role)
    return await request


async def test_a_template_committed_after_the_count_makes_the_delete_answer_409_and_keep_both(
    client, session_factory, local_root, ledger, tag
):
    driver_id = await _upload(client, tag, "race.zip", PLAIN)
    template_name = f"pg-live-tpl-{tag}"

    async def commit_a_template():
        async with session_factory() as other:
            other.add(DeviceTemplate(name=template_name, driver_id=driver_id, sections=[]))
            await other.commit()

    with _before_row_delete("D", commit_a_template) as done:
        refused = await _as("D", client.delete(f"/drivers/{driver_id}"))

    assert done == [True]
    assert refused.status_code == 409
    assert refused.json() == IN_USE
    row = await _assert_row_on_its_archive(session_factory, local_root, driver_id, PLAIN)
    assert _files_under(local_root) == [row.storage_key]
    download = await client.get(f"/drivers/{driver_id}/download")
    assert download.status_code == 200
    assert download.content == PLAIN

    async with session_factory() as s:
        await s.execute(delete(DeviceTemplate).where(DeviceTemplate.name == template_name))
        await s.commit()

    retried = await client.delete(f"/drivers/{driver_id}")

    assert retried.status_code == 204
    assert await _row(session_factory, driver_id) is None
    assert _files_under(local_root) == []


async def test_overlapping_replaces_never_mix_two_uploads_in_one_row(
    client, session_factory, local_root, ledger, tag
):
    """R2 reads the row, R1 replaces it whole, then R2 goes on with the original's own
    name and bytes. An UPDATE of only the columns that differ from what R2 read would
    leave R2's key with R1's hash, size, name, and flags."""
    driver_id = await _upload(client, tag, "a.zip", PLAIN)
    gate, reached = asyncio.Event(), asyncio.Event()

    with _upload_gate("R2", gate, reached):
        second = asyncio.create_task(_as("R2", _replace(client, driver_id, "a.zip", PLAIN)))
        await reached.wait()
        first = await _replace(client, driver_id, "b.zip", FLAGGED)
        gate.set()
        second = await second

    # The row first: it holds one upload whole, R1's, whatever either request answered.
    row = await _assert_row_on_its_archive(session_factory, local_root, driver_id, FLAGGED)
    assert (row.filename, row.supports_vrf, row.supports_dry_run) == ("b.zip", True, True)
    assert first.status_code == 200, first.text
    assert second.status_code == 409
    assert second.json() == CHANGED
    assert _files_under(local_root) == [row.storage_key]


async def test_a_replace_that_read_the_row_before_a_delete_answers_404_and_stores_nothing(
    client, session_factory, local_root, ledger, tag
):
    driver_id = await _upload(client, tag, "a.zip", PLAIN)
    gate, reached = asyncio.Event(), asyncio.Event()

    with _upload_gate("R2", gate, reached):
        replace = asyncio.create_task(_as("R2", _replace(client, driver_id, "a.zip", FLAGGED)))
        await reached.wait()
        deleted = await client.delete(f"/drivers/{driver_id}")
        gate.set()
        replace = await replace

    assert deleted.status_code == 204
    assert replace.status_code == 404
    assert replace.json() == NOT_FOUND
    assert await _row(session_factory, driver_id) is None
    assert _files_under(local_root) == []


async def test_a_delete_that_read_the_row_before_a_replace_removes_the_replacement(
    client, session_factory, local_root, ledger, tag
):
    driver_id = await _upload(client, tag, "a.zip", PLAIN)
    replaced: list[httpx.Response] = []

    async def replace_whole():
        replaced.append(await _replace(client, driver_id, "b.zip", FLAGGED))

    with _before_row_delete("D", replace_whole) as done:
        deleted = await _as("D", client.delete(f"/drivers/{driver_id}"))

    assert done == [True]
    assert replaced[0].status_code == 200, replaced[0].text
    assert deleted.status_code == 204
    assert await _row(session_factory, driver_id) is None
    assert _files_under(local_root) == []
