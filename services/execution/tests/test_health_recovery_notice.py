"""A recovery is sent exactly when the failure it ends was reported (issue #2329,
OPS-POLL-11).

`failure_reported` on the health row says whether a bad_news event was staged for the
failure the device is in. It is written in the transaction that stages the event, so it
holds when the threshold changed in between and when notifications were off. Every test
polls through the real `fire_poll`, some through the real tick on a clock the test moves
(`_health_pollers`), and reads the staged outbox rows.
"""

import itertools
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from app.config import settings
from app.database import Base
from app.models.device_health_status import DeviceHealthStatus
from app.models.outbox import OutboxEvent
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._health_pollers import (
    DAY_SECONDS,
    START,
    TOKEN,
    Clock,
    FakeInventory,
    Poller,
    Timeline,
)

pytestmark = pytest.mark.asyncio

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture
async def poller(monkeypatch):
    monkeypatch.setattr(settings, "health_poll_max_consecutive_failures", 3)
    monkeypatch.setattr(settings, "health_poll_notify_enabled", True)
    Clock.current = START
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield Poller(TestSessionLocal, [])
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _device(**values) -> uuid.UUID:
    device_id = uuid.uuid4()
    async with TestSessionLocal() as db:
        db.add(DeviceHealthStatus(device_id=device_id, next_poll_at=START, **values))
        await db.commit()
    return device_id


async def _row(device_id: uuid.UUID) -> DeviceHealthStatus:
    async with TestSessionLocal() as db:
        return await db.get(DeviceHealthStatus, device_id)


async def _events(device_id: uuid.UUID) -> list[str]:
    """The kinds of the staged events of one device, oldest first."""
    async with TestSessionLocal() as db:
        found = (await db.execute(select(OutboxEvent))).scalars().all()
    mine = [e.payload for e in found if e.payload["device_id"] == str(device_id)]
    return [p["transition_kind"] for p in sorted(mine, key=lambda p: p["timestamp"])]


async def _poll(poller: Poller, device_id: uuid.UUID, *, good: bool) -> list[str]:
    """One poll; the kinds of the events it staged."""
    before = await _events(device_id)
    Clock.current += timedelta(seconds=60)
    (poller.failing.discard if good else poller.failing.add)(device_id)
    await poller.module.fire_poll(TestSessionLocal, device_id, 60)
    after = await _events(device_id)
    assert after[: len(before)] == before
    return after[len(before) :]


# --- The issue's cases ---


@pytest.mark.parametrize("failures", [1, 2])
async def test_a_failure_nobody_was_told_about_ends_in_silence(poller, failures):
    device = await _device()
    for good in [False] * failures + [True, True]:
        assert await _poll(poller, device, good=good) == []
    row = await _row(device)
    assert (row.last_status, row.consecutive_failures) == ("HEALTHY", 0)


@pytest.mark.parametrize("failures", [3, 4, 7])
async def test_a_reported_failure_ends_in_one_recovery(poller, failures):
    device = await _device()
    for _ in range(failures):
        await _poll(poller, device, good=False)
    assert await _events(device) == ["bad_news"]
    assert await _poll(poller, device, good=True) == ["recovery"]
    assert await _poll(poller, device, good=True) == []
    # The next short failure is a new one, and nobody is told of it.
    assert await _poll(poller, device, good=False) == []
    assert await _poll(poller, device, good=True) == []


# --- The space: the count, the threshold, and the setting, at the failure and after ---


@pytest.mark.parametrize("before", list(itertools.product([2, 4], [True, False])))
@pytest.mark.parametrize("after", list(itertools.product([2, 4], [True, False])))
@pytest.mark.parametrize("failures", range(6))
@pytest.mark.parametrize("more", [0, 1, 2])
async def test_a_recovery_is_staged_exactly_when_its_failure_was(
    poller, monkeypatch, before, after, failures, more
):
    """`failures` failed polls under one (threshold, notifications), `more` under
    another, then two good ones: the threshold kept, raised, and lowered, notifications
    on and off on either side. The expected events are derived from the polls alone."""
    device = await _device()
    count, told = 0, False
    for (threshold, notify), polls in ((before, failures), (after, more)):
        monkeypatch.setattr(settings, "health_poll_max_consecutive_failures", threshold)
        monkeypatch.setattr(settings, "health_poll_notify_enabled", notify)
        for _ in range(polls):
            count += 1
            expected = ["bad_news"] if notify and count == threshold else []
            assert await _poll(poller, device, good=False) == expected
            told = told or bool(expected)
            assert (await _row(device)).failure_reported is told

    # after[1]: with notifications off nothing is staged at all (OPS-POLL-12).
    expected = ["recovery"] if told and after[1] else []
    assert await _poll(poller, device, good=True) == expected
    assert (await _row(device)).failure_reported is False
    monkeypatch.setattr(settings, "health_poll_notify_enabled", True)
    assert await _poll(poller, device, good=True) == []


