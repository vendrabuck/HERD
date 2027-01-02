"""A booking beside the delete of its topology, over both services' real routes and one
Postgres (RES-TOPO-10, TOPO-DEL-4, TOPO-DEL-5; issue #2669).

Exactly one of the two wins. Either the delete is refused and the reservation has the topology
it names, or the booking is refused and nothing of it is left but a FAILED row nobody was told
of. `outcome_of` is the one judgment of that, for every test here.
"""

import asyncio
import json
import random
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from app.config import settings
from app.models.outbox import OutboxEvent
from app.models.owed_release import OwedRelease
from app.models.reservation import Reservation, ReservationStatus
from app.services import reservation_service as svc
from app.tasks import expiration
from herd_common.pg_live_suite import pg_live_target
from sqlalchemy import func, select, text, update

from tests._booked_topology import SVC, Hold, Round, booked_topology_bench

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


# Of each race. A round takes some 60 ms.
ROUNDS = 160
LIVE = {
    ReservationStatus.PENDING,
    ReservationStatus.PENDING_PROVISION,
    ReservationStatus.ACTIVE,
}


@pytest.fixture
async def bench(monkeypatch, tmp_path):
    async with booked_topology_bench(PG_DSN, "topology_delete", tmp_path, monkeypatch) as made:
        yield made


def _kind(scheduled: bool, named: bool, exclusive: bool, dynamic: bool) -> str:
    words = ["scheduled" if scheduled else "now", "revision" if named else "no revision"]
    return ", ".join(words + ["exclusive"] * exclusive + ["instance"] * dynamic)


KINDS = {
    _kind(*flags): flags
    for flags in [
        (s, n, e, d)
        for s in (False, True)
        for n in (True, False)
        for e in (False, True)
        for d in (False, True)
    ]
}


async def _book(made: Round, kind: str):
    scheduled, named, exclusive, dynamic = KINDS[kind]
    fields: dict = {"topology_revision": 1} if named else {}
    if exclusive:
        made.bench.inventory.exclusive.add(str(made.a))
    if dynamic:
        fields["dynamic_requests"] = [{"template_id": str(uuid.uuid4())}]
    if scheduled:
        start = datetime.now(timezone.utc) + timedelta(days=1)
        fields["start_time"] = start.isoformat()
        fields["end_time"] = (start + timedelta(hours=1)).isoformat()
    return await made.book(**fields)


async def _delete(made: Round):
    return await made.bench.editor.delete(f"/topologies/{made.topology_id}")


async def _stored(made: Round) -> bool:
    async with made.bench.cabling.engine.connect() as conn:
        rows = await conn.execute(
            text("SELECT 1 FROM topologies WHERE id = :t"), {"t": made.topology_id}
        )
        return rows.first() is not None


async def _events(made: Round, reservation_id: uuid.UUID) -> list[str]:
    async with made.bench.ledger.sessions() as db:
        subjects = await db.execute(
            select(OutboxEvent.subject).where(
                OutboxEvent.payload["reservation_id"].as_string() == str(reservation_id)
            )
        )
        return sorted(s.removeprefix("herd.reservations.") for s in subjects.scalars())


async def _forks(made: Round, reservation_id: uuid.UUID) -> int:
    async with made.bench.cabling.engine.connect() as conn:
        rows = await conn.execute(
            text("SELECT count(*) FROM reservation_fork WHERE reservation_id = :r"),
            {"r": reservation_id},
        )
        return rows.scalar_one()


async def _nothing_is_left(made: Round, row: Reservation) -> None:
    """Of a refused booking: no live row, no device, no fork, no debt, and nobody told."""
    assert row.status == ReservationStatus.FAILED
    assert row.ended_at is not None
    assert made.bench.inventory.status(made.a) == "AVAILABLE"
    assert await _events(made, row.id) == []
    assert await _forks(made, row.id) == 0
    async with made.bench.ledger.sessions() as db:
        owed = select(func.count()).where(OwedRelease.reservation_id == row.id)
        assert await db.scalar(owed) == 0


