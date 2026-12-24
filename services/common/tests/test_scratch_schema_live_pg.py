"""Postgres-live proof of `herd_common.pg_live_suite.scratch_schema` (issue #2245).

A live suite commits in a scratch schema so that no service of the stack whose database
the gate names can see its rows. On a real server, with a second scratch schema standing
in for the service's (it holds the same tables under the same names):

- rows committed on the yielded schema are there and nowhere else, and the schema, its
  tables, and its enum type are gone after, also when the body raised;
- two at once have schemas of their own;
- a process killed inside the body leaves its schema and the rows it committed there, and
  the stand-in holds none of them;
- tables that cannot be made leave no schema.

Env contract as in every live suite (`herd_common.pg_live_suite`, issue #1401). The suite
touches no schema but the scratch ones it makes, and drops the one the killed process
leaves.
"""

from __future__ import annotations

import asyncio
import enum
import sys
from pathlib import Path

import pytest
from herd_common.pg_live_suite import SCRATCH_PREFIX, pg_live_target, scratch_schema
from sqlalchemy import Column, Enum, Integer, MetaData, Table, func, insert, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


class State(enum.Enum):
    WAITING = "WAITING"


METADATA = MetaData()
EVENTS = Table(
    "scratch_events",
    METADATA,
    Column("id", Integer, primary_key=True),
    Column("state", Enum(State, name="scratch_state"), nullable=False),
)
CHILD_SECONDS = 60


async def _run(schema: str, *statements):
    """Send the statements on one connection in `schema`, commit, and return the last
    one's scalar."""
    engine = create_async_engine(PG_DSN, connect_args={"server_settings": {"search_path": schema}})
    try:
        async with engine.begin() as conn:
            for statement in statements:
                result = await conn.execute(statement)
            return result.scalar() if result.returns_rows else None
    finally:
        await engine.dispose()


def _row(number: int):
    return insert(EVENTS).values(id=number, state=State.WAITING)


COUNT = select(func.count()).select_from(EVENTS)


async def _left_of(name: str) -> tuple[int, int]:
    """How many schemas have this name, and how many types live in one."""
    schemas = text("SELECT count(*) FROM pg_namespace WHERE nspname = :n").bindparams(n=name)
    types = text(
        "SELECT count(*) FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace "
        "WHERE n.nspname = :n"
    ).bindparams(n=name)
    return await _run("pg_catalog", schemas), await _run("pg_catalog", types)


async def test_rows_stay_in_the_schema_and_it_is_dropped_after():
    async with scratch_schema(PG_DSN, METADATA, "stand_in") as stand_in:
        async with scratch_schema(PG_DSN, METADATA, "mine") as mine:
            assert mine.startswith(f"{SCRATCH_PREFIX}mine_")
            await _run(mine, _row(1))
            assert await _run(mine, COUNT) == 1
            assert await _run(stand_in, COUNT) == 0
            schemas, types = await _left_of(mine)
            assert schemas == 1 and types > 0
        assert await _left_of(mine) == (0, 0)
        assert await _run(stand_in, COUNT) == 0
    assert await _left_of(stand_in) == (0, 0)


async def test_it_is_dropped_when_the_body_raises():
    with pytest.raises(RuntimeError, match="the test failed"):
        async with scratch_schema(PG_DSN, METADATA, "raises") as mine:
            await _run(mine, _row(1))
            raise RuntimeError("the test failed")
    assert await _left_of(mine) == (0, 0)


async def test_two_at_once_have_schemas_of_their_own():
    both_in = asyncio.Barrier(2)

    async def one(number: int) -> tuple[str, int]:
        async with scratch_schema(PG_DSN, METADATA, "at_once") as mine:
            await _run(mine, *(_row(n) for n in range(number)))
            async with asyncio.timeout(CHILD_SECONDS):
                await both_in.wait()
            return mine, await _run(mine, COUNT)

    (first, ones), (second, twos) = await asyncio.gather(one(1), one(2))
    assert first != second
    assert (ones, twos) == (1, 2)


async def test_a_killed_process_leaves_its_rows_where_only_its_schema_holds_them():
    child = (
        "import asyncio, sys\n"
        "from tests import test_scratch_schema_live_pg as suite\n"
        "async def main():\n"
        "    async with suite.scratch_schema(sys.argv[1], suite.METADATA, 'killed') as mine:\n"
        "        suite.PG_DSN = sys.argv[1]\n"
        "        await suite._run(mine, suite._row(7))\n"
        "        print(mine, flush=True)\n"
        "        await asyncio.Event().wait()\n"
        "asyncio.run(main())\n"
    )
    async with scratch_schema(PG_DSN, METADATA, "stand_in") as stand_in:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            child,
            PG_DSN,
            cwd=Path(__file__).resolve().parents[1],
            stdout=asyncio.subprocess.PIPE,
        )
        try:
            line = await asyncio.wait_for(process.stdout.readline(), CHILD_SECONDS)
        finally:
            process.kill()
            await process.communicate()
        mine = line.decode().strip()
        assert mine.startswith(f"{SCRATCH_PREFIX}killed_"), "the child never got to its body"
        try:
            assert await _run(mine, select(EVENTS.c.id)) == 7
            assert await _run(stand_in, COUNT) == 0
        finally:
            await _run(mine, text(f'DROP SCHEMA "{mine}" CASCADE'))


async def test_tables_that_cannot_be_made_leave_no_schema():
    broken = MetaData()
    Table("t", broken, Column("id", Integer, server_default=text("no_such_function()")))
    with pytest.raises(DBAPIError, match="no_such_function"):
        async with scratch_schema(PG_DSN, broken, "broken"):
            pytest.fail("the body ran with no tables")
    like = text("SELECT count(*) FROM pg_namespace WHERE nspname LIKE 'scratch\\_broken\\_%'")
    assert await _run("pg_catalog", like) == 0
