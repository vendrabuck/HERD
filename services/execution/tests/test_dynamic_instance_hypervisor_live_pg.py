"""Postgres-live proof that a dynamic-instance row keeps the hypervisor it names (#1976).

Invariant: a dynamic-instance ledger row names the hypervisor its instance was, or may
have been, created on, and every recipe call made for the row, create and teardown
alike, acts on that hypervisor. The template's current hypervisor names only the
hypervisor of a row being inserted. Before issue #1976 a create redelivered after an
admin pointed the template at another hypervisor read the template's new hypervisor,
created the instance there, and left the row naming the old one, which teardown then
destroyed on.

The SQLite tests in tests/test_nats_consumer_dynamic.py pin the decision at every
ledger state. Here the ledger is the real `execution.dynamic_instances` table, with
its unique request id deciding the insert race the way it does in production:

  - at every ledger state (no row, CREATING without and with an instance_ref, ACTIVE
    without and with a device, DESTROYED) a redelivered create, with the template
    now naming another hypervisor, then a teardown of the reservation: every
    execution_runs row written for the reservation is keyed on the row's hypervisor
    (the template's new one only for a request that had no row), the row's
    hypervisor_id never changes, and a live row ends DESTROYED;
  - a concurrent delivery that commits the row on the old hypervisor after this
    delivery's own reads, so this delivery's INSERT trips the real unique
    constraint: the create still acts on the winner's row hypervisor.

Inventory reads come from a stub reader; the driver load, the sandbox, the device
create and delete, the reservation re-check, and the callback are patched. Everything
from the ledger down is the real thing, including the execution_runs rows the recipe
steps write.

Used ledger (issue #819 and docs/specs/TESTING.md): this suite runs in the gate's
`_gate-pg-live-tests` phase against the gate's already-migrated, already-used
execution schema. Every test runs on random request, reservation, template, and
hypervisor ids, seeds FOREIGN rows under other random reservations (a CREATING row
with an instance_ref on the same template and old hypervisor, an ACTIVE row with a
device on the new hypervisor, and a DESTROYED row), snapshots every
dynamic_instances row it does not own before and after and asserts nothing changed,
asserts it wrote no execution_runs row for a foreign reservation, and deletes its own
and its seeded rows (and its own execution_runs rows) in a finally. It does not
snapshot all of execution_runs: that table is the append-only audit of every driver
action, and a live gate stack's own retry tick may append to it during the run.

Connections set search_path to the execution schema rather than flipping
`__table__.schema` (the reason is in test_wiring_retry_due_predicate_live_pg.py) and a
5 s lock_timeout, so a writer that waits on a lock nobody releases fails in seconds.

Env contract identical to the other execution live-pg suites:
    HERD_TEST_PG_DSN        SQLAlchemy asyncpg DSN of the database to use. Unset or
                            empty, the suite is skipped and connects to nothing; a
                            named database that does not answer skips it too.
    HERD_TEST_PG_REQUIRED   "1" (or any value not in ("", "0")) turns either skip
                            into an error at setup (herd_common.pg_live_suite).
"""

from __future__ import annotations

import uuid
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from app.models.dynamic_instance import DynamicInstance
from app.models.execution_run import ExecutionRun
from app.services import dynamic_instance_service
from app.services.nats_consumer import _execute_dynamic_teardown, _handle_provision_requested
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._upstream_stub import StubUpstreamReader

_PG = pg_live_target()
PG_DSN = _PG.dsn


pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


EXECUTION_SCHEMA = "execution"
LOCK_TIMEOUT = "5s"

SUCCESS = {"success": True, "output": {"success": True}, "error": None, "duration_ms": 1}
CREATE_OK = {
    "success": True,
    "output": {"success": True, "instance_ref": "vm-live", "field_data": {}},
    "error": None,
    "duration_ms": 1,
}


@pytest.fixture
async def pg_engine():
    engine = create_async_engine(
        PG_DSN,
        connect_args={
            "server_settings": {"search_path": EXECUTION_SCHEMA, "lock_timeout": LOCK_TIMEOUT}
        },
    )
    await assert_connected_schema(engine, EXECUTION_SCHEMA)
    yield engine
    await engine.dispose()


