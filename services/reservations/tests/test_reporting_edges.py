"""Edge-case coverage for reporting_service helpers.

Complements test_reporting_service.py with cases the v0 acceptance tests skip:
- _split_hours_per_day boundary math (zero-width, exact-midnight, multi-day).
- build_utilization_report invariants (empty result set, status filter,
  reservation that lies fully outside the window, malformed device_id strings,
  naive datetime handling).
- What the report query loads: rows that overlap the window, in a counted status.
- The order of each section's rows, and which name a user's row takes.
- fetch_user_groups_map resilience (404 per user, malformed JSON body).
- report_to_csv shape regressions (header line per section, empty buckets).
"""

import csv
import uuid
from datetime import datetime, timedelta, timezone
from io import StringIO
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from app.models.reservation import Base, Reservation, ReservationStatus
from app.schemas.reservation import DeviceBucket, UserBucket, UtilizationReport
from app.services.reporting_service import (
    _split_hours_per_day,
    build_utilization_report,
    fetch_user_groups_map,
    report_to_csv,
    rollup_by_group,
)
from herd_common.enums import TopologyType
from sqlalchemy import event, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

NOW = datetime(2026, 4, 1, 12, 0, tzinfo=timezone.utc)
USER_A = uuid.uuid4()
USER_B = uuid.uuid4()


@pytest.fixture
async def db_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as session:
        yield session
    await engine.dispose()


def _res(
    user_id,
    owner_name,
    device_ids,
    start,
    end,
    status=ReservationStatus.COMPLETED,
    topology_type=TopologyType.PHYSICAL,
):
    return Reservation(
        id=uuid.uuid4(),
        user_id=user_id,
        owner_name=owner_name,
        device_ids=device_ids,
        topology_id=None,
        topology_type=topology_type,
        start_time=start,
        end_time=end,
        status=status,
    )


# --- _split_hours_per_day ---


def test_split_hours_zero_width_returns_empty():
    moment = datetime(2026, 4, 1, 12, 0, tzinfo=timezone.utc)
    assert _split_hours_per_day(moment, moment) == []


def test_split_hours_end_before_start_returns_empty():
    start = datetime(2026, 4, 1, 12, 0, tzinfo=timezone.utc)
    end = start - timedelta(hours=1)
    assert _split_hours_per_day(start, end) == []


def test_split_hours_within_one_day():
    start = datetime(2026, 4, 1, 9, 0, tzinfo=timezone.utc)
    end = datetime(2026, 4, 1, 12, 0, tzinfo=timezone.utc)
    out = _split_hours_per_day(start, end)
    assert out == [("2026-04-01", 3.0)]


def test_split_hours_across_midnight():
    """A reservation that straddles 00:00 UTC must split into two day buckets."""
    start = datetime(2026, 4, 1, 22, 0, tzinfo=timezone.utc)
    end = datetime(2026, 4, 2, 1, 0, tzinfo=timezone.utc)
    out = _split_hours_per_day(start, end)
    assert out == [("2026-04-01", 2.0), ("2026-04-02", 1.0)]


def test_split_hours_three_days_full_middle():
    """A 50-hour reservation covering all of day 2 must produce a 24h middle bucket."""
    start = datetime(2026, 4, 1, 23, 0, tzinfo=timezone.utc)
    end = datetime(2026, 4, 4, 1, 0, tzinfo=timezone.utc)
    out = _split_hours_per_day(start, end)
    assert out == [
        ("2026-04-01", 1.0),
        ("2026-04-02", 24.0),
        ("2026-04-03", 24.0),
        ("2026-04-04", 1.0),
    ]


# --- build_utilization_report invariants ---


@pytest.mark.asyncio
async def test_build_report_empty_returns_zeros(db_session):
    report = await build_utilization_report(db_session, NOW - timedelta(days=1), NOW, None)
    assert report.total_hours == 0
    assert report.total_reservations == 0
    assert report.by_user == []
    assert report.by_device == []
    assert report.by_topology_type == []
    assert report.by_day == []


@pytest.mark.asyncio
async def test_build_report_window_end_must_be_after_start(db_session):
    with pytest.raises(ValueError):
        await build_utilization_report(db_session, NOW, NOW - timedelta(hours=1), None)


