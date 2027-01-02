"""Postgres-live proof that one reservation never stops the purpose sweep, and that what one
may spend is counted whoever else writes its row (issue #2648, RES-PURPOSE-5 to
RES-PURPOSE-7).

The sweep's own step runs over rows of several owners, each refused for another of the
reasons ai-orchestrator can give, with an outage in the middle. Then an hour in which
ai-orchestrator cannot be reached, or fails before it asks a model, which moves nothing of any
row but its place in the queue; and an hour of 500s, which the attempts bound.
Then a row that ends every tick by itself, which stops nobody. Then a second actor: the
sweep and Classify now whose refusals arrive at the same moment, `ROUNDS` times, and another
writer of the row between the question and the count. SQLite serializes writers, so only
Postgres shows an attempt that two readers of one count both wrote.

Every row is committed in a scratch schema of the test's own that holds strangers'
reservations first (issue #2245), compared after.
"""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest
from app.config import settings
from app.models.reservation import Reservation, ReservationStatus, TopologyType
from app.services.purpose_service import classify_purpose_one
from app.tasks.expiration import _run_purpose_classify_reconcile
from herd_common.pg_live_suite import pg_live_target
from sqlalchemy import delete, select, text, update

from tests._purpose_classify_answers import (
    COUNTS_AN_ATTEMPT,
    REFUSALS_WITH_A_REASON,
    SUGGESTION_BODY,
)
from tests._scratch_ledger import scratch_ledger

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


ROUNDS = 1000
OF_THE_ROW = [(r, s) for r, s, outcome in REFUSALS_WITH_A_REASON if outcome in COUNTS_AN_ATTEMPT]


@pytest.fixture
async def sessions():
    async with scratch_ledger(PG_DSN, "purpose_sweep") as ledger:
        with (
            patch("app.services.purpose_service.AsyncSessionLocal", new=ledger.sessions),
            patch("app.tasks.expiration.AsyncSessionLocal", new=ledger.sessions),
        ):
            yield ledger.sessions


async def _insert(sessions, *, minutes: int = 5, attempts: int = 0) -> uuid.UUID:
    now = datetime.now(timezone.utc)
    row = Reservation(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        device_ids=[str(uuid.uuid4())],
        topology_type=TopologyType.PHYSICAL,
        purpose="t",
        start_time=now - timedelta(hours=3),
        end_time=now - timedelta(hours=1),
        status=ReservationStatus.COMPLETED,
        purpose_classify_requested_at=now - timedelta(minutes=minutes),
        purpose_classify_attempts=attempts,
    )
    async with sessions() as s:
        s.add(row)
        await s.commit()
    return row.id


async def _row(sessions, rid: uuid.UUID) -> tuple[int, dict | None, str | None] | None:
    columns = (
        Reservation.purpose_classify_attempts,
        Reservation.purpose_suggestion,
        Reservation.purpose_category,
    )
    async with sessions() as s:
        found = (await s.execute(select(*columns).where(Reservation.id == rid))).one_or_none()
        return None if found is None else tuple(found)


def _refused(reason: str, status: int) -> httpx.Response:
    return httpx.Response(status, json={"detail": "refused", "reason": reason})


def _orchestrator(answer):
    async def _call(*args, **kwargs):
        return await answer(uuid.UUID(kwargs["json_body"]["reservation_id"]))

    return patch("app.services.purpose_service.call_service", new=_call)


async def test_every_owners_row_is_reached_past_every_refused_one(sessions):
    """One refused row for each reason, each before a row that can be classified, and every
    row another owner's. An outage takes the second and third tick."""
    refused, usable = {}, []
    for n, answer in enumerate(OF_THE_ROW):
        refused[await _insert(sessions, minutes=100 - 2 * n)] = answer
        usable.append(await _insert(sessions, minutes=99 - 2 * n))
    late = await _insert(sessions, minutes=1)
    asked: list[uuid.UUID] = []
    outage = False

    async def answer(rid):
        asked.append(rid)
        if outage:
            return _refused("provider_error", 502)
        if rid in refused:
            return _refused(*refused[rid])
        return httpx.Response(200, json=SUGGESTION_BODY)

    cap = settings.purpose_classify_max_attempts
    with (
        _orchestrator(answer),
        patch.object(settings, "purpose_classify_batch_size", 2 * len(refused)),
    ):
        await _run_purpose_classify_reconcile()
        for rid in usable:
            assert await _row(sessions, rid) == (0, SUGGESTION_BODY, None)
        outage = True
        asked.clear()
        for _ in range(2):
            await _run_purpose_classify_reconcile()
        assert len(asked) == 2
        for rid in refused:
            assert await _row(sessions, rid) == (1, None, None)
        assert await _row(sessions, late) == (0, None, None)
        outage = False
        asked.clear()
        for _ in range(cap + 2):
            await _run_purpose_classify_reconcile()

    for rid in refused:
        assert asked.count(rid) == cap - 1
        assert await _row(sessions, rid) == (cap, None, None)
    assert asked.count(late) == 1
    assert await _row(sessions, late) == (0, SUGGESTION_BODY, None)


async def _rows_but_their_place(sessions, rids: list[uuid.UUID]) -> dict[str, dict]:
    query = text(
        "SELECT t.id::text, to_jsonb(t) - 'purpose_classify_requested_at' "
        "FROM reservations t WHERE t.id = ANY(:ids)"
    )
    async with sessions() as s:
        return dict((await s.execute(query, {"ids": rids})).all())


