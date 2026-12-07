"""Driver rows and stored archives stay consistent across a replace, a delete, a race,
or a failure.

The invariant (issue #1811): a committed ``driver_packages`` row always names an
archive that is stored and holds the bytes its ``sha256`` describes, with the size,
file name, and capability flags of that archive. A failure at any step may leave an
orphan archive, never a row without its archive or a row describing other bytes. The
file replace and the delete are run here through the ASGI app on the real
``app.storage`` local backend (a temporary directory), so the assertions read the
files themselves:

- file replace (``replace_driver_file``), under the same file name and a new one: a
  storage failure, a refused statement, a refused commit, and a commit of unknown
  outcome each leave the row on the old archive, still stored; the old archive is
  still stored when the commit runs and is removed only after it, with the
  replacement's own directory; every replace stores under a fresh key; a removal that
  fails is logged, and so is a commit of unknown outcome, by the driver id and the
  error's class name only (INV-DRV-12, INV-DRV-20);
- delete (``delete_driver``): the archive is still stored when the row's delete
  commits and is removed only after it; a foreign-key refusal, at the statement or
  the commit, answers the count check's 409, and any other failure a 500, both
  leaving the row and its archive; a removal that fails after the commit, and a
  commit of unknown outcome, are logged the same way (INV-DRV-13);
- races, sequenced deterministically: two overlapping replaces, a replace overlapping
  a delete, and a delete overlapping a replace each end with the surviving row on its
  own archive and exactly the archives no row names removed (INV-DRV-12,
  INV-DRV-13);
- file names at the most bytes the store holds, multi-byte ones included, upload,
  replace, and download, and one byte longer is the 422 of both alike, storing
  nothing (INV-DRV-12, INV-DRV-25).

The upload's own storage failure is pinned here too; its duplicate-name cleanup is
INV-DRV-9's.

Every driver here is uploaded first, so its row starts on an upload's
``<driver id>/<file name>`` key, the shape rows stored before #1811 have; a replace
moves it to a replacement key, and a second replace and a delete start from that one.

A statement or commit failure is made by replacing ``AsyncSession.execute`` or
``AsyncSession.commit`` for one request; the real refusal of a delete by the template
foreign key, and the races on two real sessions, are in
``test_driver_archive_races_live_pg.py``.
"""

import asyncio
import contextvars
import hashlib
import io
import json
import logging
import re
import uuid
import zipfile
from contextlib import contextmanager
from unittest.mock import patch
from urllib.parse import unquote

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
from sqlalchemy.sql.dml import Delete, Update

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

V1 = b"PK\x03\x04 first archive"
V2 = b"PK\x03\x04 second archive, different bytes"
V3 = b"PK\x03\x04 third archive, other bytes again"

# Text a database or a storage error carries; it must reach no response and no log.
ERROR_TEXT = "sentinel-error-text-1811"

IN_USE = {"detail": "Cannot delete driver: templates still reference it"}
CHANGED = {
    "detail": (
        "Driver file was replaced by another request during this upload; "
        "this file was not applied, upload it again"
    )
}
NOT_FOUND = {"detail": "Driver package not found"}

_REAL_COMMIT = AsyncSession.commit
_REAL_EXECUTE = AsyncSession.execute

# A replacement key: <driver id>/<32 hex>/<file name>.
_REPLACEMENT_KEY = re.compile(r"^(?P<id>[0-9a-f-]{36})/(?P<hex>[0-9a-f]{32})/(?P<name>.+)$")

# Which request a step belongs to, for the race tests' gates. A context variable set in
# the task that sends the request reaches every task the app starts for it.
_ROLE: contextvars.ContextVar[str] = contextvars.ContextVar("role", default="")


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
    root = tmp_path / "store"
    root.mkdir()
    storage._backend = "local"
    storage._local_path = root
    yield root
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


def _dirs_under(root) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_dir())


def _driver_zip(meta: dict, body: str = "") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("driver.py", f"class Driver:\n    pass\n{body}")
        zf.writestr("driver_metadata.json", json.dumps(meta))
    return buf.getvalue()


async def _row_count() -> int:
    async with TestSessionLocal() as db:
        return (await db.execute(select(func.count()).select_from(DriverPackage))).scalar()


async def _row(driver_id: str) -> DriverPackage | None:
    async with TestSessionLocal() as db:
        return await db.get(DriverPackage, uuid.UUID(driver_id))