@pytest.mark.asyncio
async def test_build_report_window_end_equal_to_start_rejected(db_session):
    with pytest.raises(ValueError):
        await build_utilization_report(db_session, NOW, NOW, None)


@pytest.mark.asyncio
async def test_build_report_filters_by_status(db_session):
    """A status filter must exclude non-matching reservations even though
    their windows overlap."""
    device_id = str(uuid.uuid4())
    db_session.add(
        _res(
            USER_A,
            "alice",
            [device_id],
            NOW - timedelta(hours=4),
            NOW - timedelta(hours=2),
            status=ReservationStatus.COMPLETED,
        )
    )
    db_session.add(
        _res(
            USER_B,
            "bob",
            [device_id],
            NOW - timedelta(hours=3),
            NOW - timedelta(hours=1),
            status=ReservationStatus.CANCELLED,
        )
    )
    await db_session.commit()
    report = await build_utilization_report(
        db_session,
        NOW - timedelta(days=1),
        NOW,
        [ReservationStatus.COMPLETED],
    )
    user_ids = {b.user_id for b in report.by_user}
    assert user_ids == {USER_A}


@pytest.mark.asyncio
async def test_build_report_clips_hours_to_window(db_session):
    """A reservation that starts before window_start must only count the
    in-window hours."""
    device_id = str(uuid.uuid4())
    db_session.add(
        _res(
            USER_A,
            "alice",
            [device_id],
            NOW - timedelta(hours=6),
            NOW - timedelta(hours=2),
            status=ReservationStatus.COMPLETED,
        )
    )
    await db_session.commit()
    # Window covers only the last 3 hours of the reservation.
    report = await build_utilization_report(
        db_session, NOW - timedelta(hours=5), NOW - timedelta(hours=2), None
    )
    assert report.by_user[0].hours == pytest.approx(3.0, abs=0.01)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("start_offset", "end_offset"),
    [
        (timedelta(hours=-3), timedelta(0)),
        (timedelta(hours=24), timedelta(hours=27)),
        (timedelta(hours=5), timedelta(hours=5)),
        (timedelta(days=-30), timedelta(days=-29)),
        (timedelta(days=30), timedelta(days=31)),
    ],
    ids=[
        "ends-at-window-start",
        "starts-at-window-end",
        "zero-length-inside",
        "far-before",
        "far-after",
    ],
)
async def test_a_row_with_no_overlap_is_skipped(db_session, start_offset, end_offset):
    """OPS-REPORT-2: "one with no overlap is skipped". Beside one counted row, a row
    that overlaps the 24-hour window for no time at all (far before or after it,
    touching either bound, or of zero length inside it) shows in none of the totals or
    the user, device, topology type, day, and purpose sections. The two rows have
    different users and devices."""
    window_start = NOW - timedelta(days=1)
    window_end = NOW
    counted_device = uuid.uuid4()
    skipped_device = uuid.uuid4()
    db_session.add(
        _res(
            USER_A,
            "alice",
            [str(counted_device)],
            window_start + timedelta(hours=1),
            window_start + timedelta(hours=3),
        )
    )
    db_session.add(
        _res(
            USER_B,
            "bob",
            [str(skipped_device)],
            window_start + start_offset,
            window_start + end_offset,
        )
    )
    await db_session.commit()

    report = await build_utilization_report(
        db_session, window_start, window_end, [ReservationStatus.COMPLETED]
    )

    assert report.total_reservations == 1
    assert report.total_hours == pytest.approx(2.0)
    assert [(b.user_id, b.hours, b.reservation_count) for b in report.by_user] == [(USER_A, 2.0, 1)]
    assert [(b.device_id, b.hours) for b in report.by_device] == [(counted_device, 2.0)]
    assert [(b.topology_type, b.reservation_count) for b in report.by_topology_type] == [
        (TopologyType.PHYSICAL, 1)
    ]
    assert [(b.day, b.hours) for b in report.by_day] == [
        ((window_start + timedelta(hours=1)).date().isoformat(), 2.0)
    ]
    assert [(b.purpose_category, b.reservations) for b in report.by_purpose] == [
        ("unclassified", 1)
    ]


