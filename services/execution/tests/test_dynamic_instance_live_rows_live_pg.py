"""Postgres-live proof of execution's count of live dynamic-instance ledger rows and of
the retire of a row no recipe step ran for (issues #2004 and #2005; DYN-HOLD-1,
DYN-HOLD-4).

On the real `execution.dynamic_instances` table, beside the rows a used gate schema
already holds:

  - `count_live_rows` counts exactly this test's CREATING and ACTIVE rows of a template,
    or of a hypervisor, never its DESTROYED rows and never a foreign row, seeded live
    and DESTROYED on other templates and hypervisors;
  - the migration's two partial indexes exist with the live predicate, and the count's
    query, as a prepared statement under a forced generic plan, is planned on one of
    those partial indexes, so it never reads the table's DESTROYED history;
  - `retire_unstarted` retires a CREATING row with no ref and no device, and leaves
    every other of the twelve shapes of status x ref x device (`RETIRE_SHAPES`) as it
    was, and every other row of the lab with it.

Used ledger (issue #819 and docs/specs/TESTING.md): random template, hypervisor, request,
and reservation ids; foreign rows seeded under other random ids; every row this test
does not own snapshotted before and after and unchanged; its own and its seeded rows
deleted in a finally.

Connections set search_path to the execution schema and a 5 s lock_timeout. Env
contract identical to the other execution live-pg suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED; herd_common.pg_live_suite).
"""

from __future__ import annotations

import itertools
import uuid

import pytest
from app.models.dynamic_instance import LIVE_PREDICATE, DynamicInstance
from app.services.dynamic_instance_service import count_live_rows, retire_unstarted
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import delete, event, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")

EXECUTION_SCHEMA = "execution"
INDEXES = {
    "ix_dynamic_instances_live_template": "template_id",
    "ix_dynamic_instances_live_hypervisor": "hypervisor_id",
}

# (status, instance_ref, has device)
SHAPES = [
    ("CREATING", None, False),
    ("CREATING", "vm-1", False),
    ("ACTIVE", "vm-2", True),
    ("ACTIVE", "vm-3", False),
    ("DESTROYED", "vm-4", False),
    ("DESTROYED", None, False),
]

# Every (status, instance_ref, has device) a retire can meet: the full product.
RETIRE_SHAPES = list(
    itertools.product(("CREATING", "ACTIVE", "DESTROYED"), (None, "vm-r"), (False, True))
)


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def session_factory():
    engine = create_async_engine(
        PG_DSN,
        connect_args={"server_settings": {"search_path": EXECUTION_SCHEMA, "lock_timeout": "5s"}},
    )
    await assert_connected_schema(engine, EXECUTION_SCHEMA)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _seed(session_factory, template_id, hypervisor_id, shapes) -> list[uuid.UUID]:
    request_ids = []
    async with session_factory() as s:
        for status, ref, has_device in shapes:
            request_ids.append(uuid.uuid4())
            s.add(
                DynamicInstance(
                    request_id=request_ids[-1],
                    reservation_id=uuid.uuid4(),
                    template_id=template_id,
                    hypervisor_id=hypervisor_id,
                    device_id=uuid.uuid4() if has_device else None,
                    instance_ref=ref,
                    status=status,
                )
            )
        await s.commit()
    return request_ids


async def _snapshot(session_factory, exclude) -> dict:
    async with session_factory() as s:
        rows = (await s.execute(select(DynamicInstance))).scalars().all()
        return {
            r.request_id: (r.template_id, r.hypervisor_id, r.status, r.instance_ref, r.device_id)
            for r in rows
            if r.request_id not in exclude
        }


@pytest.fixture
async def lab(session_factory):
    """This test's template and hypervisor with a row in every shape; foreign rows in
    every shape on another template on the same hypervisor, the same template's id on
    another hypervisor is never used (ids are random), and another template and
    hypervisor."""
    own = {"template": uuid.uuid4(), "hypervisor": uuid.uuid4(), "rows": []}
    foreign_template, foreign_hypervisor = uuid.uuid4(), uuid.uuid4()
    foreign = []
    foreign += await _seed(session_factory, foreign_template, own["hypervisor"], SHAPES)
    foreign += await _seed(session_factory, foreign_template, foreign_hypervisor, SHAPES)
    own["rows"] += await _seed(session_factory, own["template"], own["hypervisor"], SHAPES)
    own["foreign_template"] = foreign_template
    try:
        before = await _snapshot(session_factory, set(own["rows"]))
        assert set(foreign) <= set(before)
        try:
            yield own
        finally:
            after = await _snapshot(session_factory, set(own["rows"]))
            async with session_factory() as s:
                await s.execute(
                    delete(DynamicInstance).where(DynamicInstance.request_id.in_(own["rows"]))
                )
                await s.commit()
            assert after == before
    finally:
        async with session_factory() as s:
            await s.execute(delete(DynamicInstance).where(DynamicInstance.request_id.in_(foreign)))
            await s.commit()


