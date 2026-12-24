"""POST /availability and the 409 window-conflict body, through the real routes (#1939).

The availability answer and the booking conflict check run one predicate through one
helper, so they can never disagree. The tables below prove it from the outside: for
every window shape against another booking (touching at either end of the half-open
windows, containing, contained, equal, overlapping either end by one microsecond),
every reservation status, exclusive and non-exclusive devices, and bookings that carry
dynamic requests, the endpoint's verdict for a device is `free` exactly when a create
of that window is not refused for a time conflict (every stub device is AVAILABLE and
every window in the future, so no other check refuses here), and the 409's
`conflicts` list is the endpoint's own answer for the busy devices without the holder
fields. The same is shown for the two
PATCH paths, which judge with the edited reservation excluded: an added device and an
end-time extension. The 409's `free_at` is the last run's end when a gap splits the
window, the flag that says `free_at` is only a lower bound reaches both bodies, and a
window longer than the duration cap is refused with create's sentence.

The routes run on the private in-memory SQLite harness; inventory's device read and
the visibility lookup are the only stubs, and each stub answers what inventory would.
"""

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from app.config import settings
from app.models.reservation import (
    Reservation,
    ReservationDynamicRequest,
    ReservationStatus,
    TopologyType,
)
from app.services.reservation_service import DevicesNotAnswered, ReservationStatusChanged
from sqlalchemy import select

from tests._harness import TestSessionLocal

SVC = "app.services.reservation_service"
ROUTER = "app.routers.reservations"

OWNER = str(uuid.uuid4())
OTHER = str(uuid.uuid4())
ADMIN = str(uuid.uuid4())
DEVICE = str(uuid.uuid4())
SHARED = str(uuid.uuid4())
SECOND = str(uuid.uuid4())

USER_PAYLOAD = {"sub": OWNER, "username": "owner", "role": "user"}
ADMIN_PAYLOAD = {"sub": ADMIN, "username": "admin", "role": "admin"}

FORBIDDEN = {"detail": "You do not have access to one or more requested devices"}
VISIBILITY_UNAVAILABLE = {
    "detail": "Could not verify device visibility; availability was not checked. Retry the request."
}
NOT_FOUND = {"detail": "Reservation not found"}

HOLDING = [
    ReservationStatus.PENDING,
    ReservationStatus.PENDING_PROVISION,
    ReservationStatus.ACTIVE,
]
NOT_HOLDING = [ReservationStatus.COMPLETED, ReservationStatus.CANCELLED, ReservationStatus.FAILED]
ALL_STATUSES = HOLDING + NOT_HOLDING
assert set(ALL_STATUSES) == set(ReservationStatus)

US = timedelta(microseconds=1)
H = timedelta(hours=1)


@pytest.fixture(autouse=True)
def _clock():
    """Read the clock when each test starts, never at import (#1561). T is a whole
    hour a day ahead, so every window below is a future (PENDING) booking."""
    global T
    T = (datetime.now(timezone.utc) + timedelta(days=1)).replace(minute=0, second=0, microsecond=0)


def _iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def _device(device_id: str, *, exclusive: bool = True) -> dict:
    return {
        "id": device_id,
        "name": f"dev-{device_id[:8]}",
        "topology_type": "PHYSICAL",
        "status": "AVAILABLE",
        "exclusive": exclusive,
    }


def _inventory(*, shared: frozenset = frozenset({SHARED})):
    """Inventory's batch read: every asked device exists; those in `shared` are
    non-exclusive."""

    async def fetch(ids, token):
        return [_device(str(d), exclusive=str(d) not in shared) for d in ids]

    return fetch


async def _insert(
    status,
    device_ids,
    start,
    end,
    *,
    user_id=OTHER,
    dynamic_templates=(),
) -> uuid.UUID:
    rid = uuid.uuid4()
    async with TestSessionLocal() as s:
        row = Reservation(
            id=rid,
            user_id=uuid.UUID(user_id),
            owner_name="someone",
            device_ids=[str(d) for d in device_ids],
            topology_type=TopologyType.PHYSICAL if device_ids else TopologyType.CLOUD,
            purpose="private purpose text",
            start_time=start,
            end_time=end,
            status=status,
        )
        row.dynamic_requests = [
            ReservationDynamicRequest(template_id=uuid.UUID(t)) for t in dynamic_templates
        ]
        s.add(row)
        await s.commit()
    return rid


@pytest.fixture
def as_user(make_client):
    return lambda: make_client(USER_PAYLOAD)


@pytest.fixture
def as_admin(make_client):
    return lambda: make_client(ADMIN_PAYLOAD)


@pytest.fixture
def visible():
    """The non-admin's visibility lookup answers with every test device."""
    with patch(
        f"{ROUTER}._fetch_visible_device_ids_strict",
        new=AsyncMock(return_value={DEVICE, SHARED, SECOND}),
    ) as mock:
        yield mock


@pytest.fixture
def inventory():
    with patch(f"{SVC}._fetch_devices", new=_inventory()) as fetch:
        yield fetch


