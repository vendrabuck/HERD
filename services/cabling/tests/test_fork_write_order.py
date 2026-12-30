"""Within one page session the newest canvas of a fork stays, whatever order its writes
arrive in, and no write is stored past its `apply_by` (issues #2425 and #2426;
TOPO-ORDER-1, TOPO-ORDER-2).

Through the real routes on SQLite. That the comparison holds between two connections, and
what a save does that waited for another one's lock, is `test_fork_write_order_live_pg.py`.

A canvas made as number n has its nodes at x = n, and the canvas the fork was made with
(version 1, what a restore here brings back) at x = -1, so where the nodes stand says which
canvas is stored.
"""

import itertools
import logging
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from app.models.fork import ForkCanvasMark, ForkVersion, ReservationFork
from app.routes import forks
from app.services import fork_save_service, fork_write_order, version_service
from app.services.fork_write_order import (
    FORK_CANVAS_SUPERSEDED_DETAIL,
    FORK_WRITE_EXPIRED_DETAIL,
    MAX_MARKS_PER_FORK,
)
from fastapi import HTTPException
from herd_common.fork_write_order import MAX_CANVAS_NUMBER
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from tests.test_fork_versions import (  # noqa: F401
    TestSessionLocal,
    _canvas,
    _create_fork_from_parent,
    _get_version_id,
    _hdr,
    _internal_token,
    _make_physical,
    _members,
    client,
    setup_db,
)

SESSION, OTHER = uuid.uuid4(), uuid.uuid4()
KINDS = ("draft", "save", "restore")
UNNAMED = {"absent": {}, "null": {"write_order": None, "apply_by": None}}
EVERY_KIND = pytest.mark.parametrize("kind", KINDS)


def _at(canvas: dict, x: int) -> dict:
    return {**canvas, "nodes": [{**n, "position": {"x": x, "y": 0}} for n in canvas["nodes"]]}


class Fork:
    """An ACTIVE fork whose version 1 wires one line; `two` draws a second one."""

    async def make(self, client):  # noqa: F811
        a, b, c = (uuid.uuid4() for _ in range(3))
        await _make_physical(a, "a0", b, "b0")
        await _make_physical(a, "a1", c, "c0")
        self.client = client
        self.two = _canvas([a, b, c], [(0, 1), (0, 2)])
        self.rid, self.id = await _create_fork_from_parent(
            client, _at(_canvas([a, b, c], [(0, 1)]), -1)
        )
        self.version_1 = await _get_version_id(client, self.rid, 1)
        return self

    async def write(self, kind, number, session=SESSION, apply_by=None, **extra):
        body = dict(extra)
        if session is not None:
            body["write_order"] = {"session_id": str(session), "number": number}
        if apply_by is not None:
            body["apply_by"] = apply_by if isinstance(apply_by, str) else apply_by.isoformat()
        base = f"/internal/forks/{self.rid}"
        if kind == "restore":
            method, path = "POST", f"{base}/versions/{self.version_1}/restore"
        else:
            method, path = (
                ("PUT", f"{base}/canvas") if kind == "draft" else ("POST", f"{base}/save")
            )
            body["canvas_data"] = _at(self.two, number)
        if kind == "save":
            body["member_device_ids"] = _members(self.two)
        return await self.client.request(method, path, json=body, headers=_hdr())

    async def state(self):
        """Everything a write may change: the draft, its restore marker, the versions, the
        wiring, and the marks."""
        fork = (await self.client.get(f"/internal/forks/{self.rid}", headers=_hdr())).json()
        fork.pop("updated_at")
        return fork, await self.marks()

    async def marks(self) -> dict[uuid.UUID, int]:
        async with TestSessionLocal() as db:
            rows = await db.execute(
                select(ForkCanvasMark.session_id, ForkCanvasMark.number).where(
                    ForkCanvasMark.fork_id == self.id
                )
            )
            return dict(rows.all())

    async def x(self) -> int:
        fork = (await self.client.get(f"/internal/forks/{self.rid}", headers=_hdr())).json()
        return fork["canvas_data"]["nodes"][0]["position"]["x"]