@pytest.fixture
def session_factory(pg_engine):
    # expire_on_commit=False mirrors herd_common.database.make_database.
    return async_sessionmaker(pg_engine, expire_on_commit=False)


def _session_ctx(session_factory):
    """A get_db_session factory of the shape the consumer expects: every session it
    opens checks out its own pooled connection."""

    class _Ctx:
        async def __aenter__(self):
            self._session = session_factory()
            return self._session

        async def __aexit__(self, *args):
            await self._session.close()

    return lambda: _Ctx()


class _Ids:
    """One test's own ids and the ids of the foreign rows it seeds."""

    def __init__(self):
        self.request_id = str(uuid.uuid4())
        self.reservation_id = str(uuid.uuid4())
        self.user_id = str(uuid.uuid4())
        self.template_id = str(uuid.uuid4())
        self.driver_id = str(uuid.uuid4())
        self.device_id = str(uuid.uuid4())
        self.row_hv = str(uuid.uuid4())
        self.moved_hv = str(uuid.uuid4())
        # Each hypervisor has its own secret, so a recipe call shows whose it was given.
        self.secret_ids = {self.row_hv: str(uuid.uuid4()), self.moved_hv: str(uuid.uuid4())}
        self.foreign_reservations = [str(uuid.uuid4()) for _ in range(3)]
        self.foreign_requests: list[str] = []

    def template(self) -> dict:
        # The template after the admin's edit: it names the moved hypervisor.
        return {
            "id": self.template_id,
            "name": "live-pg dynamic",
            "template_type": "dynamic",
            "driver_id": self.driver_id,
            "driver_sha256": "sha256live",
            "driver_filename": "recipe.zip",
            "connection_type": "Hypervisor",
            "hypervisor_id": self.moved_hv,
            "sections": [],
        }

    def hypervisor(self, hv_id: str) -> dict:
        return {
            "id": hv_id,
            "name": f"hv-{hv_id[:8]}",
            "endpoint": f"https://{hv_id}.example:8006",
            "hypervisor_type": "proxmox",
            "secret_id": self.secret_ids[hv_id],
            "enabled": True,
        }

    @staticmethod
    def credentials(hv_id: str) -> dict:
        return {"username": "root", "password": f"credential-of-{hv_id}"}

    def reader(self) -> StubUpstreamReader:
        return StubUpstreamReader(
            templates={self.template_id: self.template()},
            hypervisors={
                self.row_hv: self.hypervisor(self.row_hv),
                self.moved_hv: self.hypervisor(self.moved_hv),
            },
            secrets={
                secret_id: self.credentials(hv_id) for hv_id, secret_id in self.secret_ids.items()
            },
            client=AsyncMock(),
        )

    def event(self) -> dict:
        return {
            "event": "reservation.provision_requested",
            "reservation_id": self.reservation_id,
            "user_id": self.user_id,
            "device_ids": [],
            "dynamic_requests": [{"id": self.request_id, "template_id": self.template_id}],
            "event_id": str(uuid.uuid4()),
        }


async def _seed_foreign(session_factory, ids: _Ids) -> None:
    """Rows of other reservations a correct create and teardown never touch."""
    shapes = [
        ("CREATING", "vm-foreign-a", None, ids.row_hv),
        ("ACTIVE", "vm-foreign-b", str(uuid.uuid4()), ids.moved_hv),
        ("DESTROYED", "vm-foreign-c", None, ids.row_hv),
    ]
    async with session_factory() as db:
        for reservation_id, (status, ref, device, hv) in zip(
            ids.foreign_reservations, shapes, strict=True
        ):
            request_id = str(uuid.uuid4())
            ids.foreign_requests.append(request_id)
            db.add(
                DynamicInstance(
                    request_id=uuid.UUID(request_id),
                    reservation_id=uuid.UUID(reservation_id),
                    template_id=uuid.UUID(ids.template_id),
                    hypervisor_id=uuid.UUID(hv),
                    status=status,
                    instance_ref=ref,
                    device_id=uuid.UUID(device) if device else None,
                )
            )
        await db.commit()


