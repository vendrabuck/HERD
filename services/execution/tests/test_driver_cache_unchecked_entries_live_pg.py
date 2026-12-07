"""Postgres-live proof that migration 0026 makes every driver cache entry recorded
before the loader checked downloaded bytes load once more (issue #1821, CFG-LOAD-8).

Before #1821 `load_driver` recorded a cache row under the SHA256 its caller passed
without hashing the downloaded bytes, and the archive is not kept, so an existing entry
cannot be hashed again in place. Migration 0026 sets every row's `sha256` to
`unchecked`, a value the loader can never be asked for (it refuses any expected value
that is not 64 lowercase hexadecimal characters), so each driver's next load misses.

In a scratch schema of its own, created and committed for the test and dropped after,
whose `driver_cache` table is filled with rows of several drivers at the 0025 shape:

- the upgrade sets every row's `sha256` to the marker and changes no other column;
- the first `load_driver` of each driver after it downloads once, checks the bytes,
  replaces the row in place (same id), and removes the old directory; the second is a
  hit with no download;
- a first load whose download does not hash to the expected SHA256 leaves the marked
  row and its directory exactly as they were, and a good download after it replaces
  them;
- the downgrade is a no-op: every row is read back unchanged.

Used cache table (issue #819, docs/specs/TESTING.md): in the gate this suite runs
against the gate's already-used execution schema. It never writes that schema (its
only statements there are reads and the scratch schema's CREATE and DROP), so it does
not compare the rows before and after, which the running stack may change meanwhile;
it asserts that every row there records the marker or a SHA256.

Env contract identical to the other execution live-pg suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED, herd_common.pg_live_suite).
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import uuid
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.models.driver_cache import DriverCache
from app.services.driver_loader import DriverDigestMismatchError, is_sha256_hex, load_driver
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")

EXECUTION_SCHEMA = "execution"

_MIGRATION_PATH = (
    Path(__file__).resolve().parent.parent
    / "migrations"
    / "versions"
    / "0026_driver_cache_entries_load_once_more.py"
)
_spec = importlib.util.spec_from_file_location(
    "driver_cache_entries_load_once_more", _MIGRATION_PATH
)
_migration = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_migration)

DRIVER_PY = """
class Driver:
    def __init__(self, context):
        self.context = context
    def login(self): return {"success": True}
    def logout(self): return {"success": True}
    def connect_ports(self, a, b): return {"success": True}
    def disconnect_ports(self, a, b): return {"success": True}
    def status(self): return {"reachable": True}