async def test_the_count_is_exactly_the_live_rows_of_the_key(session_factory, lab):
    live = sum(1 for status, _r, _d in SHAPES if status != "DESTROYED")
    async with session_factory() as s:
        assert await count_live_rows(s, template_id=lab["template"]) == live
        # The hypervisor also carries the foreign template's live rows.
        assert await count_live_rows(s, hypervisor_id=lab["hypervisor"]) == 2 * live
        assert await count_live_rows(s, template_id=lab["foreign_template"]) == 2 * live
        assert await count_live_rows(s, template_id=uuid.uuid4()) == 0


async def test_the_partial_indexes_hold_the_live_predicate(session_factory):
    async with session_factory() as s:
        rows = (
            await s.execute(
                text(
                    "SELECT indexname, indexdef FROM pg_indexes "
                    "WHERE schemaname = :schema AND tablename = 'dynamic_instances'"
                ),
                {"schema": EXECUTION_SCHEMA},
            )
        ).all()
    defs = {name: definition for name, definition in rows}
    for name, column in INDEXES.items():
        definition = defs[name]
        assert f"({column})" in definition, definition
        # Postgres renders IN as `= ANY (ARRAY[...])`.
        assert "WHERE" in definition and "'CREATING'" in definition and "'ACTIVE'" in definition
        assert "DESTROYED" not in definition
    assert LIVE_PREDICATE == "status IN ('CREATING', 'ACTIVE')"


@pytest.mark.parametrize("key", ["template_id", "hypervisor_id"])
async def test_the_count_statement_is_planned_on_the_partial_index(session_factory, lab, key):
    """The statement `count_live_rows` sends, captured from the driver, prepared with
    its parameters, and planned with the generic plan forced (`plan_cache_mode`, the
    plan a prepared statement settles on after its first five executions) and
    sequential scans disabled, so the planner must use an index whose predicate it can
    prove without the parameters' values: the plan reads one of the two partial
    live-row indexes, so it never visits a DESTROYED row. On a table this small the
    planner may scan the other key's partial index and filter by the key, which reads
    live rows only too, so either index passes. The statuses must be literals in the
    statement (`LIVE_PREDICATE`); sent as bound parameters, a generic plan cannot prove
    either index's predicate and this fails."""
    value = lab["template"] if key == "template_id" else lab["hypervisor"]
    engine = session_factory.kw["bind"]
    sent: list[tuple[str, tuple]] = []

    def _capture(conn, cursor, statement, parameters, context, executemany):
        if "count(" in statement and "dynamic_instances" in statement:
            sent.append((statement, tuple(parameters)))

    event.listen(engine.sync_engine, "before_cursor_execute", _capture)
    try:
        async with session_factory() as s:
            assert await count_live_rows(s, **{key: value}) > 0
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _capture)
    [(statement, parameters)] = sent

    name = f"live_count_{uuid.uuid4().hex}"
    async with session_factory() as s:
        await s.execute(text("SET LOCAL enable_seqscan = off"))
        await s.execute(text("SET LOCAL plan_cache_mode = force_generic_plan"))
        await s.execute(text(f"PREPARE {name} AS {statement}"))
        try:
            arguments = ", ".join(f"'{p}'" for p in parameters)
            plan = "\n".join(
                row[0]
                for row in (await s.execute(text(f"EXPLAIN EXECUTE {name}({arguments})"))).all()
            )
        finally:
            await s.execute(text(f"DEALLOCATE {name}"))
            await s.rollback()
    assert any(index in plan for index in INDEXES), plan


@pytest.mark.parametrize("shape", RETIRE_SHAPES, ids=[f"{s}-{r}-{d}" for s, r, d in RETIRE_SHAPES])
async def test_retire_unstarted_retires_only_an_unstarted_creating_row(session_factory, lab, shape):
    """A row of `shape` beside the lab's rows of every shape on the same template and
    hypervisor: only a CREATING row with no ref and no device is retired, and no other
    row of the lab changes (the foreign rows are held by the lab fixture)."""
    [request_id] = await _seed(session_factory, lab["template"], lab["hypervisor"], [shape])
    lab["rows"].append(request_id)

    async def lab_rows():
        async with session_factory() as s:
            rows = (
                await s.execute(
                    select(DynamicInstance).where(
                        DynamicInstance.request_id.in_(lab["rows"]),
                        DynamicInstance.request_id != request_id,
                    )
                )
            ).scalars()
            return sorted(
                (str(r.request_id), r.status, r.instance_ref, str(r.device_id)) for r in rows
            )

    before = await lab_rows()
    async with session_factory() as s:
        retired = await retire_unstarted(s, request_id)
    status, ref, has_device = shape
    expected = status == "CREATING" and ref is None and not has_device
    assert retired is expected
    async with session_factory() as s:
        row = (
            await s.execute(select(DynamicInstance).where(DynamicInstance.request_id == request_id))
        ).scalar_one()
    assert (row.status, row.instance_ref, row.device_id is not None) == (
        "DESTROYED" if expected else status,
        ref,
        has_device,
    )
    assert await lab_rows() == before