async def _assert_row_on_its_archive(root, driver_id: str, data: bytes) -> DriverPackage:
    """The row is committed, names a stored archive, and that archive holds `data`,
    whose SHA256, size, file name, and both declared capability flags the row
    records."""
    row = await _row(driver_id)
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
def _statement_raising(kind: type, exc: Exception):
    """Every `kind` (Update or Delete) statement on driver_packages raises `exc`."""

    async def execute(self, statement, *args, **kwargs):
        if isinstance(statement, kind) and statement.table.name == DriverPackage.__tablename__:
            raise exc
        return await _REAL_EXECUTE(self, statement, *args, **kwargs)

    with patch.object(AsyncSession, "execute", execute):
        yield


@contextmanager
def _commit_observed(observe):
    """Every commit calls `observe()` first, then commits."""

    async def commit(self):
        observe()
        await _REAL_COMMIT(self)

    with patch.object(AsyncSession, "commit", commit):
        yield


# A replace under the file name it already has, and under a new one.
NAMES = [pytest.param("old.zip", id="same-name"), pytest.param("new.zip", id="new-name")]


# --- log records: the driver id and the error's class name, nothing else ---


def _extras(record: logging.LogRecord, control: logging.LogRecord) -> dict:
    return {k: v for k, v in record.__dict__.items() if k not in control.__dict__}


def _records(caplog, action: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if getattr(r, "action", None) == action]


def _assert_class_only(caplog, action, driver_id, args, forbidden) -> None:
    """Exactly one record of `action`, whose arguments are `args` and whose only
    attributes beyond a plain record's are the action and the driver id; no
    attribute holds any of `forbidden` (keys, file names, the error's text)."""
    logging.getLogger("app.services.driver_service").warning("control")
    control = caplog.records[-1]
    (record,) = _records(caplog, action)
    assert record.args == args
    assert _extras(record, control) == {"action": action, "driver_id": driver_id}
    for value in record.__dict__.values():
        for text in forbidden:
            assert text not in str(value)
    assert ERROR_TEXT not in caplog.text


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
    match = _REPLACEMENT_KEY.match(row.storage_key)
    assert match and (match["id"], match["name"]) == (driver_id, filename)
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


async def test_every_replace_stores_under_a_fresh_key_even_for_the_same_bytes(client, local_root):
    """Two replaces with the same name and the same bytes: a key derived from the
    content would be the row's own key on the second, which would then remove the
    archive the row names."""
    driver_id = (await _create(client, "pkg.zip", V1)).json()["id"]
    assert (await _replace(client, driver_id, "pkg.zip", V2)).status_code == 200
    first_key = (await _row(driver_id)).storage_key

    assert (await _replace(client, driver_id, "pkg.zip", V2)).status_code == 200

    row = await _assert_row_on_its_archive(local_root, driver_id, V2)
    assert row.storage_key != first_key
    assert _files_under(local_root) == [row.storage_key]
    download = await client.get(f"/drivers/{driver_id}/download")
    assert download.status_code == 200
    assert download.content == V2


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


# A refusal at the replace's UPDATE statement, or at its commit (nothing committed).
REFUSALS = [
    pytest.param(
        lambda: _statement_raising(Update, DataError("UPDATE", {}, Exception(ERROR_TEXT))),
        id="statement-data",
    ),
    pytest.param(
        lambda: _statement_raising(Update, OperationalError("UPDATE", {}, Exception(ERROR_TEXT))),
        id="statement-operational",
    ),
    pytest.param(
        lambda: _commit_raising(IntegrityError("COMMIT", {}, Exception(ERROR_TEXT))),
        id="commit-integrity",
    ),
    pytest.param(
        lambda: _commit_raising(DataError("COMMIT", {}, Exception(ERROR_TEXT))),
        id="commit-data",
    ),
]


@pytest.mark.parametrize("refusal", REFUSALS)
@pytest.mark.parametrize("filename", NAMES)
async def test_a_refused_replace_leaves_the_row_on_its_archive_and_removes_the_new_one(
    client, local_root, filename, refusal
):
    driver_id = (await _create(client, "old.zip", V1)).json()["id"]
    old_key = (await _row(driver_id)).storage_key

    with refusal():
        resp = await _replace(client, driver_id, filename, V2)

    assert resp.status_code == 500
    assert resp.text == "Internal Server Error"
    row = await _assert_row_on_its_archive(local_root, driver_id, V1)
    assert (row.storage_key, row.filename) == (old_key, "old.zip")
    assert _files_under(local_root) == [old_key]
    # The replacement's own directory went with it.
    assert _dirs_under(local_root) == [driver_id]
    download = await client.get(f"/drivers/{driver_id}/download")
    assert download.status_code == 200
    assert download.content == V1


