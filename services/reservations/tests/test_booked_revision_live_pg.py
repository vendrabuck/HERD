"""A booking that names revision N of a topology beside a save that makes N + 1, over both
services' real routes and one Postgres (RES-TOPO-7, RES-TOPO-9; issue #2427).

Reservations runs here, on a scratch ledger; cabling is a process of its own on a scratch
schema (`_cabling_process.py`). Each round has a topology, three devices, and two cables of
its own: revision 1 draws the cable from A to B, revision 2 the one from A to C, and the
booking holds all three, so only the revision tells the two states apart. A booking made is
judged by its fork: the lines drawn there, and the wires built for them.
"""

import asyncio
import json
import random
import time
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import jwt
import pytest
from app.config import settings
from app.database import get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.reservation import Reservation, ReservationStatus
from app.routers.reservations import bearer_scheme
from app.services import reservation_service as svc
from herd_common.pg_live_suite import pg_live_target
from sqlalchemy import select, text

from tests._cabling_process import CABLING_SECRET_KEY, cabling_process
from tests._harness import override_bearer
from tests._scratch_ledger import scratch_ledger

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


SVC = "app.services.reservation_service"
OWNER = str(uuid.uuid4())
# Of the race alone. Each takes some 50 ms.
ROUNDS = 100


def _record(device_id) -> dict:
    return {
        "id": str(device_id),
        "name": "d",
        "status": "AVAILABLE",
        "topology_type": "PHYSICAL",
        "exclusive": False,
    }


class Round:
    """One topology at revision 1, which draws A to B, and its two cables."""

    def __init__(self, bench: "Bench"):
        self.bench = bench
        self.a, self.b, self.c = (uuid.uuid4() for _ in range(3))
        self.topology_id = ""

    async def make(self) -> "Round":
        async with self.bench.cabling.engine.begin() as conn:
            for other, port in ((self.b, "to-b"), (self.c, "to-c")):
                await conn.execute(
                    text(
                        "INSERT INTO connections (id, device_a_id, port_a, device_b_id, port_b,"
                        " connection_type, sharing, created_by) VALUES (:id, :a, :p, :b, 'to-a',"
                        " 'ethernet', 'exclusive', 't')"
                    ),
                    {"id": uuid.uuid4(), "a": self.a, "p": port, "b": other},
                )
        made = await self.bench.editor.post("/topologies", json={"name": "Rack 4"})
        assert made.status_code == 201, made.text
        self.topology_id = made.json()["id"]
        saved = await self.save(0, "ab")
        assert (saved.status_code, saved.json()["revision"]) == (200, 1), saved.text
        return self

    async def save(self, revision: int, line: str) -> httpx.Response:
        ends = {"a": self.a, "b": self.b, "c": self.c}
        canvas = {
            "nodes": [
                {"id": n, "type": "device", "data": {"device": {"id": str(ends[n])}}} for n in line
            ],
            "edges": [{"id": line, "source": line[0], "target": line[1]}],
        }
        return await self.bench.editor.put(
            f"/topologies/{self.topology_id}",
            json={"canvas_data": canvas, "expected_revision": revision},
        )

    async def book(self, **fields) -> httpx.Response:
        now = datetime.now(timezone.utc)
        body = {
            "device_ids": [str(d) for d in (self.a, self.b, self.c)],
            "topology_id": self.topology_id,
            "start_time": now.isoformat(),
            "end_time": (now + timedelta(hours=1)).isoformat(),
            **fields,
        }
        return await self.bench.booker.post("/", json=body)

    async def booked(self) -> list[Reservation]:
        async with self.bench.ledger.sessions() as db:
            rows = await db.execute(
                select(Reservation).where(Reservation.topology_id == uuid.UUID(self.topology_id))
            )
            return list(rows.scalars())

    async def drawn(self, reservation_id: uuid.UUID) -> tuple[list[str], list[str]]:
        """The lines on the reservation's drawing, and the wires built for them."""
        async with self.bench.cabling.engine.connect() as conn:
            canvas, fork_id = (
                await conn.execute(
                    text("SELECT canvas_data, id FROM reservation_fork WHERE reservation_id = :r"),
                    {"r": reservation_id},
                )
            ).one()
            wires = await conn.execute(
                text("SELECT edge_key FROM fork_connections WHERE fork_id = :f"), {"f": fork_id}
            )
            return [edge["id"] for edge in canvas["edges"]], [row.edge_key for row in wires]

    async def outcome(self, answer: httpx.Response) -> str:
        """`booked` or `refused`, after checking that what stands is what the answer says."""
        rows = await self.booked()
        if answer.status_code == 409:
            assert answer.json()["detail"]["error"] == "topology_changed"
            assert answer.json()["detail"]["current_revision"] == 2
            assert rows == []
            return "refused"
        assert answer.status_code == 201, answer.text
        (row,) = rows
        assert row.status == ReservationStatus.ACTIVE
        assert await self.drawn(row.id) == (["ab"], ["ab"]), "the drawing is not revision 1's"
        return "booked"


