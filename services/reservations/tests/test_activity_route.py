"""`GET /{id}/activity` through the real route (issue #1944, RES-ACTIVITY-8).

The owner and any admin read it; anyone else gets exactly the answer an unknown id
gets. The figures come from a seeded ledger; `measured` is false, with both figures 0,
for a status that never held its devices and for a reservation that ended before the
ledger began; `scope` is the fixed text, byte for byte; no field names a user.
"""

from __future__ import annotations

import math
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from app.models.activity_ledger import ActivityLedgerStart, DeviceActivityHour
from app.models.reservation import Reservation, ReservationStatus, TopologyType
from sqlalchemy import update

from tests._harness import TestSessionLocal

UTC = timezone.utc
OWNER = uuid.uuid4()
OTHER = uuid.uuid4()
SINCE = datetime(2026, 1, 1, tzinfo=UTC)
START = datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
SCOPE = "activity through HERD; sessions opened directly on a device are not seen"
NOT_FOUND = {"detail": "Reservation not found"}
ANSWER_KEYS = {
    "reservation_id",
    "since",
    "measured",
    "window_start",
    "window_end",
    "reserved_device_hours",
    "active_device_hours",
    "devices",
    "long_running_declared_at",
    "long_running_note",
    "scope",
}
DEVICE_KEYS = {"device_id", "reserved_hours", "active_hours", "last_activity_at"}


def _payload(sub: uuid.UUID, role: str = "user") -> dict:
    return {"sub": str(sub), "username": f"u-{role}", "role": role}


async def _seed(
    *,
    devices: list[uuid.UUID],
    status=ReservationStatus.COMPLETED,
    start=START,
    end=START + timedelta(hours=3),
    ended_at=None,
    declared_at=None,
    note=None,
    hours: dict[uuid.UUID, list[int]] | None = None,
) -> uuid.UUID:
    rid = uuid.uuid4()
    async with TestSessionLocal() as s:
        await s.execute(update(ActivityLedgerStart).values(started_at=SINCE))
        s.add(
            Reservation(
                id=rid,
                user_id=OWNER,
                owner_name="owner",
                device_ids=devices,
                topology_type=TopologyType.PHYSICAL,
                purpose="activity",
                start_time=start,
                end_time=end,
                status=status,
                ended_at=ended_at,
                long_running_declared_at=declared_at,
                long_running_note=note,
            )
        )
        await s.flush()
        for device, offsets in (hours or {}).items():
            for offset in offsets:
                hour = start + timedelta(hours=offset)
                s.add(
                    DeviceActivityHour(
                        reservation_id=rid,
                        device_id=device,
                        hour_start=hour,
                        first_at=hour + timedelta(minutes=1),
                        last_at=hour + timedelta(minutes=50),
                    )
                )
        await s.commit()
    return rid


async def _get(make_client, rid, payload):
    async with make_client(payload) as client:
        return await client.get(f"/{rid}/activity")


async def test_the_owner_reads_the_figures_of_a_seeded_ledger(make_client):
    a, b = sorted([uuid.uuid4(), uuid.uuid4()], key=str)
    rid = await _seed(devices=[b, a], hours={a: [0, 2], b: [1]})
    # Another reservation's rows on the same device: never counted here.
    await _seed(devices=[a], hours={a: [0, 1, 2]})
    resp = await _get(make_client, rid, _payload(OWNER))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == ANSWER_KEYS
    assert body["reservation_id"] == str(rid)
    assert body["measured"] is True
    assert (body["reserved_device_hours"], body["active_device_hours"]) == (6, 3)
    assert datetime.fromisoformat(body["since"]) == SINCE
    assert datetime.fromisoformat(body["window_start"]) == START
    assert datetime.fromisoformat(body["window_end"]) == START + timedelta(hours=3)
    assert [set(d) for d in body["devices"]] == [DEVICE_KEYS, DEVICE_KEYS]
    # In the order of the device ids, never by activity.
    assert [(d["device_id"], d["reserved_hours"], d["active_hours"]) for d in body["devices"]] == [
        (str(a), 3, 2),
        (str(b), 3, 1),
    ]
    last = {d["device_id"]: datetime.fromisoformat(d["last_activity_at"]) for d in body["devices"]}
    assert last == {
        str(a): START + timedelta(hours=2, minutes=50),
        str(b): START + timedelta(hours=1, minutes=50),
    }
    assert body["scope"] == SCOPE
    assert str(OWNER) not in resp.text


@pytest.mark.parametrize("role", ["admin", "superadmin"])
async def test_an_admin_reads_any_reservation(make_client, role):
    device = uuid.uuid4()
    rid = await _seed(devices=[device], hours={device: [0]})
    resp = await _get(make_client, rid, _payload(OTHER, role))
    assert resp.status_code == 200, resp.text
    assert resp.json()["active_device_hours"] == 1


async def test_anyone_else_gets_the_answer_an_unknown_id_gets(make_client):
    rid = await _seed(devices=[uuid.uuid4()])
    other = await _get(make_client, rid, _payload(OTHER))
    unknown = await _get(make_client, uuid.uuid4(), _payload(OTHER))
    assert (
        (other.status_code, other.json())
        == (unknown.status_code, unknown.json())
        == (
            404,
            NOT_FOUND,
        )
    )