async def _availability(client_factory, device_ids, start, end, **extra):
    async with client_factory() as client:
        return await client.post(
            "/availability",
            json={
                "device_ids": list(device_ids),
                "start_time": _iso(start),
                "end_time": _iso(end),
                **extra,
            },
        )


def _entry(body: dict, device_id: str) -> dict:
    [entry] = [d for d in body["devices"] if d["device_id"] == device_id]
    return entry


# --- the shapes of the answer -------------------------------------------------------


async def test_a_non_admin_answer_carries_no_holder_field(as_user, visible, inventory):
    rid = await _insert(ReservationStatus.PENDING, [DEVICE], T + H, T + 3 * H)
    resp = await _availability(as_user, [DEVICE, SHARED], T, T + 2 * H)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "start_time": _iso(T),
        "end_time": _iso(T + 2 * H),
        "devices": [
            {
                "device_id": DEVICE,
                "exclusive": True,
                "free": False,
                "free_at": _iso(T + 3 * H),
                "free_at_is_lower_bound": False,
                "busy": [{"start_time": _iso(T + H), "end_time": _iso(T + 3 * H)}],
            },
            {
                "device_id": SHARED,
                "exclusive": False,
                "free": True,
                "free_at": None,
                "free_at_is_lower_bound": False,
                "busy": [],
            },
        ],
    }
    assert str(rid) not in resp.text
    assert OTHER not in resp.text
    assert "someone" not in resp.text
    assert "private purpose text" not in resp.text


async def test_an_admin_answer_names_the_holding_reservations(as_admin, inventory):
    first = await _insert(ReservationStatus.ACTIVE, [DEVICE], T + H, T + 2 * H)
    second = await _insert(ReservationStatus.PENDING, [DEVICE], T + 2 * H, T + 4 * H)
    resp = await _availability(as_admin, [DEVICE], T, T + 3 * H)
    assert resp.status_code == 200, resp.text
    assert _entry(resp.json(), DEVICE) == {
        "device_id": DEVICE,
        "exclusive": True,
        "free": False,
        "free_at": _iso(T + 4 * H),
        "free_at_is_lower_bound": False,
        "busy": [
            {
                "start_time": _iso(T + H),
                "end_time": _iso(T + 4 * H),
                "reservation_ids": [str(first), str(second)],
            }
        ],
    }


async def test_a_free_device_answers_no_holder_field_for_an_admin_either(as_admin, inventory):
    resp = await _availability(as_admin, [DEVICE], T, T + H)
    assert resp.status_code == 200, resp.text
    assert _entry(resp.json(), DEVICE) == {
        "device_id": DEVICE,
        "exclusive": True,
        "free": True,
        "free_at": None,
        "free_at_is_lower_bound": False,
        "busy": [],
    }


async def test_a_run_reaches_past_the_window_and_free_at_says_when_it_ends(
    as_user, visible, inventory
):
    """Back-to-back bookings join into one run, also where the later one starts after
    the window ends, so free_at is when the device is really free again."""
    await _insert(ReservationStatus.ACTIVE, [DEVICE], T - 2 * H, T + H)
    await _insert(ReservationStatus.PENDING, [DEVICE], T + H, T + 5 * H)
    await _insert(ReservationStatus.PENDING, [DEVICE], T + 5 * H, T + 6 * H)
    await _insert(ReservationStatus.PENDING, [DEVICE], T + 7 * H, T + 8 * H)
    resp = await _availability(as_user, [DEVICE], T, T + 30 * timedelta(minutes=1))
    assert _entry(resp.json(), DEVICE)["busy"] == [
        {"start_time": _iso(T - 2 * H), "end_time": _iso(T + 6 * H)}
    ]
    assert _entry(resp.json(), DEVICE)["free_at"] == _iso(T + 6 * H)


async def test_a_gap_inside_the_window_gives_two_runs_and_free_at_is_the_last_end(
    as_user, visible, inventory
):
    await _insert(ReservationStatus.PENDING, [DEVICE], T + H, T + 2 * H)
    await _insert(ReservationStatus.PENDING, [DEVICE], T + 4 * H, T + 5 * H)
    resp = await _availability(as_user, [DEVICE], T, T + 10 * H)
    entry = _entry(resp.json(), DEVICE)
    assert entry["busy"] == [
        {"start_time": _iso(T + H), "end_time": _iso(T + 2 * H)},
        {"start_time": _iso(T + 4 * H), "end_time": _iso(T + 5 * H)},
    ]
    assert (entry["free"], entry["free_at"]) == (False, _iso(T + 5 * H))


async def test_times_are_answered_as_utc_instants_whatever_offset_was_sent(
    as_user, visible, inventory
):
    await _insert(ReservationStatus.PENDING, [DEVICE], T + H, T + 2 * H)
    plus5 = timezone(timedelta(hours=5))
    async with as_user() as client:
        resp = await client.post(
            "/availability",
            json={
                "device_ids": [DEVICE],
                "start_time": T.astimezone(plus5).isoformat(),
                "end_time": (T + H + US).astimezone(plus5).isoformat(),
            },
        )
        naive = await client.post(
            "/availability",
            json={
                "device_ids": [DEVICE],
                "start_time": T.replace(tzinfo=None).isoformat(),
                "end_time": (T + H).replace(tzinfo=None).isoformat(),
            },
        )
    assert (resp.json()["start_time"], resp.json()["end_time"]) == (
        _iso(T),
        _iso(T + H + US),
    )
    assert _entry(resp.json(), DEVICE)["free"] is False
    assert _entry(naive.json(), DEVICE)["free"] is True


