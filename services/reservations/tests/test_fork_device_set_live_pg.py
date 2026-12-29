"""An edit of a reservation's devices, a fork save, and a prune, in the orders in which they
can reach cabling, over both services' real routes (RES-FORK-27, RES-FORK-28, TOPO-ORDER-3).

Reservations runs here, on a scratch ledger; cabling is a process of its own on a scratch
schema (`_cabling_process.py`). A save is held in cabling by a lock on its cable table,
which it reads before it takes the fork's row; a prune or an answer is held back where
reservations sends it. A wait is seen in `pg_stat_activity`, never assumed from a sleep.
"""

import asyncio
import json
import re
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from app.config import settings
from app.database import get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.reservation import (
    Reservation,
    ReservationDevice,
    ReservationStatus,
    TopologyType,
)
from app.routers.reservations import bearer_scheme
from app.services import reservation_service as svc
from app.tasks.expiration import _run_pending_prune_reconcile
from herd_common.fork_device_set import FORK_DEVICE_SET_CHANGED_ERROR
from herd_common.pg_live_suite import pg_live_target
from sqlalchemy import delete, select, text

from tests._cabling_process import cabling_process
from tests._harness import override_bearer
from tests._scratch_ledger import scratch_ledger

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture(autouse=True)
def _edits_tell_cabling(edits_tell_cabling):
    """Every edit here makes its call to cabling (conftest.py stubs it elsewhere)."""


SVC = "app.services.reservation_service"
OWNER = uuid.uuid4()
LIMIT = 20.0


def _record(device_id) -> dict:
    return {
        "id": str(device_id),
        "name": "d",
        "status": "AVAILABLE",
        "topology_type": "PHYSICAL",
        "template_id": str(uuid.uuid4()),
        "exclusive": True,
    }


class Bench:
    """One ACTIVE reservation of A, B, and C, with a cable between each two, and its fork."""

    def __init__(self, ledger, cabling, client):
        self.ledger, self.cabling, self.client = ledger, cabling, client
        self.rid = uuid.uuid4()
        self.devices = {name: uuid.uuid4() for name in "ABC"}
        self._names = {device: name for name, device in self.devices.items()}
        self._started: list[asyncio.Task] = []

    async def make(self):
        now = datetime.now(timezone.utc)
        async with self.cabling.engine.begin() as conn:
            for x, y in ("AB", "AC", "BC"):
                await conn.execute(
                    text(
                        "INSERT INTO connections (id, device_a_id, port_a, device_b_id, port_b,"
                        " connection_type, sharing, created_by) VALUES (:id, :a, :pa, :b, :pb,"
                        " 'ethernet', 'exclusive', 't')"
                    ),
                    {
                        "id": uuid.uuid4(),
                        "a": self.devices[x],
                        "pa": f"to-{y}",
                        "b": self.devices[y],
                        "pb": f"to-{x}",
                    },
                )
        async with self.ledger.sessions() as db:
            row = Reservation(
                id=self.rid,
                user_id=OWNER,
                topology_type=TopologyType.PHYSICAL,
                purpose="t",
                start_time=now - timedelta(hours=1),
                end_time=now + timedelta(hours=2),
                status=ReservationStatus.ACTIVE,
            )
            row.add_devices(self.devices.values(), {})
            db.add(row)
            await db.commit()
        await svc._lazy_create_reservation_fork(self.rid, None, str(OWNER))
        saved = await self.save("AB", "AC")
        assert saved.status_code == 200, saved.text
        return self

    def start(self, call) -> asyncio.Task:
        task = asyncio.create_task(call)
        self._started.append(task)
        return task

    async def end(self):
        for task in self._started:
            task.cancel()
        await asyncio.gather(*self._started, return_exceptions=True)

    async def save(self, *lines, alone=""):
        drawn = sorted({name for line in (*lines, alone) for name in line})
        canvas = {
            "nodes": [
                {"id": n, "type": "device", "data": {"device": {"id": str(self.devices[n])}}}
                for n in drawn
            ],
            "edges": [{"id": line, "source": line[0], "target": line[1]} for line in lines],
        }
        return await self.client.post(f"/{self.rid}/fork/save", json={"canvas_data": canvas})

    async def edit(self, names: str):
        body = {"device_ids": [str(self.devices[n]) for n in names]}
        return await self.client.patch(f"/{self.rid}", json=body)

    async def tick(self):
        await _run_pending_prune_reconcile()

    async def held(self) -> str:
        async with self.ledger.sessions() as db:
            found = await db.execute(
                select(ReservationDevice.device_id).where(
                    ReservationDevice.reservation_id == self.rid
                )
            )
            return "".join(sorted(self._names[d] for d in found.scalars()))

    async def owed(self) -> str:
        async with self.ledger.sessions() as db:
            stored = await db.scalar(
                select(Reservation.pending_fork_prune_device_ids).where(Reservation.id == self.rid)
            )
            return "".join(sorted(self._names[uuid.UUID(d)] for d in stored or []))

    async def number(self) -> int:
        async with self.ledger.sessions() as db:
            return await db.scalar(
                select(Reservation.device_set_number).where(Reservation.id == self.rid)
            )

    async def wired(self) -> list[str]:
        async with self.cabling.engine.connect() as conn:
            rows = await conn.execute(text("SELECT device_a_id, device_b_id FROM fork_connections"))
            return sorted("".join(sorted((self._names[a], self._names[b]))) for a, b in rows)

    async def told(self) -> int:
        async with self.cabling.engine.connect() as conn:
            return await conn.scalar(
                text("SELECT number FROM fork_device_sets WHERE reservation_id = :r"),
                {"r": self.rid},
            )

    @asynccontextmanager
    async def saves_held_in_cabling(self):
        async with self.cabling.engine.connect() as holder:
            await holder.execute(text("LOCK TABLE connections IN ACCESS EXCLUSIVE MODE"))
            yield
            await holder.rollback()

    async def one_waits_for_the_cables(self, task: asyncio.Task):
        """Until a connection waits for a lock on this test's own cable table."""
        query = text(
            "SELECT count(*) FROM pg_locks l JOIN pg_class c ON c.oid = l.relation"
            " JOIN pg_namespace n ON n.oid = c.relnamespace"
            " WHERE n.nspname = :s AND c.relname = 'connections' AND NOT l.granted"
        )

        async def seen():
            while True:
                assert not task.done(), f"it did not wait: {task}"
                async with self.ledger.sessions() as db:
                    if await db.scalar(query, {"s": self.cabling.schema_name}):
                        return
                await asyncio.sleep(0.02)

        await asyncio.wait_for(seen(), LIMIT)


