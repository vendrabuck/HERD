"""Migration 0037 on staged runs, shared by test_recipe_runs_follow_the_field_types.py (SQLite)
and test_recipe_runs_follow_the_field_types_live_pg.py (PostgreSQL 16) (DYN-CTX-7).

`CASES` holds a run of every shape the migration's docstring names, with the output it holds
afterwards; `Stage` writes them, runs the real revision, and reads every column back.
"""

import json
import uuid
from datetime import datetime, timezone

from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.models.dynamic_instance import DynamicInstance
from app.models.execution_run import ExecutionRun
from sqlalchemy import select

from tests._migration_module import load_migration

migration = load_migration("0037_recipe_runs_follow_the_field_types")

MASK = "***REDACTED***"
SAME = object()
# Drivers by what their runs show: a recipe with a `dynamic_instance` run, one known only by
# the ledger's hypervisor its steps ran on, one no create of which succeeded, one a template
# was pointed at while its instance was there (known only by that instance device), a switch
# driver an admin once asked for a `create_instance`, which failed as the driver has none, and
# a Management driver that has a method of that name.
RECIPE, OLD_RECIPE, FAILING_RECIPE, LATER_RECIPE, SWITCH, MANAGEMENT = (
    uuid.uuid4() for _ in range(6)
)
# The hypervisor and the instance device of the ledger rows every stage holds.
HYPERVISOR, INSTANCE = uuid.uuid4(), uuid.uuid4()
NAMES = {"mgmt_ip": "10.0.0.9", "root_password": "gen-7731", "vm": {"disks": [1]}}
RULED = dict.fromkeys(NAMES, MASK)
CREATED = {"success": True, "instance_ref": "vm-1", "field_data": NAMES}
CREATED_RULED = {"success": True, "instance_ref": "vm-1", "field_data": RULED}


def _case(
    driver,
    action,
    output,
    after=SAME,
    *,
    status="SUCCESS",
    initiator="dynamic_instance",
    device=None,
):
    text = output if output is None or isinstance(output, bytes) else json.dumps(output)
    text = text.decode() if isinstance(text, bytes) else text
    return {
        "device_id": device or uuid.uuid4(),
        "driver_id": driver,
        "action": action,
        "status": status,
        "initiator": initiator,
        "output": text,
        "after": text if after is SAME else json.dumps(after),
    }


CASES = {
    "create": _case(RECIPE, "create_instance", CREATED, CREATED_RULED),
    "a create that failed": _case(
        RECIPE,
        "create_instance",
        {"success": False, "error": "quota", "field_data": NAMES},
        {"success": False, "error": "quota", "field_data": RULED},
        status="FAILED",
    ),
    "a create with no known initiator": _case(
        OLD_RECIPE,
        "create_instance",
        CREATED,
        CREATED_RULED,
        initiator="unknown",
        device=HYPERVISOR,
    ),
    "a failed create of a recipe nothing else names": _case(
        FAILING_RECIPE,
        "create_instance",
        {"success": False, "field_data": NAMES},
        {"success": False, "field_data": RULED},
        status="FAILED",
        initiator="unknown",
    ),
    "a login of a recipe that made no instance": _case(
        FAILING_RECIPE,
        "login",
        {"success": True, "field_data": NAMES},
        {"success": True, "field_data": RULED},
        initiator="unknown",
        device=HYPERVISOR,
    ),
    "status polled on an instance device, of a driver with no recipe step": _case(
        LATER_RECIPE,
        "status",
        {"reachable": True, "field_data": NAMES},
        {"reachable": True, "field_data": RULED},
        initiator="health_poll",
        device=INSTANCE,
    ),
    "destroy": _case(
        RECIPE,
        "destroy_instance",
        {"success": True, "field_data": NAMES},
        {"success": True, "field_data": RULED},
    ),
    "a failed destroy of a recipe nothing else names": _case(
        uuid.uuid4(),
        "destroy_instance",
        {"success": False, "field_data": NAMES},
        {"success": False, "field_data": RULED},
        status="FAILED",
        initiator="unknown",
    ),
    "login": _case(
        RECIPE,
        "login",
        {"success": True, "field_data": NAMES},
        {"success": True, "field_data": RULED},
    ),
    "status of an instance device, by an admin": _case(
        RECIPE,
        "status",
        {"reachable": True, "field_data": NAMES},
        {"reachable": True, "field_data": RULED},
        initiator="user",
    ),
    "status polled, of a recipe known by its hypervisor": _case(
        OLD_RECIPE,
        "status",
        {"reachable": True, "field_data": NAMES},
        {"reachable": True, "field_data": RULED},
        initiator="health_poll",
    ),
    "field_data that is a list": _case(
        RECIPE,
        "create_instance",
        {"success": True, "field_data": ["gen-7731"]},
        {"success": True, "field_data": MASK},
    ),
    "field_data that is null": _case(
        RECIPE,
        "create_instance",
        {"success": True, "field_data": None},
        {"success": True, "field_data": MASK},
    ),
    "a text answer": _case(RECIPE, "create_instance", "gen-7731", MASK),
    "a list answer": _case(RECIPE, "create_instance", [NAMES], MASK),
    "a text that is not JSON": _case(
        RECIPE, "create_instance", b'{\'field_data": "field_data"', MASK
    ),
    "an answer nested past the decoder's limit": _case(
        RECIPE, "create_instance", b'{"field_data": ' + b"[" * 200_000, MASK
    ),
    # Left as they are: a recipe's runs that hold no value under `field_data`.
    "an empty field_data": _case(RECIPE, "create_instance", {"success": True, "field_data": {}}),
    "a field_data that follows the rule": _case(RECIPE, "create_instance", CREATED_RULED),
    "a create with no field_data": _case(
        RECIPE, "create_instance", {"success": True, "instance_ref": "vm-2"}
    ),
    "field_data under another key": _case(
        RECIPE, "destroy_instance", {"success": True, "note": {"field_data": "kept"}}
    ),
    "a create with no output": _case(RECIPE, "create_instance", None, status="FAILED"),
    # Left as they are: every run of a driver that is no recipe.
    "a switch's create_instance, which it has not": _case(
        SWITCH, "create_instance", None, status="FAILED", initiator="user"
    ),
    "a switch's field_data": _case(
        SWITCH, "status", {"reachable": True, "field_data": NAMES}, initiator="user"
    ),
    "a switch's text answer": _case(SWITCH, "configure", "applied", initiator="user"),
    "a switch's wiring": _case(SWITCH, "add_to_vlan", {"success": True}, initiator="wiring"),
    "a Management driver's own create_instance": _case(
        MANAGEMENT, "create_instance", {"success": True}, initiator="user"
    ),
    "a Management driver's field_data": _case(
        MANAGEMENT, "status", {"reachable": True, "field_data": NAMES}, initiator="user"
    ),
    "a Management driver's text answer": _case(
        MANAGEMENT, "configure", "applied", initiator="user"
    ),
    "a Management driver's list answer": _case(MANAGEMENT, "backup", ["line 1"], initiator="user"),
}


