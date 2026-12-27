"""A shortened poll interval counts from the next registry read, not from the device's
next poll (issue #2276, OPS-POLL-17, OPS-POLL-5), and a first poll that was put off is due
at that read (issue #2277).

After a successful registry read a registered device's next poll is no further away than
a poll ending then could put it: one effective interval, or the backoff for its failure
count. It is pulled earlier and never later, and a row whose poll is running is left
alone. Every test runs the real tick on a clock the test moves, with inventory answered
at the HTTP level (`_health_pollers`). The refresh beside a booking that holds one of the
rows is in tests/test_health_shortened_interval_live_pg.py.
"""

import logging
import random
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.device_health_status import DeviceHealthStatus
from app.routers.health import require_admin
from app.services.health_scheduler import CLAIM_WINDOW, TIER_IDLE, TIER_IN_USE, _next_poll_at
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.sql.dml import Update

from tests._driver_audit import record_extras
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
_RealAsyncClient = httpx.AsyncClient

REFRESH_SECONDS = 300
THRESHOLD = 3
CAP_SECONDS = 3600
MARKER = "UPSTREAM-BODY-TEXT"


def _s(seconds: float) -> timedelta:
    return timedelta(seconds=seconds)


def _seconds(at: datetime) -> float:
    """Seconds after START; SQLite gives a time back without its zone."""
    at = at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at
    return (at - START).total_seconds()


async def _row(device_id: uuid.UUID) -> DeviceHealthStatus:
    async with TestSessionLocal() as db:
        return (
            await db.execute(
                select(DeviceHealthStatus).where(DeviceHealthStatus.device_id == device_id)
            )
        ).scalar_one()


async def _next_poll(device_id: uuid.UUID) -> float:
    return _seconds((await _row(device_id)).next_poll_at)


async def _add(next_poll_seconds: float, **values) -> uuid.UUID:
    """A row of a device polled before, unless `last_polled_at` says otherwise."""
    device_id = uuid.uuid4()
    values.setdefault("last_polled_at", START - _s(10))
    async with TestSessionLocal() as db:
        db.add(
            DeviceHealthStatus(
                device_id=device_id, next_poll_at=START + _s(next_poll_seconds), **values
            )
        )
        await db.commit()
    return device_id


@pytest.fixture
async def inventory(monkeypatch):
    fake = FakeInventory()
    fake.patch(monkeypatch)
    monkeypatch.setattr(settings, "internal_api_token", TOKEN)
    monkeypatch.setattr(settings, "health_poll_registry_refresh_seconds", REFRESH_SECONDS)
    monkeypatch.setattr(settings, "health_poll_batch_size", 1000)
    monkeypatch.setattr(settings, "health_poll_max_concurrency", 1)
    monkeypatch.setattr(settings, "health_poll_max_consecutive_failures", THRESHOLD)
    monkeypatch.setattr(settings, "health_poll_backoff_cap_seconds", CAP_SECONDS)
    monkeypatch.setattr(settings, "health_poll_in_use_interval_seconds", 0)
    monkeypatch.setattr(settings, "health_poll_idle_interval_seconds", 0)
    Clock.current = START
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield fake
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


def _polls(starts: list, device_id: uuid.UUID) -> list[float]:
    return [_seconds(at) for d, at, _ in starts if d == device_id]


# --- The issue's case, and each way an interval changes ---


