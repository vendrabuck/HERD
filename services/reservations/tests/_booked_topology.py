"""Topologies with cables of their own, booked through reservations' real routes while the real
cabling service runs beside it, over one Postgres.

For the live suites about a booking and its topology. Reservations runs in the test's process,
on a scratch ledger; cabling is a process of its own on a scratch schema
(`_cabling_process.py`) and reaches reservations at the address it is served on. `Inventory`
stands in for the one service that is not there.
"""

import asyncio
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import jwt
from app.config import settings
from app.database import get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.reservation import Reservation, ReservationStatus
from app.routers.reservations import bearer_scheme
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import select, text

from tests._cabling_process import CABLING_SECRET_KEY, NOBODY, cabling_process
from tests._scratch_ledger import scratch_ledger
from tests._served_app import served

SVC = "app.services.reservation_service"
OWNER = str(uuid.uuid4())


class Inventory:
    """Every device there is, AVAILABLE until a status is written. The ones in `exclusive` are
    exclusive. A write changes a device only under a number higher than its last one's, as
    inventory judges it."""

    def __init__(self) -> None:
        self.exclusive: set[str] = set()
        self._written: dict[str, tuple[int, str]] = {}

    def status(self, device_id) -> str:
        return self._written.get(str(device_id), (0, "AVAILABLE"))[1]

    async def read(self, device_ids, *_args, **_kwargs) -> list[dict]:
        return [
            {
                "id": str(d),
                "name": "d",
                "status": self.status(d),
                "topology_type": "PHYSICAL",
                "exclusive": str(d) in self.exclusive,
            }
            for d in device_ids
        ]

    async def write(self, device_ids, status: str, number: int) -> None:
        for d in map(str, device_ids):
            if number > self._written.get(d, (0, ""))[0]:
                self._written[d] = (number, status)


class Hold:
    """One question of cabling's, kept waiting: `reached` once it is held, `go_on` lets go."""

    def __init__(self, *, after_the_answer: bool) -> None:
        self.after_the_answer = after_the_answer
        self.reached, self.go_on = asyncio.Event(), asyncio.Event()

    async def wait(self) -> None:
        self.reached.set()
        await self.go_on.wait()


class AsCablingReachesIt:
    """The app, as cabling reaches it. While `hold` is set, what a delete asks of it (which
    reservations name the topology) is held: before the ledger is read, or with the answer read
    and not yet sent."""

    def __init__(self, asgi_app) -> None:
        self._app = asgi_app
        self.hold: Hold | None = None

    async def __call__(self, scope, receive, send) -> None:
        hold = self.hold
        if hold is None or "/internal/by-topology/" not in scope.get("path", ""):
            await self._app(scope, receive, send)
            return
        if not hold.after_the_answer:
            await hold.wait()
            await self._app(scope, receive, send)
            return
        answer: list = []

        async def keep(message) -> None:
            answer.append(message)

        await self._app(scope, receive, keep)
        await hold.wait()
        for message in answer:
            await send(message)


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
    def __init__(self, ledger, cabling, editor, booker, inventory, questions):
        self.ledger, self.cabling, self.editor, self.booker = ledger, cabling, editor, booker
        self.inventory, self.questions = inventory, questions


@asynccontextmanager
async def booked_topology_bench(
    dsn: str, label: str, tmp_path: Path, monkeypatch, *, cabling_can_ask: bool = True
) -> AsyncIterator[Bench]:
    """`cabling_can_ask` False leaves nothing at the address cabling asks reservations at: then
    a restore of a booked topology, which its edit lock refuses, is made, as the lock fails
    open (TOPO-EDIT-6), and a delete is refused."""
    monkeypatch.setattr(settings, "internal_api_token", "a-token-of-the-live-suite")
    inventory, questions = Inventory(), AsCablingReachesIt(app)

    async with (
        scratch_ledger(dsn, label) as ledger,
        served(questions) as url,
        cabling_process(
            dsn, tmp_path / "cabling.log", reservations_url=url if cabling_can_ask else NOBODY
        ) as cabling,
    ):
        monkeypatch.setattr(settings, "cabling_service_url", cabling.url)

        async def _get_db():
            async with ledger.sessions() as session:
                yield session

        app.dependency_overrides[get_db] = _get_db
        who = {"sub": OWNER, "username": "u", "role": "admin"}
        app.dependency_overrides[get_current_user_payload] = lambda: who
        claims = {**who, "type": "access", "exp": int(time.time()) + 3600}
        token = jwt.encode(claims, CABLING_SECRET_KEY, algorithm="HS256")
        # The first read of a fork passes it on to cabling, which verifies it.
        bearer = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
        app.dependency_overrides[bearer_scheme] = lambda: bearer
        with (
            patch(f"{SVC}._fetch_devices", new=inventory.read),
            patch(f"{SVC}._fetch_devices_best_effort", new=inventory.read),
            patch("app.tasks.expiration._fetch_devices_best_effort", new=inventory.read),
            patch(f"{SVC}._update_device_statuses", new=inventory.write),
            patch(f"{SVC}.AsyncSessionLocal", new=ledger.sessions),
            patch("app.services.fork_device_set.AsyncSessionLocal", new=ledger.sessions),
            patch("app.tasks.expiration.AsyncSessionLocal", new=ledger.sessions),
            patch(f"{SVC}._validate_dynamic_requests", new=AsyncMock()),
        ):
            async with (
                httpx.AsyncClient(
                    base_url=cabling.url, headers={"Authorization": f"Bearer {token}"}, timeout=30
                ) as editor,
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as booker,
            ):
                try:
                    yield Bench(ledger, cabling, editor, booker, inventory, questions)
                finally:
                    # A test that failed in between leaves a question held, and the server
                    # would wait for it to end.
                    if questions.hold is not None:
                        questions.hold.go_on.set()