@pytest.fixture
async def fork(client):  # noqa: F811
    return await Fork().make(client)


def _refused(resp, detail) -> bool:
    return (resp.status_code, resp.json()) == (409, {"detail": detail})


# --- the order ---


@pytest.mark.parametrize(
    "made",
    [
        # As the page makes them: the same canvas in a draft and in a Commit has one number.
        [("draft", 1), ("save", 2), ("draft", 2), ("restore", 3)],
        [("save", 1), ("restore", 2), ("draft", 3), ("save", 3)],
        [("draft", 1), ("restore", 2), ("restore", 3), ("save", 4)],
    ],
    ids=lambda made: "-".join(f"{kind}{n}" for kind, n in made),
)
async def test_every_arrival_order_leaves_the_newest_canvas_of_the_session(client, made):  # noqa: F811
    for order in itertools.permutations(made):
        fork = await Fork().make(client)
        newest = 0
        for kind, number in order:
            before = await fork.state()
            resp = await fork.write(kind, number)
            if number < newest:
                assert _refused(resp, FORK_CANVAS_SUPERSEDED_DETAIL), (order, kind, resp.text)
                assert await fork.state() == before, order
                continue
            assert resp.status_code == 200, (order, kind, resp.text)
            newest = number
            assert await fork.x() == (-1 if kind == "restore" else number), order
            assert await fork.marks() == {SESSION: number}
        assert newest == max(number for _kind, number in made)


@pytest.mark.parametrize("kinds", [*itertools.product(("draft", "save"), repeat=2)], ids="-".join)
async def test_the_same_canvas_sent_twice_is_taken_twice(fork, kinds):
    for kind in kinds:
        assert (await fork.write(kind, 5)).status_code == 200
    assert await fork.x() == 5
    assert await fork.marks() == {SESSION: 5}


@pytest.mark.parametrize("kinds", [*itertools.product(KINDS, repeat=2)], ids="-".join)
async def test_between_two_sessions_the_last_one_stored_stays(fork, kinds):
    """ADR 0006: the numbers of two sessions are never compared, so the lower one, sent
    last, replaces the higher."""
    first, second = kinds
    assert (await fork.write(first, 9, SESSION)).status_code == 200
    assert (await fork.write(second, 1, OTHER)).status_code == 200
    assert await fork.x() == (-1 if second == "restore" else 1)
    assert await fork.marks() == {SESSION: 9, OTHER: 1}
    # Each is still held to its own newest canvas, also after the other one wrote.
    assert _refused(await fork.write(first, 8, SESSION), FORK_CANVAS_SUPERSEDED_DETAIL)
    assert (await fork.write("draft", 9, SESSION)).status_code == 200
    assert await fork.x() == 9


@EVERY_KIND
@pytest.mark.parametrize("extra", list(UNNAMED.values()), ids=list(UNNAMED))
async def test_a_caller_that_names_no_session_is_the_last_writer(fork, kind, extra):
    """Reservations from before this rule, a page loaded before it, a script: taken after
    whatever is stored, and it leaves no mark."""
    assert (await fork.write("draft", 9, SESSION)).status_code == 200
    resp = await fork.write(kind, 3, session=None, **extra)
    assert resp.status_code == 200, resp.text
    assert await fork.x() == (-1 if kind == "restore" else 3)
    assert await fork.marks() == {SESSION: 9}


async def test_a_restore_with_no_body_is_taken_as_before(fork):
    resp = await fork.client.post(
        f"/internal/forks/{fork.rid}/versions/{fork.version_1}/restore", headers=_hdr()
    )
    assert resp.status_code == 200, resp.text
    assert await fork.x() == -1


async def test_a_save_made_before_a_restore_does_not_take_its_marker(fork):
    """Stored after it, the save's version would say it was restored from version 1 and
    hold another canvas."""
    assert (await fork.write("restore", 2)).status_code == 200
    before = await fork.state()
    assert before[0]["draft_restored_from_id"] == str(fork.version_1)
    assert _refused(await fork.write("save", 1), FORK_CANVAS_SUPERSEDED_DETAIL)
    assert await fork.state() == before