async def test_a_repeated_device_id_is_answered_once(as_user, visible, inventory):
    resp = await _availability(as_user, [DEVICE, DEVICE, SHARED, DEVICE], T, T + H)
    assert [d["device_id"] for d in resp.json()["devices"]] == [DEVICE, SHARED]


# --- exclusivity -------------------------------------------------------------------


async def test_every_device_is_judged_exclusive_when_inventory_cannot_say(as_user, visible):
    await _insert(ReservationStatus.PENDING, [SHARED], T, T + H)
    with patch(f"{SVC}._fetch_devices", new=AsyncMock(side_effect=RuntimeError("down"))):
        resp = await _availability(as_user, [SHARED], T, T + H)
    assert resp.status_code == 200, resp.text
    assert {k: _entry(resp.json(), SHARED)[k] for k in ("exclusive", "free")} == {
        "exclusive": True,
        "free": False,
    }


async def test_a_device_missing_from_inventorys_answer_is_judged_exclusive_alone(as_admin):
    """Inventory's batch leaves out an id it has no device for, and the read as the
    system finds none either: that id is judged exclusive and answered with no runs,
    and the shared device beside it by its own record (RES-PATCH-4's rule)."""
    unknown = str(uuid.uuid4())
    await _insert(ReservationStatus.PENDING, [SHARED], T, T + H)
    with patch(
        f"{SVC}._fetch_devices",
        new=AsyncMock(
            side_effect=DevicesNotAnswered([uuid.UUID(unknown)], [_device(SHARED, exclusive=False)])
        ),
    ):
        resp = await _availability(as_admin, [SHARED, unknown], T, T + H)
    assert resp.status_code == 200, resp.text
    assert [(d["device_id"], d["exclusive"], d["free"]) for d in resp.json()["devices"]] == [
        (SHARED, False, True),
        (unknown, True, True),
    ]


async def test_a_non_exclusive_device_is_free_whatever_holds_it(as_user, visible, inventory):
    await _insert(ReservationStatus.ACTIVE, [SHARED], T, T + H)
    resp = await _availability(as_user, [SHARED], T, T + H)
    assert {k: _entry(resp.json(), SHARED)[k] for k in ("exclusive", "free", "busy")} == {
        "exclusive": False,
        "free": True,
        "busy": [],
    }


async def test_inventory_is_asked_with_the_callers_token(as_user, visible):
    fetch = AsyncMock(return_value=[_device(DEVICE)])
    with patch(f"{SVC}._fetch_devices", new=fetch):
        await _availability(as_user, [DEVICE], T, T + H)
    fetch.assert_awaited_once()
    assert [str(d) for d in fetch.await_args.args[0]] == [DEVICE]
    assert fetch.await_args.args[1] == "fake-token"


# --- visibility and refusals -------------------------------------------------------


async def test_an_invisible_device_is_refused_like_a_device_that_does_not_exist(as_user, inventory):
    """Visibility fails closed through the strict lookup: a device the caller cannot
    see and an id no device has get the same 403, so the answer does not tell them
    apart."""
    hidden = str(uuid.uuid4())
    nonexistent = str(uuid.uuid4())
    await _insert(ReservationStatus.ACTIVE, [hidden], T, T + H)
    with patch(f"{ROUTER}._fetch_visible_device_ids_strict", new=AsyncMock(return_value={DEVICE})):
        refused = [
            await _availability(as_user, ids, T, T + H)
            for ids in ([hidden], [nonexistent], [DEVICE, hidden], [nonexistent, DEVICE])
        ]
        allowed = await _availability(as_user, [DEVICE], T, T + H)
    assert [(r.status_code, r.json()) for r in refused] == [(403, FORBIDDEN)] * 4
    assert allowed.status_code == 200


async def test_an_unanswerable_visibility_lookup_is_503_with_no_facts(as_user, inventory):
    from app.routers.reservations import VisibleDevicesUnavailable

    await _insert(ReservationStatus.ACTIVE, [DEVICE], T, T + H)
    with patch(
        f"{ROUTER}._fetch_visible_device_ids_strict",
        new=AsyncMock(side_effect=VisibleDevicesUnavailable("status 500")),
    ):
        resp = await _availability(as_user, [DEVICE], T, T + H)
    assert (resp.status_code, resp.json()) == (503, VISIBILITY_UNAVAILABLE)


async def test_the_lookup_is_made_for_the_caller_with_their_token(as_user, inventory):
    lookup = AsyncMock(return_value={DEVICE})
    with patch(f"{ROUTER}._fetch_visible_device_ids_strict", new=lookup):
        await _availability(as_user, [DEVICE], T, T + H)
    lookup.assert_awaited_once_with(uuid.UUID(OWNER), "fake-token")