class Bench:
    def __init__(self, ledger, cabling, editor, booker):
        self.ledger, self.cabling, self.editor, self.booker = ledger, cabling, editor, booker


@pytest.fixture
async def bench(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "internal_api_token", "a-token-of-the-live-suite")

    async def fetch(ids, *_args, **_kwargs):
        return [_record(d) for d in ids]

    async with (
        scratch_ledger(PG_DSN, "booked_revision") as ledger,
        cabling_process(PG_DSN, tmp_path / "cabling.log") as cabling,
    ):
        monkeypatch.setattr(settings, "cabling_service_url", cabling.url)

        async def _get_db():
            async with ledger.sessions() as session:
                yield session

        app.dependency_overrides[get_db] = _get_db
        app.dependency_overrides[bearer_scheme] = override_bearer
        who = {"sub": OWNER, "username": "u", "role": "admin"}
        app.dependency_overrides[get_current_user_payload] = lambda: who
        claims = {**who, "type": "access", "exp": int(time.time()) + 3600}
        token = jwt.encode(claims, CABLING_SECRET_KEY, algorithm="HS256")
        with (
            patch(f"{SVC}._fetch_devices", new=fetch),
            patch(f"{SVC}.AsyncSessionLocal", new=ledger.sessions),
            patch("app.services.fork_device_set.AsyncSessionLocal", new=ledger.sessions),
        ):
            async with (
                httpx.AsyncClient(
                    base_url=cabling.url, headers={"Authorization": f"Bearer {token}"}, timeout=30
                ) as editor,
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as booker,
            ):
                yield Bench(ledger, cabling, editor, booker)


async def test_a_save_that_landed_first_refuses_the_booking(bench):
    made = await Round(bench).make()
    assert (await made.save(1, "ac")).status_code == 200
    assert await made.outcome(await made.book(topology_revision=1)) == "refused"
    # The caller reads again and books what the topology holds now.
    again = await made.book(topology_revision=2)
    assert again.status_code == 201, again.text
    assert await made.drawn(uuid.UUID(again.json()["id"])) == (["ac"], ["ac"])


@pytest.mark.parametrize("named", [{"topology_revision": 1}, {}], ids=["named", "not named"])
async def test_a_save_between_the_judgment_and_the_fork(bench, named):
    """The booking was judged at revision 1 and is committed. With the revision named, its
    drawing is revision 1's; without, the topology's newest, as before."""
    made = await Round(bench).make()
    real = svc._create_reservation_fork_best_effort

    async def saved_first(*args, **kwargs):
        assert (await made.save(1, "ac")).status_code == 200
        return await real(*args, **kwargs)

    with patch(f"{SVC}._create_reservation_fork_best_effort", new=saved_first):
        answer = await made.book(**named)
    assert answer.status_code == 201, answer.text
    line = "ab" if named else "ac"
    assert await made.drawn(uuid.UUID(answer.json()["id"])) == ([line], [line])


async def test_a_topology_deleted_first_refuses_the_booking(bench):
    made = await Round(bench).make()
    async with bench.cabling.engine.begin() as conn:
        await conn.execute(text("DELETE FROM topologies WHERE id = :t"), {"t": made.topology_id})
    answer = await made.book(topology_revision=1)
    assert (answer.status_code, answer.json()["detail"]["error"]) == (409, "topology_gone")
    assert await made.booked() == []


async def test_a_save_and_a_booking_at_the_same_moment(bench):
    """Whichever wins, a reservation that was made for revision 1 holds revision 1's lines. The
    save is sent from 20 ms before the booking to 60 ms after it, so it lands before the
    judgment, between it and the fork, and after both; both ends must be seen."""
    dice = random.Random(2427)
    seen: Counter[str] = Counter()

    async def later(seconds: float, call):
        await asyncio.sleep(seconds)
        return await call

    for _ in range(ROUNDS):
        made = await Round(bench).make()
        after = dice.uniform(-0.02, 0.06)
        answer, saved = await asyncio.gather(
            later(max(0.0, -after), made.book(topology_revision=1)),
            later(max(0.0, after), made.save(1, "ac")),
        )
        assert saved.status_code == 200, saved.text
        seen[await made.outcome(answer)] += 1
    print(json.dumps({"rounds": ROUNDS, **seen}))
    assert seen["booked"] and seen["refused"], seen