async def test_a_save_refused_for_another_reason_leaves_no_mark(client, fork):  # noqa: F811
    """The port is held by another reservation, which is found after the mark is raised."""
    holder = Fork()
    holder.client, holder.two = client, fork.two
    holder.rid, holder.id = await _create_fork_from_parent(client, _canvas([], []))
    released = await fork.write("draft", 1, session=None)
    assert released.status_code == 200
    async with TestSessionLocal() as db:
        a = uuid.UUID(_members(fork.two)[0])
        db.add(
            fork_save_service.ForkConnection(
                fork_id=holder.id,
                device_a_id=a,
                port_a="a1",
                device_b_id=uuid.uuid4(),
                port_b="p",
                layer="L1",
                created_by="other",
            )
        )
        await db.commit()
    before = await fork.state()
    resp = await fork.write("save", 5)
    assert resp.status_code == 409 and resp.json()["detail"]["conflicts"], resp.text
    assert await fork.state() == before
    assert await fork.marks() == {}
    assert (await fork.write("draft", 4)).status_code == 200


# --- the version-number retry ---


@pytest.mark.parametrize("newer_canvas", [True, False], ids=["newer-draft", "nothing-newer"])
async def test_a_save_that_tries_again_is_compared_again(fork, monkeypatch, newer_canvas):
    """A lost version number rolls the save back, its mark with it, and gives up the row
    lock. What another request stored meanwhile is what the second try is judged by."""
    real_commit = version_service.commit_in_time
    tries = []

    async def lose_the_first(db, fork_id, apply_by):
        tries.append(1)
        if len(tries) == 1:
            await db.rollback()
            async with TestSessionLocal() as other:
                other.add(ForkVersion(fork_id=fork.id, version_number=2))
                if newer_canvas:
                    other.add(
                        ForkCanvasMark(
                            fork_id=fork.id,
                            session_id=SESSION,
                            number=6,
                            raised_at=datetime.now(timezone.utc),
                        )
                    )
                    row = await other.get(ReservationFork, fork.id)
                    row.canvas_data = _at(fork.two, 6)
                await other.commit()
            raise IntegrityError("version number taken", None, Exception())
        await real_commit(db, fork_id, apply_by)

    monkeypatch.setattr(version_service, "commit_in_time", lose_the_first)
    resp = await fork.write("save", 5)
    if newer_canvas:
        assert _refused(resp, FORK_CANVAS_SUPERSEDED_DETAIL)
        assert (await fork.x(), await fork.marks(), len(tries)) == (6, {SESSION: 6}, 1)
    else:
        assert (resp.status_code, resp.json()["version_number"]) == (200, 3)
        assert (await fork.x(), await fork.marks(), len(tries)) == (5, {SESSION: 5}, 2)


async def test_the_second_try_of_a_save_is_held_to_its_time_too(fork, monkeypatch, clock):
    """In time when it took the row lock again, late when it is ready to commit."""
    real_commit, real_claims = version_service.commit_in_time, fork_save_service.lock_port_claims
    tries = []

    async def lose_the_first(db, fork_id, apply_by):
        tries.append(1)
        if len(tries) == 1:
            await db.rollback()
            async with TestSessionLocal() as other:
                other.add(ForkVersion(fork_id=fork.id, version_number=2))
                await other.commit()
            raise IntegrityError("version number taken", None, Exception())
        await real_commit(db, fork_id, apply_by)

    async def slow_the_second_time(*args, **kwargs):
        if tries:
            clock.now += timedelta(seconds=21)
        return await real_claims(*args, **kwargs)

    monkeypatch.setattr(version_service, "commit_in_time", lose_the_first)
    monkeypatch.setattr(fork_save_service, "lock_port_claims", slow_the_second_time)
    resp = await fork.write("save", 5, apply_by=clock.now + timedelta(seconds=20))
    assert _refused(resp, FORK_WRITE_EXPIRED_DETAIL)
    assert (len(tries), await fork.marks()) == (2, {})


# --- the time ---


class Clock:
    def __init__(self, monkeypatch):
        self.now = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
        monkeypatch.setattr(fork_write_order, "_utc_now", lambda: self.now)


@pytest.fixture
def clock(monkeypatch):
    return Clock(monkeypatch)