@pytest.mark.parametrize("role", ["admin", "superadmin"])
async def test_an_admin_is_never_filtered_and_never_asks_for_visibility(
    make_client, inventory, role
):
    hidden = str(uuid.uuid4())
    await _insert(ReservationStatus.ACTIVE, [hidden], T, T + H)
    lookup = AsyncMock(side_effect=AssertionError("an admin asked for visibility"))
    with patch(f"{ROUTER}._fetch_visible_device_ids_strict", new=lookup):
        resp = await _availability(
            lambda: make_client({"sub": ADMIN, "username": "a", "role": role}), [hidden], T, T + H
        )
    assert resp.status_code == 200, resp.text
    assert _entry(resp.json(), hidden)["free"] is False
    lookup.assert_not_awaited()


@pytest.mark.parametrize(
    ("change", "loc"),
    [
        (lambda b: b.update(end_time=b["start_time"]), ["body", "end_time"]),
        (lambda b: b.update(end_time=_iso(T - US)), ["body", "end_time"]),
        (lambda b: b.update(device_ids=[]), ["body", "device_ids"]),
        (lambda b: b.update(device_ids=[str(uuid.uuid4()) for _ in range(201)]), None),
        (lambda b: b.update(device_ids=["not-a-uuid"]), ["body", "device_ids", 0]),
        (lambda b: b.pop("start_time"), ["body", "start_time"]),
        (lambda b: b.update(exclude_reservation_id="nope"), ["body", "exclude_reservation_id"]),
    ],
    ids=["end-equals-start", "end-before-start", "empty", "201-ids", "bad-id", "no-start", "bad-x"],
)
async def test_a_malformed_request_is_422_before_any_lookup(as_user, change, loc):
    body = {"device_ids": [DEVICE], "start_time": _iso(T), "end_time": _iso(T + H)}
    change(body)
    lookup = AsyncMock(side_effect=AssertionError("looked up"))
    with (
        patch(f"{ROUTER}._fetch_visible_device_ids_strict", new=lookup),
        patch(f"{SVC}._fetch_devices", new=lookup),
    ):
        async with as_user() as client:
            resp = await client.post("/availability", json=body)
    assert resp.status_code == 422, resp.text
    if loc is not None:
        assert [e["loc"] for e in resp.json()["detail"]] == [loc]
    else:
        [error] = resp.json()["detail"]
        assert (error["loc"], error["type"]) == (["body", "device_ids"], "too_long")
    if loc == ["body", "end_time"]:
        assert resp.json()["detail"][0]["msg"] == "Value error, end_time must be after start_time"
    lookup.assert_not_awaited()


async def test_a_window_longer_than_the_duration_cap_is_422_with_creates_sentence(as_user):
    """No booking can ask about a window longer than RESERVATION_MAX_DURATION_SECONDS,
    so the endpoint refuses it before any lookup, with the sentence create gives."""
    cap = settings.reservation_max_duration_seconds
    sentence = f"Value error, reservation duration exceeds the maximum of {cap}s"
    lookup = AsyncMock(side_effect=AssertionError("looked up"))
    with (
        patch(f"{ROUTER}._fetch_visible_device_ids_strict", new=lookup),
        patch(f"{SVC}._fetch_devices", new=lookup),
    ):
        resp = await _availability(as_user, [DEVICE], T, T + timedelta(seconds=cap) + US)
        async with as_user() as client:
            created = await _create(client, [DEVICE], T, T + timedelta(seconds=cap) + US)
    assert resp.status_code == 422, resp.text
    assert [(e["loc"], e["msg"]) for e in resp.json()["detail"]] == [(["body"], sentence)]
    assert [(e["loc"], e["msg"]) for e in created.json()["detail"]] == [(["body"], sentence)]
    lookup.assert_not_awaited()


async def test_a_window_of_exactly_the_cap_is_answered(as_user, visible, inventory):
    cap = timedelta(seconds=settings.reservation_max_duration_seconds)
    await _insert(ReservationStatus.PENDING, [DEVICE], T + cap - H, T + cap)
    resp = await _availability(as_user, [DEVICE], T, T + cap)
    assert resp.status_code == 200, resp.text
    assert _entry(resp.json(), DEVICE)["free_at"] == _iso(T + cap)


async def test_with_the_cap_disabled_any_window_is_answered_and_never_flagged(
    as_user, visible, inventory
):
    """A cap of 0 disables it: the window is not bounded, and the read follows a run as
    far as it goes, so free_at is exact."""
    year = timedelta(days=400)
    await _insert(ReservationStatus.PENDING, [DEVICE], T + H, T + year)
    await _insert(ReservationStatus.PENDING, [DEVICE], T + year, T + 2 * year)
    with patch.object(settings, "reservation_max_duration_seconds", 0):
        resp = await _availability(as_user, [DEVICE], T, T + year)
    assert resp.status_code == 200, resp.text
    entry = _entry(resp.json(), DEVICE)
    assert (entry["free_at"], entry["free_at_is_lower_bound"]) == (_iso(T + 2 * year), False)