class Stage:
    def __init__(self, sessions):
        self.sessions = sessions
        self.ids: dict[str, uuid.UUID] = {}

    async def seed(self, cases=None) -> None:
        async with self.sessions() as s:
            s.add(
                DynamicInstance(
                    request_id=uuid.uuid4(),
                    reservation_id=uuid.uuid4(),
                    template_id=uuid.uuid4(),
                    hypervisor_id=HYPERVISOR,
                    device_id=INSTANCE,
                    status="DESTROYED",
                )
            )
            # A create that made no device: its row names none.
            s.add(
                DynamicInstance(
                    request_id=uuid.uuid4(),
                    reservation_id=uuid.uuid4(),
                    template_id=uuid.uuid4(),
                    hypervisor_id=HYPERVISOR,
                    status="CREATING",
                )
            )
            for i, (label, case) in enumerate((cases or CASES).items()):
                self.ids[label] = uuid.uuid4()
                s.add(
                    ExecutionRun(
                        id=self.ids[label],
                        driver_sha256="sha",
                        reservation_id=uuid.uuid4() if i % 2 else None,
                        user_id=uuid.uuid4(),
                        input_params={"dry_run": False, "n": i, "field_data": "input"},
                        error=f"error {i}" if i % 2 else None,
                        duration_ms=i,
                        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
                        **{key: value for key, value in case.items() if key != "after"},
                    )
                )
            await s.commit()

    async def _run(self, step) -> None:
        def _in_operations(session):
            with Operations.context(MigrationContext.configure(session.connection())):
                step()

        async with self.sessions() as s:
            await s.run_sync(_in_operations)
            await s.commit()

    async def upgrade(self) -> None:
        await self._run(migration.upgrade)

    async def downgrade(self) -> None:
        await self._run(migration.downgrade)

    async def rows(self) -> dict[uuid.UUID, dict]:
        async with self.sessions() as s:
            found = await s.execute(select(*ExecutionRun.__table__.c))
            return {row.id: dict(row._mapping) for row in found}


async def every_shape(stage: Stage) -> None:
    """Forward, back, and forward again: each output as its case says, every other column
    and every other row as it was."""
    await stage.seed()
    before = await stage.rows()
    expected = {
        run_id: {**before[run_id], "output": CASES[label]["after"]}
        for label, run_id in stage.ids.items()
    }
    assert len(expected) == len(CASES)
    for step in (stage.upgrade, stage.downgrade, stage.upgrade):
        await step()
        assert await stage.rows() == expected


async def more_rows_than_a_batch(stage: Stage, count: int) -> None:
    await stage.seed({f"{i}": CASES["create"] for i in range(count)})
    await stage.upgrade()
    outputs = [row["output"] for row in (await stage.rows()).values()]
    assert outputs == [json.dumps(CREATED_RULED)] * count