@pytest.fixture
async def bench(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "internal_api_token", "a-token-of-the-live-suite")

    async def fetch(ids, *_args, **_kwargs):
        return [_record(d) for d in ids]

    async with (
        scratch_ledger(PG_DSN, "fork_device_set") as ledger,
        cabling_process(PG_DSN, tmp_path / "cabling.log") as cabling,
    ):
        monkeypatch.setattr(settings, "cabling_service_url", cabling.url)

        async def _get_db():
            async with ledger.sessions() as session:
                yield session

        app.dependency_overrides[get_db] = _get_db
        app.dependency_overrides[bearer_scheme] = override_bearer
        app.dependency_overrides[get_current_user_payload] = lambda: {
            "sub": str(OWNER),
            "username": "u",
            "role": "admin",
        }
        transport = httpx.ASGITransport(app=app)
        with (
            patch(f"{SVC}._fetch_devices", new=fetch),
            patch(f"{SVC}._fetch_devices_best_effort", new=fetch),
            patch(f"{SVC}._update_device_statuses", new=AsyncMock()),
            patch(f"{SVC}.AsyncSessionLocal", new=ledger.sessions),
            patch("app.services.fork_device_set.AsyncSessionLocal", new=ledger.sessions),
            patch("app.tasks.expiration.AsyncSessionLocal", new=ledger.sessions),
            patch("herd_common.retry.asyncio.sleep", new=AsyncMock()),
        ):
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                made = Bench(ledger, cabling, client)
                try:
                    yield await made.make()
                finally:
                    await made.end()


class HeldBack:
    """Takes the calls whose path ends so out of reservations' hands: the caller is told
    that cabling did not answer, and `land()` sends the first of them on later. With
    `answer_lost` the call goes through and only its answer is lost."""

    def __init__(self, path_end: str, *, answer_lost: bool = False):
        self.calls: list[tuple] = []
        self._real = svc._cabling_fork_call

        async def call(method, path, json_body=None, **kwargs):
            if not path.endswith(path_end):
                return await self._real(method, path, json_body, **kwargs)
            self.calls.append((method, path, json_body))
            if answer_lost:
                await self._real(method, path, json_body, **kwargs)
            raise svc.unreachable("cabling", httpx.ReadTimeout("no answer in time"))

        self._patch = patch(f"{SVC}._cabling_fork_call", new=call)

    def __enter__(self):
        self._patch.start()
        return self

    def __exit__(self, *_exc):
        self._patch.stop()

    async def land(self) -> httpx.Response:
        return await self._real(*self.calls[0])