@pytest.mark.parametrize("filename", NAMES)
async def test_a_replace_commit_of_unknown_outcome_keeps_both_archives_and_logs(
    client, local_root, filename, caplog
):
    """A lost connection at the commit may have committed the row: the new archive is
    kept (an orphan if it did not), the old one, which the row still names here, stays
    stored, and the driver id and the error's class name are logged."""
    driver_id = (await _create(client, "old.zip", V1)).json()["id"]
    old_key = (await _row(driver_id)).storage_key

    with (
        caplog.at_level(logging.WARNING, logger="app.services.driver_service"),
        _commit_raising(OperationalError("COMMIT", {}, Exception(ERROR_TEXT))),
    ):
        resp = await _replace(client, driver_id, filename, V2)

    assert resp.status_code == 500
    assert resp.text == "Internal Server Error"
    await _assert_row_on_its_archive(local_root, driver_id, V1)
    files = _files_under(local_root)
    assert len(files) == 2 and old_key in files
    (new_key,) = [f for f in files if f != old_key]
    assert _REPLACEMENT_KEY.match(new_key)["name"] == filename
    assert (local_root / new_key).read_bytes() == V2
    download = await client.get(f"/drivers/{driver_id}/download")
    assert download.content == V1
    _assert_class_only(
        caplog,
        "driver_archive_kept",
        driver_id,
        ("a file replace", uuid.UUID(driver_id), "OperationalError"),
        [old_key, new_key, filename, "old.zip"],
    )
    assert _records(caplog, "driver_archive_orphaned") == []


async def test_each_replace_removes_the_archive_the_previous_one_stored(client, local_root):
    driver_id = (await _create(client, "pkg.zip", V1)).json()["id"]
    assert (await _replace(client, driver_id, "pkg.zip", V2)).status_code == 200
    second_key = (await _row(driver_id)).storage_key

    assert (await _replace(client, driver_id, "pkg.zip", V3)).status_code == 200

    row = await _assert_row_on_its_archive(local_root, driver_id, V3)
    assert row.storage_key != second_key
    assert _files_under(local_root) == [row.storage_key]
    # The second replacement's directory went with its archive; only the row's is left.
    assert _dirs_under(local_root) == sorted([driver_id, row.storage_key.rsplit("/", 1)[0]])
    # A row on a replacement key deletes like one on an upload key.
    assert (await client.delete(f"/drivers/{driver_id}")).status_code == 204
    assert _files_under(local_root) == []
    assert _dirs_under(local_root) == [driver_id]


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
    _assert_class_only(
        caplog,
        "driver_archive_orphaned",
        driver_id,
        ("a file replace", uuid.UUID(driver_id), "OSError"),
        [old_key, row.storage_key, "old.zip", "new.zip"],
    )


async def test_a_new_archive_that_cannot_be_removed_after_a_refused_replace_is_logged(
    client, local_root, caplog
):
    driver_id = (await _create(client, "old.zip", V1)).json()["id"]
    old_key = (await _row(driver_id)).storage_key

    with (
        caplog.at_level(logging.WARNING, logger="app.services.driver_service"),
        _commit_raising(IntegrityError("COMMIT", {}, Exception(ERROR_TEXT))),
        patch.object(driver_service, "delete_object", _failing_delete),
    ):
        resp = await _replace(client, driver_id, "old.zip", V2)

    assert resp.status_code == 500
    await _assert_row_on_its_archive(local_root, driver_id, V1)
    files = _files_under(local_root)
    assert len(files) == 2
    (new_key,) = [f for f in files if f != old_key]
    _assert_class_only(
        caplog,
        "driver_archive_orphaned",
        driver_id,
        ("a refused file replace", uuid.UUID(driver_id), "OSError"),
        [old_key, new_key, "old.zip"],
    )


# --- file name length: the bound is the store's, for upload and replace alike ---

