"""`l2_join_start.start_l2_join`, the write that comes before a port's add_to_vlan
(WIRE-L2-9): what it writes for each state the port's rows can be in, when it refuses, how
long its claim lasts, and what it costs. The histories around it are in
test_a_join_is_recorded_before_it_is_driven.py."""

import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from app.config import settings
from app.database import Base
from app.models.l2_port_assignment import L2PortAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services import l2_join_start, nats_consumer, wiring_step
from app.services.l2_join_start import start_l2_join
from app.services.l2_membership_service import (
    JOIN_LOST_ALLOCATION_RELEASED,
    JOIN_MOVED_PENDING_REMOVAL,
    park_stale_l2_build_unless_number_held,
    record_l2_failed,
    record_l2_membership_active,
)
from app.services.ledger_live_key import LiveRowWriteRefused
from app.services.wiring_claim import ParkHolds, WiringRowClaims
from app.services.wiring_due import JOIN_STARTED
from app.services.wiring_step import is_being_driven, owe_a_started_step
from sqlalchemy import event, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._held_allocation_stage import P1, P2
from tests._port_clearance import under_a_step
from tests._started_join_stage import NIL, PINNED, JoinStage

test_engine = create_async_engine(
    "sqlite+aiosqlite:///:memory:",
    echo=False,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
Sessions = async_sessionmaker(test_engine, expire_on_commit=False)

PENDING, OWED, ACTIVE = ("FAILED", "ACTIVE"), ("FAILED", "RELEASED"), ("ACTIVE", "ACTIVE")


def _in(seconds: float) -> datetime:
    return datetime.now(timezone.utc) + timedelta(seconds=seconds)


@pytest.fixture
async def stage():
    """N1 is the allocation the joins name; `other` is ACTIVE too, `gone` is RELEASED."""
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    staged = JoinStage(Sessions)
    await staged.seed_n1()
    staged.other = await staged.allocation(401)
    staged.gone = await staged.allocation(402, "RELEASED")
    yield staged
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _rows(stage) -> dict[uuid.UUID, L2PortAssignment]:
    async with Sessions() as s:
        rows = await s.scalars(select(L2PortAssignment).where(L2PortAssignment.port == P1))
        return {r.id: r for r in rows}


async def _start(stage, *, row_id=None, claims=None, holds=None):
    claims = claims if claims is not None else WiringRowClaims()
    async with Sessions() as s:
        step = await start_l2_join(
            s, stage.a, stage.n1, stage.s1, P1, claims=claims, row_id=row_id, holds=holds
        )
    return step.row_id if step is not None else None


async def _seed(stage, state, allocation, **values):
    status, intended = state
    named = {"n1": stage.n1, "other": stage.other, "gone": stage.gone, "none": NIL}[allocation]
    return await stage.seed_row(
        P1,
        status=status,
        intended=intended,
        vlan_assignment_id=named,
        **{"attempts": 3, "last_error": "boom", **values},
    )


def _facts(row) -> tuple:
    return row.status, row.intended, row.vlan_assignment_id, row.attempts, row.last_error


async def test_a_first_join_gets_a_row_of_its_own_under_the_pass_s_claim(stage):
    claims = WiringRowClaims()
    started = await _start(stage, claims=claims)
    rows = await _rows(stage)
    assert list(rows) == [started]
    assert _facts(rows[started]) == (*PENDING, stage.n1, 0, JOIN_STARTED)
    assert is_being_driven(rows[started])
    stamp = claims.held[started]
    assert rows[started].claimed_until == stamp.replace(tzinfo=None)
    assert claims.held_direction[started] == "ACTIVE"


@pytest.mark.parametrize("by", ["a_save", "a_retry"])
@pytest.mark.parametrize("reason", ["boom", PINNED])
@pytest.mark.parametrize("allocation", ["n1", "gone", "none"])
async def test_a_pending_join_is_the_row_started(stage, allocation, reason, by):
    """On this allocation, or moved off one it can hold nothing on. A pinned reason goes too:
    the terminal teardown leaves a pinned row as it is, and this one may now be a member."""
    row = await _seed(stage, PENDING, allocation, last_error=reason)
    assert await _start(stage, row_id=row if by == "a_retry" else None) == row
    rows = await _rows(stage)
    assert list(rows) == [row]
    assert _facts(rows[row]) == (*PENDING, stage.n1, 3, JOIN_STARTED)
    assert is_being_driven(rows[row])


async def test_a_re_add_turns_the_owed_removal_on_this_allocation_into_the_join(stage):
    row = await _seed(stage, OWED, "n1")
    assert await _start(stage) == row
    assert _facts((await _rows(stage))[row]) == (*PENDING, stage.n1, 3, JOIN_STARTED)


@pytest.mark.parametrize("claimed", [False, True])
@pytest.mark.parametrize("number", ["another", "the_same"])
async def test_an_owed_removal_on_another_allocation_keeps_its_row(stage, number, claimed):
    """While another pass drives that removal, a join in its number waits, and the save is
    applied again (WIRE-L2-10). A removal from another number touches only that number
    (docs/DRIVERS.md), so the join starts beside it."""
    if number == "the_same":
        stage.other = await stage.allocation(stage.vlan, apart=True)
    owed = await _seed(stage, OWED, "other", claimed_until=_in(60) if claimed else None)
    before = _facts((await _rows(stage))[owed])
    holds = ParkHolds()
    started = await _start(stage, holds=holds)
    rows = await _rows(stage)
    assert _facts(rows[owed]) == before
    if number == "the_same" and claimed:
        assert started is None and set(rows) == {owed}
        assert holds.opposed == {(stage.s1, P1, str(stage.other))}
        return
    assert set(rows) == {owed, started} and owed != started
    assert _facts(rows[started]) == (*PENDING, stage.n1, 0, JOIN_STARTED)
    assert holds.opposed == set()


async def test_a_pending_join_on_another_active_allocation_is_parked_in_the_same_commit(
    stage, caplog
):
    pending = await _seed(stage, PENDING, "other")
    started = await _start(stage)
    rows = await _rows(stage)
    assert _facts(rows[pending]) == (*OWED, stage.other, 0, JOIN_MOVED_PENDING_REMOVAL)
    assert _facts(rows[started]) == (*PENDING, stage.n1, 0, JOIN_STARTED)
    (line,) = [r for r in caplog.records if getattr(r, "action", "") == "l2_moved_join_parked"]
    assert line.levelname == "WARNING"


# --- when it refuses ---


@pytest.mark.parametrize(
    ("state", "allocation", "opposed"),
    [
        (ACTIVE, "n1", False),
        (ACTIVE, "other", False),
        (PENDING, "n1", False),
        (PENDING, "other", True),
        (OWED, "n1", True),
    ],
    ids=["a_member", "a_member_elsewhere", "started", "started_elsewhere", "being_removed"],
)
async def test_a_port_another_pass_has_in_hand_is_not_joined(stage, state, allocation, opposed):
    """Nothing is written. A save learns from `holds.opposed` that the other pass's drive ends
    in something else than what it wants, so it is applied again."""
    claimed = {} if state == ACTIVE else {"claimed_until": _in(60)}
    row = await _seed(stage, state, allocation, **claimed)
    before = _facts((await _rows(stage))[row])
    holds, claims = ParkHolds(), WiringRowClaims()
    assert await _start(stage, holds=holds, claims=claims) is None
    rows = await _rows(stage)
    assert list(rows) == [row] and _facts(rows[row]) == before
    assert len(holds.opposed) == opposed
    assert claims.held == {}


async def test_a_join_started_elsewhere_is_found_beside_a_row_on_this_allocation(stage):
    """The port owes a removal from N1, the row a join on N1 would take, while another pass is
    joining it to `other`: the port is not joined to a second number meanwhile."""
    owed = await _seed(stage, OWED, "n1")
    started = await _seed(stage, PENDING, "other", claimed_until=_in(60))
    before = {k: _facts(r) for k, r in (await _rows(stage)).items()}
    holds = ParkHolds()
    assert await _start(stage, holds=holds) is None
    assert {k: _facts(r) for k, r in (await _rows(stage)).items()} == before
    assert set(before) == {owed, started}
    assert holds.opposed == {(stage.s1, P1, str(stage.other))}


async def test_an_ended_claim_holds_nothing(stage):
    row = await _seed(stage, PENDING, "n1", claimed_until=_in(-1))
    assert await _start(stage) == row


async def test_an_ended_reservation_starts_no_join(stage):
    await stage.freeze()
    assert await _start(stage) is None
    assert await _rows(stage) == {}


async def test_a_released_allocation_starts_no_join_and_the_failure_is_recorded(stage):
    stage.n1 = stage.gone
    assert await _start(stage) is None
    (row,) = (await _rows(stage)).values()
    assert _facts(row) == (*PENDING, stage.gone, 1, JOIN_LOST_ALLOCATION_RELEASED)
    assert row.claimed_until is None


@pytest.mark.parametrize("now", ["released", "owes_a_removal", "claimed", "moved", "beside"])
async def test_a_retry_whose_row_has_changed_since_it_was_read_drives_nothing(stage, now):
    """`moved`: the row names another ACTIVE allocation. `beside`: the port has a row on this
    allocation too, which the one-live-row index keeps apart."""
    state, allocation, values = {
        "released": (("RELEASED", "RELEASED"), "n1", {}),
        "owes_a_removal": (OWED, "n1", {}),
        "claimed": (PENDING, "n1", {"claimed_until": _in(60)}),
        "moved": (PENDING, "other", {}),
        "beside": (PENDING, "gone", {}),
    }[now]
    row = await _seed(stage, state, allocation, **values)
    if now == "beside":
        await _seed(stage, OWED, "n1")
    before = {i: _facts(r) for i, r in (await _rows(stage)).items()}
    claims = WiringRowClaims()
    assert await _start(stage, row_id=row, claims=claims) is None
    assert {i: _facts(r) for i, r in (await _rows(stage)).items()} == before
    assert claims.held == {}
    assert claims.lost == ({row} if now in ("released", "claimed") else set())
    assert claims.wrong_direction == ({row} if now == "owes_a_removal" else set())


async def _take(row, **values):
    async with Sessions() as other:
        await other.execute(
            update(L2PortAssignment).where(L2PortAssignment.id == row).values(**values)
        )
        await other.commit()


async def test_the_rows_are_judged_as_they_stand_not_as_the_session_read_them(stage):
    row = await _seed(stage, PENDING, "n1")
    async with Sessions() as s:
        read = await s.get(L2PortAssignment, row)
        assert read.claimed_until is None
        await s.commit()
        await _take(row, claimed_until=_in(60))
        claims = WiringRowClaims()
        assert await start_l2_join(s, stage.a, stage.n1, stage.s1, P1, claims=claims) is None


async def test_a_row_joined_between_the_read_and_the_write_is_left_as_it_is(stage):
    """The write names the state it was decided on, and the next round reads the port again."""
    row = await _seed(stage, PENDING, "n1")
    real = l2_join_start._pending_join_elsewhere

    async def _joined_meanwhile(db, row_id, allocation):
        await _take(row, status="ACTIVE", last_error=None)
        return await real(db, row_id, allocation)

    with patch.object(l2_join_start, "_pending_join_elsewhere", new=_joined_meanwhile):
        assert await _start(stage) is None
    assert _facts((await _rows(stage))[row]) == (*ACTIVE, stage.n1, 3, None)


async def test_a_retry_s_lost_allocation_is_recorded_on_its_own_row(stage):
    """The port's other row, which owes a removal from that very allocation, stays as it is."""
    stage.n1 = stage.gone
    own, owed = await _seed(stage, PENDING, "none"), await _seed(stage, OWED, "gone")
    before = _facts((await _rows(stage))[owed])
    assert await _start(stage, row_id=own) is None
    rows = await _rows(stage)
    assert _facts(rows[owed]) == before
    assert _facts(rows[own]) == (*PENDING, NIL, 4, JOIN_LOST_ALLOCATION_RELEASED)


async def test_a_start_that_loses_every_round_is_raised_and_drives_nothing(stage):
    async def _lost(db, *_args, **_kwargs):
        await db.rollback()
        return l2_join_start._ROUND_LOST

    with patch.object(l2_join_start, "_start_once", new=_lost):
        with pytest.raises(LiveRowWriteRefused):
            await stage.save(P1)
    assert ("add_to_vlan", P1, stage.vlan) not in stage._calls


@pytest.mark.parametrize("state", [ACTIVE, OWED, ("RELEASED", "ACTIVE")])
async def test_the_teardown_s_word_changes_a_started_join_only(stage, state):
    row = await _seed(stage, state, "n1")
    before = _facts((await _rows(stage))[row])
    async with Sessions() as s:
        await owe_a_started_step(s, L2PortAssignment, row)
    assert _facts((await _rows(stage))[row]) == before


async def test_a_start_that_cannot_be_written_drives_nothing(stage):
    async def _refused(*_args, **_kwargs):
        raise OperationalError("INSERT", {}, Exception("connection lost"))

    with patch.object(wiring_step, "insert_live_row", new=_refused):
        with pytest.raises(OperationalError):
            await stage.save(P1)
    assert stage._calls == []
    assert await _rows(stage) == {}


# --- the other writers of the ledger leave it alone ---


async def _record_by_key(stage, s):
    await record_l2_membership_active(s, stage.a, stage.n1, stage.s1, P1)


async def _fail_by_key(stage, s):
    await record_l2_failed(s, stage.a, stage.n1, stage.s1, P1, 1, "boom", intended="ACTIVE")


@pytest.mark.parametrize("write", [_record_by_key, _fail_by_key])
async def test_a_write_by_key_leaves_a_join_started_on_another_allocation(stage, write):
    started = await _seed(stage, PENDING, "other", claimed_until=_in(60))
    before = _facts((await _rows(stage))[started])
    async with Sessions() as s:
        await write(stage, s)
    row = (await _rows(stage))[started]
    assert _facts(row) == before and is_being_driven(row)


async def test_a_save_that_drops_the_port_is_told_of_the_join_also_when_the_number_is_held(stage):
    """Another reservation's membership holds the number on the port, which settles a stale
    row nobody drives; a started join stays its holder's, and the save is applied again."""
    async with Sessions() as s:
        other = VlanAssignment(
            reservation_id=uuid.uuid4(),
            fabric_id=uuid.uuid4(),
            vlan_id=stage.vlan,
            switch_device_ids=[stage.s1],
            defined_switch_ids=[],
            created_switch_ids=[],
            status="ACTIVE",
        )
        s.add(other)
        await s.flush()
        s.add(
            L2PortAssignment(
                reservation_id=other.reservation_id,
                vlan_assignment_id=other.id,
                switch_device_id=uuid.UUID(stage.s1),
                port=P1,
                status="ACTIVE",
                intended="ACTIVE",
                attempts=0,
            )
        )
        await s.commit()
    started = await _seed(stage, PENDING, "n1", claimed_until=_in(60))
    read = (await _rows(stage))[started]
    holds = ParkHolds()
    async with Sessions() as s:
        parked = await park_stale_l2_build_unless_number_held(
            s, started, "its intent is gone", read_row=read, vlan_id=stage.vlan, hold=holds
        )
    assert parked is None
    assert _facts((await _rows(stage))[started]) == _facts(read)
    assert holds.opposed == {(stage.s1, P1, str(stage.n1))}


# --- how long, and what it costs ---


async def test_a_port_whose_pass_died_is_driven_by_the_first_tick_after_its_claim(stage):
    """The bound of WIRE-L2-9: at the default driver timeout the claim lasts 420 seconds from
    the start. A tick one second before that leaves the port alone, and so does a save; the
    first one at its end drives the join."""
    assert settings.execution_timeout_seconds == 30 and not settings.allow_driver_pip_install
    began = datetime.now(timezone.utc)
    stage.fault = "process_ended"
    await stage.step("the join", stage.save(P1))
    (row,) = (await _rows(stage)).values()
    stamp = row.claimed_until.replace(tzinfo=timezone.utc)
    assert timedelta(0) <= stamp - timedelta(seconds=420) - began < timedelta(seconds=30)

    class _Clock(datetime):
        at = stamp

        @classmethod
        def now(cls, tz=None):
            return cls.at

    with (
        patch("app.services.wiring_claim.datetime", _Clock),
        patch("app.services.l2_membership_service.datetime", _Clock),
    ):
        _Clock.at = stamp - timedelta(seconds=1)
        assert await stage.tick(P1) == []
        assert ("add_to_vlan", P1, stage.vlan) not in await stage.save(P1)
        _Clock.at = stamp
        assert await stage.tick(P1) == [("add_to_vlan", P1, stage.vlan)]
    assert (await _rows(stage))[row.id].status == "ACTIVE"


async def test_a_join_a_save_started_at_the_attempts_cap_is_driven_once_its_claim_has_ended(stage):
    """A save joins a port whose row is at the cap and its pass dies; the event is delivered
    again inside the claim and leaves the port to its holder. The tick after the claim drives
    it, and a failure it records is at the cap again."""
    cap = settings.wiring_retry_max_attempts
    row = await _seed(stage, PENDING, "n1", attempts=cap)
    stage.fault = "process_ended"
    await stage.step("the join", stage.save(P1))
    assert ("add_to_vlan", P1, stage.vlan) not in await stage.save(P1)
    await stage.end_claims()
    stage.refuse = {(stage.s1, "add_to_vlan")}
    assert await stage.tick(P1) == [("add_to_vlan", P1, stage.vlan)]
    assert (await _rows(stage))[row].attempts > cap
    assert await stage.tick(P1) == []


@pytest.mark.parametrize("timeout", [1, 4, 14, 30, 120])
def test_the_claim_outlives_the_call_and_the_tries_for_its_result(timeout, monkeypatch):
    """The longest a holder may take between its start and its record: every attempt of the
    add to its timeout with the backoff, and the result tried to the end of its window
    (CFG-EXEC-25); then the same for the undo of a lost join."""
    from app.services.execution_service import RESULT_WRITE_WINDOW_SECONDS
    from app.services.wiring_claim import _worst_case_ms, claim_budget

    monkeypatch.setattr(settings, "execution_timeout_seconds", timeout)
    longest = 2 * (_worst_case_ms(1) / 1000 + RESULT_WRITE_WINDOW_SECONDS)
    assert claim_budget(l2_join_start.JOIN_DRIVER_ACTIONS).total_seconds() > longest


@pytest.mark.parametrize("ports", [1, 5])
async def test_a_first_join_costs_one_commit_more_and_a_retry_none(stage, ports):
    """Counted against the same pass with the start replaced by what came before it: nothing
    for a save's first join, the claim's own commit for a retry."""
    names = [f"0/1/{i}" for i in range(ports)]
    commits = []

    def _count(_conn):
        commits.append(1)

    async def _of(call) -> int:
        commits.clear()
        await call
        return len(commits)

    async def _as_before(db, res, va, switch, port, *, claims, row_id=None, holds=None):
        if row_id is None:
            row_id = uuid.uuid4()  # a row that is not there: the record inserts its own
        else:
            assert await claims.claim(db, L2PortAssignment, row_id, intended="ACTIVE")
        step = under_a_step("add_to_vlan", switch, port)
        return replace(step, row_id=row_id)

    event.listen(test_engine.sync_engine, "commit", _count)
    try:
        counts = {}
        for name, start in (("now", l2_join_start.start_l2_join), ("before", _as_before)):
            fresh = JoinStage(Sessions, 300 if name == "now" else 301)
            await fresh.seed_n1()
            with patch.object(l2_join_start, "start_l2_join", new=start):
                save = await _of(fresh.save(*names))
                failed = [
                    await fresh.seed_row(p, status="FAILED", switch=fresh.s2, last_error="boom")
                    for p in names
                ]
                far = [(fresh.s2, p) for p in names]
                counts[name] = (save, await _of(fresh.tick(*names, *far)))
            assert [(await fresh.row(r))[0] for r in failed] == ["ACTIVE"] * ports
    finally:
        event.remove(test_engine.sync_engine, "commit", _count)
    assert counts["now"] == (counts["before"][0] + ports, counts["before"][1])


async def test_every_add_in_the_product_is_driven_by_the_function_that_starts_it():
    """`_apply_one_vlan_action` is the one caller of add_to_vlan (`PORT_ACTIONS` guard), and
    drives nothing when the start answers None."""
    calls = []

    async def _none(*_args, **_kwargs):
        return None

    async def _drive(*args, **_kwargs):
        calls.append(args)

    with (
        patch.object(l2_join_start, "start_l2_join", new=_none),
        patch.object(nats_consumer, "_drive_vlan_call", new=_drive),
    ):
        await nats_consumer._apply_one_vlan_action(
            None, "add_to_vlan", "", {}, set(), None, None, "", None, P2, 300, None
        )
    assert calls == []
