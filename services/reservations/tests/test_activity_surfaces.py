"""Reserved against active device-hours on the list and the report (issue #1946).

The invariant: wherever the service answers how much a reservation was used, the
figures come from RES-ACTIVITY-7's one definition, so a list item says exactly what
`GET /{id}/activity` says for it; a report row is the SUM of A and the SUM of R over
its reservations, never an average of ratios; the list reads the ledger once per
page and the report once per window; no answer ranks anything or names a user in a
figure. Each answer carries `since` and the scope sentence.

What is replaced: the dependency overrides of the directory's `make_client` fixture
(the harness database and the caller's claims), the inventory and auth calls the
report makes (respx), and on the create and release routes the inventory calls of
those paths, patched as `test_reservations.py` does. Everything else runs.
"""

from __future__ import annotations

import csv
import io
import random
import re
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import respx
from app.config import settings
from app.models.activity_ledger import ActivityLedgerStart, DeviceActivityHour
from app.models.reservation import Reservation, ReservationStatus, TopologyType
from app.schemas.reservation import (
    ActivityReportRow,
    ActivityReportSection,
    UtilizationReport,
)
from app.services.activity_service import (
    ACTIVITY_STATUSES,
    MeasuredWindow,
    ceil_hour,
    window_in_report,
)
from app.services.reporting_service import (
    build_utilization_report,
    report_to_csv,
    rollup_activity_by_group,
)
from herd_common.csv_safety import csv_safe_cell
from sqlalchemy import delete, event, update

from tests._harness import TestSessionLocal, engine

UTC = timezone.utc
HOUR = timedelta(hours=1)
SINCE = datetime(2026, 1, 1, tzinfo=UTC)
T = datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
# The report's clock: well after every seeded reservation.
LATER = datetime(2026, 7, 1, tzinfo=UTC)
SCOPE = "activity through HERD; sessions opened directly on a device are not seen"
OWNER = uuid.uuid4()
OTHER = uuid.uuid4()
SUMMARY_KEYS = {"since", "measured", "reserved_device_hours", "active_device_hours", "scope"}
ROW_KEYS = {
    "id",
    "name",
    "active_device_hours",
    "reserved_device_hours",
    "declared_long_running_device_hours",
    "cancelled_device_hours",
}
CSV_HEADER = [
    "scope",
    "id",
    "name",
    "active_device_hours",
    "reserved_device_hours",
    "declared_long_running_device_hours",
    "of_which_cancelled_device_hours",
]
CALLER_BEARER = "Bearer activity-report-caller"


def _payload(sub: uuid.UUID, role: str = "user") -> dict:
    return {"sub": str(sub), "username": f"u-{role}", "role": role}


async def _set_since(since: datetime | None = SINCE) -> None:
    async with TestSessionLocal() as s:
        if since is None:
            await s.execute(delete(ActivityLedgerStart))
        else:
            await s.execute(update(ActivityLedgerStart).values(started_at=since))
        await s.commit()


async def _seed(
    *,
    devices: list[uuid.UUID],
    user: uuid.UUID = OWNER,
    owner_name: str = "owner",
    status: ReservationStatus = ReservationStatus.COMPLETED,
    start: datetime = T,
    hours: int = 3,
    ended_at: datetime | None = None,
    declared: bool = False,
    ledger: dict[uuid.UUID, list[int]] | None = None,
) -> uuid.UUID:
    """One reservation of `hours` hours from `start`, and ledger rows at the given
    hour offsets from the hour of `start`, each event inside its hour."""
    rid = uuid.uuid4()
    async with TestSessionLocal() as s:
        s.add(
            Reservation(
                id=rid,
                user_id=user,
                owner_name=owner_name,
                device_ids=devices,
                topology_type=TopologyType.PHYSICAL,
                purpose="activity",
                start_time=start,
                end_time=start + hours * HOUR,
                status=status,
                ended_at=ended_at,
                long_running_declared_at=T - HOUR if declared else None,
            )
        )
        await s.flush()
        first = start.replace(minute=0, second=0, microsecond=0)
        for device, offsets in (ledger or {}).items():
            for offset in offsets:
                hour = first + offset * HOUR
                s.add(
                    DeviceActivityHour(
                        reservation_id=rid,
                        device_id=device,
                        hour_start=hour,
                        first_at=hour + timedelta(minutes=50),
                        last_at=hour + timedelta(minutes=55),
                    )
                )
        await s.commit()
    return rid


async def _report(start: datetime, end: datetime, statuses=None, **kwargs) -> UtilizationReport:
    async with TestSessionLocal() as s:
        return await build_utilization_report(
            s,
            start,
            end,
            [ReservationStatus.COMPLETED],
            activity_status_filter=statuses,
            now=LATER,
            **kwargs,
        )


def _figures(rows: list[ActivityReportRow]) -> dict:
    return {
        r.name: (
            r.active_device_hours,
            r.reserved_device_hours,
            r.declared_long_running_device_hours,
            r.cancelled_device_hours,
        )
        for r in rows
    }