# The longest file name the store holds, in UTF-8 bytes: a path component holds 255,
# and the atomic write's temporary name adds 22 (`.<name>.<16 hex>.tmp`), so 233.
LONGEST = 233
NAME_BOUNDS = [
    pytest.param("a" * (LONGEST - 4) + ".zip", id="ascii"),
    # 114 two-byte characters, one one-byte, and ".zip": 233 bytes, 119 characters.
    pytest.param("\u00e9" * 114 + "a.zip", id="two-byte"),
    # 57 four-byte characters, one one-byte, and ".zip": 233 bytes, 62 characters.
    pytest.param("\U0001d11e" * 57 + "a.zip", id="four-byte"),
]
# The same names one byte longer.
PAST_BOUNDS = [
    pytest.param("a" * (LONGEST + 1 - 4) + ".zip", id="ascii"),
    pytest.param("\u00e9" * 115 + ".zip", id="two-byte"),
    pytest.param("\U0001d11e" * 57 + "ab.zip", id="four-byte"),
]
TOO_MANY_BYTES = {
    "detail": f"Invalid file name: at most {LONGEST} bytes in UTF-8, "
    "the most the driver store holds in a file name"
}


def test_the_file_name_bound_is_the_component_limit_less_the_temporary_name():
    """233 on a file system whose names hold 255 bytes, derived from the temporary name
    the write uses, not retyped."""
    temporary = storage._temporary_name("pkg.zip")
    assert len(temporary.encode()) - len(b"pkg.zip") == 22
    assert storage.FILE_NAME_MAX_BYTES == storage.PATH_COMPONENT_MAX_BYTES - 22 == LONGEST


@pytest.mark.parametrize("filename", NAME_BOUNDS)
async def test_a_file_name_at_the_bound_is_uploaded_and_replaced_and_downloads(
    client, local_root, filename
):
    assert len(filename.encode()) == LONGEST
    created = await _create(client, filename, V1)
    assert created.status_code == 201, created.text
    driver_id = created.json()["id"]
    assert (await client.get(f"/drivers/{driver_id}/download")).content == V1

    resp = await _replace(client, driver_id, filename, V2)

    assert resp.status_code == 200, resp.text
    assert resp.json()["filename"] == filename
    row = await _assert_row_on_its_archive(local_root, driver_id, V2)
    assert _files_under(local_root) == [row.storage_key]
    download = await client.get(f"/drivers/{driver_id}/download")
    assert (download.status_code, download.content) == (200, V2)
    assert _attachment_name(download.headers["content-disposition"]) == filename


def _attachment_name(disposition: str) -> str:
    """The file name a `Content-Disposition: attachment` header names, either form."""
    plain = re.fullmatch(r'attachment; filename="([^"]*)"', disposition)
    if plain:
        return plain.group(1)
    extended = re.fullmatch(r"attachment; filename\*=utf-8''(\S+)", disposition)
    assert extended, disposition
    return unquote(extended.group(1), errors="strict")


DOWNLOAD_NAMES = [
    pytest.param("pkg.zip", 'attachment; filename="pkg.zip"', id="ascii"),
    pytest.param("caf\u00e9.zip", "attachment; filename*=utf-8''caf%C3%A9.zip", id="latin-1"),
    pytest.param("\U0001d11e.zip", "attachment; filename*=utf-8''%F0%9D%84%9E.zip", id="four-byte"),
]


@pytest.mark.parametrize(("filename", "disposition"), DOWNLOAD_NAMES)
async def test_both_download_routes_name_any_stored_file_name_in_their_header(
    client, local_root, monkeypatch, filename, disposition
):
    """A header is sent in latin-1: a file name an upload takes with any other
    character is percent-encoded as RFC 6266's `filename*`, so the download answers
    the archive instead of 500 (INV-DRV-2)."""
    from app.config import settings

    monkeypatch.setattr(settings, "internal_api_token", "download-token")
    created = await _create(client, filename, V1)
    assert created.status_code == 201, created.text
    driver_id = created.json()["id"]

    for path, headers in (
        (f"/drivers/{driver_id}/download", {}),
        (f"/drivers/{driver_id}/internal-download", {"X-Internal-Token": "download-token"}),
    ):
        resp = await client.get(path, headers=headers)
        assert (resp.status_code, resp.content) == (200, V1), path
        assert resp.headers["content-disposition"] == disposition
        assert _attachment_name(disposition) == filename


