"""A booking that names revision N of a topology beside a save that makes N + 1, over both
services' real routes and one Postgres (RES-TOPO-7, RES-TOPO-9; issues #2427 and #2553).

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
from unittest.mock import AsyncMock, patch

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
from app.tasks import expiration
from fastapi.security import HTTPAuthorizationCredentials
from herd_common.pg_live_suite import pg_live_target
from sqlalchemy import select, text

from tests._cabling_process import CABLING_SECRET_KEY, cabling_process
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
        who = {"sub": OWNER, "username": "u", "role": "admin"}
        app.dependency_overrides[get_current_user_payload] = lambda: who
        claims = {**who, "type": "access", "exp": int(time.time()) + 3600}
        token = jwt.encode(claims, CABLING_SECRET_KEY, algorithm="HS256")
        # The first read of a fork passes it on to cabling, which verifies it.
        bearer = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
        app.dependency_overrides[bearer_scheme] = lambda: bearer
        with (
            patch(f"{SVC}._fetch_devices", new=fetch),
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


# --- every step that makes a fork takes the revision booked (issue #2553) ---------------------


async def _by_the_provision_result(bench, rid):
    answer = await bench.booker.post(
        f"/internal/{rid}/provision-result",
        json={"succeeded": True, "device_ids": []},
        headers={"X-Internal-Token": settings.internal_api_token},
    )
    assert (answer.status_code, answer.json()["applied"]) == (200, True), answer.text


async def _by_the_sweep(bench, rid):
    async with bench.ledger.sessions() as db:
        others = await db.execute(select(Reservation.id).where(Reservation.id != rid))
        known = set(others.scalars())
    await expiration._backstop_missing_forks(known)


async def _by_the_first_read(bench, rid, answer: int = 200):
    read = await bench.booker.get(f"/{rid}/fork")
    assert read.status_code == answer, read.text


STEPS = {
    "provision result": _by_the_provision_result,
    "sweep": _by_the_sweep,
    "first read": _by_the_first_read,
}


async def _book_without_a_fork(made: Round, step: str, **fields) -> uuid.UUID:
    """A booking of revision 1 whose fork the named step will make: it waits for an instance,
    or its own tries at the fork made none."""
    if step == "provision result":
        fields["dynamic_requests"] = [{"template_id": str(uuid.uuid4())}]
    with patch(f"{SVC}._make_fork_of_started_booking", new=AsyncMock()):
        answer = await made.book(**fields)
    assert answer.status_code == 201, answer.text
    return uuid.UUID(answer.json()["id"])


async def _saved(made: Round):
    assert (await made.save(1, "ac")).status_code == 200


async def _saved_by_an_admin(made: Round):
    other = {"sub": str(uuid.uuid4()), "username": "admin", "role": "admin", "type": "access"}
    token = jwt.encode(
        {**other, "exp": int(time.time()) + 3600}, CABLING_SECRET_KEY, algorithm="HS256"
    )
    made.bench.editor.headers["Authorization"] = f"Bearer {token}"
    await _saved(made)


async def _saved_and_renamed(made: Round):
    await _saved(made)
    path = f"/topologies/{made.topology_id}"
    renamed = await made.bench.editor.put(path, json={"name": "Rack 5", "expected_revision": 2})
    assert renamed.status_code == 200, renamed.text


async def _saved_and_the_booked_one_restored(made: Round):
    """The booked canvas is the newest again, under a version of its own."""
    await _saved(made)
    await _restore(made, 1)


async def _restore(made: Round, number: int):
    path = f"/topologies/{made.topology_id}/versions"
    versions = (await made.bench.editor.get(path)).json()["items"]
    (version_id,) = [v["id"] for v in versions if v["version_number"] == number]
    restored = await made.bench.editor.post(f"{path}/{version_id}/restore", json={})
    assert restored.status_code == 200, restored.text


async def _taken_away(made: Round, table: str, column: str):
    """What a delete leaves whose guard asked reservations before the booking was stored."""
    async with made.bench.cabling.engine.begin() as conn:
        await conn.execute(
            text(f"DELETE FROM {table} WHERE {column} = :t"), {"t": made.topology_id}
        )


async def _deleted(made: Round):
    await _saved(made)
    await _taken_away(made, "topologies", "id")


async def _its_versions_deleted(made: Round):
    """No route does this; the topology still holds its newest canvas."""
    await _saved(made)
    await _taken_away(made, "topology_versions", "topology_id")


SECOND_ACTORS = {
    "nobody": (AsyncMock(), "ab", "ab"),
    "a save by the owner": (_saved, "ab", "ac"),
    "a save by an admin": (_saved_by_an_admin, "ab", "ac"),
    "a save and a rename": (_saved_and_renamed, "ab", "ac"),
    "a restore of the booked one": (_saved_and_the_booked_one_restored, "ab", "ab"),
    "a delete of the topology": (_deleted, None, "empty"),
    "a delete of its versions": (_its_versions_deleted, None, "ac"),
}


async def _is_drawn(bench, rid, line: str | None):
    """`line` alone is drawn and wired; "empty" is a fork of nothing; None is no fork at all,
    and a refusal the owner reads."""
    async with bench.cabling.engine.connect() as conn:
        rows = await conn.execute(
            text("SELECT canvas_data FROM reservation_fork WHERE reservation_id = :r"), {"r": rid}
        )
        canvases = list(rows.scalars())
    shown = (await bench.booker.get(f"/{rid}")).json()
    assert shown["status"] == ReservationStatus.ACTIVE.value
    if line is None:
        assert canvases == []
        assert shown["wiring_refusal"]["reason"] == "topology_gone"
        return
    assert shown["wiring_refusal"] is None
    if line == "empty":
        assert canvases == [None]
        return
    assert len(canvases) == 1
    assert (await Round(bench).drawn(rid)) == ([line], [line])


@pytest.mark.parametrize("named", [True, False], ids=["named", "not named"])
@pytest.mark.parametrize("second", SECOND_ACTORS)
@pytest.mark.parametrize("step", STEPS)
async def test_a_second_actor_between_the_booking_and_the_step_that_makes_its_fork(
    bench, step, second, named
):
    acts, line_booked, line_newest = SECOND_ACTORS[second]
    made = await Round(bench).make()
    rid = await _book_without_a_fork(made, step, **({"topology_revision": 1} if named else {}))
    await acts(made)
    # A first read of a reservation whose version is gone is the 503 of a refused create.
    expected = 503 if named and line_booked is None else 200
    await STEPS[step](bench, rid, **({"answer": expected} if step == "first read" else {}))
    await _is_drawn(bench, rid, line_booked if named else line_newest)


async def test_an_older_version_restored_after_the_booking_is_not_its_drawing(bench):
    """The booked revision is the second one; the restore makes the first the newest."""
    made = await Round(bench).make()
    await _saved(made)
    rid = await _book_without_a_fork(made, "provision result", topology_revision=2)
    await _restore(made, 1)
    await _by_the_provision_result(bench, rid)
    await _is_drawn(bench, rid, "ac")


async def test_the_steps_race_for_one_reservation_beside_a_save(bench):
    """The provision result, two sweeps, and two first reads at the same moment, and a save of
    the topology among them: one fork, of the revision booked, with one version."""
    dice = random.Random(2553)

    async def after(seconds: float, call):
        await asyncio.sleep(seconds)
        return await call

    makers: Counter[str] = Counter()
    for _ in range(ROUNDS):
        made = await Round(bench).make()
        rid = await _book_without_a_fork(made, "provision result", topology_revision=1)
        reads = [after(dice.uniform(0, 0.05), bench.booker.get(f"/{rid}/fork")) for _ in range(2)]
        sweeps = [after(dice.uniform(0, 0.05), _by_the_sweep(bench, rid)) for _ in range(2)]
        result = after(dice.uniform(0, 0.02), _by_the_provision_result(bench, rid))
        first, second, *_ = await asyncio.gather(
            *reads, *sweeps, result, after(dice.uniform(0, 0.05), made.save(1, "ac"))
        )
        # 404 is a read that came before the reservation was ACTIVE.
        for read in (first, second):
            assert read.status_code in (200, 404), read.text
            makers[f"read {read.status_code}"] += 1
        await _is_drawn(bench, rid, "ab")
        async with bench.cabling.engine.connect() as conn:
            versions = await conn.execute(
                text(
                    "SELECT count(*) FROM fork_versions v JOIN reservation_fork f"
                    " ON f.id = v.fork_id WHERE f.reservation_id = :r"
                ),
                {"r": rid},
            )
            assert versions.scalar_one() == 1
    print(json.dumps({"rounds": ROUNDS, **makers}))
    assert makers["read 200"], makers