async def test_each_change_of_an_interval_counts_from_the_next_registry_read(inventory):
    """One poller, default settings, every device polled at 0 s and changed at 10 s. The
    poller sees the interval inventory resolves, so a change on the device, on its
    template, and a move to another template reach it alike. The read is at 300 s."""
    starts: list = []
    poller = Poller(TestSessionLocal, starts)
    shortened, on_template, beside_it, lengthened, kept, removed = ids = [
        uuid.uuid4() for _ in range(6)
    ]
    inventory.intervals = dict.fromkeys(ids, DAY_SECONDS)
    inventory.intervals[lengthened] = 600
    timeline = Timeline()
    timeline.every(30, poller.tick, first=0, until=1230)
    change = {shortened: 60, on_template: 90, beside_it: 90, lengthened: DAY_SECONDS}
    timeline.at(10, lambda: inventory.intervals.update({**change, removed: None}))
    await timeline.run()

    assert _polls(starts, shortened) == [0, *range(360, 1231, 60)]
    assert _polls(starts, on_template) == [0, *range(390, 1231, 90)]
    assert _polls(starts, beside_it) == _polls(starts, on_template)
    # Not later: the poll keeps its time, and the new interval counts from it.
    assert _polls(starts, lengthened) == [0, 600]
    assert await _next_poll(lengthened) == 600 + DAY_SECONDS
    assert (_polls(starts, kept), await _next_poll(kept)) == ([0], DAY_SECONDS)
    # Outside the registry: OPS-POLL-16's, asked about and never polled.
    assert _polls(starts, removed) == [0]


async def test_a_change_made_while_the_poller_was_down_is_found_at_its_first_read(inventory):
    """The new poller's registry never held the old interval."""
    starts: list = []
    device = uuid.uuid4()
    inventory.intervals[device] = DAY_SECONDS
    await Poller(TestSessionLocal, starts).tick()
    inventory.intervals[device] = 60

    Clock.current = START + _s(5000)
    await Poller(TestSessionLocal, starts).tick()

    assert await _next_poll(device) == 5060


async def test_a_peer_with_an_older_registry_does_not_bring_the_old_interval_back(inventory):
    """The interval is shortened at 100 s. One poller reads it at 165 s and pulls the poll
    to 225 s. The other, whose registry is from 0 s, polls the device at 240 s, puts the
    next poll a day away, and stops. The first one's read at 465 s pulls it closer again,
    although that poller's own registry has held the new interval all along."""
    starts: list = []
    older, newer = Poller(TestSessionLocal, starts), Poller(TestSessionLocal, starts)
    device = uuid.uuid4()
    inventory.intervals[device] = DAY_SECONDS
    timeline = Timeline()
    timeline.every(30, older.tick, first=0, until=240)
    timeline.at(100, lambda: inventory.intervals.update({device: 60}))
    timeline.at(165, newer.tick)
    timeline.every(30, newer.tick, first=465, until=650)
    await timeline.run()

    assert [(_seconds(at), by) for _, at, by in starts] == [
        (0, older),
        (240, older),
        (525, newer),
        (585, newer),
        (645, newer),
    ]


# --- Every state of a row, at one read ---

# The row before the read at 0 s, the interval that read gives, and its next poll after:
# (next poll, failures, claimed until), interval, expected, and expected when the device
# was never polled: due now, unless it is due already or its first poll is running.
STATES = {
    "due": ((-100, 0, None), 60, -100, -100),
    "due_now": ((0, 0, None), 60, 0, 0),
    "nearer_than_the_interval": ((59, 0, None), 60, 59, 0),
    "exactly_one_interval_away": ((60, 0, None), 60, 60, 0),
    "one_second_too_far": ((61, 0, None), 60, 60, 0),
    "a_day_away": ((DAY_SECONDS, 0, None), 60, 60, 0),
    "failing_below_the_threshold": ((DAY_SECONDS, 1, None), 60, 60, 0),
    "failing_at_the_threshold": ((DAY_SECONDS, THRESHOLD, None), 60, 60, 0),
    "interval_longer_than_the_wait": ((3600, 0, None), DAY_SECONDS, 3600, 0),
    # A running poll, whose tick began at 0 s and at 100 s before.
    "claimed": ((300, 0, 300), 30, 300, 300),
    "claimed_a_while_ago": ((200, 0, 200), 30, 200, 200),
    "claimed_and_failing": ((300, 9, 300), 30, 300, 300),
    # A row at the same distance that is a schedule and not a claim, a poll that crashed
    # and whose row was scheduled again since included.
    "five_minutes_away_and_not_claimed": ((300, 0, None), 30, 30, 0),
    "five_minutes_away_after_a_claim_that_passed": ((300, 0, 0), 30, 30, 0),
}