async def _loaded_reservations(db_session, *args, **kwargs) -> list[Reservation]:
    """Run build_utilization_report and return the Reservation rows its query loaded.

    The session forgets every row first, so each row the query returns is loaded fresh
    and fires the ORM `load` event. The report skips a row with no overlap in Python,
    so what the query loads is not visible in the report itself."""
    db_session.expunge_all()
    loaded: list[Reservation] = []

    def _on_load(target, _context):
        loaded.append(target)

    event.listen(Reservation, "load", _on_load)
    try:
        await build_utilization_report(db_session, *args, **kwargs)
    finally:
        event.remove(Reservation, "load", _on_load)
    return loaded


@pytest.mark.asyncio
async def test_the_report_query_loads_only_rows_that_overlap_the_window(db_session):
    """OPS-REPORT-2: the report query loads only reservations that end after the
    window's start and start before its end, and loads a zero-length one inside the
    window (which the report then skips). Loaded: rows inside, of zero length inside,
    across either bound, and across the whole window. Not loaded: a row ending exactly
    at the start, one starting exactly at the end, and one far before and one far after
    the window. Every row is COMPLETED, the status asked for."""
    window_start = NOW - timedelta(days=1)
    window_end = NOW

    def _row(start, end):
        return _res(USER_A, "alice", [str(uuid.uuid4())], start, end)

    hour = timedelta(hours=1)
    loaded_rows = [
        _row(window_start + hour, window_start + 2 * hour),
        _row(window_start + 5 * hour, window_start + 5 * hour),
        _row(window_start - hour, window_start + hour),
        _row(window_end - hour, window_end + hour),
        _row(window_start - hour, window_end + hour),
    ]
    skipped_rows = [
        _row(window_start - hour, window_start),
        _row(window_end, window_end + hour),
        _row(window_start - timedelta(days=30), window_start - timedelta(days=29)),
        _row(window_end + timedelta(days=29), window_end + timedelta(days=30)),
    ]
    db_session.add_all([*loaded_rows, *skipped_rows])
    await db_session.commit()

    loaded = await _loaded_reservations(
        db_session, window_start, window_end, [ReservationStatus.COMPLETED]
    )

    assert sorted(str(r.id) for r in loaded) == sorted(str(r.id) for r in loaded_rows)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_filter", "fleet_status_filter", "fleet_devices", "expected"),
    [
        ([ReservationStatus.COMPLETED], None, None, {ReservationStatus.COMPLETED}),
        (
            [ReservationStatus.COMPLETED],
            [ReservationStatus.ACTIVE, ReservationStatus.COMPLETED],
            None,
            {ReservationStatus.COMPLETED},
        ),
        (
            [ReservationStatus.COMPLETED],
            [ReservationStatus.ACTIVE, ReservationStatus.COMPLETED],
            [],
            {ReservationStatus.ACTIVE, ReservationStatus.COMPLETED},
        ),
        (
            [ReservationStatus.PENDING, ReservationStatus.CANCELLED],
            None,
            [],
            {ReservationStatus.PENDING, ReservationStatus.CANCELLED},
        ),
        (
            [ReservationStatus.CANCELLED],
            [ReservationStatus.ACTIVE],
            [],
            {ReservationStatus.ACTIVE, ReservationStatus.CANCELLED},
        ),
        ([ReservationStatus.COMPLETED], [], [], set(ReservationStatus)),
        (None, None, None, set(ReservationStatus)),
    ],
    ids=[
        "user-and-device-sections-only",
        "no-fleet-section",
        "fleet-section-adds-its-statuses",
        "fleet-section-takes-the-same-statuses",
        "user-section-status-outside-the-fleet-list",
        "fleet-section-counts-every-status",
        "every-status-counted",
    ],
)
async def test_the_report_query_loads_only_the_statuses_a_section_counts(
    db_session, status_filter, fleet_status_filter, fleet_devices, expected
):
    """OPS-REPORT-2: the report query loads only reservations in a status the user,
    device, fleet, or activity section counts. One row per status lies inside the window.
    With no inventory list there is no fleet section, so a fleet status list adds
    nothing. With one (empty here) the query loads the statuses of both sections, also
    when neither list contains the other: the fleet section counts its own list, the user
    section's when its list is left out (None), and every status when its list is empty.
    With no user status list every status is counted and loaded. The activity section is
    given the user section's list, as the routes give it, and counts only the statuses
    of that list that count activity (OPS-REPORT-18), so it loads nothing more here."""
    window_start = NOW - timedelta(days=1)
    for status in ReservationStatus:
        db_session.add(
            _res(
                USER_A,
                "alice",
                [str(uuid.uuid4())],
                window_start + timedelta(hours=1),
                window_start + timedelta(hours=2),
                status=status,
            )
        )
    await db_session.commit()

    loaded = await _loaded_reservations(
        db_session,
        window_start,
        NOW,
        status_filter,
        fleet_status_filter=fleet_status_filter,
        fleet_devices=fleet_devices,
        activity_status_filter=status_filter,
    )

    assert sorted(r.status.value for r in loaded) == sorted(s.value for s in expected)


