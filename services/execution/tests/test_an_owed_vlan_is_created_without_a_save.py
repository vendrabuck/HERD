"""While a reservation is live, every switch its allocation names has the VLAN, or the create is
owed, tried again without a save, and shown (WIRE-VLAN-15, WIRE-STATUS-15). On SQLite, through the
service's own reconcile, tick, manual retry, and status route; the cases and the passes that meet
run on PostgreSQL 16 in test_an_owed_vlan_is_created_without_a_save_live_pg.py.
"""

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from app.config import settings
from app.database import Base
from app.models.l2_port_assignment import L2PortAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services import nats_consumer, vlan_define, vlan_define_retry, vlan_service
from app.services.vlan_define import (
    DefineClaim,
    DefineRecord,
    claim_ended_if_raised,
    forget_left_defines,
    record_define_failed,
    without_driver_text,
)
from app.services.vlan_define_retry import owed_defines
from app.services.wiring.upstream import TransientUpstreamError
from app.services.wiring_claim import claim_budget, claim_is_live, claim_until
from app.services.wiring_due import CREATE_STARTED
from app.services.wiring_retry_service import reattempt_reservation
from app.services.wiring_step import (
    CREATE_IS_ANOTHER_PASS_S,
    CREATE_WAITS_FOR_A_DELETE,
    start_vlan_create,
)
from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._held_allocation_stage import P1, P2, P3
from tests._owed_define_stage import (
    ATTEMPTS,
    FAILURES,
    SECRET,
    PathStage,
    a_create_that_failed_once,
    statements,
    the_vlan_is_there,
)

