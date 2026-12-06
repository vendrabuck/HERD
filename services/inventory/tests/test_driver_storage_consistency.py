"""Driver rows and stored archives stay consistent across a replace, a delete, or a failure.

The invariant (issue #1811): a committed ``driver_packages`` row always names an
archive that is stored and holds the bytes its ``sha256`` describes. A failure at any
step may leave an orphan archive (logged), never a row without its archive or a row
describing other bytes. Every path that writes or removes an archive is run here
through the ASGI app on the real ``app.storage`` local backend (a temporary
directory), so the assertions read the files themselves:

- upload (``create_driver``): a storage failure commits no row (INV-DRV-20);
- file replace (``replace_driver_file``), under the same file name and a new one: a
  storage failure, a refused commit, and a commit of unknown outcome each leave the
  row on the old archive, still stored; the old archive is still stored when the
  commit runs and is removed only after it; a removal that fails after the commit is
  logged (INV-DRV-12, INV-DRV-20);
- delete (``delete_driver``): the archive is still stored when the row's delete
  commits and is removed only after it; a refused commit answers the count check's
  409 and a failed one a 500, both leaving the row and its archive; a removal that
  fails after the commit is logged (INV-DRV-13).

Every driver here is uploaded first, so its row starts on an upload's
``<driver id>/<file name>`` key, the shape rows stored before #1811 have; a replace
moves it to a replacement key, and a second replace and a delete start from that one.

A commit failure is made by replacing ``AsyncSession.commit`` for one request; the
real refusal of a delete by the template foreign key on PostgreSQL is in
``test_driver_delete_race_live_pg.py``.
"""

import hashlib
import io
import logging
import uuid
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from app import storage
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.driver_package import DriverPackage
from app.services import driver_service
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.exc import DataError, IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

V1 = b"PK\x03\x04 first archive"
V2 = b"PK\x03\x04 second archive, different bytes"
V3 = b"PK\x03\x04 third archive, other bytes again"

# Text a database or a storage error carries; it must reach no response and no log.
ERROR_TEXT = "sentinel-error-text-1811"

IN_USE = {"detail": "Cannot delete driver: templates still reference it"}

_REAL_COMMIT = AsyncSession.commit


async def _override_get_db():
    async with TestSessionLocal() as session:
        yield session


def _override_admin():
    return {"sub": "00000000-0000-0000-0000-000000000001", "username": "admin", "role": "admin"}


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
def local_root(tmp_path):
    storage._backend = "local"
    storage._local_path = tmp_path
    yield tmp_path
    storage._backend = "none"
    storage._client = None
    storage._local_path = None


@pytest.fixture
async def client(local_root):
    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user_payload] = _override_admin
    # A storage failure surfaces as the 500 a real client sees, not as a raise.
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


def _files_under(root) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


async def _row_count() -> int:
    async with TestSessionLocal() as db:
        return (await db.execute(select(func.count()).select_from(DriverPackage))).scalar()


async def _row(driver_id: str) -> DriverPackage | None:
    async with TestSessionLocal() as db:
        return await db.get(DriverPackage, uuid.UUID(driver_id))


async def _assert_row_on_its_archive(root, driver_id: str, data: bytes) -> DriverPackage:
    """The row is committed, names a stored archive, and that archive holds `data`,
    whose SHA256 and size the row records."""
    row = await _row(driver_id)
    assert row is not None
    stored = (root / row.storage_key).read_bytes()
    assert stored == data
    assert row.sha256 == hashlib.sha256(stored).hexdigest()
    assert row.size_bytes == len(stored)
    return row


async def _create(client, filename: str, data: bytes):
    return await client.post(
        "/drivers",
        data={"name": "Consistency", "connection_type": "Management"},
        files={"file": (filename, io.BytesIO(data), "application/zip")},
    )


