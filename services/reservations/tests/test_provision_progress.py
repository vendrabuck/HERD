"""The provision timeout measures silence, not the time since the booking (issue #2584,
RES-SWEEP-6, RES-PROGRESS-1 to RES-PROGRESS-6).

Both directions, as tables over the sweep's real cycle: a reservation is not failed while
execution is at work on it or on what is ahead of it, and every way that work can stop ends
it. The times below are seconds before the cycle; the timeout is 900 and the longest wait
behind other work 86400, the defaults. Races are in test_provision_progress_live_pg.py.
"""

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from app.config import Settings, settings
from app.database import Base, engine
from app.models.outbox import OutboxEvent
from app.models.reservation import (
    ProvisionFailure,
    ReservationStatus,
    provisioning_answer,
)
from app.routers.reservations import _withhold_from_other_users
from app.schemas.reservation import ReservationResponse
from app.services import activity_consumer, provision_progress, reservation_service
from app.tasks import expiration
from herd_common.jetstream import PermanentMessageError
from herd_common.provision_progress import (
    ProvisionStage,
    build_provision_progress,
)
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests._waiting_rows import read, sign, utc, waiting_row

sessions = async_sessionmaker(engine, expire_on_commit=False)

PENDING_PROVISION = ReservationStatus.PENDING_PROVISION
FAILED = ReservationStatus.FAILED
S = ProvisionStage
F = ProvisionFailure
DAY = 86400
ALWAYS = provision_progress.HEARD_ALWAYS


@pytest.fixture(autouse=True)
async def tables():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    with (
        patch.object(expiration, "end_fork_and_release_devices", new=AsyncMock()),
        patch.object(reservation_service, "end_fork_and_release_devices", new=AsyncMock()),
    ):
        yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
def now():
    return datetime.now(timezone.utc)


def ago(now, seconds):
    return now - timedelta(seconds=seconds)


async def store(*rows):
    async with sessions() as db:
        db.add_all(rows)
        await db.commit()
    return [row.id for row in rows]


async def hear(one_sign, at):
    async with sessions() as db:
        await provision_progress.record_progress(db, one_sign, at)
        await db.commit()


async def failed_events(rid):
    async with sessions() as db:
        events = (await db.scalars(select(OutboxEvent))).all()
    return [
        e
        for e in events
        if e.subject == "herd.reservations.failed" and e.payload["reservation_id"] == str(rid)
    ]


# What was last stored on a row, and what the cycle makes of it: (case, seconds waited,
# seconds since the last sign or None, stage, the failure or None when it goes on waiting).
CYCLES = [
    ("fresh, nothing heard", 899, None, None, None),
    ("nothing ever heard", 901, None, None, F.NOT_STARTED),
    ("nothing ever heard, past the longest wait", DAY + 901, None, None, F.NOT_STARTED),
    ("waits behind work that goes on", 50_000, 30, None, None),
    ("waits behind work that stopped", 50_000, 901, None, F.NOT_STARTED),
    ("waited the longest time behind others", DAY + 901, 901, None, F.QUEUE_TOO_LONG),
    ("at work on it, past the old timeout", 5_000, 899, S.MAKING, None),
    ("at work on it, past the longest wait", 2 * DAY, 30, S.MAKING, None),
    ("went silent at work on it", 5_000, 901, S.MAKING, F.STOPPED),
    ("another try is due", 5_000, 120, S.RETRYING, None),
    ("the other try never came", 5_000, 901, S.RETRYING, F.STOPPED),
    ("made, the result on its way", 5_000, 10, S.FINISHED, None),
    ("made, the result lost", 5_000, 901, S.FINISHED, F.RESULT_LOST),
    ("given up, the report lost", 5_000, 901, S.GAVE_UP, F.GIVEN_UP),
    ("a step that hangs", 5_000, 901, S.STALLED, F.STEP_OVERRAN),
]


@pytest.mark.parametrize(
    "waited, silent, stage, failure", [c[1:] for c in CYCLES], ids=[c[0] for c in CYCLES]
)
async def test_the_sweep_judges_the_silence(now, waited, silent, stage, failure):
    heard = None if silent is None else ago(now, silent)
    (rid,) = await store(
        waiting_row(now, waited=waited, provision_progress_at=heard, provision_stage=stage)
    )
    await expiration._run_expiration_cycle()
    row = await read(sessions, rid)
    assert row.provision_failure == (failure.value if failure else None)
    assert row.status == (FAILED if failure else PENDING_PROVISION)
    assert len(await failed_events(rid)) == (1 if failure else 0)
    assert (row.ended_at is not None) == bool(failure)