async def test_a_run_that_reaches_the_reads_edge_is_flagged_in_the_answer_and_the_409(
    as_admin, as_user, visible, inventory
):
    """With a 2-hour cap the read for [T, T+1h) ends at T+3h: a chain that reaches it is
    answered with free_at at the edge and the flag, and the booking beyond the edge is
    not read (an admin sees which reservations were)."""
    first = await _insert(ReservationStatus.PENDING, [DEVICE], T, T + 2 * H)
    second = await _insert(ReservationStatus.PENDING, [DEVICE], T + 2 * H, T + 3 * H)
    await _insert(ReservationStatus.PENDING, [DEVICE], T + 3 * H, T + 4 * H)
    with patch.object(settings, "reservation_max_duration_seconds", 7200):
        resp = await _availability(as_admin, [DEVICE], T, T + H)
        mine = await _availability(as_user, [DEVICE], T, T + H)
        async with as_admin() as client:
            created = await _create(client, [DEVICE], T, T + H)
    assert _entry(resp.json(), DEVICE) == {
        "device_id": DEVICE,
        "exclusive": True,
        "free": False,
        "free_at": _iso(T + 3 * H),
        "free_at_is_lower_bound": True,
        "busy": [
            {
                "start_time": _iso(T),
                "end_time": _iso(T + 3 * H),
                "reservation_ids": [str(first), str(second)],
            }
        ],
    }
    assert {k: _entry(mine.json(), DEVICE)[k] for k in ("free_at", "free_at_is_lower_bound")} == {
        "free_at": _iso(T + 3 * H),
        "free_at_is_lower_bound": True,
    }
    assert created.status_code == 409, created.text
    assert created.json()["conflicts"] == [
        {
            "device_id": DEVICE,
            "free_at": _iso(T + 3 * H),
            "free_at_is_lower_bound": True,
            "busy": [{"start_time": _iso(T), "end_time": _iso(T + 3 * H)}],
        }
    ]


# With a 2-hour cap the read for [T, T+2h) spans [T-2h, T+4h). Each case books runs
# that a gap splits inside the window: (runs as hour offsets, the flag the 409 and the
# answer must carry). Only the LAST run decides the flag.
TWO_RUN_EDGE_CASES = {
    # The first run is short; the last reaches the span's end.
    "only-the-last-run-reaches-the-edge": ([(0, 0.5), (1, 4)], True),
    # The first run is long, begun before the span's start; the last ends inside it.
    "only-the-first-run-is-long": ([(-3, 0.5), (1, 1.5)], False),
}


@pytest.mark.parametrize("case", list(TWO_RUN_EDGE_CASES))
async def test_a_creates_409_flags_free_at_by_the_last_run_alone(case, as_user, visible, inventory):
    runs, flagged = TWO_RUN_EDGE_CASES[case]
    for s, e in runs:
        await _insert(ReservationStatus.PENDING, [DEVICE], T + s * H, T + e * H)
    with patch.object(settings, "reservation_max_duration_seconds", 7200):
        async with as_user() as client:
            created = await _create(client, [DEVICE], T, T + 2 * H)
        answer = await _availability(as_user, [DEVICE], T, T + 2 * H)
    assert created.status_code == 409, created.text
    [conflict] = created.json()["conflicts"]
    assert conflict == {
        "device_id": DEVICE,
        "free_at": _iso(T + runs[-1][1] * H),
        "free_at_is_lower_bound": flagged,
        "busy": [{"start_time": _iso(T + s * H), "end_time": _iso(T + e * H)} for s, e in runs],
    }
    assert conflict == _conflict_view(_entry(answer.json(), DEVICE))


async def test_a_device_named_busy_but_gone_by_the_span_read_is_answered_free(
    as_user, visible, inventory
):
    """The route holds no lock, so a holding reservation can be cancelled between the
    overlap read and the span read (RES-CONFLICT-7): the device is then answered free,
    with no runs."""
    await _insert(ReservationStatus.PENDING, [DEVICE], T, T + 2 * H)
    with patch(f"{SVC}._holding_windows", new=AsyncMock(return_value=[])) as span_read:
        resp = await _availability(as_user, [DEVICE], T, T + H)
    assert resp.status_code == 200, resp.text
    assert _entry(resp.json(), DEVICE) == {
        "device_id": DEVICE,
        "exclusive": True,
        "free": True,
        "free_at": None,
        "free_at_is_lower_bound": False,
        "busy": [],
    }
    span_read.assert_awaited_once()
    assert span_read.await_args.args[1] == [uuid.UUID(DEVICE)]


async def test_two_hundred_devices_is_the_bound_and_is_accepted(as_admin, inventory):
    ids = [str(uuid.uuid4()) for _ in range(200)]
    resp = await _availability(as_admin, ids, T, T + H)
    assert resp.status_code == 200, resp.text
    assert [d["device_id"] for d in resp.json()["devices"]] == ids