@pytest.mark.parametrize("polled_before", [True, False], ids=["polled", "never_polled"])
@pytest.mark.parametrize("state", STATES)
async def test_a_registry_read_leaves_each_row_at_most_one_interval_away(
    inventory, state, polled_before
):
    (next_poll, failures, claimed), interval, after_a_poll, never_polled = STATES[state]
    device = await _add(
        next_poll,
        consecutive_failures=failures,
        claimed_until=None if claimed is None else START + _s(claimed),
        last_polled_at=START - _s(10) if polled_before else None,
    )
    inventory.intervals[device] = interval
    poller = Poller(TestSessionLocal, [])

    async with TestSessionLocal() as db, httpx.AsyncClient() as client:
        await poller.module._refresh_registry_if_due(client, START, db)

    row = await _row(device)
    assert _seconds(row.next_poll_at) == (after_a_poll if polled_before else never_polled)
    assert (row.consecutive_failures, row.last_status, row.poll_tier) == (
        failures,
        "UNKNOWN",
        TIER_IDLE,
    )
    assert (row.claimed_until is None) == (claimed is None)


async def test_a_device_outside_the_registry_is_not_pulled(inventory):
    """OPS-POLL-16 has the far-off ones; the near ones keep their schedule."""
    cleared, deleted = await _add(250), await _add(300)
    inventory.intervals[cleared] = None
    poller = Poller(TestSessionLocal, [])
    await poller.tick()
    assert (await _next_poll(cleared), await _next_poll(deleted)) == (250, 300)


# --- Backoff (OPS-POLL-9) ---


@pytest.mark.parametrize("failures", [0, 1, 3, 4, 5, 8, 9, 40])
@pytest.mark.parametrize("new", [30, 60, 600, DAY_SECONDS])
@pytest.mark.parametrize("old", [30, 60, 600, DAY_SECONDS])
async def test_a_backoff_is_recomputed_from_the_new_interval_and_never_dropped(
    inventory, old, new, failures
):
    """A row the real schedule put there under the old interval, at a read under the new
    one. Expected values are written out here, not taken from the scheduler's helper."""
    if failures <= THRESHOLD:
        shortest = longest = new
    else:
        shortest = min(new * 2 ** (failures - THRESHOLD), CAP_SECONDS)
        longest = shortest + new / 2
    before = _seconds(_next_poll_at(old, failures, START))
    device = await _add(before, consecutive_failures=failures)
    inventory.intervals[device] = new
    poller = Poller(TestSessionLocal, [])

    await poller.tick()

    after = await _next_poll(device)
    if before <= longest:
        assert after == before
    else:
        assert shortest <= after <= longest
    if old == new:
        assert after == before


async def test_devices_in_backoff_pulled_by_one_read_are_spread_out(inventory):
    """The jitter of a backoff is drawn anew for each device, so devices that fail
    together are not all polled at one time after a read that pulls them."""
    ids = [await _add(DAY_SECONDS, consecutive_failures=6) for _ in range(20)]
    inventory.intervals.update(dict.fromkeys(ids, 60))
    await Poller(TestSessionLocal, []).tick()
    assert len({await _next_poll(d) for d in ids}) > 1