@pytest.mark.asyncio
async def test_the_report_query_loads_the_activity_sections_default_statuses(db_session):
    """OPS-REPORT-2, OPS-REPORT-18: with no activity status list (the routes' default
    when no `status` is given) the query also loads every status that counts activity,
    ACTIVE, COMPLETED, and CANCELLED, beside the user section's COMPLETED; never a
    PENDING, PENDING_PROVISION, or FAILED row."""
    window_start = NOW - timedelta(days=1)
    for status in ReservationStatus:
        db_session.add(
            _res(
                USER_A,
                "alice",
                [str(uuid.uuid4())],
                window_start + timedelta(hours=1),
                window_start + timedelta(hours=2),
                status=status,
            )
        )
    await db_session.commit()

    loaded = await _loaded_reservations(
        db_session, window_start, NOW, [ReservationStatus.COMPLETED]
    )

    assert sorted(r.status.value for r in loaded) == ["ACTIVE", "CANCELLED", "COMPLETED"]


@pytest.mark.asyncio
async def test_malformed_device_id_rejected_at_write_time(db_session):
    """A malformed device id can no longer corrupt reporting: the typed
    reservation_devices join table rejects it when the reservation is built,
    so the old "skip bad ids in the rollup" defense is now enforced upstream.
    A well-formed reservation alongside it still reports normally."""
    with pytest.raises(ValueError):
        _res(
            USER_A,
            "alice",
            ["not-a-uuid", str(uuid.uuid4())],
            NOW - timedelta(hours=3),
            NOW - timedelta(hours=1),
        )

    db_session.add(
        _res(
            USER_A,
            "alice",
            [str(uuid.uuid4())],
            NOW - timedelta(hours=3),
            NOW - timedelta(hours=1),
        )
    )
    await db_session.commit()
    report = await build_utilization_report(db_session, NOW - timedelta(days=1), NOW, None)
    assert report.total_reservations == 1
    assert len(report.by_device) == 1


@pytest.mark.asyncio
async def test_build_report_day_buckets_count_unique_reservations_per_day(db_session):
    """A reservation that spans two days must increment the count for each day
    once (not double-count within the same reservation)."""
    db_session.add(
        _res(
            USER_A,
            "alice",
            [str(uuid.uuid4())],
            datetime(2026, 4, 1, 23, 0, tzinfo=timezone.utc),
            datetime(2026, 4, 2, 1, 0, tzinfo=timezone.utc),
        )
    )
    await db_session.commit()
    report = await build_utilization_report(
        db_session,
        datetime(2026, 3, 31, tzinfo=timezone.utc),
        datetime(2026, 4, 3, tzinfo=timezone.utc),
        None,
    )
    days = {b.day: b for b in report.by_day}
    assert days["2026-04-01"].reservation_count == 1
    assert days["2026-04-02"].reservation_count == 1


# --- build_utilization_report: row order, counts, and names ---


async def _seed_in_order(db_session, *rows):
    """Commit one COMPLETED reservation per (user, owner_name, devices, hours, purpose),
    each with a later start, end, and id than the one before, so every order the query
    may return them in is the order given here."""
    start = NOW - timedelta(days=5)
    for index, (user_id, owner_name, device_ids, hours, purpose) in enumerate(rows):
        begin = start + timedelta(hours=10 * index)
        r = _res(user_id, owner_name, device_ids, begin, begin + timedelta(hours=hours))
        r.id = uuid.UUID(int=index + 1)
        r.purpose_category = purpose
        db_session.add(r)
        await db_session.flush()
    await db_session.commit()