async def test_an_exclude_id_must_be_the_callers_own_reservation(as_user, visible, inventory):
    """Anyone else's reservation, and an id no reservation has, are the same 404, so the
    parameter cannot probe other people's bookings; the caller's own is excluded."""
    theirs = await _insert(ReservationStatus.PENDING, [DEVICE], T, T + H)
    mine = await _insert(ReservationStatus.PENDING, [SECOND], T, T + H, user_id=OWNER)
    refused = [
        await _availability(as_user, [DEVICE], T, T + H, exclude_reservation_id=str(rid))
        for rid in (theirs, uuid.uuid4())
    ]
    own = await _availability(as_user, [SECOND], T, T + H, exclude_reservation_id=str(mine))
    without = await _availability(as_user, [SECOND], T, T + H)
    assert [(r.status_code, r.json()) for r in refused] == [(404, NOT_FOUND)] * 2
    assert _entry(own.json(), SECOND)["free"] is True
    assert _entry(without.json(), SECOND)["free"] is False


async def test_an_admin_may_exclude_anyones_reservation(as_admin, inventory):
    theirs = await _insert(ReservationStatus.PENDING, [DEVICE], T, T + H)
    resp = await _availability(as_admin, [DEVICE], T, T + H, exclude_reservation_id=str(theirs))
    unknown = await _availability(
        as_admin, [DEVICE], T, T + H, exclude_reservation_id=str(uuid.uuid4())
    )
    assert _entry(resp.json(), DEVICE)["free"] is True
    assert (unknown.status_code, unknown.json()) == (404, NOT_FOUND)


async def test_visibility_is_judged_before_the_exclude_id(as_user, inventory):
    """The 403 depends only on the body and the caller's visibility, as on PATCH."""
    theirs = await _insert(ReservationStatus.PENDING, [DEVICE], T, T + H)
    with patch(f"{ROUTER}._fetch_visible_device_ids_strict", new=AsyncMock(return_value=set())):
        resp = await _availability(as_user, [DEVICE], T, T + H, exclude_reservation_id=str(theirs))
    assert (resp.status_code, resp.json()) == (403, FORBIDDEN)


# --- the availability answer equals the booking's verdict --------------------------

# (request start, request end) in hours from T, against another booking of [10, 12).
SHAPES = {
    "ends-where-the-booking-starts": (8 * H, 10 * H),
    "starts-where-the-booking-ends": (12 * H, 14 * H),
    "contains-it": (9 * H, 13 * H),
    "inside-it": (10 * H + 30 * timedelta(minutes=1), 11 * H),
    "equal": (10 * H, 12 * H),
    "overlaps-its-start": (9 * H, 11 * H),
    "overlaps-its-end": (11 * H, 13 * H),
    "one-microsecond-into-its-start": (8 * H, 10 * H + US),
    "one-microsecond-before-its-end": (12 * H - US, 14 * H),
    "before-it": (5 * H, 7 * H),
    "after-it": (13 * H, 15 * H),
}
HELD_START, HELD_END = 10 * H, 12 * H
TEMPLATE = str(uuid.uuid4())


async def _create(client, device_ids, start, end, *, dynamic=False):
    body = {"device_ids": device_ids, "start_time": _iso(start), "end_time": _iso(end)}
    if dynamic:
        body["dynamic_requests"] = [{"template_id": TEMPLATE}]
    with (
        patch(f"{SVC}._validate_dynamic_requests", new=AsyncMock()),
        patch(f"{SVC}._update_device_statuses", new=AsyncMock()),
        patch(f"{ROUTER}._fetch_visible_device_ids", new=AsyncMock(return_value=None)),
    ):
        return await client.post("/", json=body)


def _conflict_view(entry: dict) -> dict:
    """What a 409 carries for a busy device: the availability entry without `exclusive`,
    `free`, and every holder field."""
    return {
        "device_id": entry["device_id"],
        "free_at": entry["free_at"],
        "free_at_is_lower_bound": entry["free_at_is_lower_bound"],
        "busy": [{"start_time": r["start_time"], "end_time": r["end_time"]} for r in entry["busy"]],
    }


async def _assert_answer_equals_create(client_factory, device_ids, start, end, *, dynamic=False):
    answer = await _availability(client_factory, device_ids, start, end)
    assert answer.status_code == 200, answer.text
    busy = [e for e in answer.json()["devices"] if not e["free"]]
    async with client_factory() as client:
        created = await _create(client, device_ids, start, end, dynamic=dynamic)
    if not busy:
        assert created.status_code == 201, created.text
    else:
        assert created.status_code == 409, created.text
        assert created.json() == {
            "detail": f"Time conflict: devices {[e['device_id'] for e in busy]} "
            "already reserved in the requested window",
            "conflicts": [_conflict_view(e) for e in busy],
        }
    return answer.json(), created


@pytest.mark.parametrize("status", ALL_STATUSES, ids=lambda s: s.value)
@pytest.mark.parametrize("shape", list(SHAPES))
async def test_the_answer_equals_a_creates_verdict_for_every_shape_and_status(
    as_user, visible, inventory, shape, status
):
    await _insert(status, [DEVICE, SHARED], T + HELD_START, T + HELD_END)
    start, end = SHAPES[shape]
    answer, _ = await _assert_answer_equals_create(as_user, [DEVICE, SHARED], T + start, T + end)
    overlaps = start < HELD_END and end > HELD_START
    assert _entry(answer, DEVICE)["free"] is not (overlaps and status in HOLDING)
    assert _entry(answer, SHARED)["free"] is True