async def test_a_device_in_backoff_is_polled_no_more_often_for_the_registry_reads(inventory):
    """Six hours of reads every five minutes over a device that never answers."""
    starts: list = []
    poller = Poller(TestSessionLocal, starts)
    device = uuid.uuid4()
    poller.failing.add(device)
    inventory.intervals[device] = 60
    timeline = Timeline()
    timeline.every(30, poller.tick, first=0, until=6 * 3600)
    await timeline.run()

    times = _polls(starts, device)
    assert inventory.registry_reads == 73
    for failures, (a, b) in enumerate(zip(times, times[1:], strict=False), start=1):
        wait = min(60 * 2 ** max(0, failures - THRESHOLD), CAP_SECONDS)
        jitter = 30 if failures > THRESHOLD else 0
        assert wait <= b - a <= wait + jitter + 30, f"after failure {failures}"
    assert len(times) >= 12


async def test_a_raised_threshold_ends_a_backoff_at_the_next_read(inventory, monkeypatch):
    """The limit follows the settings in force, as a poll's own schedule does."""
    device = await _add(3000, consecutive_failures=5)
    inventory.intervals[device] = 60
    monkeypatch.setattr(settings, "health_poll_max_consecutive_failures", 10)
    await Poller(TestSessionLocal, []).tick()
    assert await _next_poll(device) == 60


# --- A running poll ---


@pytest.mark.parametrize("tier", [TIER_IDLE, TIER_IN_USE])
@pytest.mark.parametrize("ends", ["answers", "crashes"])
@pytest.mark.parametrize("polled_before", [True, False], ids=["later_poll", "first_poll"])
async def test_a_read_during_a_poll_leaves_the_device_to_that_poll(
    inventory, ends, tier, polled_before
):
    """A peer reads the shortened interval while the device is being polled, and ticks on
    for four minutes: it polls nothing, although during a first poll the row looks like
    one that was put off (`last_polled_at` is null and the next poll five minutes after
    the tick, in both). The poll's own outcome then schedules the next
    one, and the peer's next read pulls that closer; after a crash the row comes due when
    the claim ends."""
    starts: list = []
    slow, peer = Poller(TestSessionLocal, starts), Poller(TestSessionLocal, starts)
    last_polled_at = START - _s(DAY_SECONDS) if polled_before else None
    device = await _add(0, poll_tier=tier, last_polled_at=last_polled_at)
    inventory.intervals[device] = DAY_SECONDS

    async def _meanwhile(_device_id):
        inventory.intervals[device] = 30
        for second in range(1, 242, 30):
            Clock.current = START + _s(second)
            await peer.tick()
            assert await _next_poll(device) == CLAIM_WINDOW.total_seconds()
        if ends == "crashes":
            raise RuntimeError(MARKER)

    slow.during_poll = _meanwhile
    await slow.tick()
    assert [(d, by) for d, _, by in starts] == [(device, slow)]
    if ends == "answers":
        assert await _next_poll(device) == 241 + DAY_SECONDS
        assert (await _row(device)).claimed_until is None

    for second in range(271, 421, 30):
        Clock.current = START + _s(second)
        await peer.tick()
    # The peer read at 1 s, so again at 301 s.
    first = 331 if ends == "answers" else 301
    assert _polls(starts, device)[1:] == list(range(first, 421, 30))


@pytest.mark.parametrize("fails", [False, True])
async def test_a_poll_that_ends_clears_its_claim_whatever_its_outcome(inventory, fails):
    """A claim left behind would keep the next reads from pulling the device closer."""
    device = await _add(0)
    inventory.intervals[device] = DAY_SECONDS
    poller = Poller(TestSessionLocal, [])
    if fails:
        poller.failing.add(device)
    await poller.tick()
    row = await _row(device)
    assert (row.consecutive_failures, row.claimed_until) == (int(fails), None)


# --- Tiers (OPS-TIER-2) ---