async def test_a_save_under_way_during_an_edit_is_judged_by_the_devices_after_it(bench):
    async with bench.saves_held_in_cabling():
        save = bench.start(bench.save("AB", "AC", "BC"))
        await bench.one_waits_for_the_cables(save)
        edited = await asyncio.wait_for(bench.edit("AB"), LIMIT)
        assert edited.status_code == 200, edited.text
        assert (await bench.held(), await bench.wired()) == ("AB", ["AB"])
    answer = await asyncio.wait_for(save, LIMIT)
    assert (answer.status_code, answer.json()) == (
        409,
        {
            "detail": {
                "error": "fork_device_not_member",
                "device_ids": [str(bench.devices["C"])],
            }
        },
    )
    assert await bench.wired() == ["AB"]


async def test_a_save_under_way_during_an_edit_is_stored_when_the_devices_after_it_allow_it(
    bench,
):
    """The page is told nothing of it: the save is sent again for the new set."""
    async with bench.saves_held_in_cabling():
        save = bench.start(bench.save("AB"))
        await bench.one_waits_for_the_cables(save)
        assert (await asyncio.wait_for(bench.edit("AB"), LIMIT)).status_code == 200
    answer = await asyncio.wait_for(save, LIMIT)
    assert answer.status_code == 200, answer.text
    assert (await bench.held(), await bench.wired()) == ("AB", ["AB"])


async def test_a_prune_that_arrives_after_its_device_was_added_back_changes_nothing(bench):
    with HeldBack("/prune-devices") as prune:
        assert (await bench.edit("AB")).status_code == 200
        assert (await bench.held(), await bench.owed()) == ("AB", "C")
    assert (await bench.edit("ABC")).status_code == 200
    late = await prune.land()
    assert (late.status_code, late.json()["detail"]["error"]) == (
        409,
        FORK_DEVICE_SET_CHANGED_ERROR,
    )
    await bench.tick()
    assert (await bench.held(), await bench.owed()) == ("ABC", "")
    assert await bench.wired() == ["AB", "AC"]


@pytest.mark.parametrize("edit", ["AB", "ABC", "AC"])
async def test_an_edit_cabling_was_told_of_and_that_changed_nothing_holds_nothing_back(bench, edit):
    """Its number is one the reservation never had. What comes next goes past it: a save, a
    prune that is owed, and an edit, whatever it changes."""
    with HeldBack("/prune-devices"):
        assert (await bench.edit("AB")).status_code == 200
    before = await bench.number()
    with HeldBack("/device-set", answer_lost=True):
        # One device joins and one leaves, which raises the number twice.
        refused = await bench.edit("AC")
    assert (refused.status_code, refused.json()) == (
        503,
        {"detail": "Failed to contact cabling service: ReadTimeout"},
    )
    assert (await bench.held(), await bench.owed(), await bench.number()) == ("AB", "C", before)
    assert await bench.told() > before

    if edit != "AB":
        assert (await bench.edit(edit)).status_code == 200
        await bench.tick()
        gone = {"ABC": "", "AC": "B"}[edit]
        assert (await bench.held(), await bench.owed()) == (edit, "")
        assert not [line for line in await bench.wired() if set(line) & set(gone)]
        return
    saved = await bench.save("AB")
    assert saved.status_code == 200, saved.text
    await bench.tick()
    assert (await bench.owed(), await bench.wired()) == ("", ["AB"])
    assert await bench.number() == await bench.told()


async def test_two_attempts_at_one_prune_settle_it(bench):
    with HeldBack("/prune-devices") as prune:
        assert (await bench.edit("AB")).status_code == 200
    await asyncio.wait_for(asyncio.gather(bench.tick(), bench.tick()), LIMIT)
    assert (await bench.owed(), await bench.wired()) == ("", ["AB"])
    late = await prune.land()
    assert (late.status_code, late.json()["changed"]) == (200, False)