class _Statements:
    """Every statement the harness engine sends while the context is open."""

    def __enter__(self):
        self.sent: list[str] = []
        event.listen(engine.sync_engine, "before_cursor_execute", self._record)
        return self

    def _record(self, conn, cursor, statement, *args):
        self.sent.append(statement)

    def __exit__(self, *exc):
        event.remove(engine.sync_engine, "before_cursor_execute", self._record)

    def naming(self, table: str) -> list[str]:
        return [s for s in self.sent if re.search(rf"(?<![\w.]){table}(?!\w)", s)]


# --- the clipped window (OPS-REPORT-19) ---------------------------------------------


def test_ceil_hour_is_the_next_boundary_or_itself():
    assert ceil_hour(T) == T
    assert ceil_hour(T + timedelta(microseconds=1)) == T + HOUR
    assert ceil_hour(T - timedelta(microseconds=1)) == T
    last = datetime(9999, 12, 31, 23, 30, tzinfo=UTC)
    assert ceil_hour(last) == datetime.max.replace(tzinfo=UTC)


@pytest.mark.parametrize(
    ("report_start", "report_end", "first", "hours"),
    [
        (T - 10 * HOUR, T + 10 * HOUR, T, 3),
        # A bucket that starts one microsecond before the start is out; one at it is in.
        (T + HOUR - timedelta(microseconds=1), T + 10 * HOUR, T + HOUR, 2),
        (T + timedelta(microseconds=1), T + 10 * HOUR, T + HOUR, 2),
        (T + HOUR, T + 10 * HOUR, T + HOUR, 2),
        # A bucket that starts at the end is out; one a microsecond before it is in.
        (T - 10 * HOUR, T + 2 * HOUR, T, 2),
        (T - 10 * HOUR, T + 2 * HOUR + timedelta(microseconds=1), T, 3),
        (T - 10 * HOUR, T + timedelta(microseconds=1), T, 1),
    ],
)
def test_an_hour_counts_when_it_starts_in_the_report_window(report_start, report_end, first, hours):
    window = MeasuredWindow(start=T, end=T + 3 * HOUR, first_hour=T, hours=3)
    clipped = window_in_report(window, report_start, report_end)
    assert (clipped.first_hour, clipped.hours) == (first, hours)
    assert (clipped.start, clipped.end) == (window.start, window.end)


@pytest.mark.parametrize(
    ("report_start", "report_end"),
    [
        (T + 3 * HOUR, T + 4 * HOUR),
        (T - HOUR, T),
        (T + 2 * HOUR + timedelta(seconds=1), T + 9 * HOUR),
    ],
)
def test_no_hour_of_the_window_in_the_report_is_none(report_start, report_end):
    window = MeasuredWindow(start=T, end=T + 3 * HOUR, first_hour=T, hours=3)
    assert window_in_report(window, report_start, report_end) is None
    assert window_in_report(None, T, T + HOUR) is None


# --- the list figure (RES-ACTIVITY-11) ----------------------------------------------