@pytest.mark.parametrize(
    "in_use, idle, registry, tier, expected",
    [
        (45, 0, DAY_SECONDS, TIER_IN_USE, 45),
        (45, 0, DAY_SECONDS, TIER_IDLE, DAY_SECONDS),
        (0, 120, DAY_SECONDS, TIER_IDLE, 120),
        (0, 120, DAY_SECONDS, TIER_IN_USE, DAY_SECONDS),
        (45, 120, 30, TIER_IN_USE, 45),
        (45, 120, 30, TIER_IDLE, 120),
        (0, 0, 60, TIER_IN_USE, 60),
        # An override longer than the registry's interval is the interval in force.
        (0, DAY_SECONDS, 60, TIER_IDLE, DAY_SECONDS),
    ],
)
async def test_the_interval_in_force_is_the_tiers(
    inventory, monkeypatch, in_use, idle, registry, tier, expected
):
    """A setting changes with a restart, so the first read of the new process applies it."""
    monkeypatch.setattr(settings, "health_poll_in_use_interval_seconds", in_use)
    monkeypatch.setattr(settings, "health_poll_idle_interval_seconds", idle)
    device = await _add(DAY_SECONDS, poll_tier=tier)
    inventory.intervals[device] = registry
    await Poller(TestSessionLocal, []).tick()
    assert await _next_poll(device) == expected


async def test_a_booking_that_shortens_the_interval_without_an_override_counts_too(
    inventory, monkeypatch
):
    """Only the idle tier has an override. A booking then moves the device to the
    registry's shorter interval and leaves its next poll (OPS-TIER-3); the read pulls it."""
    monkeypatch.setattr(settings, "health_poll_idle_interval_seconds", DAY_SECONDS)
    starts: list = []
    poller = Poller(TestSessionLocal, starts)
    device = uuid.uuid4()
    inventory.intervals[device] = 60
    timeline = Timeline()
    timeline.every(30, poller.tick, first=0, until=480)
    timeline.at(10, lambda: poller.book([device]))
    await timeline.run()
    assert _polls(starts, device) == [0, 360, 420, 480]


# --- A row put off before its device got an interval (issue #2277) ---


@pytest.mark.parametrize("interval", [60, DAY_SECONDS])
async def test_a_row_put_off_before_its_device_got_an_interval_is_polled_at_the_read_that_lists_it(
    inventory, interval
):
    """Booked without an interval, put off to 570 s by the tick at 270 s, interval set at
    285 s, listed and polled by the tick that reads the registry at 300 s, and from then
    on polled at its interval: the reads at 600 s and 900 s make nothing due again. The
    device booked with it that gets no interval is asked about once a refresh, at the time
    it was put off to and not at the reads."""
    starts: list = []
    poller = Poller(TestSessionLocal, starts)
    device, without = uuid.uuid4(), uuid.uuid4()
    inventory.intervals.update({device: None, without: None})
    timeline = Timeline()
    timeline.every(30, poller.tick, first=0, until=930)
    timeline.at(265, lambda: poller.book([device, without]))
    timeline.at(285, lambda: inventory.intervals.update({device: interval}))
    await timeline.run()

    assert _polls(starts, device) == list(range(300, 931, interval))
    assert _polls(starts, without) == []
    asked = [(_seconds(at), set(ids)) for at, ids in inventory.asked]
    assert asked == [(270, {device, without}), (570, {without}), (870, {without})]


async def test_a_put_off_row_is_polled_in_the_tick_whose_registry_read_was_slow(inventory):
    """The row is due as of the start of the tick, as a seeded one is, so the seconds the
    read took do not leave it to the next tick."""
    starts: list = []
    poller = Poller(TestSessionLocal, starts)
    device = await _add(300, last_polled_at=None)
    inventory.intervals[device] = DAY_SECONDS
    fetch = poller.module._fetch_registry

    async def _slow(client):
        fetched = await fetch(client)
        Clock.current += _s(5)
        return fetched

    poller.module._fetch_registry = _slow
    await poller.tick()
    assert _polls(starts, device) == [5]


# --- What a read writes, and a database that refuses ---