async def test_an_edit_waits_for_cabling_to_answer_and_is_made_once_it_does(bench):
    bench.cabling.stop()
    refused = await bench.edit("AB")
    assert (refused.status_code, refused.json()) == (
        503,
        {"detail": "Failed to contact cabling service: ConnectError"},
    )
    assert (await bench.held(), await bench.owed(), await bench.wired()) == (
        "ABC",
        "",
        ["AB", "AC"],
    )
    await bench.cabling.start()
    assert (await bench.edit("AB")).status_code == 200
    assert (await bench.held(), await bench.owed(), await bench.wired()) == ("AB", "", ["AB"])


async def test_a_create_under_way_during_an_edit_is_sent_again_for_the_devices_after_it(bench):
    """The first fork of another reservation, whose create reads no parent."""
    other = Bench(bench.ledger, bench.cabling, bench.client)
    now = datetime.now(timezone.utc)
    async with bench.ledger.sessions() as db:
        row = Reservation(
            id=other.rid,
            user_id=OWNER,
            topology_type=TopologyType.PHYSICAL,
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=2),
            status=ReservationStatus.ACTIVE,
        )
        row.add_devices(other.devices.values(), {})
        db.add(row)
        await db.commit()
    real, sent, edited = svc._cabling_fork_call, [], []

    async def after_an_edit(method, path, json_body=None, **kwargs):
        if path != "/internal/forks":
            return await real(method, path, json_body, **kwargs)
        if not edited:
            edited.append(await asyncio.wait_for(other.edit("AB"), LIMIT))
        answer = await real(method, path, json_body, **kwargs)
        sent.append((sorted(json_body["member_device_ids"]), answer.status_code))
        return answer

    with patch(f"{SVC}._cabling_fork_call", new=after_an_edit):
        await svc._lazy_create_reservation_fork(other.rid, None, str(OWNER))
    ids = {n: str(d) for n, d in other.devices.items()}
    assert edited[0].status_code == 200, edited[0].text
    assert sent == [
        (sorted(ids.values()), 409),
        (sorted([ids["A"], ids["B"]]), 201),
    ]


async def test_a_save_that_draws_a_device_an_edit_added_meanwhile_is_judged_by_the_devices_after_it(
    bench,
):
    """It is sent for the set before the edit first, and then for the one after it."""
    assert (await bench.edit("AB")).status_code == 200
    real, edited = svc._cabling_fork_call, []

    async def after_an_edit(method, path, json_body=None, **kwargs):
        if path.endswith("/save") and not edited:
            edited.append(await asyncio.wait_for(bench.edit("ABC"), LIMIT))
        return await real(method, path, json_body, **kwargs)

    with patch("app.routers.reservations._cabling_fork_call", new=after_an_edit):
        answer = await bench.save("AB", "AC")
    assert edited[0].status_code == 200, edited[0].text
    assert answer.status_code == 200, answer.text
    assert (await bench.held(), await bench.wired()) == ("ABC", ["AB", "AC"])


async def test_a_create_whose_topology_draws_a_device_an_edit_added_meanwhile_makes_the_fork(
    bench,
):
    """No refusal is recorded, and the sweep has nothing left to ask."""
    ids = {n: str(d) for n, d in bench.devices.items()}
    drawn = {
        "nodes": [
            {"id": n, "type": "device", "data": {"device": {"id": ids[n]}}} for n in ("B", "C")
        ],
        "edges": [{"id": "BC", "source": "B", "target": "C"}],
    }
    topology = uuid.uuid4()
    async with bench.cabling.engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO topologies (id, name, created_by, canvas_data)"
                " VALUES (:id, 't', :by, CAST(:canvas AS json))"
            ),
            {"id": topology, "by": OWNER, "canvas": json.dumps(drawn)},
        )
    other = Bench(bench.ledger, bench.cabling, bench.client)
    other.devices, other._names = bench.devices, bench._names
    now = datetime.now(timezone.utc)
    async with bench.ledger.sessions() as db:
        # Nothing else holds the three devices.
        await db.execute(
            delete(ReservationDevice).where(ReservationDevice.reservation_id == bench.rid)
        )
        row = Reservation(
            id=other.rid,
            user_id=OWNER,
            topology_type=TopologyType.PHYSICAL,
            topology_id=topology,
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=2),
            status=ReservationStatus.ACTIVE,
        )
        row.add_devices([bench.devices["B"]], {})
        db.add(row)
        await db.commit()
    real, edited = httpx.AsyncClient.post, []

    async def after_an_edit(self, url, **kwargs):
        if url.endswith("/internal/forks") and not edited:
            edited.append(await asyncio.wait_for(other.edit("BC"), LIMIT))
        return await real(self, url, **kwargs)

    with patch("httpx.AsyncClient.post", new=after_an_edit):
        assert await svc._create_reservation_fork_best_effort(other.rid, topology, str(OWNER))
    assert edited[0].status_code == 200, edited[0].text
    assert not svc.is_fork_membership_refused(other.rid)
    async with bench.ledger.sessions() as db:
        kept = await db.get(Reservation, other.rid)
        assert (kept.wiring_refusal_record, await other.held()) == (None, "BC")
    async with bench.cabling.engine.connect() as conn:
        made = "SELECT count(*) FROM reservation_fork WHERE reservation_id = :r"
        assert await conn.scalar(text(made), {"r": other.rid}) == 1