async def _list(make_client, payload, **params):
    async with make_client(payload) as client:
        resp = await client.get("/", params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _activity(make_client, rid):
    async with make_client(_payload(OWNER, "admin")) as client:
        resp = await client.get(f"/{rid}/activity")
    assert resp.status_code == 200, resp.text
    return resp.json()


async def test_a_page_of_fifty_reads_the_ledger_once_and_matches_each_reservations_answer(
    make_client,
):
    """Fifty reservations of every status, random windows, devices, early ends, a
    removed device's rows, and a row past an early end (the race RES-ACTIVITY-7's read
    excludes): the page asks the ledger ONE statement, and every item's figures equal
    `GET /{id}/activity`'s for that reservation."""
    await _set_since(T - 5 * HOUR)
    rng = random.Random(1946)
    rids = []
    for i in range(50):
        devices = [uuid.uuid4() for _ in range(rng.randint(0, 3))]
        removed = uuid.uuid4()
        start = T + timedelta(minutes=rng.randint(-600, 600))
        hours = rng.randint(1, 6)
        status = rng.choice(list(ReservationStatus))
        ended_at = None
        if (
            status in {ReservationStatus.COMPLETED, ReservationStatus.CANCELLED}
            and rng.random() < 0.5
        ):
            ended_at = start + timedelta(minutes=rng.randint(-30, hours * 60))
        span = hours + 1
        ledger = {d: rng.sample(range(span), rng.randint(0, span)) for d in devices}
        ledger[removed] = [0]
        rids.append(
            await _seed(
                devices=devices,
                status=status,
                start=start,
                hours=hours,
                ended_at=ended_at,
                owner_name=f"o{i}",
                ledger=ledger,
            )
        )
    with _Statements() as statements:
        body = await _list(make_client, _payload(OWNER), limit=50)
    assert len(statements.naming("device_activity_hours")) == 1
    assert len(body["items"]) == 50
    measured = 0
    for item in body["items"]:
        summary = item["activity"]
        assert set(summary) == SUMMARY_KEYS
        own = await _activity(make_client, item["id"])
        assert (
            summary["measured"],
            summary["reserved_device_hours"],
            summary["active_device_hours"],
        ) == (own["measured"], own["reserved_device_hours"], own["active_device_hours"])
        assert datetime.fromisoformat(summary["since"]) == T - 5 * HOUR
        assert summary["scope"] == SCOPE
        measured += summary["measured"]
    # The sample exercised both answers.
    assert 0 < measured < 50


async def test_a_ledger_row_past_the_real_end_counts_on_neither_surface(make_client):
    """A row whose hour starts at the booked end, or at an early end, is outside `H`
    (RES-ACTIVITY-7): the list item, `GET /{id}/activity`, and the report all leave it
    out, so the three answers agree on a ledger the writer could leave behind."""
    await _set_since()
    a, b = uuid.uuid4(), uuid.uuid4()
    # Booked 10:00 to 13:00; rows at 10:00 and at 13:00, the hour the booking ends.
    booked = await _seed(devices=[a], user=uuid.uuid4(), owner_name="booked", ledger={a: [0, 3]})
    # Released at 11:00; rows at 10:00 and 11:00, the hour the release ends it.
    released = await _seed(
        devices=[b], user=uuid.uuid4(), owner_name="released", ended_at=T + HOUR, ledger={b: [0, 1]}
    )
    admin = await _list(make_client, _payload(OTHER, "admin"), all="true")
    listed = {i["id"]: i["activity"] for i in admin["items"]}
    for rid, reserved in ((booked, 3), (released, 1)):
        own = await _activity(make_client, rid)
        assert (own["reserved_device_hours"], own["active_device_hours"]) == (reserved, 1)
        assert (
            listed[str(rid)]["reserved_device_hours"],
            listed[str(rid)]["active_device_hours"],
        ) == (reserved, 1)
    section = (await _report(T - HOUR, T + 24 * HOUR)).activity
    assert _figures(section.by_user) == {"booked": (1, 3, 0, 0), "released": (1, 1, 0, 0)}


@pytest.mark.parametrize(
    ("start", "reserved", "active"),
    [(T, 3, 1), (T + timedelta(minutes=30), 4, 2)],
    ids=["starts-on-the-hour", "starts-mid-hour"],
)
async def test_a_ledger_row_before_the_start_counts_on_no_surface(
    make_client, start, reserved, active
):
    """A row whose hour ends at or before `start_time` is outside `H` (RES-ACTIVITY-7),
    though the writer never leaves one: the list item, `GET /{id}/activity`, and the
    report leave it out, so A never exceeds R. Rows at 09:00 (before the start's hour)
    and at the start's own hour and the next; the 10:00 row counts for a start at
    10:30, whose window meets that hour, and so does the 11:00 row."""
    await _set_since()
    device = uuid.uuid4()
    offsets = [-1, 0] if start == T else [-1, 0, 1]
    rid = await _seed(devices=[device], owner_name="early", start=start, ledger={device: offsets})
    own = await _activity(make_client, rid)
    assert (own["reserved_device_hours"], own["active_device_hours"]) == (reserved, active)
    listed = {i["id"]: i["activity"] for i in (await _list(make_client, _payload(OWNER)))["items"]}
    assert (
        listed[str(rid)]["reserved_device_hours"],
        listed[str(rid)]["active_device_hours"],
    ) == (reserved, active)
    section = (await _report(T - 3 * HOUR, T + 24 * HOUR)).activity
    assert _figures(section.by_user) == {"early": (active, reserved, 0, 0)}


async def test_the_list_counts_from_the_hour_of_since_not_from_since(make_client):
    """`since` at 10:30, a reservation from 08:00 to 13:00: `W` starts at 10:30, so `H`
    is 10:00, 11:00, and 12:00, and the 10:00 row counts though it starts before
    `since`; the 09:00 row does not. The list item equals `GET /{id}/activity`."""
    await _set_since(T + timedelta(minutes=30))
    device = uuid.uuid4()
    rid = await _seed(devices=[device], start=T - 2 * HOUR, hours=5, ledger={device: [1, 2, 3]})
    (item,) = (await _list(make_client, _payload(OWNER)))["items"]
    assert item["id"] == str(rid)
    summary = item["activity"]
    assert (summary["measured"], summary["reserved_device_hours"]) == (True, 3)
    assert summary["active_device_hours"] == 2
    own = await _activity(make_client, rid)
    assert (own["reserved_device_hours"], own["active_device_hours"]) == (3, 2)


async def test_the_list_counts_no_ledger_row_at_or_after_the_hour_past_now():
    """An ACTIVE reservation from 08:00 to 15:00 read at 10:30: `H` is 08:00, 09:00, and
    10:00, so R is 3, and of rows in every booked hour only those three count; the
    rows from 11:00 on, past the read's clock, do not (RES-ACTIVITY-7)."""
    from app.services.activity_service import page_activity

    await _set_since()
    device = uuid.uuid4()
    rid = await _seed(
        devices=[device],
        status=ReservationStatus.ACTIVE,
        start=T - 2 * HOUR,
        hours=7,
        ledger={device: list(range(7))},
    )
    async with TestSessionLocal() as s:
        reservation = await s.get(Reservation, rid)
        _since, figures = await page_activity(s, [reservation], now=T + timedelta(minutes=30))
    got = figures[rid]
    assert (got.reserved_device_hours, got.active_device_hours) == (3, 3)


async def test_the_report_counts_no_ledger_row_at_or_after_the_hour_past_now():
    """The report's clock is LATER (midnight); an ACTIVE reservation from 22:00 to
    03:00 with a row in every booked hour, in a report window that runs past the clock:
    `H` is 22:00 and 23:00, so A and R are both 2, never the five rows the ledger
    holds before the booked end."""
    await _set_since()
    device = uuid.uuid4()
    await _seed(
        devices=[device],
        owner_name="running",
        status=ReservationStatus.ACTIVE,
        start=LATER - 2 * HOUR,
        hours=5,
        ledger={device: list(range(5))},
    )
    section = (await _report(LATER - 3 * HOUR, LATER + 24 * HOUR)).activity
    assert _figures(section.by_user) == {"running": (2, 2, 0, 0)}


async def test_a_page_with_no_measured_row_reads_no_ledger(make_client):
    await _set_since()
    await _seed(devices=[uuid.uuid4()], status=ReservationStatus.PENDING)
    with _Statements() as statements:
        body = await _list(make_client, _payload(OWNER))
    assert statements.naming("device_activity_hours") == []
    assert body["items"][0]["activity"]["measured"] is False


async def test_a_user_lists_only_their_own_rows_and_an_admin_lists_every_row(make_client):
    a, b = uuid.uuid4(), uuid.uuid4()
    await _set_since()
    mine = await _seed(devices=[a, b], ledger={a: [0, 1], b: [2]})
    theirs = await _seed(devices=[a], user=OTHER, start=T + 5 * HOUR, ledger={a: [0]})
    body = await _list(make_client, _payload(OWNER))
    assert [i["id"] for i in body["items"]] == [str(mine)]
    summary = body["items"][0]["activity"]
    assert datetime.fromisoformat(summary["since"]) == SINCE
    assert {k: v for k, v in summary.items() if k != "since"} == {
        "measured": True,
        "reserved_device_hours": 6,
        "active_device_hours": 3,
        "scope": SCOPE,
    }
    admin = await _list(make_client, _payload(OTHER, "admin"), all="true")
    figures = {
        i["id"]: (i["activity"]["active_device_hours"], i["activity"]["reserved_device_hours"])
        for i in admin["items"]
    }
    assert figures == {str(mine): (3, 6), str(theirs): (1, 3)}


async def test_without_a_ledger_start_no_item_is_measured(make_client):
    device = uuid.uuid4()
    await _set_since(None)
    await _seed(devices=[device], ledger={device: [0]})
    item = (await _list(make_client, _payload(OWNER)))["items"][0]
    assert item["activity"] == {
        "since": None,
        "measured": False,
        "reserved_device_hours": 0,
        "active_device_hours": 0,
        "scope": SCOPE,
    }


# --- every other route answers activity null (RES-ACTIVITY-11) ------------------------


def _device_answer(device_id: str) -> dict:
    now = datetime.now(UTC).isoformat()
    return {
        "id": device_id,
        "name": f"device-{device_id[:8]}",
        "template_id": str(uuid.uuid4()),
        "template_name": "Firewall",
        "template_icon": None,
        "topology_type": "PHYSICAL",
        "status": "AVAILABLE",
        "field_data": {},
        "exclusive": True,
        "created_at": now,
        "updated_at": now,
    }


async def test_every_other_route_answering_a_reservation_leaves_activity_null(make_client):
    """Create, GET /{id}, PATCH, the purpose category PATCH, the long-running PUT,
    release, and the calendar (which shows other users' rows to a non-admin) all
    answer `activity: null`, though the same reservation is measured with activity
    on the list."""
    await _set_since(datetime.now(UTC) - timedelta(days=1))
    device = str(uuid.uuid4())
    now = datetime.now(UTC)
    owner = _payload(OWNER)
    answers = {}
    async with make_client(owner) as client:
        with (
            patch(
                "app.services.reservation_service._fetch_devices",
                new=AsyncMock(return_value=[_device_answer(device)]),
            ),
            patch("app.services.reservation_service._update_device_statuses", new=AsyncMock()),
        ):
            created = await client.post(
                "/",
                json={
                    "device_ids": [device],
                    "purpose": "activity null",
                    "start_time": (now - timedelta(minutes=1)).isoformat(),
                    "end_time": (now + timedelta(hours=3)).isoformat(),
                },
            )
        assert created.status_code == 201, created.text
        rid = created.json()["id"]
        answers["create"] = created
        # A ledger row in the current hour, so the reservation has activity to show.
        async with TestSessionLocal() as s:
            hour = now.replace(minute=0, second=0, microsecond=0)
            s.add(
                DeviceActivityHour(
                    reservation_id=uuid.UUID(rid),
                    device_id=uuid.UUID(device),
                    hour_start=hour,
                    first_at=now,
                    last_at=now,
                )
            )
            await s.commit()
        listed = await client.get("/")
        assert listed.json()["items"][0]["activity"]["active_device_hours"] == 1
        answers["detail"] = await client.get(f"/{rid}")
        answers["patch"] = await client.patch(f"/{rid}", json={"purpose": "edited"})
        answers["purpose category"] = await client.patch(
            f"/{rid}/purpose-category", json={"purpose_category": None}
        )
        answers["long-running"] = await client.put(f"/{rid}/long-running", json={"note": "soak"})
    async with make_client(_payload(OTHER, "admin")) as client:
        answers["calendar"] = await client.get(
            "/calendar",
            params={
                "range_start": (now - timedelta(hours=1)).isoformat(),
                "range_end": (now + timedelta(hours=4)).isoformat(),
            },
        )
    async with make_client(owner) as client:
        with patch("app.services.reservation_service._update_device_statuses", new=AsyncMock()):
            answers["release"] = await client.put(f"/{rid}/release")
    for name, resp in answers.items():
        assert resp.status_code in (200, 201), (name, resp.text)
        bodies = resp.json() if isinstance(resp.json(), list) else [resp.json()]
        assert bodies, name
        for body in bodies:
            assert body["id"] == rid, name
            assert "activity" in body and body["activity"] is None, name


# --- the report section (OPS-REPORT-18 to OPS-REPORT-21) -----------------------------


async def test_a_users_figure_is_the_sum_of_a_over_the_sum_of_r():
    """1 of 10 and 1 of 2 are 2 of 12 for the user (1/6 = 0.1667); an average of the
    two ratios would be 0.3."""
    await _set_since()
    a, b = uuid.uuid4(), uuid.uuid4()
    await _seed(devices=[a], owner_name="alice", hours=10, ledger={a: [4]})
    await _seed(devices=[b], owner_name="alice", start=T + 20 * HOUR, hours=2, ledger={b: [0]})
    section = (await _report(T - HOUR, T + 2 * 24 * HOUR)).activity
    assert _figures(section.by_user) == {"alice": (2, 12, 0, 0)}
    assert {r.id: (r.active_device_hours, r.reserved_device_hours) for r in section.by_device} == {
        a: (1, 10),
        b: (1, 2),
    }
    row = section.by_user[0]
    assert round(row.active_device_hours / row.reserved_device_hours, 4) == 0.1667


@pytest.mark.parametrize(
    ("report_start", "report_end", "expected"),
    [
        (T - HOUR + timedelta(microseconds=1), T + 2 * HOUR, (2, 2)),
        (T - HOUR, T + 2 * HOUR, (3, 3)),
        (T - HOUR + timedelta(microseconds=1), T + 2 * HOUR + timedelta(microseconds=1), (3, 3)),
    ],
    ids=["one-microsecond-before-start-out-and-at-end-out", "at-start-in", "before-end-in"],
)
async def test_bucket_membership_at_the_report_windows_edges(report_start, report_end, expected):
    """An hour counts when it starts in [start, end): the bucket starting one
    microsecond before the start is out, one starting at the start is in, one starting
    at the end is out; the same buckets bound A and R."""
    await _set_since()
    device = uuid.uuid4()
    await _seed(devices=[device], start=T - 2 * HOUR, hours=6, ledger={device: [0, 1, 2, 3, 4, 5]})
    section = (await _report(report_start, report_end)).activity
    (row,) = section.by_device
    assert (row.active_device_hours, row.reserved_device_hours) == expected


async def test_a_reservation_starting_after_the_end_inside_its_hour_counts_that_hour():
    """The report ends at 10:30; a reservation from 10:40 has the 10:00 bucket, which
    starts in the window, so its activity section counts it, while the hour sections
    count it nothing (it has no hours in the window)."""
    await _set_since()
    device = uuid.uuid4()
    await _seed(
        devices=[device],
        owner_name="late",
        start=T + timedelta(minutes=40),
        hours=3,
        ledger={device: [0, 1]},
    )
    report = await _report(T - HOUR, T + timedelta(minutes=30))
    assert _figures(report.activity.by_user) == {"late": (1, 1, 0, 0)}
    assert report.by_user == []


async def test_the_declared_and_cancelled_columns_count_only_their_own_reservations():
    await _set_since()
    a, b, c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _seed(devices=[a], owner_name="dana", hours=3, declared=True, ledger={a: [0]})
    await _seed(
        devices=[b],
        owner_name="dana",
        status=ReservationStatus.CANCELLED,
        hours=5,
        ended_at=T + timedelta(minutes=90),
    )
    await _seed(devices=[c], owner_name="dana", status=ReservationStatus.ACTIVE, hours=4)
    section = (await _report(T - HOUR, T + 24 * HOUR)).activity
    # R: 3 declared + 2 cancelled (10:00 and 11:00 meet [10:00, 11:30)) + 4.
    assert _figures(section.by_user) == {"dana": (1, 9, 3, 2)}
    devices = {
        r.id: (r.declared_long_running_device_hours, r.cancelled_device_hours)
        for r in section.by_device
    }
    assert devices == {a: (3, 0), b: (0, 2), c: (0, 0)}


@pytest.mark.parametrize(
    ("statuses", "expected"),
    [
        (None, {"active", "completed", "cancelled"}),
        ([ReservationStatus.COMPLETED], {"completed"}),
        ([ReservationStatus.CANCELLED, ReservationStatus.PENDING], {"cancelled"}),
        ([ReservationStatus.PENDING, ReservationStatus.FAILED], set()),
    ],
)
async def test_the_section_counts_the_given_statuses_that_count_activity(statuses, expected):
    await _set_since()
    for status in ReservationStatus:
        device = uuid.uuid4()
        await _seed(
            devices=[device],
            user=uuid.uuid4(),
            owner_name=status.value.lower(),
            status=status,
            ledger={device: [0]},
        )
    section = (await _report(T - HOUR, T + 24 * HOUR, statuses)).activity
    assert {r.name for r in section.by_user} == expected


async def test_rows_come_out_in_name_order_whatever_the_figures():
    """Seeded so the figures fall in the reverse of the name order: the rows still
    come out by name in code point order (uppercase before lowercase), then by id."""
    await _set_since()
    names = ["zed", "amy", "Bob"]
    devices = {}
    users = {}
    for i, name in enumerate(names):
        device = uuid.uuid4()
        devices[name] = device
        users[name] = uuid.uuid4()
        await _seed(
            devices=[device],
            user=users[name],
            owner_name=name,
            hours=3 - i,
            ledger={device: list(range(3 - i))},
        )
    twin_ids = [uuid.uuid4(), uuid.uuid4()]
    for user in twin_ids:
        await _seed(devices=[uuid.uuid4()], user=user, owner_name="amy", hours=1)
    device_names = {devices["zed"]: "a-switch", devices["amy"]: "B-router", devices["Bob"]: "c"}
    section = (await _report(T - HOUR, T + 24 * HOUR, device_names=device_names)).activity
    assert [r.name for r in section.by_user] == ["Bob", "amy", "amy", "amy", "zed"]
    amy_ids = sorted([users["amy"], *twin_ids], key=str)
    assert [r.id for r in section.by_user if r.name == "amy"] == amy_ids
    named = [r.name for r in section.by_device if r.name]
    assert named == ["B-router", "a-switch", "c"]


async def test_the_report_figures_equal_a_brute_force_count_of_the_definition():
    """Random reservations, ledgers, and report windows: every user and device row
    equals the sums computed straight from RES-ACTIVITY-7 and OPS-REPORT-19, an hour
    at a time."""
    rng = random.Random(19461)
    since = T - 3 * HOUR
    await _set_since(since)
    users = [uuid.uuid4() for _ in range(4)]
    pool = [uuid.uuid4() for _ in range(6)]
    seeded = []
    for i in range(40):
        devices = rng.sample(pool, rng.randint(0, 3))
        start = T + timedelta(minutes=rng.randint(-480, 480))
        hours = rng.randint(1, 8)
        status = rng.choice(list(ReservationStatus))
        ended_at = None
        if (
            status in {ReservationStatus.COMPLETED, ReservationStatus.CANCELLED}
            and rng.random() < 0.5
        ):
            ended_at = start + timedelta(minutes=rng.randint(0, hours * 60))
        span = hours + 1
        ledger = {d: rng.sample(range(span), rng.randint(0, span)) for d in devices}
        user = rng.choice(users)
        rid = await _seed(
            devices=devices,
            user=user,
            owner_name=str(user),
            status=status,
            start=start,
            hours=hours,
            ended_at=ended_at,
            declared=rng.random() < 0.3,
            ledger=ledger,
        )
        seeded.append((rid, user, devices, start, start + hours * HOUR, status, ended_at))

    async with TestSessionLocal() as s:
        rows = (await s.execute(DeviceActivityHour.__table__.select())).all()
        declared = {
            r.id: r.long_running_declared_at is not None
            for r in (await s.execute(Reservation.__table__.select())).all()
        }
    ledger_rows = {(r.reservation_id, r.device_id, r.hour_start.replace(tzinfo=UTC)) for r in rows}

    for _ in range(6):
        report_start = T + timedelta(minutes=rng.randint(-600, 300))
        report_end = report_start + timedelta(minutes=rng.randint(1, 900))
        section = (await _report(report_start, report_end)).activity
        users_expected: dict[uuid.UUID, list[int]] = {}
        devices_expected: dict[uuid.UUID, list[int]] = {}
        for rid, user, devices, start, end, status, ended_at in seeded:
            if status not in ACTIVITY_STATUSES:
                continue
            real_end = min(end, ended_at) if ended_at is not None else end
            w_start, w_end = max(start, since), min(real_end, LATER)
            hour = w_start.replace(minute=0, second=0, microsecond=0)
            counted = []
            while hour < w_end:
                if report_start <= hour < report_end:
                    counted.append(hour)
                hour += HOUR
            if not counted or not devices:
                continue
            for device in devices:
                active = sum((rid, device, h) in ledger_rows for h in counted)
                reserved = len(counted)
                for sums, key in ((users_expected, user), (devices_expected, device)):
                    total = sums.setdefault(key, [0, 0, 0, 0])
                    total[0] += active
                    total[1] += reserved
                    total[2] += reserved if declared[rid] else 0
                    total[3] += reserved if status == ReservationStatus.CANCELLED else 0
        got_users = {r.id: list(_figures([r]).values())[0] for r in section.by_user}
        got_devices = {
            r.id: (
                r.active_device_hours,
                r.reserved_device_hours,
                r.declared_long_running_device_hours,
                r.cancelled_device_hours,
            )
            for r in section.by_device
        }
        assert got_users == {k: tuple(v) for k, v in users_expected.items()}
        assert got_devices == {k: tuple(v) for k, v in devices_expected.items()}


async def test_the_report_reads_the_ledger_in_one_statement():
    await _set_since()
    for _ in range(5):
        device = uuid.uuid4()
        await _seed(devices=[device], ledger={device: [0, 1]})
    with _Statements() as statements:
        section = (await _report(T - HOUR, T + 24 * HOUR)).activity
    assert len(statements.naming("device_activity_hours")) == 1
    assert sum(r.active_device_hours for r in section.by_user) == 10


async def test_without_a_ledger_start_the_section_is_empty_and_says_so():
    device = uuid.uuid4()
    await _set_since(None)
    await _seed(devices=[device], ledger={device: [0]})
    section = (await _report(T - HOUR, T + 24 * HOUR)).activity
    assert (section.since, section.scope) == (None, SCOPE)
    assert (section.by_user, section.by_group, section.by_device) == ([], [], [])


def test_no_row_field_names_a_ranking_or_a_judgement():
    """OPS-REPORT-21: the section's rows carry an id, a name, and four sums; no rank,
    no ratio, no idle or least-active field anywhere in the section's schema."""
    assert set(ActivityReportRow.model_fields) == ROW_KEYS
    assert set(ActivityReportSection.model_fields) == {
        "since",
        "scope",
        "by_user",
        "by_group",
        "by_device",
    }
    words = " ".join([*ActivityReportRow.model_fields, *ActivityReportSection.model_fields])
    for word in ("rank", "idle", "inactive", "unused", "wasted", "ratio", "pct", "least", "most"):
        assert word not in words


# --- the group roll-up (OPS-REPORT-20) ------------------------------------------------


def _row(uid, name, a, r, d=0, c=0) -> ActivityReportRow:
    return ActivityReportRow(
        id=uid,
        name=name,
        active_device_hours=a,
        reserved_device_hours=r,
        declared_long_running_device_hours=d,
        cancelled_device_hours=c,
    )


def test_a_user_in_two_groups_counts_in_both_and_a_user_in_none_is_ungrouped():
    u1, u2, u3 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    g1, g2 = uuid.uuid4(), uuid.uuid4()
    rows = rollup_activity_by_group(
        [_row(u1, "a", 1, 10, 2, 3), _row(u2, "b", 4, 5), _row(u3, "c", 0, 7, 0, 7)],
        {u1: [(g1, "lab-west"), (g2, "QA")], u2: [(g1, "lab-west")], u3: []},
    )
    assert [(r.id, r.name) for r in rows] == [(g2, "QA"), (None, "Ungrouped"), (g1, "lab-west")]
    assert _figures(rows) == {
        "QA": (1, 10, 2, 3),
        "Ungrouped": (0, 7, 0, 7),
        "lab-west": (5, 15, 2, 3),
    }


def test_when_auth_cannot_answer_every_user_is_ungrouped():
    u1, u2 = uuid.uuid4(), uuid.uuid4()
    rows = rollup_activity_by_group([_row(u1, "a", 1, 2), _row(u2, "b", 3, 4)], {})
    assert _figures(rows) == {"Ungrouped": (4, 6, 0, 0)}


# --- the CSV section (OPS-REPORT-22) --------------------------------------------------


def test_the_csv_section_lists_users_then_groups_then_devices_with_neutralized_names():
    uid, device = uuid.uuid4(), uuid.uuid4()
    report = UtilizationReport(
        window_start=T,
        window_end=T + HOUR,
        total_hours=0,
        total_reservations=0,
        by_user=[],
        by_device=[],
        activity=ActivityReportSection(
            since=SINCE,
            scope=SCOPE,
            by_user=[_row(uid, "+alice", 1, 3, 1, 0)],
            by_group=[_row(None, "Ungrouped", 1, 3, 1, 0)],
            by_device=[_row(device, "=HYPERLINK(1)", 1, 3, 1, 0)],
        ),
    )
    rows = list(csv.reader(io.StringIO(report_to_csv(report, "activity"))))
    assert rows[0] == CSV_HEADER
    assert rows[1:] == [
        ["user", str(uid), csv_safe_cell("+alice"), "1.0000", "3.0000", "1.0000", "0.0000"],
        ["group", "", "Ungrouped", "1.0000", "3.0000", "1.0000", "0.0000"],
        [
            "device",
            str(device),
            csv_safe_cell("=HYPERLINK(1)"),
            "1.0000",
            "3.0000",
            "1.0000",
            "0.0000",
        ],
    ]
    assert rows[3][2] != "=HYPERLINK(1)" and rows[1][2] != "+alice"


def test_a_report_without_the_section_writes_the_header_alone():
    report = UtilizationReport(
        window_start=T,
        window_end=T + HOUR,
        total_hours=0,
        total_reservations=0,
        by_user=[],
        by_device=[],
    )
    assert list(csv.reader(io.StringIO(report_to_csv(report, "activity")))) == [CSV_HEADER]


# --- the routes (functional) ----------------------------------------------------------


@pytest.fixture
def network(monkeypatch):
    """Inventory names one device, auth puts the owner in one group, execution counts
    zero runs; every other call fails the test."""
    monkeypatch.setattr(settings, "internal_api_token", "activity-internal-token")
    with respx.mock(assert_all_called=False) as router:
        router.inventory = []
        router.groups = {}
        router.inventory_route = router.get(
            url__startswith=f"{settings.inventory_service_url}/devices"
        )
        router.inventory_route.mock(
            side_effect=lambda request: httpx.Response(
                200, json={"items": router.inventory, "total": len(router.inventory)}
            )
        )
        router.auth_route = router.post(f"{settings.auth_service_url}/groups/users/groups")
        router.auth_route.mock(side_effect=lambda request: httpx.Response(200, json=router.groups))
        router.get(url__startswith=f"{settings.execution_service_url}/runs").mock(
            return_value=httpx.Response(200, json={"total": 0})
        )
        yield router


def _report_params(**extra) -> dict:
    return {"start": (T - HOUR).isoformat(), "end": (T + 24 * HOUR).isoformat(), **extra}


async def _seed_report_rows(network):
    await _set_since()
    a, b = uuid.uuid4(), uuid.uuid4()
    group = uuid.uuid4()
    network.inventory = [{"id": str(a), "name": "=edge-1", "status": "AVAILABLE"}]
    network.groups = {str(OWNER): [{"id": str(group), "name": "lab-west"}]}
    await _seed(
        devices=[a, b], owner_name="owner", status=ReservationStatus.ACTIVE, ledger={a: [0]}
    )
    await _seed(devices=[b], user=OTHER, owner_name="other", start=T + 4 * HOUR, hours=2)
    return a, b, group


async def test_the_json_report_answers_the_section_with_names_and_groups(make_client, network):
    a, b, group = await _seed_report_rows(network)
    async with make_client(_payload(OWNER, "admin")) as client:
        resp = await client.get(
            "/reports/utilization",
            params=_report_params(),
            headers={"Authorization": CALLER_BEARER},
        )
    assert resp.status_code == 200, resp.text
    section = resp.json()["activity"]
    assert datetime.fromisoformat(section["since"]) == SINCE
    assert section["scope"] == SCOPE
    assert [set(r) for r in section["by_user"]] == [ROW_KEYS, ROW_KEYS]
    users = {
        r["name"]: (r["active_device_hours"], r["reserved_device_hours"])
        for r in section["by_user"]
    }
    # The default statuses count the ACTIVE row, which the hours sections do not.
    assert users == {"other": (0, 2), "owner": (1, 6)}
    assert [b_["owner_name"] for b_ in resp.json()["by_user"]] == ["other"]
    groups = [(r["id"], r["name"], r["reserved_device_hours"]) for r in section["by_group"]]
    assert groups == [(None, "Ungrouped", 2), (str(group), "lab-west", 6)]
    devices = [(r["id"], r["name"], r["reserved_device_hours"]) for r in section["by_device"]]
    assert devices == [(str(b), "", 5), (str(a), "=edge-1", 3)]


async def test_the_csv_route_serves_the_activity_section(make_client, network):
    a, b, group = await _seed_report_rows(network)
    async with make_client(_payload(OWNER, "admin")) as client:
        resp = await client.get(
            "/reports/utilization.csv",
            params=_report_params(section="activity"),
            headers={"Authorization": CALLER_BEARER},
        )
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("text/csv")
    assert 'filename="utilization-activity-' in resp.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(resp.text)))
    assert rows[0] == CSV_HEADER
    assert [(r[0], r[1], r[2], r[4]) for r in rows[1:]] == [
        ("user", str(OTHER), "other", "2.0000"),
        ("user", str(OWNER), "owner", "6.0000"),
        ("group", "", "Ungrouped", "2.0000"),
        ("group", str(group), "lab-west", "6.0000"),
        ("device", str(b), "", "5.0000"),
        ("device", str(a), csv_safe_cell("=edge-1"), "3.0000"),
    ]