"""


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


def _package(tag: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("driver.py", DRIVER_PY + f"\nVERSION = {tag!r}\n")
    return buf.getvalue()


def _engine(schema: str):
    return create_async_engine(
        PG_DSN,
        connect_args={"server_settings": {"search_path": schema, "lock_timeout": "5s"}},
    )


async def _rows(engine) -> list[tuple]:
    async with engine.connect() as conn:
        result = await conn.execute(
            text(
                "SELECT id, driver_id, sha256, local_path, metadata_json, config_schema_json, "
                "cached_at FROM driver_cache ORDER BY id"
            )
        )
        return [tuple(r) for r in result.all()]


def _run(sync_conn, step) -> None:
    with Operations.context(MigrationContext.configure(sync_conn)):
        step()


async def _load(engine, cache_root: Path, driver_id: uuid.UUID, package: bytes, expected: str):
    download = AsyncMock(return_value=package)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    with (
        patch("app.services.driver_loader.download_driver_package", new=download),
        patch("app.services.driver_loader.extract_config_schema_json", return_value=None),
        patch("app.services.driver_loader.settings") as mock_settings,
    ):
        mock_settings.driver_cache_path = str(cache_root)
        async with sessions() as session:
            path = await load_driver(session, driver_id, expected, "driver.zip", "Layer 1 Switch")
    return path, download.await_count


async def test_the_execution_schema_records_only_the_marker_or_a_sha256():
    engine = _engine(EXECUTION_SCHEMA)
    try:
        await assert_connected_schema(engine, EXECUTION_SCHEMA)
        recorded = {row[2] for row in await _rows(engine)}
    finally:
        await engine.dispose()
    assert all(v == _migration.UNCHECKED_MARKER or is_sha256_hex(v) for v in recorded), recorded


async def test_migration_0026_makes_every_entry_load_once_more_and_downgrade_keeps_the_rows(
    tmp_path,
):
    scratch = f"driver_cache_0026_{uuid.uuid4().hex[:12]}"
    execution = _engine(EXECUTION_SCHEMA)
    await assert_connected_schema(execution, EXECUTION_SCHEMA)
    async with execution.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{scratch}"'))
    engine = _engine(scratch)
    try:
        await assert_connected_schema(engine, scratch)
        async with engine.begin() as conn:
            await conn.run_sync(
                lambda c: DriverCache.metadata.create_all(c, tables=[DriverCache.__table__])
            )

        # A used cache at the 0025 shape: four drivers, each row recorded under the
        # SHA256 its caller passed, one of them over bytes of another version.
        cache_root = tmp_path / "cache"
        cache_root.mkdir()
        drivers = {}
        async with engine.begin() as conn:
            for i in range(4):
                driver_id = uuid.uuid4()
                package = _package(f"v{i}")
                old_dir = cache_root / f"{driver_id}-before-0026"
                old_dir.mkdir()
                (old_dir / "driver.py").write_text(DRIVER_PY + "\nVERSION = 'cached'\n")
                drivers[driver_id] = (package, old_dir, f"v{i}")
                await conn.execute(
                    text(
                        "INSERT INTO driver_cache (id, driver_id, sha256, local_path, "
                        "metadata_json, config_schema_json) VALUES (:id, :d, :s, :p, :m, :c)"
                    ),
                    {
                        "id": uuid.uuid4(),
                        "d": driver_id,
                        "s": hashlib.sha256(package).hexdigest(),
                        "p": str(old_dir),
                        "m": '{"supports_dry_run": false, "supports_vrf": false}',
                        "c": None if i % 2 else '{"type": "object"}',
                    },
                )
        before = await _rows(engine)
        assert len(before) == 4

        assert _migration._schema is None
        async with engine.begin() as conn:
            await conn.run_sync(_run, _migration.upgrade)
        upgraded = await _rows(engine)
        assert [r[2] for r in upgraded] == [_migration.UNCHECKED_MARKER] * 4
        assert [r[:2] + r[3:] for r in upgraded] == [r[:2] + r[3:] for r in before]

        # The downgrade is a no-op: the original values are not kept.
        async with engine.begin() as conn:
            await conn.run_sync(_run, _migration.downgrade)
        assert await _rows(engine) == upgraded

        ids_by_driver = {r[1]: r[0] for r in upgraded}
        first_id = next(iter(drivers))

        # A first load whose download does not hash to the expected value leaves the
        # marked row and its directory exactly as they were.
        package, old_dir, _tag = drivers[first_id]
        with pytest.raises(DriverDigestMismatchError):
            await _load(
                engine, cache_root, first_id, _package("other"), hashlib.sha256(package).hexdigest()
            )
        assert await _rows(engine) == upgraded
        assert (old_dir / "driver.py").is_file()

        # Every driver misses once, is checked, and is replaced in place.
        for driver_id, (package, old_dir, tag) in drivers.items():
            sha = hashlib.sha256(package).hexdigest()
            path, downloads = await _load(engine, cache_root, driver_id, package, sha)
            assert downloads == 1
            assert not old_dir.exists()
            assert (Path(path) / "driver.py").read_text().endswith(f"VERSION = {tag!r}\n")
            again, downloads = await _load(engine, cache_root, driver_id, package, sha)
            assert (again, downloads) == (path, 0)
        final = {r[1]: r for r in await _rows(engine)}
        assert {d: final[d][0] for d in drivers} == ids_by_driver
        assert {d: final[d][2] for d in drivers} == {
            d: hashlib.sha256(p).hexdigest() for d, (p, _dir, _tag) in drivers.items()
        }
        assert sorted(p.name for p in cache_root.iterdir()) == sorted(
            Path(final[d][3]).name for d in drivers
        )
    finally:
        await engine.dispose()
        async with execution.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{scratch}" CASCADE'))
        async with execution.connect() as conn:
            exists = (
                await conn.execute(
                    text("SELECT count(*) FROM information_schema.schemata WHERE schema_name = :s"),
                    {"s": scratch},
                )
            ).scalar_one()
        await execution.dispose()
    assert exists == 0