def _housekeeping(ledger_schema: str, cabling_schema: str) -> list[str]:
    """The three queries of the operations runbook, on this suite's two schemas."""
    runbook = (Path(__file__).resolve().parents[3] / "docs" / "OPERATIONS.md").read_text()
    section = runbook.split("### Wires of devices a reservation no longer holds", 1)[1]
    section = section.split("\n## ", 1)[0]
    queries = re.findall(r"```sql\n(.*?);\n```", section, re.S)
    for name, schema in (("reservations", ledger_schema), ("cabling", cabling_schema)):
        queries = [re.sub(rf"\b{name}\.(?=[a-z])", f'"{schema}".', q) for q in queries]
    return [q.replace(":", r"\:") for q in queries]


async def test_the_housekeeping_queries_keep_what_an_edit_beside_them_owes(bench):
    """The second waits for an edit under way and adds to what that edit left owed."""
    find, release, owed = _housekeeping(bench.ledger.schema_name, bench.cabling.schema_name)
    leave = delete(ReservationDevice).where(ReservationDevice.reservation_id == bench.rid)
    c, b = (str(bench.devices[n]) for n in "CB")
    async with bench.ledger.sessions() as db:
        assert (await db.execute(text(find))).all() == []
        await db.execute(leave.where(ReservationDevice.device_id == bench.devices["C"]))
        await db.commit()
        assert [str(row.device_id) for row in await db.execute(text(find))] == [c]

    async def run():
        async with bench.ledger.sessions() as db:
            await db.execute(text(release))
            await db.commit()

    async with bench.ledger.sessions() as edit:
        row = await edit.get(Reservation, bench.rid, with_for_update=True)
        row.pending_fork_prune_device_ids = [b]
        await edit.execute(leave.where(ReservationDevice.device_id == bench.devices["B"]))
        await edit.flush()
        beside = bench.start(run())
        waiting = text(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
            " AND wait_event_type = 'Lock' AND query LIKE 'WITH latest%'"
        )
        async with asyncio.timeout(LIMIT):
            while not await edit.scalar(waiting):
                await edit.execute(text("SELECT pg_stat_clear_snapshot()"))
                await asyncio.sleep(0.02)
        await edit.commit()
    await asyncio.wait_for(beside, LIMIT)
    assert await bench.owed() == "BC"
    async with bench.ledger.sessions() as db:
        assert (await db.execute(text(find))).all() == []
        assert [row.id for row in await db.execute(text(owed))] == [bench.rid]
        await db.rollback()
        await bench.tick()
        assert (await bench.owed(), await bench.wired()) == ("", [])
        assert (await db.execute(text(find))).all() == (await db.execute(text(owed))).all() == []


async def test_a_device_drawn_with_no_wire_is_listed_with_nothing_to_release(bench):
    """A release of nothing saves no version, so the canvas draws the device still."""
    find, release, owed = _housekeeping(bench.ledger.schema_name, bench.cabling.schema_name)
    assert (await bench.save("AB", alone="C")).status_code == 200
    assert (await bench.edit("AB")).status_code == 200
    for _ in range(2):
        assert (await bench.owed(), await bench.wired()) == ("", ["AB"])
        async with bench.ledger.sessions() as db:
            [row] = await db.execute(text(find))
            assert (row.device_id, row.wires, row.routes) == (str(bench.devices["C"]), 0, 0)
            await db.execute(text(release))
            await db.commit()
            assert (await db.execute(text(find))).all() == []
            assert len((await db.execute(text(owed))).all()) == 1
        await bench.tick()