async def _report(db_session):
    return await build_utilization_report(
        db_session, NOW - timedelta(days=6), NOW, [ReservationStatus.COMPLETED]
    )


async def test_every_section_lists_its_largest_hours_first(db_session):
    """The larger total comes last by ID, name and category."""
    alice, bob = uuid.UUID(int=1), uuid.UUID(int=2)
    short, long_ = str(uuid.UUID(int=11)), str(uuid.UUID(int=12))
    await _seed_in_order(
        db_session,
        (alice, "alice", [short], 1, "dev"),
        (bob, "bob", [long_], 6, "qa"),
        (alice, "alice", [short], 1, "dev"),
    )
    await db_session.execute(
        update(Reservation)
        .where(Reservation.user_id == alice)
        .values(topology_type=TopologyType.CLOUD)
    )
    await db_session.commit()

    report = await _report(db_session)

    assert [(b.owner_name, b.hours) for b in report.by_user] == [("bob", 6.0), ("alice", 2.0)]
    assert [(str(b.device_id), b.hours) for b in report.by_device] == [(long_, 6.0), (short, 2.0)]
    assert [(b.topology_type, b.hours) for b in report.by_topology_type] == [
        (TopologyType.PHYSICAL, 6.0),
        (TopologyType.CLOUD, 2.0),
    ]
    assert [(b.purpose_category, b.device_hours) for b in report.by_purpose] == [
        ("qa", 6.0),
        ("dev", 2.0),
    ]
    assert [(b.owner_name, b.purpose_category) for b in report.by_user_purpose] == [
        ("bob", "qa"),
        ("alice", "dev"),
    ]
    assert [(str(b.device_id), b.purpose_category) for b in report.by_device_purpose] == [
        (long_, "qa"),
        (short, "dev"),
    ]


async def test_a_suggested_purpose_counts_in_no_confirmed_section(db_session):
    device = str(uuid.uuid4())
    await _seed_in_order(
        db_session, (USER_A, "alice", [device], 3, None), (USER_B, "bob", [device], 1, "qa")
    )
    suggested = await db_session.get(Reservation, uuid.UUID(int=1))
    suggested.purpose_suggestion = {"top_category": "training"}
    await db_session.commit()

    report = await _report(db_session)

    assert [(b.purpose_category, b.device_hours) for b in report.by_purpose_suggested] == [
        ("training", 3.0)
    ]
    assert [(b.purpose_category, b.device_hours) for b in report.by_purpose] == [("qa", 1.0)]
    assert [(b.owner_name, b.purpose_category) for b in report.by_user_purpose] == [("bob", "qa")]
    assert [
        (str(b.device_id), b.purpose_category, b.device_hours) for b in report.by_device_purpose
    ] == [(device, "qa", 1.0)]


async def test_a_reservation_with_no_device_counts_under_its_purpose_with_no_hours(db_session):
    await _seed_in_order(db_session, (USER_A, "alice", [], 2, "dev"))

    report = await _report(db_session)

    assert [(b.purpose_category, b.reservations, b.device_hours) for b in report.by_purpose] == [
        ("dev", 1, 0.0)
    ]


async def test_every_section_gives_hours_to_four_decimals(db_session):
    device, switch = uuid.uuid4(), uuid.uuid4()
    await _seed_in_order(db_session, (USER_A, "alice", [str(device)], 1000 / 3600, "dev"))

    with patch(
        "app.services.reporting_service._fetch_transit_devices",
        new=AsyncMock(return_value={uuid.UUID(int=1): [switch]}),
    ):
        report = await _report(db_session)

    assert report.total_hours == 0.2778
    for bucket in (*report.by_user, *report.by_topology_type, *report.by_day, *report.by_device):
        assert bucket.hours == 0.2778
    for bucket in (*report.by_purpose, *report.by_user_purpose, *report.by_device_purpose):
        assert bucket.device_hours == 0.2778
    assert {b.device_id: b.transit_hours for b in report.by_device} == {device: 0.0, switch: 0.2778}
    assert {b.device_id: b.transit_device_hours for b in report.by_device_purpose} == {
        device: 0.0,
        switch: 0.2778,
    }