async def _seed_own(session_factory, ids: _Ids, state: str) -> None:
    """REQUEST_ID's row on the old hypervisor, in the named ledger state."""
    if state == "absent":
        return
    shape = {
        "CREATING": ("CREATING", None, None),
        "CREATING with ref": ("CREATING", "vm-live", None),
        "ACTIVE without device": ("ACTIVE", "vm-live", None),
        "ACTIVE with device": ("ACTIVE", "vm-live", ids.device_id),
        "DESTROYED": ("DESTROYED", None, None),
    }[state]
    status, ref, device = shape
    async with session_factory() as db:
        db.add(
            DynamicInstance(
                request_id=uuid.UUID(ids.request_id),
                reservation_id=uuid.UUID(ids.reservation_id),
                template_id=uuid.UUID(ids.template_id),
                hypervisor_id=uuid.UUID(ids.row_hv),
                status=status,
                instance_ref=ref,
                device_id=uuid.UUID(device) if device else None,
            )
        )
        await db.commit()


def _snapshot_row(row: DynamicInstance) -> tuple:
    return (
        row.request_id,
        row.reservation_id,
        row.template_id,
        row.hypervisor_id,
        row.status,
        row.instance_ref,
        row.device_id,
        row.error,
    )


async def _foreign_snapshot(session_factory, ids: _Ids) -> dict:
    """Every dynamic_instances row this test does not own, by id."""
    async with session_factory() as db:
        rows = (
            (
                await db.execute(
                    select(DynamicInstance).where(
                        DynamicInstance.request_id != uuid.UUID(ids.request_id)
                    )
                )
            )
            .scalars()
            .all()
        )
    return {row.id: _snapshot_row(row) for row in rows}


async def _own_row(session_factory, ids: _Ids) -> DynamicInstance | None:
    async with session_factory() as db:
        return await dynamic_instance_service.get_by_request_id(db, ids.request_id)


async def _run_keys(session_factory, reservation_id: str) -> list[tuple[str, str]]:
    async with session_factory() as db:
        runs = (
            (
                await db.execute(
                    select(ExecutionRun).where(
                        ExecutionRun.reservation_id == uuid.UUID(reservation_id)
                    )
                )
            )
            .scalars()
            .all()
        )
    return sorted((run.action, str(run.device_id)) for run in runs)


async def _cleanup(session_factory, ids: _Ids) -> None:
    own_and_seeded = [uuid.UUID(r) for r in [ids.request_id, *ids.foreign_requests]]
    async with session_factory() as db:
        await db.execute(
            delete(DynamicInstance).where(DynamicInstance.request_id.in_(own_and_seeded))
        )
        await db.execute(
            delete(ExecutionRun).where(ExecutionRun.reservation_id == uuid.UUID(ids.reservation_id))
        )
        await db.commit()


def _patches(executed: list[tuple[str, str, str]], ids: _Ids) -> list:
    """Every seam but the ledger and the run rows. `executed` records each sandbox
    call as (action, the hypervisor endpoint, the credential the recipe was given)."""

    def _execute(driver_path, action, context, **kwargs):
        executed.append(
            (action, context["HERD_hypervisor_endpoint"], context["HERD_secret_password"])
        )
        return CREATE_OK if action == "create_instance" else SUCCESS

    pending = SimpleNamespace(verified=True, reported_status="PENDING_PROVISION")
    return [
        patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/r")),
        patch("app.services.driver_sandbox.execute_driver_method", side_effect=_execute),
        patch(
            "app.services.nats_consumer._create_dynamic_device",
            new=AsyncMock(return_value={"id": ids.device_id}),
        ),
        patch(
            "app.services.nats_consumer._delete_dynamic_device",
            new=AsyncMock(return_value="deleted"),
        ),
        patch(
            "app.services.nats_consumer._verify_reservation_event",
            new=AsyncMock(return_value=pending),
        ),
        patch("app.services.nats_consumer._post_provision_result_best_effort", new=AsyncMock()),
    ]


_LEDGER_STATES = [
    "absent",
    "CREATING",
    "CREATING with ref",
    "ACTIVE without device",
    "ACTIVE with device",
    "DESTROYED",
]