async def _it_is_booked(made: Round, kind: str, row: Reservation) -> None:
    """A reservation whose topology is there, and the drawing of it once it is ACTIVE."""
    scheduled, _named, exclusive, dynamic = KINDS[kind]
    assert await _stored(made), "a live reservation names a topology that is gone"
    if scheduled:
        assert (row.status, await _events(made, row.id)) == (ReservationStatus.PENDING, [])
        return
    assert made.bench.inventory.status(made.a) == ("RESERVED" if exclusive else "AVAILABLE")
    if dynamic:
        assert row.status == ReservationStatus.PENDING_PROVISION
        assert await _events(made, row.id) == ["provision_requested"]
        return
    assert row.status == ReservationStatus.ACTIVE
    assert await _events(made, row.id) == ["created", "wiring_changed"]
    assert await made.drawn(row.id) == (["ab"], ["ab"])


async def outcome_of(made: Round, kind: str, booked, deleted) -> str:
    """Who won, after checking that what stands is what the two answers say."""
    rows = await made.booked()
    if booked.status_code == 409:
        assert booked.json()["detail"] == {
            "error": "topology_gone",
            "message": "The topology was deleted after it was read, so nothing was booked",
            "current_revision": None,
        }
        assert deleted.status_code == 204, "both were refused"
        assert not await _stored(made)
        for row in rows:
            await _nothing_is_left(made, row)
        return "refused after its row" if rows else "refused before its row"
    assert booked.status_code == 201, booked.text
    (row,) = rows
    assert deleted.status_code == 409, (kind, deleted.status_code, row.status)
    assert deleted.json()["detail"] == {
        "error": "topology_in_use",
        "reservation_ids": [str(row.id)],
    }
    await _it_is_booked(made, kind, row)
    return "booked"


async def _later(seconds: float, call):
    await asyncio.sleep(max(0.0, seconds))
    return await call


# --- at the same moment -----------------------------------------------------------------------


async def test_a_booking_and_the_delete_of_its_topology_at_the_same_moment(bench):
    """Every kind of booking in turn. The delete is sent from 20 ms before the booking to 40 ms
    after it, so each of the two asks first in some rounds, and each way it can end is seen."""
    dice = random.Random(2669)
    seen: Counter[str] = Counter()
    kinds = list(KINDS)
    for number in range(ROUNDS):
        kind = kinds[number % len(kinds)]
        made = await Round(bench).make()
        after = dice.uniform(-0.02, 0.04)
        booked, deleted = await asyncio.gather(
            _later(-after, _book(made, kind)), _later(after, _delete(made))
        )
        seen[await outcome_of(made, kind, booked, deleted)] += 1
    print(json.dumps({"rounds": ROUNDS, **seen}))
    assert seen["booked"] and seen["refused after its row"] and seen["refused before its row"], seen


# --- one held at each of its steps, the other at each of its own ------------------------------

# The steps of a booking, each by the function that begins the next one.
BOOKING_STEPS = {
    "judged": "_claim_device_windows",
    "stored": "require_stored_topology",
    "answered": "_start_stored_booking",
    "started": "_make_fork_of_started_booking",
}


def _before(step: str, act):
    """Run `act` in a booking once, when it has finished `step`."""
    real = getattr(svc, BOOKING_STEPS[step])
    done = False

    async def first(*args, **kwargs):
        nonlocal done
        if not done:
            done = True
            await act()
        return await real(*args, **kwargs)

    return patch(f"{SVC}.{BOOKING_STEPS[step]}", new=first)


@pytest.mark.parametrize("step", BOOKING_STEPS)
async def test_a_whole_delete_between_two_steps_of_a_booking(bench, step):
    """Before the row is stored the delete wins; from then on the booking does. A scheduled
    booking ends when cabling has answered, so it has the first two steps alone."""
    for kind, (scheduled, *_) in KINDS.items():
        if scheduled and step in ("answered", "started"):
            continue
        made = await Round(bench).make()
        answers = []

        async def delete(made=made, answers=answers):
            if step == "stored":
                # The delete waits for an answer of this service, and the booking for the
                # delete: it holds no connection that the answer could need.
                assert bench.ledger.default_engine.pool.checkedout() == 0
            answers.append(await _delete(made))

        with _before(step, delete):
            booked = await _book(made, kind)
        expected = "refused after its row" if step == "judged" else "booked"
        assert await outcome_of(made, kind, booked, answers[0]) == expected, kind