async def _replace(client, driver_id: str, filename: str, data: bytes):
    return await client.put(
        f"/drivers/{driver_id}/file",
        files={"file": (filename, io.BytesIO(data), "application/zip")},
    )


def _failing_upload(key, data, content_type=""):
    raise OSError(28, "No space left on device")


def _failing_delete(key):
    raise OSError(5, ERROR_TEXT)


@contextmanager
def _commit_raising(exc: Exception):
    """Every commit raises `exc` and commits nothing."""

    async def commit(self):
        raise exc

    with patch.object(AsyncSession, "commit", commit):
        yield


@contextmanager
def _commit_observed(observe):
    """Every commit calls `observe()` first, then commits."""

    async def commit(self):
        observe()
        await _REAL_COMMIT(self)

    with patch.object(AsyncSession, "commit", commit):
        yield


# The refusals a database answers to a statement: nothing was committed.
REFUSALS = [
    pytest.param(IntegrityError("UPDATE", {}, Exception(ERROR_TEXT)), id="integrity"),
    pytest.param(DataError("UPDATE", {}, Exception(ERROR_TEXT)), id="data"),
]

# A replace under the file name it already has, and under a new one.
NAMES = [pytest.param("old.zip", id="same-name"), pytest.param("new.zip", id="new-name")]


def _orphan_warnings(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if getattr(r, "action", None) == "driver_archive_orphaned"]


# --- create ---


async def test_a_storage_failure_on_create_commits_no_row(client, local_root):
    with patch.object(driver_service, "upload_object", _failing_upload):
        resp = await _create(client, "pkg.zip", V1)

    assert resp.status_code == 500
    # The framework's generic answer: no storage error text reaches the client.
    assert resp.text == "Internal Server Error"
    assert await _row_count() == 0
    assert _files_under(local_root) == []


# --- replace ---


@pytest.mark.parametrize("filename", NAMES)
async def test_a_replace_moves_the_row_to_a_new_key_and_removes_the_old_archive(
    client, local_root, filename
):
    driver_id = (await _create(client, "old.zip", V1)).json()["id"]
    old_key = (await _row(driver_id)).storage_key

    resp = await _replace(client, driver_id, filename, V2)

    assert resp.status_code == 200, resp.text
    assert resp.json()["sha256"] == hashlib.sha256(V2).hexdigest()
    row = await _assert_row_on_its_archive(local_root, driver_id, V2)
    assert row.storage_key != old_key
    assert row.storage_key.startswith(f"{driver_id}/")
    assert row.storage_key.endswith(f"-{filename}")
    assert _files_under(local_root) == [row.storage_key]
    download = await client.get(f"/drivers/{driver_id}/download")
    assert download.status_code == 200
    assert download.content == V2


@pytest.mark.parametrize("filename", NAMES)
async def test_the_old_archive_is_still_stored_when_the_replace_commits(
    client, local_root, filename
):
    driver_id = (await _create(client, "old.zip", V1)).json()["id"]
    old_key = (await _row(driver_id)).storage_key
    at_commit: list[tuple[list[str], bytes]] = []

    def observe():
        at_commit.append((_files_under(local_root), (local_root / old_key).read_bytes()))

    with _commit_observed(observe):
        resp = await _replace(client, driver_id, filename, V2)

    assert resp.status_code == 200, resp.text
    new_key = (await _row(driver_id)).storage_key
    # At the commit the old archive still holds the old bytes, beside the new one.
    assert at_commit == [(sorted([old_key, new_key]), V1)]
    assert _files_under(local_root) == [new_key]


async def test_a_storage_failure_on_replace_leaves_the_row_on_the_old_archive(client, local_root):
    created = (await _create(client, "old.zip", V1)).json()
    driver_id = created["id"]

    with patch.object(driver_service, "upload_object", _failing_upload):
        resp = await _replace(client, driver_id, "new.zip", V2)

    assert resp.status_code == 500
    assert resp.text == "Internal Server Error"
    row = (await client.get(f"/drivers/{driver_id}")).json()
    assert row["filename"] == "old.zip"
    assert row["sha256"] == hashlib.sha256(V1).hexdigest()
    assert row["size_bytes"] == len(V1)
    assert _files_under(local_root) == [f"{driver_id}/old.zip"]
    download = await client.get(f"/drivers/{driver_id}/download")
    assert download.status_code == 200
    assert download.content == V1