@pytest.mark.parametrize("state", _LEDGER_STATES)
async def test_redelivered_create_and_teardown_act_on_the_rows_hypervisor(session_factory, state):
    ids = _Ids()
    get_db = _session_ctx(session_factory)
    try:
        await _seed_foreign(session_factory, ids)
        await _seed_own(session_factory, ids, state)
        foreign_before = await _foreign_snapshot(session_factory, ids)

        executed: list[tuple[str, str, str]] = []
        with ExitStack() as stack:
            for p in _patches(executed, ids):
                stack.enter_context(p)
            await _handle_provision_requested(
                ids.event(), get_db, dedupe_key="live:1", reader=ids.reader()
            )
            await _execute_dynamic_teardown(ids.reservation_id, ids.user_id, get_db, ids.reader())

        acted_on = ids.moved_hv if state == "absent" else ids.row_hv
        create = ["login", "create_instance", "logout"]
        destroy = ["login", "destroy_instance", "logout"]
        # A finished row skips the create; a DESTROYED one is refused and is no
        # teardown candidate; every other state creates, then is torn down.
        expected_actions = {"ACTIVE with device": destroy, "DESTROYED": []}.get(
            state, create + destroy
        )
        assert [action for action, _, _ in executed] == expected_actions
        assert {(endpoint, credential) for _, endpoint, credential in executed} <= {
            (f"https://{acted_on}.example:8006", _Ids.credentials(acted_on)["password"])
        }

        runs = await _run_keys(session_factory, ids.reservation_id)
        assert sorted(action for action, _ in runs) == sorted(expected_actions)
        assert {hv for _, hv in runs} <= {acted_on}

        row = await _own_row(session_factory, ids)
        assert row is not None
        assert str(row.hypervisor_id) == acted_on
        assert row.status == "DESTROYED"

        assert await _foreign_snapshot(session_factory, ids) == foreign_before
        for reservation_id in ids.foreign_reservations:
            assert await _run_keys(session_factory, reservation_id) == []
    finally:
        await _cleanup(session_factory, ids)


async def test_a_row_another_delivery_commits_after_our_reads_keeps_its_hypervisor(
    session_factory,
):
    """This delivery finds no row (twice: its own pre-read and the insert's read) and
    reads the template's moved hypervisor; a delivery that read the template before the
    edit commits the row on the old hypervisor before this delivery's INSERT, which
    then trips the real unique constraint and re-reads the winner's row. The create
    acts on the winner's hypervisor, with that hypervisor's own credentials: its secret
    is read again too, never kept from the first read."""
    ids = _Ids()
    get_db = _session_ctx(session_factory)
    real_get = dynamic_instance_service.get_by_request_id
    count = {"n": 0}

    async def _winner_commits_after_the_second_read(db, request_id, *, reservation_id=None):
        count["n"] += 1
        found = await real_get(db, request_id, reservation_id=reservation_id)
        if count["n"] == 2:
            await _seed_own(session_factory, ids, "CREATING")
        return found

    try:
        await _seed_foreign(session_factory, ids)
        foreign_before = await _foreign_snapshot(session_factory, ids)

        executed: list[tuple[str, str, str]] = []
        reader = ids.reader()
        with ExitStack() as stack:
            for p in _patches(executed, ids):
                stack.enter_context(p)
            stack.enter_context(
                patch.object(
                    dynamic_instance_service,
                    "get_by_request_id",
                    side_effect=_winner_commits_after_the_second_read,
                )
            )
            await _handle_provision_requested(
                ids.event(), get_db, dedupe_key="live:1", reader=reader
            )

        # Pre-read, the insert's read, and the re-read after the unique violation.
        assert count["n"] == 3
        assert reader.reads_of("hypervisor") == [ids.moved_hv, ids.row_hv]
        assert reader.reads_of("secret_value") == [
            ids.secret_ids[ids.moved_hv],
            ids.secret_ids[ids.row_hv],
        ]
        row_credential = _Ids.credentials(ids.row_hv)["password"]
        assert executed == [
            (action, f"https://{ids.row_hv}.example:8006", row_credential)
            for action in ("login", "create_instance", "logout")
        ]
        runs = await _run_keys(session_factory, ids.reservation_id)
        assert {hv for _, hv in runs} == {ids.row_hv}
        row = await _own_row(session_factory, ids)
        assert (row.status, str(row.hypervisor_id)) == ("ACTIVE", ids.row_hv)

        assert await _foreign_snapshot(session_factory, ids) == foreign_before
        for reservation_id in ids.foreign_reservations:
            assert await _run_keys(session_factory, reservation_id) == []
    finally:
        await _cleanup(session_factory, ids)