async def _a_lock_of_cabling_is_waited_for(bench) -> None:
    """Until a request of cabling waits for a row another one holds."""
    waiting = text(
        "SELECT 1 FROM pg_stat_activity WHERE wait_event_type = 'Lock'"
        " AND query LIKE '%FOR KEY SHARE%' AND query LIKE '%topologies%'"
    )
    async with asyncio.timeout(4):
        while True:
            async with bench.cabling.engine.connect() as conn:
                if (await conn.execute(waiting)).first() is not None:
                    return
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("answer_read", [True, False], ids=["has its answer", "has not asked yet"])
async def test_a_booking_while_a_delete_is_under_way_waits_for_its_end(bench, answer_read):
    """The delete holds the topology. The booking is stored and waits for it; which of the two
    wins is decided by whether the delete had read the reservations before that."""
    for kind in KINDS:
        made = await Round(bench).make()
        hold = bench.questions.hold = Hold(after_the_answer=answer_read)
        deleting = asyncio.create_task(_delete(made))
        await hold.reached.wait()
        booking = asyncio.create_task(_book(made, kind))
        await _a_lock_of_cabling_is_waited_for(bench)
        assert not booking.done() and not deleting.done()
        hold.go_on.set()
        booked, deleted = await asyncio.gather(booking, deleting)
        expected = "refused after its row" if answer_read else "booked"
        assert await outcome_of(made, kind, booked, deleted) == expected, kind


async def test_a_booking_does_not_wait_for_a_save(bench):
    """A save under way holds the topology's row too, and may hold it for long."""
    made = await Round(bench).make()
    async with bench.cabling.engine.connect() as conn:
        await conn.execute(
            text("UPDATE topologies SET name = 'Rack 5' WHERE id = :t"), {"t": made.topology_id}
        )
        for kind in ("now, revision", "scheduled, no revision"):
            async with asyncio.timeout(svc.TOPOLOGY_STORED_TIMEOUT_SECONDS / 2):
                booked = await _book(made, kind)
            assert booked.status_code == 201, booked.text
        await conn.rollback()


async def test_a_delete_that_stopped_halfway_refuses_no_booking(bench):
    """Cabling dies while it holds the topology. Nothing of the delete is left."""
    made = await Round(bench).make()
    hold = bench.questions.hold = Hold(after_the_answer=True)
    deleting = asyncio.create_task(_delete(made))
    await hold.reached.wait()
    bench.cabling.stop(at_once=True)
    hold.go_on.set()
    await asyncio.gather(deleting, return_exceptions=True)
    bench.questions.hold = None
    await bench.cabling.start()
    for kind in ("now, revision", "scheduled, no revision"):
        booked = await _book(made, kind)
        assert booked.status_code == 201, booked.text


# --- a reservations that stops before it has asked --------------------------------------------


class Stopped(BaseException):
    """The process ends here."""


async def _stored_and_stopped(made: Round, kind: str, *, deleted: bool) -> uuid.UUID:
    """The id of a booking whose process stopped with its row committed and cabling not asked
    yet, beside a delete that asked before the row was committed (`deleted`), or beside none."""
    hold = made.bench.questions.hold = Hold(after_the_answer=True) if deleted else None
    deleting = asyncio.create_task(_delete(made)) if hold else None
    if hold:
        await hold.reached.wait()

    async def stops(*_args):
        raise Stopped

    with patch(f"{SVC}.require_stored_topology", new=stops), pytest.raises(BaseException):
        await _book(made, kind)
    if hold:
        hold.go_on.set()
        assert (await deleting).status_code == 204
        made.bench.questions.hold = None
    (row,) = await made.booked()
    assert row.status in LIVE
    assert await _events(made, row.id) == []
    return row.id


async def _time_passes(made: Round, rid: uuid.UUID) -> None:
    """A scheduled booking's start has come, and a stored start is past its timeout."""
    past = datetime.now(timezone.utc) - timedelta(seconds=settings.provision_timeout_seconds + 60)
    values = {"start_time": past, "end_time": past + timedelta(days=1)}
    async with made.bench.ledger.sessions() as db:
        row = await db.get(Reservation, rid)
        if row.provision_started_at is not None:
            values["provision_started_at"] = past
        await db.execute(update(Reservation).where(Reservation.id == rid).values(**values))
        await db.commit()