async def test_a_read_with_nothing_changed_adds_one_select_and_no_write(inventory):
    """Rows of every kind the scheduler writes, under the interval and settings in
    force: whatever their number, the read takes no lock and updates nothing."""
    random.seed(2276)
    for failures in (0, 2, 3, 4, 6, 20):
        for interval in (30, 300, DAY_SECONDS):
            wait = _seconds(_next_poll_at(interval, failures, START))
            inventory.intervals[await _add(wait, consecutive_failures=failures)] = interval
    poller = Poller(TestSessionLocal, [])
    statements: list[str] = []

    def _seen(_conn, _cursor, statement, *_rest):
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", _seen)
    try:
        async with TestSessionLocal() as db:
            await poller.module._pull_polls_closer(db, inventory.intervals, START)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _seen)
    assert [s.split()[0] for s in statements] == ["SELECT"]


async def test_rows_past_one_chunk_are_pulled_too(inventory, monkeypatch):
    poller = Poller(TestSessionLocal, [])
    monkeypatch.setattr(poller.module, "MAKE_DUE_CHUNK", 2)
    ids = [await _add(DAY_SECONDS) for _ in range(5)]
    intervals = dict(zip(ids, (30, 60, 90, 120, 150), strict=True))
    inventory.intervals.update(intervals)
    await poller.tick()
    assert {d: await _next_poll(d) for d in ids} == intervals


class _FailsOnUpdate:
    """A session factory whose UPDATEs raise while `down`, as a database that refuses."""

    def __init__(self):
        self.down = True

        class _Session(AsyncSession):
            async def execute(session, statement, *args, **kwargs):
                if self.down and isinstance(statement, Update):
                    raise RuntimeError(MARKER)
                return await super().execute(statement, *args, **kwargs)

        self._factory = async_sessionmaker(engine, expire_on_commit=False, class_=_Session)

    def __call__(self):
        return self._factory()


async def test_a_failure_to_pull_stops_neither_the_refresh_nor_the_tick(inventory, caplog):
    """The registry is the new one, one line names the exception class only, the row
    keeps its schedule, and the next refresh takes it."""
    device = await _add(DAY_SECONDS)
    inventory.intervals[device] = 60
    poller = Poller(_FailsOnUpdate(), [])

    with caplog.at_level(logging.INFO):
        stats = await poller.tick()

    assert (stats["rows_due"], poller.registry) == (0, {device: 60})
    assert await _next_poll(device) == DAY_SECONDS
    (record,) = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert record_extras(record) == {
        "action": "health_polls_not_pulled_closer",
        "error_class": "RuntimeError",
    }
    assert MARKER not in caplog.text

    poller.sf.down = False
    Clock.current += _s(REFRESH_SECONDS)
    await poller.tick()
    assert await _next_poll(device) == REFRESH_SECONDS + 60


async def test_a_failed_registry_read_pulls_nothing(inventory):
    device = await _add(DAY_SECONDS)
    inventory.intervals[device] = 60
    inventory.registry_up = False
    await Poller(TestSessionLocal, []).tick()
    assert await _next_poll(device) == DAY_SECONDS


# --- Through the route ---


async def test_the_device_health_list_shows_the_closer_poll(inventory):
    """Functional: the tick, then `GET /device-health` as an admin reads it. The claim is
    the scheduler's own bookkeeping and is not in the answer, nor is `failure_reported`."""
    device = await _add(DAY_SECONDS, last_status="HEALTHY")
    inventory.intervals[device] = 60
    await Poller(TestSessionLocal, []).tick()

    async def _db():
        async with TestSessionLocal() as session:
            yield session

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[require_admin] = lambda: {"sub": str(uuid.uuid4()), "role": "admin"}
    try:
        async with _RealAsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            resp = await client.get("/device-health")
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 200, resp.text
    (item,) = resp.json()["items"]
    assert _seconds(datetime.fromisoformat(item["next_poll_at"])) == 60
    assert item["last_status"] == "HEALTHY"
    assert set(item) == {
        "device_id",
        "last_polled_at",
        "last_status",
        "last_run_id",
        "consecutive_failures",
        "next_poll_at",
    }