async def test_a_span_cap_of_one_day_is_a_cap(db_session):
    with patch("app.services.reporting_service.settings.utilization_max_span_days", 1):
        await build_utilization_report(db_session, NOW - timedelta(days=1), NOW, None)
        with pytest.raises(ValueError, match="cannot exceed 1 days"):
            await build_utilization_report(
                db_session, NOW - timedelta(days=1, seconds=1), NOW, None
            )


async def test_a_users_row_counts_each_of_the_users_reservations(db_session):
    await _seed_in_order(db_session, (USER_A, "alice", [], 1, None), (USER_A, "alice", [], 2, None))

    report = await _report(db_session)

    assert [(b.reservation_count, b.hours) for b in report.by_user] == [(2, 3.0)]
    assert report.total_reservations == 2


async def test_a_user_whose_reservation_has_no_owner_name_has_an_empty_one(db_session):
    await _seed_in_order(db_session, (USER_A, "", [], 1, "dev"))
    # A NULL column: an insert of None would store the column's default instead.
    await db_session.execute(update(Reservation).values(owner_name=None))
    await db_session.commit()
    db_session.expire_all()

    report = await _report(db_session)

    assert [b.owner_name for b in report.by_user] == [""]
    assert [b.owner_name for b in report.by_user_purpose] == [""]


async def test_today_a_users_row_takes_the_name_of_the_first_reservation_loaded(db_session):
    """What the report does today, not a rule: a name that changed, or that the first
    row lacks, is not looked for in the user's later reservations."""
    await _seed_in_order(
        db_session,
        (USER_A, "old-name", [], 1, "dev"),
        (USER_A, "new-name", [], 1, "dev"),
        (USER_B, "", [], 1, "dev"),
        (USER_B, "bob", [], 1, "dev"),
    )

    report = await _report(db_session)

    assert {b.user_id: b.owner_name for b in report.by_user} == {USER_A: "old-name", USER_B: ""}
    assert {b.user_id: b.owner_name for b in report.by_user_purpose} == {
        USER_A: "old-name",
        USER_B: "",
    }


@pytest.mark.parametrize("reverse", [False, True])
async def test_equal_hours_sort_by_id_then_purpose(db_session, reverse):
    """The same totals must give the same rows in either load order, even for namesakes."""
    users = [uuid.UUID(int=n) for n in (1, 3)]
    devices = [uuid.UUID(int=n) for n in (15, 16)]
    rows = [
        (user, "same", [str(device)], 2, purpose)
        for user, device in zip(users, devices, strict=True)
        for purpose in ("dev", "qa")
    ]
    await _seed_in_order(db_session, *(reversed(rows) if reverse else rows))

    report = await _report(db_session)

    assert [b.user_id for b in report.by_user] == users
    assert [b.device_id for b in report.by_device] == devices
    assert [b.purpose_category for b in report.by_purpose] == ["dev", "qa"]
    assert [(b.user_id, b.purpose_category) for b in report.by_user_purpose] == [
        (users[0], "dev"),
        (users[0], "qa"),
        (users[1], "dev"),
        (users[1], "qa"),
    ]
    assert [(b.device_id, b.purpose_category) for b in report.by_device_purpose] == [
        (devices[0], "dev"),
        (devices[0], "qa"),
        (devices[1], "dev"),
        (devices[1], "qa"),
    ]


async def test_equal_hours_sort_topology_types_and_suggestions_by_category(db_session):
    device = str(uuid.uuid4())
    await _seed_in_order(db_session, *[(USER_A, "alice", [device], 2, None)] * 2)
    first = await db_session.get(Reservation, uuid.UUID(int=1))
    second = await db_session.get(Reservation, uuid.UUID(int=2))
    first.purpose_suggestion = {"top_category": "training"}
    second.purpose_suggestion = {"top_category": "dev"}
    second.topology_type = TopologyType.CLOUD
    await db_session.commit()

    report = await _report(db_session)

    assert [b.topology_type for b in report.by_topology_type] == [
        TopologyType.CLOUD,
        TopologyType.PHYSICAL,
    ]
    assert [b.purpose_category for b in report.by_purpose_suggested] == ["dev", "training"]