@pytest.mark.parametrize("refusal", REFUSALS)
@pytest.mark.parametrize("filename", NAMES)
async def test_a_refused_replace_commit_leaves_the_row_on_its_archive_and_removes_the_new_one(
    client, local_root, filename, refusal
):
    driver_id = (await _create(client, "old.zip", V1)).json()["id"]
    old_key = (await _row(driver_id)).storage_key

    with _commit_raising(refusal):
        resp = await _replace(client, driver_id, filename, V2)

    assert resp.status_code == 500
    assert resp.text == "Internal Server Error"
    row = await _assert_row_on_its_archive(local_root, driver_id, V1)
    assert (row.storage_key, row.filename) == (old_key, "old.zip")
    assert _files_under(local_root) == [old_key]
    download = await client.get(f"/drivers/{driver_id}/download")
    assert download.status_code == 200
    assert download.content == V1


@pytest.mark.parametrize("filename", NAMES)
async def test_a_replace_commit_of_unknown_outcome_keeps_both_archives(
    client, local_root, filename
):
    """A lost connection at the commit may have committed the row: the new archive is
    kept (an orphan if it did not), and the old one, which the row still names here,
    stays stored."""
    driver_id = (await _create(client, "old.zip", V1)).json()["id"]
    old_key = (await _row(driver_id)).storage_key

    with _commit_raising(OperationalError("COMMIT", {}, Exception(ERROR_TEXT))):
        resp = await _replace(client, driver_id, filename, V2)

    assert resp.status_code == 500
    assert resp.text == "Internal Server Error"
    await _assert_row_on_its_archive(local_root, driver_id, V1)
    files = _files_under(local_root)
    assert len(files) == 2 and old_key in files
    (new_key,) = [f for f in files if f != old_key]
    assert new_key.endswith(f"-{filename}")
    assert (local_root / new_key).read_bytes() == V2
    download = await client.get(f"/drivers/{driver_id}/download")
    assert download.content == V1


async def test_each_replace_removes_the_archive_the_previous_one_stored(client, local_root):
    driver_id = (await _create(client, "pkg.zip", V1)).json()["id"]
    assert (await _replace(client, driver_id, "pkg.zip", V2)).status_code == 200
    second_key = (await _row(driver_id)).storage_key

    assert (await _replace(client, driver_id, "pkg.zip", V3)).status_code == 200

    row = await _assert_row_on_its_archive(local_root, driver_id, V3)
    assert row.storage_key != second_key
    assert _files_under(local_root) == [row.storage_key]
    # A row on a replacement key deletes like one on an upload key.
    assert (await client.delete(f"/drivers/{driver_id}")).status_code == 204
    assert _files_under(local_root) == []


async def test_an_old_archive_that_cannot_be_removed_after_a_replace_is_logged_by_class_only(
    client, local_root, caplog
):
    driver_id = (await _create(client, "old.zip", V1)).json()["id"]
    old_key = (await _row(driver_id)).storage_key

    with (
        caplog.at_level(logging.WARNING, logger="app.services.driver_service"),
        patch.object(driver_service, "delete_object", _failing_delete),
    ):
        resp = await _replace(client, driver_id, "new.zip", V2)

    assert resp.status_code == 200, resp.text
    assert ERROR_TEXT not in resp.text
    row = await _assert_row_on_its_archive(local_root, driver_id, V2)
    assert _files_under(local_root) == sorted([old_key, row.storage_key])
    (record,) = _orphan_warnings(caplog)
    assert record.getMessage() == (
        f"Driver archive not removed after a file replace: {driver_id} (OSError)"
    )
    assert record.driver_id == driver_id
    assert ERROR_TEXT not in caplog.text