def _write_logs(caplog):
    return [
        (level, message)
        for name, level, message in caplog.record_tuples
        if name == fork_write_order.__name__
    ]


@EVERY_KIND
@pytest.mark.parametrize("session", [SESSION, None], ids=["session", "no-session"])
async def test_a_write_past_its_time_changes_nothing(fork, clock, kind, session, caplog):
    before = await fork.state()
    resp = await fork.write(kind, 5, session, clock.now - timedelta(microseconds=1))
    assert _refused(resp, FORK_WRITE_EXPIRED_DETAIL)
    assert _write_logs(caplog) == [
        (
            logging.WARNING,
            f"fork_write_expired fork_id={fork.id} stage=row_lock seconds_late=0.000001",
        )
    ]
    # An earlier write of the same canvas may be stored, so it speaks of this one alone.
    assert resp.json()["detail"]["message"] == (
        "The server took too long, so this attempt was not stored. Try again."
    )
    assert await fork.state() == before
    # Its number is still free: the same canvas is taken when it is sent again in time.
    caplog.clear()
    assert (await fork.write(kind, 5, session, clock.now)).status_code == 200
    assert _write_logs(caplog) == []


@EVERY_KIND
async def test_a_write_whose_time_runs_out_while_it_works_changes_nothing(
    fork, clock, monkeypatch, kind, caplog
):
    """In time when it had the row lock, late when it is ready to commit."""
    module, name = (
        (fork_save_service, "lock_port_claims")
        if kind == "save"
        else (forks, "validate_canvas_edges")
    )
    real = getattr(module, name)

    async def slowly(*args, **kwargs):
        clock.now += timedelta(seconds=21)
        return await real(*args, **kwargs)

    monkeypatch.setattr(module, name, slowly)
    before = await fork.state()
    resp = await fork.write(kind, 5, apply_by=clock.now + timedelta(seconds=20))
    assert _refused(resp, FORK_WRITE_EXPIRED_DETAIL)
    assert _write_logs(caplog) == [
        (
            logging.WARNING,
            f"fork_write_expired fork_id={fork.id} stage=before_commit seconds_late=1.000000",
        )
    ]
    assert await fork.state() == before


async def test_a_write_whose_time_runs_out_as_it_is_sent_to_the_database_changes_nothing(
    fork, clock, monkeypatch
):
    """The last look at the clock comes after the flush, which can wait too."""
    real = AsyncSession.flush

    async def slowly(self, *args, **kwargs):
        await real(self, *args, **kwargs)
        clock.now += timedelta(seconds=11)

    before = await fork.state()
    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "flush", slowly)
        resp = await fork.write("draft", 5, apply_by=clock.now + timedelta(seconds=10))
    assert _refused(resp, FORK_WRITE_EXPIRED_DETAIL)
    assert await fork.state() == before


@pytest.mark.parametrize("meanwhile", ["newer-draft", "time-runs-out"])
async def test_a_save_that_chooses_its_paths_again_is_judged_again(
    fork, clock, monkeypatch, meanwhile
):
    """Another reservation took a port, so the save gives up the row lock and begins again
    from path choice. It is still held to its number and its time."""
    choose, check = forks.load_fork_path_inputs, fork_save_service.check_claims_after_choice
    choices, before = [], None

    async def choose_again(*args, **kwargs):
        nonlocal before
        choices.append(1)
        if len(choices) == 2:
            if meanwhile == "newer-draft":
                assert (await fork.write("draft", 6)).status_code == 200
            else:
                clock.now += timedelta(seconds=21)
            before = await fork.state()
        return await choose(*args, **kwargs)

    async def lose_the_first(*args, **kwargs):
        if len(choices) == 1:
            raise fork_save_service.RestartPathChoice(HTTPException(status_code=409))
        await check(*args, **kwargs)

    monkeypatch.setattr(forks, "load_fork_path_inputs", choose_again)
    monkeypatch.setattr(fork_save_service, "check_claims_after_choice", lose_the_first)
    resp = await fork.write("save", 5, apply_by=clock.now + timedelta(seconds=20))
    refusal = {
        "newer-draft": FORK_CANVAS_SUPERSEDED_DETAIL,
        "time-runs-out": FORK_WRITE_EXPIRED_DETAIL,
    }[meanwhile]
    assert _refused(resp, refusal), resp.text
    assert (len(choices), await fork.state()) == (2, before)


