"""An edit of a reservation's devices and a fork save or create, in the orders in which they
can reach cabling, over both services' real routes (RES-FORK-27, RES-FORK-28, TOPO-ORDER-3).

Reservations runs here, on a scratch ledger; cabling is a process of its own on a scratch
schema (`_cabling_process.py`). A save is held in cabling by a lock on its cable table,
which it reads before it takes the fork's row. A wait
is seen in `pg_stat_activity`, never assumed from a sleep.
"""

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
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
from herd_common.pg_live_suite import pg_live_target
from sqlalchemy import select, text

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

    async def save(self, *lines):
        drawn = sorted({name for line in lines for name in line})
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

    async def wired(self) -> list[str]:
        async with self.cabling.engine.connect() as conn:
            rows = await conn.execute(text("SELECT device_a_id, device_b_id FROM fork_connections"))
            return sorted("".join(sorted((self._names[a], self._names[b]))) for a, b in rows)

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