NOT_REACHED = [
    httpx.ConnectError("refused"),
    httpx.ConnectTimeout("no connection in time"),
    httpx.PoolTimeout("none free in time"),
    httpx.WriteTimeout("not sent whole in time"),
    httpx.RemoteProtocolError("closed before the answer"),
    httpx.Response(521, text="the server is down"),
    # It was reached and failed before it asked a model (issue #2662).
    _refused("failed_before_asking", 503),
]


def _ending(down) -> str:
    return str(down.status_code) if isinstance(down, httpx.Response) else type(down).__name__


@pytest.mark.parametrize("down", NOT_REACHED, ids=_ending)
async def test_an_hour_without_the_orchestrator_costs_no_row_an_attempt(sessions, down):
    """Sixty ticks over rows of several owners, at 0, 1, and 2 attempts: each asks for the next
    row and stops, and nothing of a row moves but its place in the queue. The first tick after
    it classifies them all."""
    rids = [await _insert(sessions, minutes=90 - n, attempts=n % 3) for n in range(9)]
    before = await _rows_but_their_place(sessions, rids)
    asked: list[uuid.UUID] = []

    async def unreachable(rid):
        asked.append(rid)
        if isinstance(down, httpx.Response):
            return down
        raise down

    with _orchestrator(unreachable):
        for _ in range(60):
            await _run_purpose_classify_reconcile()
    assert asked == [rids[n % len(rids)] for n in range(60)]
    assert await _rows_but_their_place(sessions, rids) == before

    async def answer(rid):
        return httpx.Response(200, json=SUGGESTION_BODY)

    with _orchestrator(answer):
        await _run_purpose_classify_reconcile()
    for n, rid in enumerate(rids):
        assert await _row(sessions, rid) == (n % 3, SUGGESTION_BODY, None)


@pytest.mark.parametrize("down", NOT_REACHED, ids=_ending)
async def test_a_row_that_ends_every_tick_by_itself_stops_nobody(sessions, down):
    """Two such rows before three others, in ten ticks: each costs the others one tick, is asked
    again once they are done, and has no attempt counted."""
    alone = [await _insert(sessions, minutes=90 - n) for n in range(2)]
    behind = [await _insert(sessions, minutes=30 - n) for n in range(3)]
    asked: list[uuid.UUID] = []

    async def answer(rid):
        asked.append(rid)
        if rid not in alone:
            return httpx.Response(200, json=SUGGESTION_BODY)
        if isinstance(down, httpx.Response):
            return down
        raise down

    with _orchestrator(answer):
        for _ in range(10):
            await _run_purpose_classify_reconcile()
    assert asked[:6] == [*alone, *behind, alone[0]]
    assert set(asked[6:]) == set(alone)
    for rid in behind:
        assert await _row(sessions, rid) == (0, SUGGESTION_BODY, None)
    for rid in alone:
        assert await _row(sessions, rid) == (0, None, None)


async def test_a_500_for_every_row_is_asked_as_often_as_the_attempts_allow(sessions):
    """Each such answer may have cost the tokens of a reply, and the attempts are all that bounds
    them: sixty ticks over twenty rows ask 60 times, not once a row and tick (issue #2662)."""
    rids = [await _insert(sessions, minutes=90 - n) for n in range(20)]
    asked: list[uuid.UUID] = []

    async def broken(rid):
        asked.append(rid)
        return httpx.Response(500, text="Internal Server Error")

    cap = settings.purpose_classify_max_attempts
    with _orchestrator(broken):
        await _run_purpose_classify_reconcile()
        assert asked == rids
        for _ in range(59):
            await _run_purpose_classify_reconcile()
    assert asked == rids * cap
    for rid in rids:
        assert await _row(sessions, rid) == (cap, None, None)


async def test_two_refusals_at_the_same_moment_are_two_attempts(sessions):
    """The sweep and Classify now ask for one row, and both answers arrive together."""
    rid = await _insert(sessions)
    both = asyncio.Barrier(2)

    async def answer(_rid):
        await both.wait()
        return _refused("answer_unusable", 502)

    with _orchestrator(answer):
        for done in range(1, ROUNDS + 1):
            outcomes = await asyncio.gather(classify_purpose_one(rid), classify_purpose_one(rid))
            assert outcomes == ["unusable", "unusable"]
            assert await _row(sessions, rid) == (2 * done, None, None)


OTHER_WRITERS = {
    "a suggestion is stored": (
        update(Reservation).values(purpose_suggestion=SUGGESTION_BODY),
        (3, SUGGESTION_BODY, None),
    ),
    "a person sets the category": (
        update(Reservation).values(purpose_category="training"),
        (3, None, "training"),
    ),
    "the backfill gives it its attempts back": (
        update(Reservation).values(purpose_classify_attempts=0),
        (1, None, None),
    ),
    "the row is deleted": (delete(Reservation), None),
}


@pytest.mark.parametrize("name", OTHER_WRITERS)
async def test_another_writer_between_the_question_and_the_count_loses_nothing(sessions, name):
    """The other write commits while the model is asked. Both writes stand, and the rows
    behind are still reached."""
    write, after = OTHER_WRITERS[name]
    rid = await _insert(sessions, attempts=2)
    behind = await _insert(sessions, minutes=1)

    async def answer(asked):
        if asked != rid:
            return httpx.Response(200, json=SUGGESTION_BODY)
        async with sessions() as s:
            await s.execute(write.where(Reservation.id == rid))
            await s.commit()
        return _refused("answer_unusable", 502)

    with _orchestrator(answer):
        await _run_purpose_classify_reconcile()
    assert await _row(sessions, rid) == after
    assert await _row(sessions, behind) == (0, SUGGESTION_BODY, None)