# --- fetch_user_groups_map edge cases ---


@pytest.mark.asyncio
async def test_fetch_user_groups_map_empty_user_list_returns_empty():
    out = await fetch_user_groups_map([], "Bearer tok")
    assert out == {}


@pytest.mark.asyncio
async def test_fetch_user_groups_map_non_200_fails_soft_to_empty():
    """A non-200 from the batch endpoint yields every user empty, not an error."""
    not_found = httpx.Response(404)
    with patch("httpx.AsyncClient") as mock_cls:
        instance = mock_cls.return_value.__aenter__.return_value
        instance.post = AsyncMock(return_value=not_found)
        result = await fetch_user_groups_map([USER_A, USER_B], "Bearer tok")
    assert result == {USER_A: [], USER_B: []}


@pytest.mark.asyncio
async def test_fetch_user_groups_map_transport_error_fails_soft_for_all():
    """A transport error on the single batch call must not fail the report:
    every requested user resolves to an empty membership list."""
    with patch("httpx.AsyncClient") as mock_cls:
        instance = mock_cls.return_value.__aenter__.return_value
        instance.post = AsyncMock(side_effect=httpx.ConnectError("boom"))
        result = await fetch_user_groups_map([USER_A, USER_B], "Bearer tok")
    assert result == {USER_A: [], USER_B: []}


@pytest.mark.asyncio
async def test_fetch_user_groups_map_missing_name_falls_back_to_empty_string():
    gid = uuid.uuid4()
    resp = httpx.Response(200, json={str(USER_A): [{"id": str(gid)}]})
    with patch("httpx.AsyncClient") as mock_cls:
        instance = mock_cls.return_value.__aenter__.return_value
        instance.post = AsyncMock(return_value=resp)
        result = await fetch_user_groups_map([USER_A], "Bearer tok")
    assert result[USER_A] == [(gid, "")]


# --- rollup_by_group additional cases ---


def test_rollup_by_group_ungrouped_aggregates_hours_across_users():
    """Two users with no group attachment must share a single Ungrouped row."""
    buckets = [
        UserBucket(user_id=USER_A, owner_name="alice", reservation_count=1, hours=2.0),
        UserBucket(user_id=USER_B, owner_name="bob", reservation_count=1, hours=3.0),
    ]
    result = rollup_by_group(buckets, {USER_A: [], USER_B: []})
    assert len(result) == 1
    assert result[0].group_id is None
    assert result[0].hours == pytest.approx(5.0)
    assert result[0].reservation_count == 2


def test_group_hours_sort_before_group_id():
    alice, bob = uuid.UUID(int=1), uuid.UUID(int=2)
    low, high = uuid.UUID(int=11), uuid.UUID(int=12)
    users = [
        UserBucket(user_id=alice, owner_name="alice", reservation_count=1, hours=2.0),
        UserBucket(user_id=bob, owner_name="bob", reservation_count=1, hours=6.0),
    ]
    rows = rollup_by_group(users, {alice: [(low, "first")], bob: [(high, "second")]})
    assert [(b.group_id, b.hours) for b in rows] == [(high, 6.0), (low, 2.0)]


def test_equal_group_hours_sort_by_id_with_ungrouped_first():
    users = [
        UserBucket(user_id=u, owner_name="same", reservation_count=1, hours=2.0)
        for u in (USER_A, USER_B)
    ]
    low, high = uuid.UUID(int=0), uuid.UUID(int=1)
    rows = rollup_by_group(users, {USER_A: [(high, "same"), (low, "same")]})
    assert [b.group_id for b in rows] == [None, low, high]


def test_rollup_by_group_empty_input_returns_empty():
    assert rollup_by_group([], {}) == []


# --- report_to_csv ---


def _empty_report():
    return UtilizationReport(
        window_start=NOW - timedelta(days=1),
        window_end=NOW,
        total_hours=0.0,
        total_reservations=0,
        by_user=[],
        by_device=[],
    )