@pytest.mark.parametrize("shape", list(SHAPES))
async def test_the_answer_equals_a_creates_verdict_with_dynamic_requests_on_both_sides(
    as_user, visible, inventory, shape
):
    """A booking that carries dynamic requests holds its devices like any other, and a
    create that carries them is judged on its devices like any other; a dynamic-only
    booking holds no device."""
    await _insert(
        ReservationStatus.PENDING,
        [DEVICE],
        T + HELD_START,
        T + HELD_END,
        dynamic_templates=[TEMPLATE],
    )
    await _insert(
        ReservationStatus.PENDING_PROVISION,
        [],
        T,
        T + 20 * H,
        dynamic_templates=[TEMPLATE],
    )
    start, end = SHAPES[shape]
    answer, _ = await _assert_answer_equals_create(
        as_user, [DEVICE, SECOND], T + start, T + end, dynamic=True
    )
    overlaps = start < HELD_END and end > HELD_START
    assert _entry(answer, DEVICE)["free"] is not overlaps
    assert _entry(answer, SECOND)["free"] is True


async def test_the_answer_equals_a_creates_verdict_for_several_devices_at_once(
    as_user, visible, inventory
):
    await _insert(ReservationStatus.ACTIVE, [SECOND], T + H, T + 2 * H)
    await _insert(ReservationStatus.PENDING, [DEVICE], T + 2 * H, T + 3 * H)
    answer, created = await _assert_answer_equals_create(
        as_user, [SECOND, SHARED, DEVICE], T + H, T + 3 * H
    )
    assert [e["device_id"] for e in answer["devices"] if not e["free"]] == [SECOND, DEVICE]
    assert created.json()["detail"] == (
        f"Time conflict: devices ['{SECOND}', '{DEVICE}'] already reserved in the requested window"
    )


async def test_the_answer_equals_a_creates_verdict_when_inventory_cannot_say(as_user, visible):
    """Inventory down: the endpoint judges the shared device as exclusive (busy), and a
    create cannot book at all (503), so the answer never says free where a booking of
    the window would succeed."""
    await _insert(ReservationStatus.PENDING, [SHARED], T, T + H)
    with patch(f"{SVC}._fetch_devices", new=AsyncMock(side_effect=RuntimeError("down"))):
        answer = await _availability(as_user, [SHARED], T, T + H)
        async with as_user() as client:
            created = await _create(client, [SHARED], T, T + H)
    assert _entry(answer.json(), SHARED)["free"] is False
    assert created.status_code == 503


# --- PATCH: the same answer with the edited reservation excluded ------------------

# The other booking of the added device, in hours from T, against the edited
# reservation's window [9, 13).
HOLDER_SHAPES = {
    "ends-where-mine-starts": (7 * H, 9 * H),
    "starts-where-mine-ends": (13 * H, 15 * H),
    "inside-mine": (10 * H, 11 * H),
    "contains-mine": (8 * H, 14 * H),
    "overlaps-my-start": (8 * H, 9 * H + US),
    "overlaps-my-end": (13 * H - US, 14 * H),
}


@pytest.mark.parametrize("status", ALL_STATUSES, ids=lambda s: s.value)
@pytest.mark.parametrize("holder", list(HOLDER_SHAPES))
async def test_the_answer_equals_a_patch_adds_verdict(as_user, visible, inventory, holder, status):
    mine = await _insert(ReservationStatus.PENDING, [SECOND], T + 9 * H, T + 13 * H, user_id=OWNER)
    hs, he = HOLDER_SHAPES[holder]
    await _insert(status, [DEVICE], T + hs, T + he)
    answer = await _availability(
        as_user, [SECOND, DEVICE], T + 9 * H, T + 13 * H, exclude_reservation_id=str(mine)
    )
    assert _entry(answer.json(), SECOND)["free"] is True
    entry = _entry(answer.json(), DEVICE)
    with patch(f"{SVC}._update_device_statuses", new=AsyncMock()):
        async with as_user() as client:
            resp = await client.patch(f"/{mine}", json={"device_ids": [SECOND, DEVICE]})
    if entry["free"]:
        assert resp.status_code == 200, resp.text
    else:
        assert resp.status_code == 409, resp.text
        assert resp.json() == {
            "detail": (
                f"Time conflict: devices ['{DEVICE}'] already reserved in the requested window"
            ),
            "conflicts": [_conflict_view(entry)],
        }
    overlaps = hs < 13 * H and he > 9 * H
    assert entry["free"] is not (overlaps and status in HOLDING)