@pytest.mark.parametrize("too_long", PAST_BOUNDS)
async def test_a_file_name_one_byte_past_the_bound_is_refused_alike_by_upload_and_replace(
    client, local_root, too_long
):
    """A 422 before anything is stored; without the bound local storage raises
    OSError 36 (ENAMETOOLONG) and the route answers 500."""
    assert len(too_long.encode()) == LONGEST + 1

    created = await _create(client, too_long, V1)

    assert (created.status_code, created.json()) == (422, TOO_MANY_BYTES)
    assert await _row_count() == 0
    assert _files_under(local_root) == []

    driver_id = (await _create(client, "old.zip", V1)).json()["id"]
    replaced = await _replace(client, driver_id, too_long, V2)

    assert (replaced.status_code, replaced.json()) == (422, TOO_MANY_BYTES)
    await _assert_row_on_its_archive(local_root, driver_id, V1)
    assert _files_under(local_root) == [f"{driver_id}/old.zip"]
    assert _dirs_under(local_root) == [driver_id]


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


class _Refusal(Exception):
    """An asyncpg-shaped refusal: its class is its SQLSTATE, its text is the sentinel."""

    def __init__(self, sqlstate: str) -> None:
        super().__init__(ERROR_TEXT)
        self.sqlstate = sqlstate


def _delete_refusals(sqlstate: str) -> list:
    return [
        pytest.param(
            lambda: _statement_raising(Delete, IntegrityError("DELETE", {}, _Refusal(sqlstate))),
            id="statement",
        ),
        pytest.param(
            lambda: _commit_raising(IntegrityError("COMMIT", {}, _Refusal(sqlstate))),
            id="commit",
        ),
    ]


DELETE_REFUSALS = _delete_refusals("23503")


@pytest.mark.parametrize("refusal", DELETE_REFUSALS)
async def test_a_refused_row_delete_answers_the_in_use_409_and_keeps_row_and_archive(
    client, local_root, refusal
):
    """A template committed after the delete's count makes the foreign key refuse the
    row delete; the answer is the count check's 409, and the driver still downloads."""
    driver_id = (await _create(client, "pkg.zip", V1)).json()["id"]

    with refusal():
        resp = await client.delete(f"/drivers/{driver_id}")

    assert resp.status_code == 409
    assert resp.json() == IN_USE
    await _assert_row_on_its_archive(local_root, driver_id, V1)
    assert _files_under(local_root) == [f"{driver_id}/pkg.zip"]
    download = await client.get(f"/drivers/{driver_id}/download")
    assert download.status_code == 200
    assert download.content == V1


@pytest.mark.parametrize("refusal", _delete_refusals("23514"))
async def test_a_row_delete_refused_for_another_reason_answers_500_and_keeps_row_and_archive(
    client, local_root, refusal
):
    """Only a foreign-key refusal (SQLSTATE 23503) is "in use" (issue #1829): another
    integrity error at the statement or the commit is not the 409, and the row and its
    archive stay together."""
    driver_id = (await _create(client, "pkg.zip", V1)).json()["id"]

    with refusal():
        resp = await client.delete(f"/drivers/{driver_id}")

    assert resp.status_code == 500
    assert resp.text == "Internal Server Error"
    await _assert_row_on_its_archive(local_root, driver_id, V1)
    assert _files_under(local_root) == [f"{driver_id}/pkg.zip"]


async def test_a_failed_row_delete_answers_500_and_keeps_row_and_archive(client, local_root):
    driver_id = (await _create(client, "pkg.zip", V1)).json()["id"]

    with _statement_raising(Delete, OperationalError("DELETE", {}, Exception(ERROR_TEXT))):
        resp = await client.delete(f"/drivers/{driver_id}")

    assert resp.status_code == 500
    assert resp.text == "Internal Server Error"
    await _assert_row_on_its_archive(local_root, driver_id, V1)
    download = await client.get(f"/drivers/{driver_id}/download")
    assert download.status_code == 200
    assert download.content == V1


async def test_a_delete_commit_of_unknown_outcome_keeps_the_archive_and_logs(
    client, local_root, caplog
):
    driver_id = (await _create(client, "pkg.zip", V1)).json()["id"]

    with (
        caplog.at_level(logging.WARNING, logger="app.services.driver_service"),
        _commit_raising(OperationalError("COMMIT", {}, Exception(ERROR_TEXT))),
    ):
        resp = await client.delete(f"/drivers/{driver_id}")

    assert resp.status_code == 500
    assert resp.text == "Internal Server Error"
    await _assert_row_on_its_archive(local_root, driver_id, V1)
    download = await client.get(f"/drivers/{driver_id}/download")
    assert download.status_code == 200
    assert download.content == V1
    _assert_class_only(
        caplog,
        "driver_archive_kept",
        driver_id,
        ("a driver delete", uuid.UUID(driver_id), "OperationalError"),
        [f"{driver_id}/pkg.zip", "pkg.zip"],
    )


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
    _assert_class_only(
        caplog,
        "driver_archive_orphaned",
        driver_id,
        ("a driver delete", uuid.UUID(driver_id), "OSError"),
        [f"{driver_id}/pkg.zip", "pkg.zip"],
    )