@pytest.mark.parametrize("timeout", [900, 0])
async def test_a_wait_ends_with_the_reservations_own_time(now, monkeypatch, timeout):
    """Whatever is being heard, and also with the timeout disabled."""
    monkeypatch.setattr(settings, "provision_timeout_seconds", timeout)
    ended, open_ = await store(
        waiting_row(
            now,
            waited=300,
            end_time=ago(now, 1),
            provision_progress_at=now,
            provision_stage=S.MAKING,
        ),
        waiting_row(now, waited=300),
    )
    await expiration._run_expiration_cycle()
    row = await read(sessions, ended)
    assert (row.status, row.provision_failure) == (FAILED, F.WINDOW_ENDED)
    assert (await read(sessions, open_)).status == PENDING_PROVISION


async def test_a_sign_from_before_the_row_began_to_wait_is_not_its_silence(now):
    """A row that went back to PENDING and was claimed again keeps its old columns."""
    (rid,) = await store(
        waiting_row(now, waited=60, provision_progress_at=ago(now, 5_000), provision_stage=None)
    )
    await expiration._run_expiration_cycle()
    assert (await read(sessions, rid)).status == PENDING_PROVISION


# (case, what the sweep is told of since when signs can be heard, waited, fails)
DEAF = [
    ("listening for the whole timeout", 901, 5_000, True),
    ("listening for less than it", 899, 5_000, False),
    ("not listening", None, 5_000, False),
    ("not listening, past every bound", None, DAY + 901, True),
    ("not listening, just inside the bound", None, DAY + 899, False),
]


@pytest.mark.parametrize("since, waited, fails", [c[1:] for c in DEAF], ids=[c[0] for c in DEAF])
async def test_silence_counts_only_while_signs_can_be_heard(now, since, waited, fails):
    (rid,) = await store(waiting_row(now, waited=waited))
    await expiration._run_expiration_cycle(None if since is None else ago(now, since))
    assert (await read(sessions, rid)).status == (FAILED if fails else PENDING_PROVISION)


async def test_a_physical_row_is_measured_from_its_claim_whatever_is_heard(now):
    row = waiting_row(now, waited=901, wanted=0)
    (rid,) = await store(row)
    await hear(sign(now), now)
    assert (await read(sessions, rid)).provision_progress_at is None
    await expiration._run_expiration_cycle(None)
    assert (await read(sessions, rid)).status == ReservationStatus.PENDING


async def test_a_sign_that_commits_between_the_select_and_the_claim_keeps_the_row(now):
    (rid,) = await store(waiting_row(now, waited=5_000))
    real = expiration._claim_provision_transition

    async def heard_first(db, *args, **kwargs):
        # The same session: SQLite has one writer. The live suite uses two.
        await provision_progress.record_progress(db, sign(now), now)
        return await real(db, *args, **kwargs)

    with patch.object(expiration, "_claim_provision_transition", new=heard_first):
        await expiration._run_expiration_cycle()
    assert (await read(sessions, rid)).status == PENDING_PROVISION
    assert await failed_events(rid) == []


# --- What a sign writes -------------------------------------------------------


@pytest.mark.parametrize("stage", list(S))
async def test_a_sign_writes_what_it_says_on_the_reservation_it_names(now, stage):
    (rid,) = await store(waiting_row(now, waited=5_000, wanted=4))
    before = (await read(sessions, rid)).updated_at
    await hear(sign(ago(now, 7), rid, stage, made=3), now)
    row = await read(sessions, rid)
    assert utc(row.provision_progress_at) == now
    assert utc(row.provision_signed_at) == ago(now, 7)
    assert (row.provision_stage, row.provision_made) == (stage.value, 3)
    assert row.updated_at == before


async def test_a_sign_delivered_late_or_twice_changes_nothing(now):
    (rid,) = await store(waiting_row(now, waited=5_000, wanted=4))
    newest = sign(ago(now, 10), rid, S.FINISHED, made=4)
    await hear(newest, ago(now, 9))
    await hear(sign(ago(now, 20), rid, S.MAKING, made=3), now)
    await hear(newest, now)
    row = await read(sessions, rid)
    assert (row.provision_stage, row.provision_made) == ("finished", 4)
    assert utc(row.provision_progress_at) == ago(now, 9)