engine = create_async_engine(
    "sqlite+aiosqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
Sessions = async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def _tables():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
def stage():
    return PathStage(Sessions)


def _login(stage, *switches):
    stage.refuse = {(s, "login") for s in switches}


# --- the create is tried again, and shown meanwhile ---


@pytest.mark.parametrize("channel", ["tick", "manual_retry"])
@pytest.mark.parametrize("how", FAILURES)
async def test_a_create_that_failed_on_a_switch_between_is_made_without_a_save(stage, how, channel):
    await a_create_that_failed_once(stage, how)
    stage.calls.clear()
    await getattr(stage, channel)(*stage.path(stage.t1))
    assert stage.calls == [(stage.t1, a) for a in ("login", "create_vlan", "logout")]
    await the_vlan_is_there(stage)
    if channel == "tick":
        assert (stage.stats["defines_due"], stage.stats["defines_made"]) == (1, 1)
        assert (stage.stats["rows_due"], stage.stats["rows_retried"]) == (0, 0)
    else:
        (told,) = stage.results
        assert (told["outcome"], told["status"], told["port"]) == ("reconnected", "ACTIVE", None)
        assert told["switch_device_id"] == stage.t1


async def test_a_switch_that_never_answers_is_asked_up_to_the_cap_of_a_row(stage):
    """The attempts add up as a row's do, the tick stops at the cap, and the manual retry and the
    next save go on."""
    path = stage.path(stage.t1)
    _login(stage, stage.t1)
    await stage.save(*path)
    passes = 1
    for _ in range(10):
        before = len(stage.calls)
        await stage.tick(*path)
        passes += len(stage.calls) > before
    cap = settings.wiring_retry_max_attempts
    assert passes == -(-cap // ATTEMPTS)
    assert (await stage.record(stage.t1)).attempts == passes * ATTEMPTS >= cap
    row = (await stage.switch_rows())[stage.t1]
    assert (row["status"], row["retryable"]) == ("FAILED", True)
    assert stage.stats["defines_due"] == 0

    stage.calls.clear()
    await stage.manual_retry(*path)
    (told,) = stage.results
    assert (told["outcome"], told["status"]) == ("still_failed", "FAILED")
    assert told["attempts"] == (passes + 1) * ATTEMPTS
    assert stage.calls == [(stage.t1, "login")] * ATTEMPTS
    _login(stage)
    await stage.save(*path)
    await the_vlan_is_there(stage)


async def test_of_two_switches_between_only_the_one_that_failed_is_asked_again(stage):
    path = stage.path(stage.t1, stage.t2)
    _login(stage, stage.t2)
    await stage.save(*path)
    assert set(await stage.switch_rows()) == {stage.t2}
    stage.calls.clear()
    await stage.tick(*path)
    assert {switch for switch, _ in stage.calls} == {stage.t2}
    _login(stage)
    await stage.tick(*path)
    await the_vlan_is_there(stage)
    assert stage.asked.count(stage.t1) == 1


async def test_a_switch_where_a_port_waits_is_left_to_the_port_s_row(stage):
    """T1 is between two ports and holds one itself: its row says that the VLAN is missing, and
    its retry creates it once. A row that no retry drives leaves the create to itself."""
    path = stage.path(stage.t1, ports=(P1, (stage.s2, P2), (stage.t1, P3)))
    _login(stage, stage.t1)
    await stage.save(*path)
    assert await stage.port_rows() == [(P1, "ACTIVE"), (P2, "ACTIVE"), (P3, "FAILED")]
    assert await stage.switch_rows() == {}
    assert (await stage.record(stage.t1)).attempts == ATTEMPTS
    await stage.tick(*path)
    assert stage.stats["defines_due"] == 0
    async with Sessions() as s:
        pinned = {"last_error": "recorded hop unresolvable: a port of another kind"}
        mine = L2PortAssignment.port == P3
        await s.execute(update(L2PortAssignment).where(mine).values(**pinned))
        await s.commit()
    assert set(await stage.switch_rows()) == {stage.t1}
    _login(stage)
    await stage.tick(*path)
    await the_vlan_is_there(stage)
    assert sorted(stage.asked) == sorted([stage.s1, stage.s2, stage.t1])


async def test_one_tick_asks_a_switch_once_whoever_comes_to_it(stage):
    """A pending join's retry creates the VLAN on every switch of its allocation. What it made,
    and what it failed to make, the same tick does not ask for again."""
    path = stage.path(stage.t1)
    stage.refuse = {(stage.t1, "create_vlan"), (stage.s1, "add_to_vlan")}
    await stage.save(*path)
    for refuse, calls in ((stage.refuse, ATTEMPTS), (set(), 1)):
        stage.refuse, before = refuse, len(stage.asked)
        await stage.tick(*path)
        assert stage.stats["defines_due"] == 1
        assert len(stage.asked) - before == calls
    await the_vlan_is_there(stage)
    assert await stage.port_rows() == [(P1, "ACTIVE"), (P2, "ACTIVE")]


async def test_a_create_that_was_never_asked_reads_as_in_progress_and_is_made(stage):
    """What a pass that was cut off before the create leaves, and a row from before the column."""
    await a_create_that_failed_once(stage, "the_call_is_refused")
    async with Sessions() as s:
        await s.execute(update(VlanAssignment).values(define_records={}))
        await s.commit()
    row = (await stage.switch_rows())[stage.t1]
    assert (row["status"], row["in_progress"], row["attempts"]) == ("FAILED", True, 0)
    await stage.tick(*stage.path(stage.t1))
    await the_vlan_is_there(stage)


async def test_a_pinned_reason_is_left_to_a_save(stage):
    path = stage.path(stage.t1)
    stage.broken = {stage.t1}
    await stage.save(*path)
    row = (await stage.switch_rows())[stage.t1]
    assert (row["retryable"], row["attempts"]) == (False, 0)
    stage.broken, before = set(), len(stage.calls)
    await stage.tick(*path)
    assert stage.stats["defines_due"] == 0
    await stage.manual_retry(*path)
    assert [one["outcome"] for one in stage.results] == ["not_retryable"]
    assert len(stage.calls) == before
    await stage.save(*path)
    await the_vlan_is_there(stage)


# --- a save meanwhile ---


async def test_a_save_that_arrives_makes_it_and_the_tick_asks_nothing(stage):
    await a_create_that_failed_once(stage, "the_call_is_refused")
    path = stage.path(stage.t1)
    await stage.save(*path)
    await the_vlan_is_there(stage)
    before = len(stage.calls)
    await stage.tick(*path)
    assert len(stage.calls) == before


async def test_a_switch_a_save_took_off_the_path_gets_nothing_and_starts_anew_when_it_is_back(
    stage,
):
    await a_create_that_failed_once(stage, "the_login_is_refused")
    await stage.save(*stage.path())
    assert await stage.switch_rows() == {} and await stage.record(stage.t1) == DefineRecord()
    for channel in (stage.tick, stage.manual_retry):
        stage.calls.clear()
        await channel(*stage.path())
        assert stage.calls == []
    assert not await stage.has_vlan(stage.t1)
    _login(stage, stage.t1)
    await stage.save(*stage.path(stage.t1))
    assert (await stage.record(stage.t1)).attempts == ATTEMPTS


@pytest.mark.parametrize("channel", ["tick", "manual_retry"])
async def test_a_switch_the_fork_uses_no_more_is_not_asked_before_the_save_is_applied(
    stage, channel
):
    await a_create_that_failed_once(stage, "the_login_is_refused")
    stage.calls.clear()
    await getattr(stage, channel)(*stage.path())
    assert stage.calls == [] and (await stage.record(stage.t1)).attempts == ATTEMPTS
    if channel == "manual_retry":
        assert [one["outcome"] for one in stage.results] == ["still_failed"]


async def test_while_a_save_runs_its_creates_are_left_to_it(stage):
    await a_create_that_failed_once(stage, "the_login_is_refused")
    path = stage.path(stage.t1)
    stage.calls.clear()
    async with nats_consumer.wiring_pass_slot(stage.factory(), stage.a):
        await stage.tick(*path)
        await stage.manual_retry(*path)
    assert stage.calls == [] and [o["outcome"] for o in stage.results] == ["in_progress"]
    await stage.tick(*path)
    await the_vlan_is_there(stage)


async def test_manual_retries_hold_one_pass_slot_at_a_time(stage):
    """A slot is a database connection outside the pool, and requests come in any number."""
    path, mine = stage.path(stage.t1), []
    _login(stage, stage.t1)
    for _ in range(3):
        stage.a = str(uuid.uuid4())
        await stage.save(*path)
        mine.append(stage.a)
    _login(stage)
    held, most = set(), []
    real = nats_consumer.wiring_pass_slot

    @asynccontextmanager
    async def _counted(factory, reservation_id, *, wait=True):
        async with real(factory, reservation_id, wait=wait) as slot:
            held.add(reservation_id)
            most.append(len(held))
            await asyncio.sleep(0.01)
            yield slot
            held.discard(reservation_id)

    with patch.object(nats_consumer, "wiring_pass_slot", _counted), stage.stand_ins():
        answers = await asyncio.gather(
            *(reattempt_reservation(a, stage.factory(), reader=stage.reader(*path)) for a in mine)
        )
    assert [a["results"][0]["outcome"] for a in answers] == ["reconnected"] * 3
    assert most == [1, 1, 1]


# --- upstreams that do not answer ---


def _said(caplog, error_class: str) -> bool:
    """The retry's own lines name the class, and none has the text."""
    lines = [r for r in caplog.records if r.name == vlan_define_retry.__name__]
    assert not any(SECRET in r.getMessage() for r in lines)
    return bool(lines) and {r.error_class for r in lines} == {error_class}


async def _fails(*_args, **_kwargs):
    raise TransientUpstreamError("upstream 503 " + SECRET)


@pytest.mark.parametrize("what", ["the_fork", "the_switch"])
async def test_an_upstream_that_does_not_answer_counts_no_attempt(stage, what, caplog):
    await a_create_that_failed_once(stage, "the_login_is_refused")
    path, known = stage.path(stage.t1), await stage.record(stage.t1)
    stage.calls.clear()
    real = nats_consumer._run_vlan_definition_op
    broken = {"the_fork": (_fails, real), "the_switch": (None, _fails)}[what]
    reader = stage.reader(*path)
    if broken[0]:
        reader.read_fork_intent = _fails
    with (
        patch.object(stage, "reader", lambda *_: reader),
        patch.object(nats_consumer, "_run_vlan_definition_op", broken[1]),
    ):
        await stage.tick(*path)
        if what == "the_fork":
            await stage.manual_retry(*path)
            assert [o["outcome"] for o in stage.results] == ["still_failed"]
        else:
            with pytest.raises(TransientUpstreamError):
                await stage.manual_retry(*path)
    assert stage.calls == [] and await stage.record(stage.t1) == known
    assert _said(caplog, "TransientUpstreamError")
    await stage.tick(*path)
    await the_vlan_is_there(stage)


# --- the other direction ---


async def test_a_healthy_lab_is_asked_nothing_over_a_hundred_ticks(stage):
    """Five reservations whose switches all have their VLANs, one with a defined switch it has
    left, one still in the order its first read gave: no driver call, and one statement a tick."""
    path = stage.path(stage.t1)
    for n in range(5):
        stage.a = str(uuid.uuid4())
        await stage.save(*path)
    await stage.save(*stage.path())
    async with Sessions() as s:
        row = await s.get(VlanAssignment, (await stage.allocation_row()).id)
        row.switch_device_ids = list(reversed(row.switch_device_ids))
        await s.commit()
    stage.calls.clear()

    async def _no_defines(_factory):
        return []

    counts = []
    for due in (_no_defines, vlan_define_retry.due_defines):
        with (
            patch("app.services.wiring_retry_service.due_defines", new=due),
            statements(engine) as sent,
        ):
            await stage.tick(*path)
        counts.append(len(sent))
    assert counts[1] - counts[0] == 1
    for _ in range(100):
        await stage.tick(*path)
    assert stage.calls == []


async def test_nothing_is_created_for_a_reservation_that_ended(stage):
    """Also one that ends between the tick's choice and its start, and the teardown deletes what
    a tick created as what a save did."""
    path = stage.path(stage.t1, stage.t2)
    _login(stage, stage.t1, stage.t2)
    await stage.save(*path)
    _login(stage, stage.t2)
    await stage.tick(*path)
    assert await stage.has_vlan(stage.t1)
    _login(stage)
    stage.calls.clear()
    real = nats_consumer._define_pending_for_allocations

    async def _ended_first(*args, **kwargs):
        await stage.end()
        return await real(*args, **kwargs)

    with patch.object(nats_consumer, "_define_pending_for_allocations", _ended_first):
        await stage.tick(*path)
    assert stage.stats["defines_due"] == 1 and stage.calls == []
    assert await stage.switch_rows() == {}
    await stage.tick(*path)
    assert stage.stats["defines_due"] == 0 and stage.calls == []
    await stage.finish()
    assert stage.vlans == set()


@pytest.mark.parametrize("state", ["released", "held", "no_member", "ports_leave"])
async def test_an_allocation_nothing_uses_is_owed_nothing(stage, state):
    await a_create_that_failed_once(stage, "the_login_is_refused")
    until = claim_until(claim_budget()) if state == "held" else None
    async with Sessions() as s:
        if state == "ports_leave":
            leaves = {"status": "FAILED", "intended": "RELEASED", "attempts": 99}
            await s.execute(update(L2PortAssignment).values(**leaves))
        elif state == "no_member":
            await s.execute(update(L2PortAssignment).values(status="RELEASED"))
        else:
            values = {"status": "RELEASED", "number_held_until": until}
            await s.execute(update(VlanAssignment).values(**values))
        await s.commit()
        assert await owed_defines(s) == []
    stage.calls.clear()
    await stage.tick(*stage.path(stage.t1))
    assert stage.calls == []


async def test_a_create_waits_for_the_delete_of_its_number_and_says_so(stage):
    """No attempt is counted for the wait, and the tick after the delete creates the VLAN."""
    await a_create_that_failed_once(stage, "the_login_is_refused")
    path, number = stage.path(stage.t1), (await stage.allocation_row()).vlan_id
    held = {"status": "RELEASED", "number_held_until": claim_until(claim_budget())}
    other = await stage.new_allocation(
        number, fabric_id=uuid.uuid4(), created_switch_ids=[stage.t1], **held
    )
    stage.calls.clear()
    await stage.tick(*path)
    assert stage.calls == []
    row = (await stage.switch_rows())[stage.t1]
    assert row["last_error"] == f"create_vlan failed: {CREATE_WAITS_FOR_A_DELETE}"
    assert row["attempts"] == ATTEMPTS
    await stage.end_the_hold(other)
    await stage.tick(*path)
    await the_vlan_is_there(stage)


async def test_a_create_whose_allocation_is_released_meanwhile_is_undone(stage):
    await a_create_that_failed_once(stage, "the_login_is_refused")
    real = vlan_service.record_allocation_defined

    async def _ended_first(*args, **kwargs):
        await stage.end_beside()
        return await real(*args, **kwargs)

    with patch.object(vlan_service, "record_allocation_defined", new=_ended_first):
        await stage.tick(*stage.path(stage.t1))
    assert stage.vlans == set()


async def test_what_one_reservation_raises_keeps_no_other_from_its_turn(stage, caplog):
    path, first = stage.path(stage.t1), stage.a
    _login(stage, stage.t1)
    await stage.save(*path)
    stage.a = str(uuid.uuid4())
    await stage.save(*path)
    _login(stage)
    real = nats_consumer._define_pending_for_allocations

    async def _first_raises(ids, ctx, factory, retried=None):
        async with Sessions() as s:
            rows = [await s.get(VlanAssignment, va) for va in ids]
        if any(str(row.reservation_id) == first for row in rows):
            raise RuntimeError(SECRET)
        return await real(ids, ctx, factory, retried=retried)

    with patch.object(nats_consumer, "_define_pending_for_allocations", _first_raises):
        await stage.tick(*path)
    assert (stage.stats["defines_due"], stage.stats["defines_made"]) == (2, 1)
    await the_vlan_is_there(stage)
    assert _said(caplog, "RuntimeError")
    with patch.object(vlan_define_retry, "owed_defines", _fails):
        await stage.tick(*path)
    assert stage.stats["defines_due"] == 0


async def test_a_tick_takes_a_batch_and_leaves_the_allocation_s_other_switch(
    stage, monkeypatch, caplog
):
    monkeypatch.setattr(settings, "wiring_retry_batch_size", 1)
    path = stage.path(stage.t1, stage.t2)
    _login(stage, stage.t1, stage.t2)
    await stage.save(*path)
    _login(stage)
    for left in (1, 0):
        await stage.tick(*path)
        assert stage.stats["defines_due"] == 1 and len(await stage.owed()) == left
    assert [r for r in caplog.records if r.name == vlan_define_retry.__name__] == []


# --- the claim ---


async def _seeded(stage) -> VlanAssignment:
    await a_create_that_failed_once(stage, "the_login_is_refused")
    return await stage.allocation_row()


async def test_a_claimed_create_is_its_holder_s(stage):
    """A save, a tick, and a manual retry leave it, and a port there waits for the next tick."""
    va = await _seeded(stage)
    async with Sessions() as s:
        assert await start_vlan_create(s, va.id, stage.t1, held := DefineClaim()) is not None
        assert await start_vlan_create(s, va.id, stage.t1, late := DefineClaim()) is None
    assert late.refusal == CREATE_IS_ANOTHER_PASS_S and late.until is None
    record = await stage.record(stage.t1)
    assert record == DefineRecord(ATTEMPTS, CREATE_STARTED, held.until)
    row = (await stage.switch_rows())[stage.t1]
    assert (row["in_progress"], row["status"]) == (True, "FAILED")
    stage.calls.clear()
    path = stage.path(stage.t1, ports=(P1, (stage.s2, P2), (stage.t1, P3)))
    await stage.tick(*path)
    assert stage.stats["defines_due"] == 0
    await stage.manual_retry(*path)
    assert [one["outcome"] for one in stage.results] == ["in_progress"]
    await stage.save(*path)
    assert stage.calls == [] and await stage.record(stage.t1) == record
    (waits,) = [r for r in await stage.rows() if r.port == P3]
    assert (waits.status, waits.attempts) == ("FAILED", 0)
    assert waits.last_error == f"create_vlan failed: {CREATE_IS_ANOTHER_PASS_S}"
    async with Sessions() as s:
        await record_define_failed(s, va.id, stage.t1, 3, "boom", held)
    assert await stage.record(stage.t1) == DefineRecord(2 * ATTEMPTS, "boom")
    await stage.tick(*path)
    await the_vlan_is_there(stage)
    assert (P3, "ACTIVE") in await stage.port_rows()


async def test_a_claim_that_ran_out_is_work_again_at_the_cap_too(stage):
    await _seeded(stage)
    over = datetime.now(timezone.utc) - timedelta(seconds=1)
    cap = settings.wiring_retry_max_attempts
    await stage.set_record(stage.t1, DefineRecord(cap, "boom", over))
    await stage.tick(*stage.path(stage.t1))
    assert stage.stats["defines_due"] == 0
    await stage.set_record(stage.t1, DefineRecord(cap, CREATE_STARTED, over))
    await stage.tick(*stage.path(stage.t1))
    await the_vlan_is_there(stage)


async def test_a_failure_is_written_only_while_the_create_is_owed(stage):
    va = await _seeded(stage)
    async with Sessions() as s:
        for switch in (stage.s1, str(uuid.uuid4())):  # one that has the VLAN, one not named
            await record_define_failed(s, va.id, switch, 3, "boom", DefineClaim())
    assert set((await stage.allocation_row()).define_records) == {stage.t1}


async def test_a_late_holder_writes_no_failure_over_another_pass(stage):
    va = await _seeded(stage)
    async with Sessions() as s:
        await start_vlan_create(s, va.id, stage.t1, late := DefineClaim())
        over = datetime.now(timezone.utc) - timedelta(seconds=1)
        record = await stage.record(stage.t1)
        await stage.set_record(stage.t1, DefineRecord(record.attempts, CREATE_STARTED, over))
        await start_vlan_create(s, va.id, stage.t1, now := DefineClaim())
        await record_define_failed(s, va.id, stage.t1, 3, "late", late)
        assert (await stage.record(stage.t1)).claimed_until == now.until
        assert await vlan_service.record_allocation_defined(s, va.id, stage.t1, created=True)
        await record_define_failed(s, va.id, stage.t1, 3, "late", now)
    row = await stage.allocation_row()
    assert row.define_records == {} and stage.t1 in row.defined_switch_ids


@pytest.mark.parametrize("raised, left", [(RuntimeError, False), (asyncio.CancelledError, True)])
async def test_a_pass_that_raised_ends_its_claim_and_a_cancelled_one_keeps_it(stage, raised, left):
    await _seeded(stage)
    real = nats_consumer._run_driver_with_retry

    async def _raises(path, action, *args, **kwargs):
        if action == "create_vlan":
            raise raised(SECRET)
        return await real(path, action, *args, **kwargs)

    with patch.object(nats_consumer, "_run_driver_with_retry", _raises):
        if left:
            with pytest.raises(raised):
                await stage.save(*stage.path(stage.t1))
        else:
            await stage.tick(*stage.path(stage.t1))
    record = await stage.record(stage.t1)
    assert claim_is_live(record.claimed_until) is left
    assert (record.attempts, record.last_error) == (ATTEMPTS, CREATE_STARTED)


async def test_a_claim_that_cannot_be_ended_hides_no_exception(caplog):
    claim = DefineClaim(until=claim_until(claim_budget()))

    def _no_session():
        raise OSError(SECRET)

    with pytest.raises(RuntimeError, match="the first"):
        async with claim_ended_if_raised(_no_session, uuid.uuid4(), "s", claim):
            raise RuntimeError("the first")
    (line,) = [r for r in caplog.records if r.name == vlan_define.__name__]
    assert line.error_class == "OSError" and SECRET not in line.getMessage()


async def test_what_is_known_of_a_switch_that_left_goes_unless_a_pass_holds_it(stage):
    va = await _seeded(stage)
    gone, held = str(uuid.uuid4()), str(uuid.uuid4())
    claimed = DefineRecord(1, CREATE_STARTED, claim_until(claim_budget()))
    await stage.set_record(gone, DefineRecord(3, "boom"))
    await stage.set_record(held, claimed)
    async with Sessions() as s:
        await forget_left_defines(s, va.id)
    assert set((await stage.allocation_row()).define_records) == {stage.t1, held}


@pytest.mark.parametrize(
    "error, kept",
    [
        (SECRET, "the driver reported a failure"),
        (f"driver login failed: {SECRET}", "driver login failed"),
        (
            "driver login failed: driver raised OSError",
            "driver login failed: driver raised OSError",
        ),
        ("driver raised NetmikoAuthError", "driver raised NetmikoAuthError"),
        (f"driver raised OSError: {SECRET}", "the driver reported a failure"),
        (f"driver raised OSError\n{SECRET}", "the driver reported a failure"),
        (f"{SECRET} driver login failed: driver raised OSError", "the driver reported a failure"),
        ("driver raised " + "A" * 101, "the driver reported a failure"),
        ("Execution timed out after 30s", None),
    ],
)
def test_no_text_of_the_driver_or_switch_is_kept(error, kept):
    assert without_driver_text(error) == (kept or error)