# --- races, sequenced: the second request waits at a gate until the first is done ---

PLAIN = _driver_zip({})
FLAGGED = _driver_zip({"supports_dry_run": True, "supports_vrf": True}, body="# flagged\n")


@contextmanager
def _upload_gate(role: str, gate: asyncio.Event, reached: asyncio.Event):
    """The request sent under `role` waits, before it stores its archive (after it
    has read the row), until `gate` is set; `reached` is set when it gets there."""
    real = driver_service.run_on_storage_thread

    async def gated(fn, *args):
        if fn is driver_service.upload_object and _ROLE.get() == role:
            reached.set()
            await gate.wait()
        return await real(fn, *args)

    with patch.object(driver_service, "run_on_storage_thread", gated):
        yield


@contextmanager
def _row_delete_gate(role: str, gate: asyncio.Event, reached: asyncio.Event):
    """The request sent under `role` waits before its row DELETE statement (after it
    has read the row and counted the templates) until `gate` is set."""

    async def execute(self, statement, *args, **kwargs):
        if isinstance(statement, Delete) and _ROLE.get() == role:
            reached.set()
            await gate.wait()
        return await _REAL_EXECUTE(self, statement, *args, **kwargs)

    with patch.object(AsyncSession, "execute", execute):
        yield


async def _as(role: str, request):
    _ROLE.set(role)
    return await request


async def test_overlapping_replaces_never_mix_two_uploads_in_one_row(client, local_root):
    """R2 reads the row, R1 replaces it whole, then R2 goes on with the original's own
    name and bytes. Writing only the columns that differ from what R2 read would leave
    R2's key with R1's hash, size, name, and flags."""
    driver_id = (await _create(client, "a.zip", PLAIN)).json()["id"]
    gate, reached = asyncio.Event(), asyncio.Event()

    with _upload_gate("R2", gate, reached):
        second = asyncio.create_task(_as("R2", _replace(client, driver_id, "a.zip", PLAIN)))
        await reached.wait()
        first = await _replace(client, driver_id, "b.zip", FLAGGED)
        gate.set()
        second = await second

    # The row first: it holds one upload whole, R1's, whatever either request answered.
    row = await _assert_row_on_its_archive(local_root, driver_id, FLAGGED)
    assert (row.filename, row.supports_vrf, row.supports_dry_run) == ("b.zip", True, True)
    assert first.status_code == 200, first.text
    assert second.status_code == 409
    assert second.json() == CHANGED
    # The original's archive (unnamed after R1) and R2's (never named) are removed.
    assert _files_under(local_root) == [row.storage_key]
    assert _dirs_under(local_root) == sorted([driver_id, row.storage_key.rsplit("/", 1)[0]])


async def test_a_replace_overlapping_a_delete_answers_404_and_stores_nothing(client, local_root):
    driver_id = (await _create(client, "a.zip", PLAIN)).json()["id"]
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
    assert await _row(driver_id) is None
    assert _files_under(local_root) == []
    assert _dirs_under(local_root) == [driver_id]


async def test_a_delete_overlapping_a_replace_removes_the_archive_the_row_named_last(
    client, local_root, caplog
):
    """D reads the row on the upload's key, R replaces it whole (and removes that
    key), then D deletes the row: the archive D removes is the replacement's."""
    driver_id = (await _create(client, "a.zip", PLAIN)).json()["id"]
    gate, reached = asyncio.Event(), asyncio.Event()

    with (
        caplog.at_level(logging.WARNING, logger="app.services.driver_service"),
        _row_delete_gate("D", gate, reached),
    ):
        deleting = asyncio.create_task(_as("D", client.delete(f"/drivers/{driver_id}")))
        await reached.wait()
        replaced = await _replace(client, driver_id, "b.zip", FLAGGED)
        gate.set()
        deleting = await deleting

    assert replaced.status_code == 200, replaced.text
    assert deleting.status_code == 204
    assert await _row(driver_id) is None
    assert _files_under(local_root) == []
    assert _dirs_under(local_root) == [driver_id]
    assert _records(caplog, "driver_archive_orphaned") == []