@pytest.mark.parametrize("deleted", [True, False], ids=["topology gone", "topology there"])
async def test_a_booking_nobody_asked_about_is_asked_about_before_it_starts(bench, deleted):
    for kind in KINDS:
        made = await Round(bench).make()
        rid = await _stored_and_stopped(made, kind, deleted=deleted)
        await _time_passes(made, rid)
        # The first tick puts a start that stopped back to PENDING, the next one starts it.
        for _ in range(3):
            await expiration._run_expiration_cycle()
        (row,) = await made.booked()
        scheduled, _named, _exclusive, dynamic = KINDS[kind]
        if deleted or (dynamic and not scheduled):
            # Nobody was waiting for an answer, so the owner is told, once. A booking that
            # starts at once and waits for an instance ends by its timeout (RES-SWEEP-6).
            assert row.status == ReservationStatus.FAILED, kind
            assert await _events(made, rid) == ["failed"], kind
            assert await _forks(made, rid) == 0
            assert bench.inventory.status(made.a) == "AVAILABLE"
        else:
            await _it_is_booked(made, kind.replace("scheduled", "now"), row)


# --- the other direction: nothing else is refused ----------------------------------------------


async def test_bookings_beside_deletes_of_other_topologies(bench):
    """Each booking beside the delete of a topology that no reservation names."""
    dice = random.Random(9662)
    kinds = list(KINDS)
    for number in range(ROUNDS):
        kind = kinds[number % len(kinds)]
        made, other = await asyncio.gather(Round(bench).make(), Round(bench).make())
        after = dice.uniform(-0.02, 0.04)
        booked, deleted = await asyncio.gather(
            _later(-after, _book(made, kind)), _later(after, _delete(other))
        )
        assert (booked.status_code, deleted.status_code) == (201, 204), (booked.text, deleted.text)
        (row,) = await made.booked()
        await _it_is_booked(made, kind, row)


async def test_two_bookings_of_one_topology_beside_its_delete(bench):
    """Both are made and the delete is refused, or the delete wins and both are refused. One
    starts now and one tomorrow, so that the two do not ask for the same cable at once."""
    dice = random.Random(226)
    kinds = ("now, revision", "scheduled, no revision")
    seen: Counter[str] = Counter()
    for _ in range(ROUNDS):
        made = await Round(bench).make()
        after = dice.uniform(-0.02, 0.04)
        first, second, deleted = await asyncio.gather(
            *(_later(-after, _book(made, kind)) for kind in kinds),
            _later(after, _delete(made)),
        )
        answers = (first.status_code, second.status_code, deleted.status_code)
        assert answers in {(201, 201, 409), (409, 409, 204)}, answers
        seen[str(answers)] += 1
        rows = {str(row.id): row for row in await made.booked()}
        if first.status_code == 201:
            for kind, answer in zip(kinds, (first, second)):
                await _it_is_booked(made, kind, rows[answer.json()["id"]])
        else:
            for row in rows.values():
                await _nothing_is_left(made, row)
    print(json.dumps({"rounds": ROUNDS, **seen}))
    assert len(seen) == 2, seen


async def test_a_booking_beside_a_save_of_its_topology_is_never_told_it_is_gone(bench):
    """A save is no delete. A booking that names the revision is made, or told that the topology
    changed; one that names none is made."""
    dice = random.Random(2427)
    seen: Counter[str] = Counter()
    kinds = ["now, revision", "now, no revision", "scheduled, revision", "scheduled, no revision"]
    for number in range(ROUNDS):
        kind = kinds[number % len(kinds)]
        made = await Round(bench).make()
        after = dice.uniform(-0.02, 0.04)
        booked, saved = await asyncio.gather(
            _later(-after, _book(made, kind)), _later(after, made.save(1, "ac"))
        )
        assert saved.status_code == 200, saved.text
        if booked.status_code == 409:
            assert "no revision" not in kind
            assert booked.json()["detail"]["error"] == "topology_changed"
            assert await made.booked() == []
            seen["changed"] += 1
        else:
            assert booked.status_code == 201, booked.text
            seen["booked"] += 1
    print(json.dumps({"rounds": ROUNDS, **seen}))
    assert seen["booked"] and seen["changed"], seen