async def test_the_activity_csv_still_answers_when_inventory_and_auth_cannot(make_client, network):
    a, b, _group = await _seed_report_rows(network)
    network.inventory_route.mock(return_value=httpx.Response(503))
    network.auth_route.mock(return_value=httpx.Response(503))
    async with make_client(_payload(OWNER, "admin")) as client:
        resp = await client.get(
            "/reports/utilization.csv",
            params=_report_params(section="activity"),
            headers={"Authorization": CALLER_BEARER},
        )
    assert resp.status_code == 200, resp.text
    rows = list(csv.reader(io.StringIO(resp.text)))
    assert [(r[0], r[2]) for r in rows[1:] if r[0] != "user"] == [
        ("group", "Ungrouped"),
        ("device", ""),
        ("device", ""),
    ]


@pytest.mark.parametrize("path", ["/reports/utilization", "/reports/utilization.csv"])
async def test_both_report_routes_pass_the_status_filter_to_the_section(make_client, network, path):
    """`status=COMPLETED` on either route (OPS-REPORT-18): the section counts only the
    COMPLETED reservation of `other`, not the ACTIVE one of `owner` the default
    statuses would count."""
    await _seed_report_rows(network)
    async with make_client(_payload(OWNER, "admin")) as client:
        resp = await client.get(
            path,
            params=_report_params(section="activity", status="COMPLETED"),
            headers={"Authorization": CALLER_BEARER},
        )
    assert resp.status_code == 200, resp.text
    if path.endswith(".csv"):
        rows = list(csv.reader(io.StringIO(resp.text)))[1:]
        users = [(r[2], r[4]) for r in rows if r[0] == "user"]
    else:
        users = [
            (r["name"], r["reserved_device_hours"]) for r in resp.json()["activity"]["by_user"]
        ]
    assert users == ([("other", "2.0000")] if path.endswith(".csv") else [("other", 2)])


@pytest.mark.parametrize("path", ["/reports/utilization", "/reports/utilization.csv"])
async def test_a_non_admin_still_gets_403_on_both_report_routes(make_client, path):
    async with make_client(_payload(OWNER)) as client:
        resp = await client.get(path, params=_report_params(section="activity"))
    assert resp.status_code == 403