@pytest.mark.parametrize(
    "status",
    [ReservationStatus.PENDING, ReservationStatus.PENDING_PROVISION, ReservationStatus.FAILED],
)
async def test_a_status_that_never_held_its_devices_is_not_measured(make_client, status):
    device = uuid.uuid4()
    rid = await _seed(devices=[device], status=status, hours={device: [0, 1]})
    body = (await _get(make_client, rid, _payload(OWNER))).json()
    assert body["measured"] is False
    assert (body["reserved_device_hours"], body["active_device_hours"]) == (0, 0)
    assert (body["window_start"], body["window_end"]) == (None, None)
    assert body["devices"] == [
        {"device_id": str(device), "reserved_hours": 0, "active_hours": 0, "last_activity_at": None}
    ]


async def test_a_reservation_that_ended_before_the_ledger_began_is_not_measured(make_client):
    device = uuid.uuid4()
    start = SINCE - timedelta(days=2)
    rid = await _seed(
        devices=[device], start=start, end=SINCE - timedelta(days=1), hours={device: [0]}
    )
    body = (await _get(make_client, rid, _payload(OWNER))).json()
    assert (body["measured"], body["reserved_device_hours"], body["active_device_hours"]) == (
        False,
        0,
        0,
    )
    assert datetime.fromisoformat(body["since"]) == SINCE


async def test_an_early_release_ends_the_window_at_the_release(make_client):
    device = uuid.uuid4()
    released = START + timedelta(hours=1, minutes=10)
    rid = await _seed(
        devices=[device],
        end=START + timedelta(hours=5),
        ended_at=released,
        hours={device: [0, 1, 3]},
    )
    body = (await _get(make_client, rid, _payload(OWNER))).json()
    assert datetime.fromisoformat(body["window_end"]) == released
    # Hours 10:00 and 11:00 meet [10:00, 11:10); the 13:00 row is outside.
    assert (body["reserved_device_hours"], body["active_device_hours"]) == (2, 2)


async def test_an_active_reservation_is_measured_up_to_the_requests_clock(make_client):
    """The route measures `W` up to the clock it reads for the request, never up to
    the booked end: an ACTIVE reservation booked for days more ends its window between
    two clock reads taken around the request, and R counts only the hours up to then.
    A ledger row in a later hour of the booking is not counted."""
    a, b = uuid.uuid4(), uuid.uuid4()
    before = datetime.now(UTC)
    # Three whole hours before the hour the request starts in.
    start = before.replace(minute=0, second=0, microsecond=0) - timedelta(hours=3)
    rid = await _seed(
        devices=[a, b],
        status=ReservationStatus.ACTIVE,
        start=start,
        end=start + timedelta(days=4),
        hours={a: [0, 3, 30], b: [1]},
    )
    resp = await _get(make_client, rid, _payload(OWNER))
    after = datetime.now(UTC)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    window_end = datetime.fromisoformat(body["window_end"])
    assert before <= window_end <= after
    assert datetime.fromisoformat(body["window_start"]) == start

    def hours_up_to(at: datetime) -> int:
        return math.ceil((at - start) / timedelta(hours=1))

    # Four hours (eight device-hours) when the request stays inside the hour it
    # started in, five when the clock crosses into the next hour between the reads.
    assert body["reserved_device_hours"] == 2 * hours_up_to(window_end)
    assert body["reserved_device_hours"] in {2 * hours_up_to(before), 2 * hours_up_to(after)}
    # Hours 0 and 3 of `a` and hour 1 of `b`; hour 30 lies past the request.
    assert body["active_device_hours"] == 3


async def test_the_answer_carries_the_long_running_declaration(make_client):
    declared = datetime(2026, 6, 1, 9, 0, tzinfo=UTC)
    rid = await _seed(devices=[uuid.uuid4()], declared_at=declared, note="soak until Friday")
    body = (await _get(make_client, rid, _payload(OWNER))).json()
    assert datetime.fromisoformat(body["long_running_declared_at"]) == declared
    assert body["long_running_note"] == "soak until Friday"
    plain = await _seed(devices=[uuid.uuid4()])
    body = (await _get(make_client, plain, _payload(OWNER))).json()
    assert (body["long_running_declared_at"], body["long_running_note"]) == (None, None)


async def test_only_the_activity_route_answers_the_per_device_figures():
    """RES-ACTIVITY-8, RES-ACTIVITY-10: one operation answers `ReservationActivity`;
    the reservation answer every list and the calendar use carries no figure at its
    top level, only the optional `activity` summary, which only `GET /` fills
    (`test_activity_surfaces.py` pins that every other route leaves it null)."""
    import json

    from app.main import app

    schema = app.openapi()
    answering = sorted(
        (method.upper(), path)
        for path, operations in schema["paths"].items()
        for method, operation in operations.items()
        if 'ReservationActivity"' in json.dumps(operation.get("responses", {}))
    )
    assert answering == [("GET", "/{reservation_id}/activity")]
    fields = set(schema["components"]["schemas"]["ReservationResponse"]["properties"])
    assert not fields & {"reserved_device_hours", "active_device_hours", "devices", "since"}
    summary = set(schema["components"]["schemas"]["ReservationActivitySummary"]["properties"])
    assert summary == {"since", "measured", "reserved_device_hours", "active_device_hours", "scope"}