@pytest.mark.parametrize("names_one", [False, True])
async def test_work_on_one_event_keeps_waiting_what_is_behind_it(now, names_one):
    """The rows another event's sign reaches: open stages, inside the longest wait."""
    other = waiting_row(now, waited=10)
    kept = [waiting_row(now, waited=5_000, provision_stage=s) for s in (None, S.MAKING, S.RETRYING)]
    left = [
        waiting_row(now, waited=5_000, provision_stage=s)
        for s in (S.FINISHED, S.GAVE_UP, S.STALLED)
    ]
    left.append(waiting_row(now, waited=DAY + 1))
    left.append(waiting_row(now, waited=5_000, status=ReservationStatus.ACTIVE))
    left.append(waiting_row(now, waited=5_000, status=FAILED))
    await store(other, *kept, *left)
    await hear(sign(now, other.id if names_one else None), now)
    for row in kept:
        stored = await read(sessions, row.id)
        assert utc(stored.provision_progress_at) == now
        assert stored.provision_stage == row.provision_stage
        assert utc(stored.updated_at) == ago(now, 5_000)
    for row in left:
        assert (await read(sessions, row.id)).provision_progress_at is None


async def test_a_step_that_hangs_is_no_sign_for_what_is_behind_it(now):
    hung, behind = await store(waiting_row(now, waited=50), waiting_row(now, waited=50))
    await hear(sign(now, hung, S.STALLED), now)
    assert (await read(sessions, hung)).provision_stage == "stalled"
    assert (await read(sessions, behind)).provision_progress_at is None


@pytest.mark.parametrize("status", [s for s in ReservationStatus if s != PENDING_PROVISION])
async def test_a_sign_changes_no_reservation_that_is_not_waiting(now, status):
    (rid,) = await store(waiting_row(now, waited=50, status=status))
    await hear(sign(now, rid, made=1), now)
    row = await read(sessions, rid)
    assert row.status == status
    assert (row.provision_progress_at, row.provision_stage, row.provision_made) == (None, None, 0)


# --- The consumer and since when it hears -------------------------------------


async def test_the_consumer_records_a_sign_and_no_activity(now):
    (rid,) = await store(waiting_row(now, waited=50, wanted=2))
    payload = build_provision_progress(
        reservation_id=rid, stage=S.MAKING, made=1, occurred_at=now
    ) | {"event_id": str(uuid.uuid4())}
    assert await activity_consumer.handle_event(payload, sessions) == []
    assert (await read(sessions, rid)).provision_made == 1


@pytest.mark.parametrize(
    "broken", [{"made": None}, {"stage": "done"}, {"made": -1}, {"extra": 1}, {"occurred_at": "x"}]
)
async def test_a_sign_outside_the_contract_is_dead_lettered_with_a_fixed_text(now, broken):
    payload = build_provision_progress(
        reservation_id=uuid.uuid4(), stage=S.MAKING, made=1, occurred_at=now
    )
    with pytest.raises(PermanentMessageError) as refused:
        await activity_consumer.handle_event(payload | broken, sessions)
    assert str(refused.value) == "the provision progress event is not in the contract's form"


def test_hearing_starts_again_after_every_time_it_could_not_hear(now):
    answers = iter([False, True, True, False, True])
    hearing = provision_progress.Hearing(lambda: next(answers))
    at = [now + timedelta(seconds=60 * i) for i in range(5)]
    assert [hearing.since(t) for t in at] == [None, at[1], at[1], None, at[4]]


@pytest.mark.parametrize(
    "task_done, connected, hears",
    [(False, True, True), (True, True, False), (False, False, False), (None, True, False)],
)
def test_it_hears_while_the_durable_runs_on_a_connected_broker(task_done, connected, hears):
    app = SimpleNamespace(state=SimpleNamespace())
    state = activity_consumer._host(app).state
    state.nats = SimpleNamespace(is_connected=connected)
    if task_done is not None:
        state.activity_consumer_task = SimpleNamespace(done=lambda: task_done)
    assert activity_consumer.hears_execution(app) is hears


def test_it_hears_nothing_before_the_consumer_started():
    assert not activity_consumer.hears_execution(SimpleNamespace(state=SimpleNamespace()))