@pytest.mark.parametrize("status", ALL_STATUSES, ids=lambda s: s.value)
@pytest.mark.parametrize("holder", list(HOLDER_SHAPES))
async def test_the_answer_equals_a_patch_extensions_verdict(
    as_user, visible, inventory, holder, status
):
    """The extension judges [old end, new end): mine is [5, 9), extended to 13."""
    mine = await _insert(ReservationStatus.PENDING, [DEVICE], T + 5 * H, T + 9 * H, user_id=OWNER)
    hs, he = HOLDER_SHAPES[holder]
    await _insert(status, [DEVICE], T + hs, T + he)
    answer = await _availability(
        as_user, [DEVICE], T + 9 * H, T + 13 * H, exclude_reservation_id=str(mine)
    )
    entry = _entry(answer.json(), DEVICE)
    async with as_user() as client:
        resp = await client.patch(f"/{mine}", json={"end_time": _iso(T + 13 * H)})
    if entry["free"]:
        assert resp.status_code == 200, resp.text
    else:
        assert resp.status_code == 409, resp.text
        assert resp.json() == {
            "detail": (
                f"Time conflict: devices ['{DEVICE}'] already reserved in the extended window"
            ),
            "conflicts": [_conflict_view(entry)],
        }
    overlaps = hs < 13 * H and he > 9 * H
    assert entry["free"] is not (overlaps and status in HOLDING)


# A gap inside the window: the device is held over [1, 2) and [4, 5) of [0, 6), in hours
# from T, so the 409 has two runs and free_at is the LAST run's end.
GAP_RUNS = [(H, 2 * H), (4 * H, 5 * H)]


def _gap_conflict() -> dict:
    return {
        "device_id": DEVICE,
        "free_at": _iso(T + 5 * H),
        "free_at_is_lower_bound": False,
        "busy": [{"start_time": _iso(T + s), "end_time": _iso(T + e)} for s, e in GAP_RUNS],
    }


async def test_a_creates_409_says_free_at_is_the_last_runs_end_across_a_gap(
    as_user, visible, inventory
):
    for s, e in GAP_RUNS:
        await _insert(ReservationStatus.PENDING, [DEVICE], T + s, T + e)
    async with as_user() as client:
        created = await _create(client, [DEVICE], T, T + 6 * H)
    assert created.status_code == 409, created.text
    assert created.json()["conflicts"] == [_gap_conflict()]


async def test_a_patch_adds_409_says_free_at_is_the_last_runs_end_across_a_gap(
    as_user, visible, inventory
):
    mine = await _insert(ReservationStatus.PENDING, [SECOND], T, T + 6 * H, user_id=OWNER)
    for s, e in GAP_RUNS:
        await _insert(ReservationStatus.PENDING, [DEVICE], T + s, T + e)
    with patch(f"{SVC}._update_device_statuses", new=AsyncMock()):
        async with as_user() as client:
            resp = await client.patch(f"/{mine}", json={"device_ids": [SECOND, DEVICE]})
    assert resp.status_code == 409, resp.text
    assert resp.json()["conflicts"] == [_gap_conflict()]


async def test_a_patch_extensions_409_says_free_at_is_the_last_runs_end_across_a_gap(
    as_user, visible, inventory
):
    mine = await _insert(ReservationStatus.PENDING, [DEVICE], T, T + H, user_id=OWNER)
    for s, e in [(2 * H, 3 * H), (4 * H, 5 * H)]:
        await _insert(ReservationStatus.PENDING, [DEVICE], T + s, T + e)
    async with as_user() as client:
        resp = await client.patch(f"/{mine}", json={"end_time": _iso(T + 6 * H)})
    assert resp.status_code == 409, resp.text
    [conflict] = resp.json()["conflicts"]
    assert (conflict["free_at"], len(conflict["busy"])) == (_iso(T + 5 * H), 2)


async def test_a_lost_status_guard_still_answers_its_plain_409(as_user):
    """ReservationStatusChanged is a LookupError too; its 409 keeps the plain body."""
    mine = await _insert(ReservationStatus.PENDING, [DEVICE], T, T + H, user_id=OWNER)
    lost = ReservationStatusChanged(ReservationStatus.PENDING, ReservationStatus.CANCELLED)
    with patch(f"{ROUTER}.update_reservation", new=AsyncMock(side_effect=lost)):
        async with as_user() as client:
            resp = await client.patch(f"/{mine}", json={"purpose": "x"})
    assert (resp.status_code, resp.json()) == (
        409,
        {
            "detail": "Reservation changed status during the update (PENDING to CANCELLED); "
            "nothing was changed"
        },
    )


async def test_the_answer_reads_without_writing(as_user, visible, inventory):
    rid = await _insert(ReservationStatus.PENDING, [DEVICE], T, T + H)
    async with TestSessionLocal() as s:
        before = (await s.execute(select(Reservation))).scalars().all()
        before = [(r.id, r.status, r.start_time, r.end_time) for r in before]
    await _availability(as_user, [DEVICE], T, T + H, exclude_reservation_id=None)
    async with TestSessionLocal() as s:
        after = (await s.execute(select(Reservation))).scalars().all()
        after = [(r.id, r.status, r.start_time, r.end_time) for r in after]
    assert before == after
    assert [r[0] for r in after] == [rid]
