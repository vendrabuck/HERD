"""Migration 0036 on staged run histories, shared by test_joins_of_the_run_history.py
(SQLite) and test_joins_of_the_run_history_live_pg.py (PostgreSQL 16) (WIRE-LEDGER-23).

`RunHistoryStage` is `JoinStage` whose joins write no row before the switch is asked, as the
releases before 0036 made them, and `migrate()` runs the real migration on its database.
"""

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.models.execution_run import ExecutionRun
from app.models.l2_port_assignment import L2PortAssignment
from app.services import l2_join_start
from sqlalchemy import select

from tests._held_allocation_stage import P1
from tests._migration_module import load_migration
from tests._started_join_stage import JoinStage

migration = load_migration("0036_joins_of_the_run_history_have_rows")
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
WIRING = uuid.UUID(int=0)


async def _no_row_first(*_args, claims, row_id=None, **_kwargs):
    return row_id or uuid.uuid4()


class RunHistoryStage(JoinStage):
    async def migrate(self) -> None:
        def _upgrade(sync_session):
            with Operations.context(MigrationContext.configure(sync_session.connection())):
                migration.upgrade()

        async with self.sessions() as s:
            await s.run_sync(_upgrade)
            await s.commit()

    async def run_row(self, action, *, port=P1, vlan=None, res=None, at=0, took=1, **values):
        """One run that started `at` minutes after T0 and took `took` minutes (None: it never
        ended)."""
        started = T0 + timedelta(minutes=at)
        async with self.sessions() as s:
            s.add(
                ExecutionRun(
                    **{
                        "device_id": uuid.UUID(self.s1),
                        "driver_id": uuid.uuid4(),
                        "driver_sha256": "sha",
                        "action": action,
                        "user_id": WIRING,
                        "status": "SUCCESS" if took is not None else "RUNNING",
                        "reservation_id": uuid.UUID(res or self.a),
                        "port_a": port,
                        "input_params": {
                            "dry_run": False,
                            "method_kwargs": {"port": port, "vlan_id": vlan or self.vlan},
                        },
                        "initiator": "wiring",
                        "created_at": started,
                        "completed_at": None if took is None else started + timedelta(minutes=took),
                        **values,
                    }
                )
            )
            await s.commit()

    async def written(self) -> list[tuple]:
        """(port, intended, allocation, reason) of every row that is not RELEASED."""
        async with self.sessions() as s:
            rows = await s.scalars(
                select(L2PortAssignment)
                .where(L2PortAssignment.status != "RELEASED")
                .order_by(L2PortAssignment.port)
            )
            return [(r.port, r.intended, r.vlan_assignment_id, r.last_error) for r in rows]


# --- which ports are taken up: (the runs, what is written for P1) ---

JOIN, REMOVAL = migration.JOIN_REASON, migration.REMOVAL_REASON
TAKEN_UP = {
    "a_join_and_no_removal": ([("add_to_vlan", {})], True),
    "a_failed_join": ([("add_to_vlan", {"status": "FAILED"})], True),
    "a_join_that_never_ended": ([("add_to_vlan", {"took": None})], True),
    "a_retried_join": ([("add_to_vlan", {"initiator": "retry"})], True),
    "removed_since": ([("add_to_vlan", {}), ("remove_from_vlan", {"at": 5})], False),
    "removed_by_an_admin_since": (
        [("add_to_vlan", {}), ("remove_from_vlan", {"at": 5, "user_id": uuid.uuid4()})],
        False,
    ),
    "removed_through_another_reservation": (
        [("add_to_vlan", {}), ("remove_from_vlan", {"at": 5, "res": str(uuid.uuid4())})],
        False,
    ),
    "a_removal_that_failed": (
        [("add_to_vlan", {}), ("remove_from_vlan", {"at": 5, "status": "FAILED"})],
        True,
    ),
    "removed_before_the_latest_join": (
        [("add_to_vlan", {}), ("remove_from_vlan", {"at": 5}), ("add_to_vlan", {"at": 9})],
        True,
    ),
    "removed_while_the_join_may_still_land": (
        [("add_to_vlan", {"took": None}), ("remove_from_vlan", {"at": 9})],
        True,
    ),
    "removed_after_the_join_could_land": (
        [("add_to_vlan", {"took": None}), ("remove_from_vlan", {"at": 11})],
        False,
    ),
    "removed_from_another_number": (
        [("add_to_vlan", {}), ("remove_from_vlan", {"at": 5, "vlan": 999})],
        True,
    ),
    "joined_by_hand": ([("add_to_vlan", {"user_id": uuid.uuid4()})], False),
    "no_vlan_number_stored": ([("add_to_vlan", {"input_params": {"dry_run": False}})], False),
}


async def taken_up(stage: RunHistoryStage, case: str) -> None:
    runs, expected = TAKEN_UP[case]
    await stage.seed_n1()
    for action, values in runs:
        await stage.run_row(action, **values)
    await stage.migrate()
    assert await stage.written() == ([(P1, "ACTIVE", stage.n1, JOIN)] if expected else [])


async def a_port_a_row_names_is_left(stage: RunHistoryStage) -> None:
    """Its member, a pending join, an owed removal, and another reservation's member."""
    await stage.seed_n1()
    for port, status, intended in (
        ("0/1/1", "ACTIVE", "ACTIVE"),
        ("0/1/2", "FAILED", "ACTIVE"),
        ("0/1/3", "FAILED", "RELEASED"),
    ):
        await stage.seed_row(port, status=status, intended=intended)
        await stage.run_row("add_to_vlan", port=port)
        await stage.run_row("add_to_vlan", port=port, res=str(uuid.uuid4()))
    before = await stage.written()
    await stage.migrate()
    assert await stage.written() == before


async def the_direction(stage: RunHistoryStage, *, ended: bool, released: bool) -> None:
    """The newest allocation of the number is the one named; one port has none."""
    await stage.seed_n1()
    newest = await stage.allocation(stage.vlan, "RELEASED" if released else "ACTIVE", apart=True)
    await stage.run_row("add_to_vlan")
    await stage.run_row("add_to_vlan", port="0/1/9", vlan=77)
    if ended:
        await stage.freeze()
    await stage.migrate()
    joins = not ended and not released
    assert await stage.written() == [
        (P1, "ACTIVE" if joins else "RELEASED", newest, JOIN if joins else REMOVAL)
    ]
    await stage.migrate()
    assert len(await stage.written()) == 1, "a second upgrade adds nothing"


async def the_retry_finishes_the_rows(stage: RunHistoryStage, *, ended: bool) -> None:
    """A join of an earlier release whose record was refused: the port is in the number and no
    row names it. After the migration the number is not assigned to another reservation, and
    the retry removes the port, or joins it when the fork still asks for it."""
    await stage.seed_n1()
    with patch.object(l2_join_start, "start_l2_join", new=_no_row_first):
        stage.fault = "record_refused"
        await stage.step("the join", stage.save(P1))
    stage.broken_rule.clear()
    if ended:
        await stage.end()
        await stage.teardown()
    assert stage.members == {(stage.s1, P1, stage.vlan)}
    assert await stage.written() == []
    await stage.migrate()
    assert await stage.pick() != stage.vlan
    if ended:
        await stage.step("tick", stage.tick())
        assert stage.members == set()
        assert await stage.active_numbers() == []
        assert await stage.pick() == stage.vlan
        return
    assert await stage.tick(P1) == [("add_to_vlan", P1, stage.vlan)]
    assert [r[:3] for r in await stage.written()] == [(P1, "ACTIVE", stage.n1)]
    await stage.step("a save without the port", stage.save())
    assert stage.members == set()