# --- A row no poll has written since the column was added ---


@pytest.mark.parametrize("notify", [True, False])
@pytest.mark.parametrize("more", [0, 1])
@pytest.mark.parametrize("count", range(6))
async def test_a_failure_from_before_the_upgrade_is_judged_once_by_its_count(
    poller, monkeypatch, count, more, notify
):
    """The migration leaves NULL. The first poll settles it: reported when the count was
    at the threshold (3) with notifications on, as the earlier release reported it."""
    monkeypatch.setattr(settings, "health_poll_notify_enabled", notify)
    device = await _device(consecutive_failures=count)
    async with TestSessionLocal() as db:
        (await db.get(DeviceHealthStatus, device)).failure_reported = None
        await db.commit()

    told = notify and count >= 3
    for n in range(more):
        news = notify and count + n + 1 == 3
        assert await _poll(poller, device, good=False) == (["bad_news"] if news else [])
        told = told or news
        assert (await _row(device)).failure_reported is told
    assert await _poll(poller, device, good=True) == (["recovery"] if told else [])
    assert (await _row(device)).failure_reported is False


async def test_a_threshold_of_zero_reports_nothing_and_recovers_nothing(poller, monkeypatch):
    monkeypatch.setattr(settings, "health_poll_max_consecutive_failures", 0)
    device = await _device()
    async with TestSessionLocal() as db:
        (await db.get(DeviceHealthStatus, device)).failure_reported = None
        await db.commit()
    for good in (True, False, True):
        assert await _poll(poller, device, good=good) == []


@pytest.mark.parametrize("polls", [[True], [False, True], [False, False, True]])
async def test_a_record_an_earlier_release_left_behind_reports_no_second_recovery(poller, polls):
    """A new poller reported the failure, and one of a release without the column ended it
    and sent its recovery: the count is 0 and the record still says reported."""
    device = await _device(failure_reported=True)
    for good in polls:
        assert await _poll(poller, device, good=good) == []
        assert (await _row(device)).failure_reported is False


# --- A device whose status fails, and an event that cannot be staged ---


@pytest.mark.parametrize("failures, expected", [(1, []), (3, ["bad_news", "recovery"])])
async def test_a_degraded_device_is_judged_the_same_way(poller, failures, expected):
    """A failed `status` counts as a failed poll (OPS-POLL-7), so its notice and its
    recovery follow the same rule."""
    device = await _device()

    def _answers(status_run):
        async def _run(_db, _device, _template, action, *_args, **_kwargs):
            status = status_run if action == "status" else "SUCCESS"
            return SimpleNamespace(id=None, status=status, output=None)

        poller.module.run_driver_action = _run

    _answers("FAILED")
    for _ in range(failures):
        await _poll(poller, device, good=True)
        assert (await _row(device)).last_status == "DEGRADED"
    _answers("SUCCESS")
    await _poll(poller, device, good=True)
    assert (await _row(device)).last_status == "HEALTHY"
    assert await _events(device) == expected


async def test_a_notice_that_is_not_staged_is_not_recorded(poller, monkeypatch):
    """The event and the record are one transaction: when staging fails, the poll writes
    nothing, and the next one stages the event and records it."""
    device = await _device(consecutive_failures=2)
    staged = poller.module.enqueue_event

    async def _refused(*_args, **_kwargs):
        raise RuntimeError("refused")

    poller.module.enqueue_event = _refused
    with pytest.raises(RuntimeError):
        await _poll(poller, device, good=False)
    row = await _row(device)
    assert (row.consecutive_failures, row.failure_reported) == (2, False)

    poller.module.enqueue_event = staged
    assert await _poll(poller, device, good=False) == ["bad_news"]
    assert (await _row(device)).failure_reported is True


# --- Beside a shortened interval (issue #2276) ---


@pytest.mark.parametrize("failing_until, expected", [(300, []), (430, ["bad_news", "recovery"])])
async def test_polls_that_come_closer_together_keep_the_rule(
    poller, monkeypatch, failing_until, expected
):
    """A daily poll fails at 0 s; the interval becomes 60 s, so the next polls come at
    360 s, 420 s, and 480 s. The pull changes when a poll runs and not what it counts."""
    inventory = FakeInventory()
    inventory.patch(monkeypatch)
    monkeypatch.setattr(settings, "internal_api_token", TOKEN)
    monkeypatch.setattr(settings, "health_poll_max_consecutive_failures", 3)
    device = uuid.uuid4()
    inventory.intervals[device] = DAY_SECONDS
    poller.failing.add(device)
    timeline = Timeline()
    timeline.every(30, poller.tick, first=0, until=600)
    timeline.at(10, lambda: inventory.intervals.update({device: 60}))
    timeline.at(failing_until, lambda: poller.failing.discard(device))
    await timeline.run()
    assert await _events(device) == expected
