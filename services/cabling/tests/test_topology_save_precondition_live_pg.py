"""Postgres-live proof of the topology save precondition's compare-and-swap (issue #1813).

``commit_topology_save`` writes a save as ONE conditional UPDATE: ``revision =
revision + 1`` WHERE the row still holds the revision the save names (or, for a save
naming none, has no stored canvas). On Postgres under READ COMMITTED a second UPDATE
of the same row waits on the first one's row lock and then re-evaluates its WHERE
against the committed row, so of two saves naming the same revision exactly one is
written (TOPO-EDIT-7). The SQLite unit suite (tests/test_topology_save_precondition.py)
can only interleave the two saves one after the other: SQLite never holds a row lock
for a second session to wait on. This file holds the first save's transaction open
after its UPDATE, starts the second save from an independent session, proves it is
blocked at the database, then lets the first commit and checks the second is refused
with nothing written. The last test holds a version restore the same way, after the
statement that reads the row again under its lock.

Env contract identical to the sibling cabling live-PG files:
    HERD_TEST_PG_DSN        SQLAlchemy asyncpg DSN of the database to use. Unset or
                            empty, the suite is skipped and connects to nothing; a
                            named database that does not answer skips it too.
    HERD_TEST_PG_REQUIRED   "1" (or any value not in ("", "0")) turns either skip
                            into an error at setup (herd_common.pg_live_suite).

Gate-ledger scoping. The gate runs this suite against its ALREADY-USED cabling schema.
Each test creates one topology owned by a random user id and deletes it in a finally
(its versions cascade); every other topology's revision and version count is
snapshotted before and after and must be unchanged.
"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from app.models.topology import Topology, TopologyVersion
from app.routes import versions
from app.schemas.topology import TopologyRestoreRequest
from app.services.version_service import (
    TopologySaveRefused,
    commit_topology_save,
    commit_with_new_version,
    read_stored_topology,
)
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn


pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


# services/cabling/conftest.py forces DB_SCHEMA="" for the SQLite unit suite, so the
# mapped tables carry schema=None, while the live database's migrations created them
# under "cabling". Every connection this suite opens sets its search_path to that one
# schema (issue #1743; the suite never reassigns a table's schema).
CABLING_SCHEMA = "cabling"
_CONNECT_ARGS = {"server_settings": {"search_path": CABLING_SCHEMA}}

STORED = {"nodes": [{"id": "stored"}], "edges": []}
CANVAS_A = {"nodes": [{"id": "from-a"}], "edges": []}
CANVAS_B = {"nodes": [{"id": "from-b"}], "edges": []}


@pytest.fixture
async def session_factory():
    engine = create_async_engine(PG_DSN, connect_args=_CONNECT_ARGS)
    await assert_connected_schema(engine, CABLING_SCHEMA)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _foreign_snapshot(session_factory, owner: uuid.UUID) -> dict:
    async with session_factory() as s:
        revisions = await s.execute(
            select(Topology.id, Topology.revision).where(Topology.created_by != owner)
        )
        versions = await s.execute(
            select(TopologyVersion.topology_id, func.count())
            .join(Topology, Topology.id == TopologyVersion.topology_id)
            .where(Topology.created_by != owner)
            .group_by(TopologyVersion.topology_id)
        )
        return {
            "revisions": {r.id: r.revision for r in revisions},
            "versions": {row[0]: row[1] for row in versions},
        }


@pytest.fixture
async def owned_topology(session_factory):
    """Yield a factory making one topology owned by a random user; delete it after."""
    owner = uuid.uuid4()
    before = await _foreign_snapshot(session_factory, owner)

    async def make(canvas: dict | None) -> uuid.UUID:
        async with session_factory() as s:
            topology = Topology(name=f"live-1813-{uuid.uuid4().hex[:8]}", created_by=owner)
            topology.canvas_data = canvas
            s.add(topology)
            await s.commit()
            return topology.id

    try:
        yield make
    finally:
        async with session_factory() as s:
            await s.execute(delete(Topology).where(Topology.created_by == owner))
            await s.commit()
        assert await _foreign_snapshot(session_factory, owner) == before


async def _stored(session_factory, topology_id: uuid.UUID):
    async with session_factory() as s:
        row = (
            await s.execute(
                select(Topology.revision, Topology.canvas_data).where(Topology.id == topology_id)
            )
        ).one()
        count = (
            await s.execute(
                select(func.count())
                .select_from(TopologyVersion)
                .where(TopologyVersion.topology_id == topology_id)
            )
        ).scalar_one()
        return row.revision, row.canvas_data, count


def _snapshot(topology_id: uuid.UUID, canvas: dict) -> TopologyVersion:
    return TopologyVersion(
        topology_id=topology_id,
        canvas_data=canvas,
        name="live",
        created_by=uuid.uuid4(),
        author_name="live",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("with_version", [False, True], ids=["no version", "with a version"])
@pytest.mark.parametrize(
    ("stored", "expected"),
    [(STORED, 0), (None, None)],
    ids=["naming revision 0", "naming none over no canvas"],
)
async def test_of_two_saves_naming_one_precondition_the_second_waits_then_is_refused(
    session_factory, owned_topology, stored, expected, with_version
):
    """Save A runs its UPDATE and holds its transaction open; save B, from another
    session and naming the same precondition, is blocked on A's row lock (it has not
    finished 0.5 s later); once A commits, B's UPDATE matches no row and raises
    TopologySaveRefused, and the stored row is A's alone: one revision step, A's
    canvas, and at most A's one version."""
    topology_id = await owned_topology(stored)
    release_a = asyncio.Event()
    a_updated = asyncio.Event()
    db_a = session_factory()
    try:
        real_commit = db_a.commit

        async def held_commit():
            # Reached only after A's UPDATE ran (and, with a version, after the
            # version number was read): A holds the row lock from here.
            a_updated.set()
            await release_a.wait()
            await real_commit()

        async def save_a():
            with patch.object(db_a, "commit", side_effect=held_commit):
                await commit_topology_save(
                    db_a,
                    topology_id,
                    {"canvas_data": CANVAS_A},
                    expected_revision=expected,
                    snapshot=_snapshot(topology_id, CANVAS_A) if with_version else None,
                )

        task_a = asyncio.create_task(save_a())
        await asyncio.wait_for(a_updated.wait(), timeout=5.0)

        async def save_b():
            async with session_factory() as db_b:
                await commit_topology_save(
                    db_b,
                    topology_id,
                    {"canvas_data": CANVAS_B},
                    expected_revision=expected,
                    snapshot=_snapshot(topology_id, CANVAS_B) if with_version else None,
                )

        task_b = asyncio.create_task(save_b())
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(task_b), timeout=0.5)
        assert not task_b.done(), "save B should wait on save A's row lock"

        release_a.set()
        await asyncio.wait_for(task_a, timeout=5.0)
        with pytest.raises(TopologySaveRefused):
            await asyncio.wait_for(task_b, timeout=5.0)

        revision, canvas, versions = await _stored(session_factory, topology_id)
        assert (revision, canvas, versions) == (1, CANVAS_A, 1 if with_version else 0)
    finally:
        release_a.set()
        await db_a.close()