async def test_a_save_already_late_at_the_row_lock_does_not_wait_for_ports(
    fork, clock, monkeypatch
):
    async def never(*args, **kwargs):
        raise AssertionError("asked for the port claims of a save that is refused")

    monkeypatch.setattr(fork_save_service, "lock_port_claims", never)
    resp = await fork.write("save", 5, apply_by=clock.now - timedelta(seconds=1))
    assert _refused(resp, FORK_WRITE_EXPIRED_DETAIL)


async def test_an_older_canvas_that_is_also_late_is_answered_as_older(fork, clock):
    """The answer that says more: a newer canvas is stored, so nobody need send it again."""
    assert (await fork.write("draft", 5)).status_code == 200
    resp = await fork.write("draft", 4, apply_by=clock.now - timedelta(seconds=1))
    assert _refused(resp, FORK_CANVAS_SUPERSEDED_DETAIL)


# --- what is accepted ---


@EVERY_KIND
@pytest.mark.parametrize(
    "extra",
    [
        {"write_order": {"session_id": "not-a-uuid", "number": 1}},
        {"write_order": {"session_id": str(SESSION), "number": 0}},
        {"write_order": {"session_id": str(SESSION), "number": MAX_CANVAS_NUMBER + 1}},
        {"write_order": {"session_id": str(SESSION), "number": "5"}},
        {"write_order": {"session_id": str(SESSION), "number": 5.0}},
        {"write_order": {"session_id": str(SESSION)}},
        {"apply_by": "2026-12-24T12:00:00"},
        {"apply_by": "soon"},
    ],
    ids=["session", "low", "high", "text", "fraction", "no-number", "no-zone", "no-time"],
)
async def test_an_order_or_a_time_out_of_shape_is_422(fork, kind, extra):
    before = await fork.state()
    resp = await fork.write(kind, 5, session=None, **extra)
    assert resp.status_code == 422, resp.text
    assert await fork.state() == before


@EVERY_KIND
async def test_the_highest_number_is_stored(fork, kind):
    assert (await fork.write(kind, MAX_CANVAS_NUMBER)).status_code == 200
    assert await fork.marks() == {SESSION: MAX_CANVAS_NUMBER}


# --- how many marks, and for how long ---


async def test_a_fork_keeps_the_sessions_that_wrote_last_and_no_more(client, fork, clock):  # noqa: F811
    other_fork = await Fork().make(client)
    assert (await other_fork.write("draft", 1)).status_code == 200
    sessions = [uuid.uuid4() for _ in range(MAX_MARKS_PER_FORK)]
    for session in sessions:
        clock.now += timedelta(seconds=1)
        assert (await fork.write("draft", 1, session)).status_code == 200
    assert set(await fork.marks()) == set(sessions)
    # The first one writes again, so the second is now the one that wrote longest ago.
    clock.now += timedelta(seconds=1)
    assert (await fork.write("draft", 2, sessions[0])).status_code == 200
    # A clock that stands behind the others' does not cost the writer its own mark.
    clock.now -= timedelta(days=1)
    assert (await fork.write("draft", 1, SESSION)).status_code == 200
    marks = await fork.marks()
    assert set(marks) == {SESSION, sessions[0], *sessions[2:]}
    assert marks[sessions[0]] == 2
    assert await other_fork.marks() == {SESSION: 1}


async def test_an_archived_fork_keeps_no_mark(client, fork):  # noqa: F811
    other_fork = await Fork().make(client)
    for each in (fork, other_fork):
        assert (await each.write("draft", 1)).status_code == 200
    resp = await client.post(f"/internal/forks/{fork.rid}/archive", headers=_hdr())
    assert resp.status_code == 200
    assert await fork.marks() == {}
    assert await other_fork.marks() == {SESSION: 1}
    assert (await fork.write("draft", 2)).status_code == 409
    assert await fork.marks() == {}