async def test_the_loop_hands_each_cycle_since_when_it_hears():
    class Enough(Exception):
        pass

    cycle = AsyncMock()
    answers = iter([False, True, True])
    sleep = AsyncMock(side_effect=[None, None, Enough])
    quiet = {
        name: AsyncMock()
        for name in (
            "_run_owed_release_reconcile",
            "_run_reminder_cycle",
            "_run_fork_archive_reconcile",
            "_run_pending_prune_reconcile",
            "name_live_instance_devices",
        )
    }
    with (
        patch.multiple(expiration, _run_expiration_cycle=cycle, **quiet),
        patch.object(expiration.asyncio, "sleep", new=sleep),
        pytest.raises(Enough),
    ):
        await expiration.expiration_loop(60, lambda: next(answers))
    first, second, third = (call.args[0] for call in cycle.await_args_list)
    assert first is None
    assert second is not None and third == second


@pytest.mark.parametrize("value", [0, -1])
def test_the_longest_wait_cannot_be_switched_off(monkeypatch, value):
    monkeypatch.setenv("PROVISION_QUEUE_LIMIT_SECONDS", str(value))
    with pytest.raises(ValidationError):
        Settings()


# --- What a person is answered ------------------------------------------------

ANSWERS = [
    (PENDING_PROVISION, None, 0, None, ("waiting", 0, None)),
    (PENDING_PROVISION, S.MAKING, 2, None, ("making", 2, None)),
    (PENDING_PROVISION, S.MAKING, 2, "stopped", ("making", 2, None)),
    (PENDING_PROVISION, S.RETRYING, 2, None, ("retrying", 2, None)),
    (PENDING_PROVISION, S.FINISHED, 4, None, ("finishing", 4, None)),
    (PENDING_PROVISION, S.GAVE_UP, 1, None, ("stopped", 1, None)),
    (PENDING_PROVISION, S.STALLED, 1, None, ("stopped", 1, None)),
    (PENDING_PROVISION, "of a later release", 9, None, ("making", 4, None)),
    (FAILED, S.MAKING, 2, "stopped", ("failed", 2, "stopped")),
    (FAILED, S.MAKING, 2, None, None),
    (FAILED, S.MAKING, 2, "of a later release", None),
    (ReservationStatus.ACTIVE, S.FINISHED, 4, None, None),
    (ReservationStatus.CANCELLED, S.MAKING, 2, None, None),
]


@pytest.mark.parametrize("status, stage, made, failure, expected", ANSWERS)
def test_the_answer_says_how_far_the_instances_are(status, stage, made, failure, expected):
    answer = provisioning_answer(status=status, wanted=4, stage=stage, made=made, failure=failure)
    if expected is None:
        assert answer is None
    else:
        state, count, reason = expected
        assert answer == {"state": state, "made": count, "wanted": 4, "failure": reason}


def test_a_reservation_without_dynamic_requests_has_no_provisioning():
    assert (
        provisioning_answer(
            status=PENDING_PROVISION, wanted=0, stage=None, made=0, failure="stopped"
        )
        is None
    )


async def test_provisioning_is_the_owners_and_an_admins_alone(now):
    (rid,) = await store(waiting_row(now, waited=50, wanted=2, provision_stage=S.MAKING))
    row = await read(sessions, rid)
    for caller, is_admin, shown in [
        (row.user_id, False, True),
        (uuid.uuid4(), False, False),
        (uuid.uuid4(), True, True),
    ]:
        (answer,) = _withhold_from_other_users(
            [ReservationResponse.model_validate(row)], caller, is_admin=is_admin
        )
        assert (answer.provisioning is not None) is shown


@pytest.mark.parametrize("succeeded, failure", [(True, None), (False, "create_failed")])
async def test_the_callback_stores_that_a_create_failed(now, succeeded, failure):
    (rid,) = await store(waiting_row(now, waited=5))
    with (
        patch.object(reservation_service, "_make_fork_of_started_booking", new=AsyncMock()),
        patch.object(reservation_service, "_report_overlaps_after_exclusive_flip", new=AsyncMock()),
    ):
        async with sessions() as db:
            _, applied = await reservation_service.apply_provision_result(
                db, rid, succeeded=succeeded, device_ids=[], error="provisioning failed: X"
            )
    assert applied
    assert (await read(sessions, rid)).provision_failure == failure