async def test_csv_sections_keep_report_order(db_session):
    alice, bob = uuid.UUID(int=1), uuid.UUID(int=2)
    short, long_ = str(uuid.UUID(int=11)), str(uuid.UUID(int=12))
    await _seed_in_order(
        db_session,
        (alice, "alice", [short], 2, "dev"),
        (bob, "bob", [long_], 6, "qa"),
        (alice, "alice", [short], 1, None),
        (bob, "bob", [long_], 3, None),
    )
    for index, category in ((3, "dev"), (4, "training")):
        reservation = await db_session.get(Reservation, uuid.UUID(int=index))
        reservation.purpose_suggestion = {"top_category": category}
    await db_session.commit()

    report = await _report(db_session)

    assert [(b.purpose_category, b.device_hours) for b in report.by_purpose_suggested] == [
        ("training", 3.0),
        ("dev", 1.0),
    ]
    first_columns = {
        "user": [str(b.user_id) for b in report.by_user],
        "device": [str(b.device_id) for b in report.by_device],
        "purpose": [b.purpose_category for b in report.by_purpose],
        "user_purpose": [str(b.user_id) for b in report.by_user_purpose],
        "device_purpose": [str(b.device_id) for b in report.by_device_purpose],
        "purpose_suggested": [b.purpose_category for b in report.by_purpose_suggested],
    }
    for section, expected in first_columns.items():
        assert len(set(expected)) == 2, section
        rows = csv.reader(StringIO(report_to_csv(report, section)))
        next(rows)  # header
        assert [row[0] for row in rows] == expected, section


def test_report_to_csv_user_section_header_only_when_empty():
    csv_text = report_to_csv(_empty_report(), "user")
    lines = csv_text.strip().splitlines()
    assert lines == ["user_id,owner_name,hours,reservation_count"]


def test_report_to_csv_device_section_header_only_when_empty():
    csv_text = report_to_csv(_empty_report(), "device")
    lines = csv_text.strip().splitlines()
    assert lines == [
        "device_id,hours,reservation_count,transit_reservations,transit_hours,device_name"
    ]


def test_report_to_csv_decimal_formatting_four_places():
    """Hours are formatted with exactly 4 decimal places so the column width
    is stable across rows."""
    uid = uuid.uuid4()
    did = uuid.uuid4()
    report = UtilizationReport(
        window_start=NOW - timedelta(days=1),
        window_end=NOW,
        total_hours=1.0,
        total_reservations=1,
        by_user=[UserBucket(user_id=uid, owner_name="alice", reservation_count=1, hours=1.5)],
        by_device=[DeviceBucket(device_id=did, reservation_count=1, hours=0.3333)],
    )
    user_csv = report_to_csv(report, "user")
    device_csv = report_to_csv(report, "device")
    assert ",1.5000," in user_csv
    assert ",0.3333," in device_csv


@pytest.mark.asyncio
async def test_fetch_user_groups_map_sends_batches_of_auth_s_own_cap():
    """Issue #1466: a report's users are not bounded, so they go to auth in batches of
    500, its route's cap, each body about 20 KB; every user's groups come back."""
    from app.services.reporting_service import USER_GROUPS_BATCH

    users = [uuid.uuid4() for _ in range(1_201)]
    group = {"id": str(uuid.uuid4()), "name": "lab"}
    sent: list[list[str]] = []

    async def post(url, json, headers):
        sent.append(json["user_ids"])
        return httpx.Response(200, json={uid: [group] for uid in json["user_ids"]})

    with patch("httpx.AsyncClient") as mock_cls:
        mock_cls.return_value.__aenter__.return_value.post = post
        result = await fetch_user_groups_map(users, "Bearer tok")
    assert USER_GROUPS_BATCH == 500
    assert [len(batch) for batch in sent] == [500, 500, 201]
    assert result == {uid: [(uuid.UUID(group["id"]), "lab")] for uid in users}


@pytest.mark.asyncio
async def test_fetch_user_groups_map_one_failed_batch_fails_soft_for_all():
    calls = 0

    async def post(url, json, headers):
        nonlocal calls
        calls += 1
        return httpx.Response(200 if calls == 1 else 503, json={})

    users = [uuid.uuid4() for _ in range(600)]
    with patch("httpx.AsyncClient") as mock_cls:
        mock_cls.return_value.__aenter__.return_value.post = post
        result = await fetch_user_groups_map(users, "Bearer tok")
    assert result == {uid: [] for uid in users}