@pytest.mark.asyncio
async def test_a_rename_naming_no_revision_waits_then_is_written_after_the_save(
    session_factory, owned_topology
):
    """A rename naming no revision has no precondition (TOPO-EDIT-7, by decision): it
    waits on save A's row lock like any UPDATE, then is written over A's row, so the
    revision moves twice and the canvas stays A's."""
    topology_id = await owned_topology(STORED)
    release_a = asyncio.Event()
    a_updated = asyncio.Event()
    db_a = session_factory()
    try:
        real_commit = db_a.commit

        async def held_commit():
            # Reached only after A's UPDATE ran (and, with a version, after the
            # version number was read): A holds the row lock from here.
            a_updated.set()
            await release_a.wait()
            await real_commit()

        async def save_a():
            with patch.object(db_a, "commit", side_effect=held_commit):
                await commit_topology_save(
                    db_a, topology_id, {"canvas_data": CANVAS_A}, expected_revision=0, snapshot=None
                )

        task_a = asyncio.create_task(save_a())
        await asyncio.wait_for(a_updated.wait(), timeout=5.0)

        async def rename_b():
            async with session_factory() as db_b:
                await commit_topology_save(
                    db_b, topology_id, {"name": "renamed"}, expected_revision=None, snapshot=None
                )

        task_b = asyncio.create_task(rename_b())
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(task_b), timeout=0.5)

        release_a.set()
        await asyncio.wait_for(task_a, timeout=5.0)
        await asyncio.wait_for(task_b, timeout=5.0)

        revision, canvas, _ = await _stored(session_factory, topology_id)
        assert (revision, canvas) == (2, CANVAS_A)
    finally:
        release_a.set()
        await db_a.close()


@pytest.mark.asyncio
async def test_a_save_beside_a_restore_waits_and_the_newest_version_stays_the_stored_canvas(
    session_factory, owned_topology
):
    """A restore of the canvas it reads as stored has taken the row's lock and not written yet.
    A save of another canvas, from another session, waits for it (TOPO-VAL-16). Without the
    lock the save lands in between, the restore finds nothing to change on the row it read,
    and its version, the newest, holds another canvas than the topology."""
    topology_id = await owned_topology(CANVAS_A)
    async with session_factory() as s:
        first = _snapshot(topology_id, CANVAS_A)
        first.version_number = 1
        s.add(first)
        await s.commit()
    saves: list[asyncio.Task] = []

    async def save_b():
        async with session_factory() as db:
            await commit_topology_save(
                db,
                topology_id,
                {"canvas_data": CANVAS_B},
                expected_revision=0,
                snapshot=_snapshot(topology_id, CANVAS_B),
            )

    async def a_save_is_sent_first(db, topology, snapshot):
        saves.append(asyncio.create_task(save_b()))
        await asyncio.wait(saves, timeout=0.5)
        assert not saves[0].done(), "the save should wait on the restore's row lock"
        await commit_with_new_version(db, topology, snapshot)

    async with session_factory() as db:
        owner = (await db.get(Topology, topology_id)).created_by
        await db.rollback()
        with patch.object(versions, "commit_with_new_version", a_save_is_sent_first):
            restored = await versions.restore_version(
                topology_id,
                first.id,
                TopologyRestoreRequest(),
                SimpleNamespace(headers={}),
                {"sub": str(owner), "username": "live"},
                db,
            )
        assert restored.canvas_data == CANVAS_A
    # The restore wrote who restored, so it moved the revision the save names.
    with pytest.raises(TopologySaveRefused):
        await asyncio.wait_for(saves[0], timeout=5.0)
    assert await _stored(session_factory, topology_id) == (1, CANVAS_A, 2)
    async with session_factory() as s:
        judged = await read_stored_topology(s, topology_id)
        newest = await s.get(TopologyVersion, judged.version_id)
    assert (newest.version_number, newest.canvas_data) == (2, judged.canvas_data)