async def test_a_new_archive_that_cannot_be_removed_after_a_refused_replace_is_logged(
    client, local_root, caplog
):
    driver_id = (await _create(client, "old.zip", V1)).json()["id"]

    with (
        caplog.at_level(logging.WARNING, logger="app.services.driver_service"),
        _commit_raising(IntegrityError("UPDATE", {}, Exception(ERROR_TEXT))),
        patch.object(driver_service, "delete_object", _failing_delete),
    ):
        resp = await _replace(client, driver_id, "old.zip", V2)

    assert resp.status_code == 500
    await _assert_row_on_its_archive(local_root, driver_id, V1)
    assert len(_files_under(local_root)) == 2
    (record,) = _orphan_warnings(caplog)
    assert record.getMessage() == (
        f"Driver archive not removed after a refused file replace: {driver_id} (OSError)"
    )
    assert ERROR_TEXT not in caplog.text


# --- delete ---


async def test_a_delete_commits_the_row_delete_before_it_removes_the_archive(client, local_root):
    driver_id = (await _create(client, "pkg.zip", V1)).json()["id"]
    at_commit: list[list[str]] = []

    with _commit_observed(lambda: at_commit.append(_files_under(local_root))):
        resp = await client.delete(f"/drivers/{driver_id}")

    assert resp.status_code == 204
    assert at_commit == [[f"{driver_id}/pkg.zip"]]
    assert await _row(driver_id) is None
    assert _files_under(local_root) == []


async def test_a_refused_delete_commit_answers_the_in_use_409_and_keeps_row_and_archive(
    client, local_root
):
    """A template committed after the delete's count makes the foreign key refuse the
    row delete; the answer is the count check's 409, and the driver still downloads."""
    driver_id = (await _create(client, "pkg.zip", V1)).json()["id"]

    with _commit_raising(IntegrityError("DELETE", {}, Exception(ERROR_TEXT))):
        resp = await client.delete(f"/drivers/{driver_id}")

    assert resp.status_code == 409
    assert resp.json() == IN_USE
    await _assert_row_on_its_archive(local_root, driver_id, V1)
    assert _files_under(local_root) == [f"{driver_id}/pkg.zip"]
    download = await client.get(f"/drivers/{driver_id}/download")
    assert download.status_code == 200
    assert download.content == V1


async def test_a_failed_delete_commit_answers_500_and_keeps_row_and_archive(client, local_root):
    driver_id = (await _create(client, "pkg.zip", V1)).json()["id"]

    with _commit_raising(OperationalError("COMMIT", {}, Exception(ERROR_TEXT))):
        resp = await client.delete(f"/drivers/{driver_id}")

    assert resp.status_code == 500
    assert resp.text == "Internal Server Error"
    await _assert_row_on_its_archive(local_root, driver_id, V1)
    download = await client.get(f"/drivers/{driver_id}/download")
    assert download.status_code == 200
    assert download.content == V1


async def test_an_archive_that_cannot_be_removed_after_a_delete_is_logged_by_class_only(
    client, local_root, caplog
):
    driver_id = (await _create(client, "pkg.zip", V1)).json()["id"]

    with (
        caplog.at_level(logging.WARNING, logger="app.services.driver_service"),
        patch.object(driver_service, "delete_object", _failing_delete),
    ):
        resp = await client.delete(f"/drivers/{driver_id}")

    assert resp.status_code == 204
    assert await _row(driver_id) is None
    # The orphan is left stored.
    assert _files_under(local_root) == [f"{driver_id}/pkg.zip"]
    (record,) = _orphan_warnings(caplog)
    assert record.getMessage() == (
        f"Driver archive not removed after a driver delete: {driver_id} (OSError)"
    )
    assert ERROR_TEXT not in caplog.text
