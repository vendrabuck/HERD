"""The windowed inventory summary and candidate draw (issue #1948).

With a window, a device is counted and drawn only when its status now may be offered
(AVAILABLE, or also RESERVED for a window that does not start now) and reservations'
`POST /availability` answers it free for the whole window. `WindowUpstream` serves
inventory and reservations from one transport and judges availability from a booking
ledger by reservations' half-open predicate.
"""

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from app import config as config_module
from app.schemas.generate import GenerateWindow
from app.services import availability_client as availability_module
from app.services.availability_client import (
    AvailabilityUnavailableError,
    AvailabilityWindowRefusedError,
)
from app.services.inventory_client import (
    START_NOW_REVIEW_MARGIN_SECONDS,
    InventorySummary,
    InventoryUnavailableError,
    fetch_available_devices,
    fetch_free_devices,
    fetch_inventory_summary,
    fetch_inventory_summary_for_window,
    plans_as_start_now,
)

from tests._window_upstream import WindowUpstream, device_id, template_id

NOW = datetime(2030, 3, 1, 9, 0, tzinfo=timezone.utc)
START = datetime(2030, 3, 2, 10, 0, tzinfo=timezone.utc)
END = datetime(2030, 3, 2, 14, 0, tzinfo=timezone.utc)
WINDOW = GenerateWindow(start_time=START, end_time=END)
TOKEN = "caller.jwt.value"
US = timedelta(microseconds=1)


def _upstream(monkeypatch, templates: dict[str, list[str]]) -> WindowUpstream:
    upstream = WindowUpstream(templates=templates)
    upstream.install(monkeypatch)
    return upstream


async def _summary(window: GenerateWindow = WINDOW, now: datetime = NOW) -> InventorySummary:
    return await fetch_inventory_summary_for_window(TOKEN, window, now=now)


# --- What is counted and drawn ---------------------------------------------------


async def test_a_device_booked_over_the_whole_window_is_not_counted_and_not_drawn(monkeypatch):
    up = _upstream(monkeypatch, {"sw": ["AVAILABLE", "AVAILABLE"]})
    up.book(device_id("sw", 0), START - timedelta(hours=1), END + timedelta(hours=1))
    summary = await _summary()
    assert summary.template_counts == {"sw": 1}
    drawn = await fetch_free_devices(TOKEN, template_id("sw"), 8, WINDOW, now=NOW)
    assert [d["id"] for d in drawn] == [device_id("sw", 1)]


async def test_a_booking_inside_or_across_one_edge_of_the_window_holds_the_device(monkeypatch):
    up = _upstream(monkeypatch, {"sw": ["AVAILABLE"] * 4})
    up.book(device_id("sw", 0), START + timedelta(hours=1), START + timedelta(hours=2))
    up.book(device_id("sw", 1), START - timedelta(hours=1), START + US)
    up.book(device_id("sw", 2), END - US, END + timedelta(hours=1))
    summary = await _summary()
    assert summary.template_counts == {"sw": 1}
    drawn = await fetch_free_devices(TOKEN, template_id("sw"), 8, WINDOW, now=NOW)
    assert [d["id"] for d in drawn] == [device_id("sw", 3)]


async def test_bookings_that_only_touch_the_window_leave_the_device_free(monkeypatch):
    """Half-open windows: a booking ending exactly at the start, and one starting
    exactly at the end, hold nothing in the window, so both devices count."""
    up = _upstream(monkeypatch, {"sw": ["AVAILABLE", "AVAILABLE"]})
    up.book(device_id("sw", 0), START - timedelta(hours=3), START)
    up.book(device_id("sw", 1), END, END + timedelta(hours=3))
    summary = await _summary()
    assert summary.template_counts == {"sw": 2}
    drawn = await fetch_free_devices(TOKEN, template_id("sw"), 8, WINDOW, now=NOW)
    assert [d["id"] for d in drawn] == [device_id("sw", 0), device_id("sw", 1)]


@pytest.mark.parametrize(
    ("status", "later", "start_now"),
    [
        ("AVAILABLE", True, True),
        ("RESERVED", True, False),
        ("OFFLINE", False, False),
        ("MAINTENANCE", False, False),
        ("RETIRED", False, False),
        (None, False, False),
    ],
)
async def test_the_status_now_decides_what_may_be_offered(monkeypatch, status, later, start_now):
    """Every status, for a window that starts later and one that starts now: a
    later window offers AVAILABLE and RESERVED, a start-now window AVAILABLE only,
    and a status outside those (or none) is never offered or asked about."""
    up = _upstream(monkeypatch, {"sw": [status]})
    later_summary = await _summary()
    assert later_summary.template_counts == {"sw": int(later)}
    start_now_window = GenerateWindow(start_time=NOW, end_time=NOW + timedelta(hours=1))
    now_summary = await _summary(start_now_window)
    assert now_summary.template_counts == {"sw": int(start_now)}
    asked = [dev for body in up.availability_requests() for dev in body["device_ids"]]
    assert asked == [device_id("sw", 0)] * (int(later) + int(start_now))


async def test_the_start_now_line_is_the_grace_plus_the_review_margin(monkeypatch):
    """Issue #2018: the planner treats a window as starting now while its start is no
    more than the grace plus the review margin after now, so a RESERVED device is not
    offered on the line or inside it; one microsecond past it, it is."""
    monkeypatch.setattr(config_module.settings, "reservation_start_grace_seconds", 300)
    assert START_NOW_REVIEW_MARGIN_SECONDS == 900
    _upstream(monkeypatch, {"sw": ["RESERVED", "AVAILABLE"]})
    line = NOW + timedelta(seconds=300 + 900)
    for start, start_now in (
        (NOW + timedelta(seconds=300), True),
        (NOW + timedelta(seconds=301), True),
        (line, True),
        (line + US, False),
    ):
        window = GenerateWindow(start_time=start, end_time=line + timedelta(hours=1))
        assert plans_as_start_now(window, NOW) is start_now
        counted = (await _summary(window)).template_counts
        drawn = await fetch_free_devices(TOKEN, template_id("sw"), 8, window, now=NOW)
        if start_now:
            assert counted == {"sw": 1}
            assert [d["status"] for d in drawn] == ["AVAILABLE"]
        else:
            assert counted == {"sw": 2}
            assert [d["status"] for d in drawn] == ["RESERVED", "AVAILABLE"]


@pytest.mark.parametrize("grace", [0, 300, 3600])
def test_no_commit_within_the_margin_finds_an_offered_window_inside_the_grace(monkeypatch, grace):
    """The invariant of issue #2018, against reservations' own line (create's
    `is_future`: start minus the commit's now is more than the grace): every window
    the planner offers RESERVED devices for is still a future booking at any commit
    made within the margin after the plan, and the first window it offers them for is
    inside the grace for a commit one microsecond past the margin, which is the race
    the margin bounds and does not remove."""
    monkeypatch.setattr(config_module.settings, "reservation_start_grace_seconds", grace)
    first = NOW + timedelta(seconds=grace + START_NOW_REVIEW_MARGIN_SECONDS) + US
    window = GenerateWindow(start_time=first, end_time=first + timedelta(hours=1))
    assert plans_as_start_now(window, NOW) is False
    for seconds in (0, 1, 240, START_NOW_REVIEW_MARGIN_SECONDS):
        commit = NOW + timedelta(seconds=seconds)
        assert (window.start_time - commit).total_seconds() > grace
    late = NOW + timedelta(seconds=START_NOW_REVIEW_MARGIN_SECONDS) + US
    assert not (window.start_time - late).total_seconds() > grace


async def test_the_issues_sequence_no_longer_offers_the_reserved_device(monkeypatch):
    """Issue #2018's sequence: a window starting 8 minutes ahead, a 5-minute grace, a
    device RESERVED by a booking that ends in 6 minutes and free over the window. It
    was offered, and a commit 4 minutes later was refused; now it is not offered."""
    monkeypatch.setattr(config_module.settings, "reservation_start_grace_seconds", 300)
    up = _upstream(monkeypatch, {"sw": ["RESERVED"]})
    up.book(device_id("sw", 0), NOW - timedelta(hours=1), NOW + timedelta(minutes=6))
    start = NOW + timedelta(minutes=8)
    window = GenerateWindow(start_time=start, end_time=start + timedelta(hours=1))
    assert (await _summary(window)).template_counts == {"sw": 0}
    assert await fetch_free_devices(TOKEN, template_id("sw"), 1, window, now=NOW) == []


# --- The requests made ----------------------------------------------------------


async def test_availability_is_asked_in_chunks_of_200_over_at_most_500_devices(monkeypatch):
    up = _upstream(monkeypatch, {"big": ["AVAILABLE"] * 600})
    summary = await _summary()
    assert summary.template_counts == {"big": 500}
    [devices_request] = up.devices_requests()
    assert dict(devices_request.url.params) == {
        "template_id": template_id("big"),
        "dut_only": "true",
        "limit": "500",
    }
    bodies = up.availability_requests()
    assert [len(b["device_ids"]) for b in bodies] == [200, 200, 100]
    assert [d for b in bodies for d in b["device_ids"]] == [device_id("big", i) for i in range(500)]


async def test_every_request_carries_the_callers_jwt_and_the_window_as_utc(monkeypatch):
    up = _upstream(monkeypatch, {"sw": ["AVAILABLE"]})
    await fetch_inventory_summary_for_window(TOKEN, WINDOW, now=NOW)
    await fetch_free_devices(TOKEN, template_id("sw"), 1, WINDOW, now=NOW)
    assert {r.headers["authorization"] for r in up.requests} == {f"Bearer {TOKEN}"}
    for body in up.availability_requests():
        assert body["start_time"] == START.isoformat()
        assert body["end_time"] == END.isoformat()
        assert "exclude_reservation_id" not in body


async def test_candidates_stop_asking_once_enough_are_free(monkeypatch):
    up = _upstream(monkeypatch, {"sw": ["AVAILABLE"] * 450})
    for i in range(200):
        up.book(device_id("sw", i), START, END)
    drawn = await fetch_free_devices(TOKEN, template_id("sw"), 8, WINDOW, now=NOW)
    assert [d["id"] for d in drawn] == [device_id("sw", i) for i in range(200, 208)]
    assert [len(b["device_ids"]) for b in up.availability_requests()] == [200, 200]


async def test_candidates_short_of_the_count_return_what_is_free(monkeypatch):
    up = _upstream(monkeypatch, {"sw": ["AVAILABLE"] * 3})
    up.book(device_id("sw", 1), START, END)
    drawn = await fetch_free_devices(TOKEN, template_id("sw"), 8, WINDOW, now=NOW)
    assert [d["id"] for d in drawn] == [device_id("sw", 0), device_id("sw", 2)]
    assert await fetch_free_devices(TOKEN, template_id("sw"), 0, WINDOW, now=NOW) == []


async def test_fifty_templates_of_300_devices_make_at_most_100_availability_calls(monkeypatch):
    """The load pin of issue #1948: generation is model-bound and not in the locust
    mix, so the call count is bounded instead. 300 devices are two chunks."""
    up = _upstream(monkeypatch, {f"t{n:02d}": ["AVAILABLE"] * 300 for n in range(50)})
    summary = await _summary()
    assert set(summary.template_counts.values()) == {300}
    assert len(up.availability_requests()) == 100
    assert len(up.devices_requests()) == 50


async def test_without_a_window_the_requests_are_exactly_todays(monkeypatch):
    """Expected 5: the no-window summary and candidate draw send the same query
    parameters as before issue #1948 and never ask reservations."""
    up = _upstream(monkeypatch, {"sw": ["AVAILABLE", "RESERVED"]})
    await fetch_inventory_summary(TOKEN)
    await fetch_available_devices(TOKEN, template_id("sw"), 8)
    assert [(r.method, r.url.path, dict(r.url.params)) for r in up.requests] == [
        ("GET", "/templates", {"template_type": "device", "limit": "500"}),
        (
            "GET",
            "/devices",
            {
                "template_id": template_id("sw"),
                "status": "AVAILABLE",
                "dut_only": "true",
                "limit": "1",
            },
        ),
        (
            "GET",
            "/devices",
            {
                "template_id": template_id("sw"),
                "status": "AVAILABLE",
                "dut_only": "true",
                "limit": "8",
            },
        ),
    ]


# --- Failure is closed ----------------------------------------------------------


def _status(code: int, body: object = None):
    return lambda request: httpx.Response(code, json=body if body is not None else {"detail": "x"})


def _raise(exc_type):
    def handler(request):
        raise exc_type("reservations:8000 refused", request=request)

    return handler


def _answer(transform, status: int = 200):
    """A response of `status` whose devices list is the honest answer passed through
    `transform`."""

    def handler(request):
        ids = json.loads(request.content)["device_ids"]
        devices = [{"device_id": d, "free": True} for d in ids]
        return httpx.Response(status, json=transform(devices))

    return handler


FAILURES = {
    "connect error": _raise(httpx.ConnectError),
    "read timeout": _raise(httpx.ReadTimeout),
    "500": _status(500),
    "503": _status(503),
    "403": _status(403),
    "401": _status(401),
    "404": _status(404),
    "429": _status(429),
    "200 not json": lambda request: httpx.Response(200, text="<html>proxy</html>"),
    "200 a list": _status(200, []),
    "devices not a list": _answer(lambda d: {"devices": {"a": 1}}),
    "devices missing": _answer(lambda d: {"start_time": "x"}),
    "an entry not an object": _answer(lambda d: {"devices": ["x", *d[1:]]}),
    "free not a boolean": _answer(lambda d: {"devices": [{**d[0], "free": "true"}, *d[1:]]}),
    "free missing": _answer(lambda d: {"devices": [{"device_id": d[0]["device_id"]}, *d[1:]]}),
    "device id not a string": _answer(lambda d: {"devices": [{**d[0], "device_id": 7}, *d[1:]]}),
    "an asked device missing": _answer(lambda d: {"devices": d[1:]}),
    "an extra device": _answer(
        lambda d: {"devices": [*d, {"device_id": device_id("other", 0), "free": True}]}
    ),
    "a device twice": _answer(lambda d: {"devices": [*d, d[0]]}),
    # A refusal is a refusal whatever its body holds.
    "403 with an answer's body": _answer(lambda d: {"devices": d}, status=403),
    "409 with an answer's body": _answer(lambda d: {"devices": d}, status=409),
    "302 with an answer's body": _answer(lambda d: {"devices": d}, status=302),
}


@pytest.mark.parametrize("failure", sorted(FAILURES))
async def test_every_unusable_availability_read_fails_closed(monkeypatch, failure):
    """Each failure raises AvailabilityUnavailableError from both reads, carrying no
    upstream text, and never counts or draws a device by its status now."""
    up = _upstream(monkeypatch, {"sw": ["AVAILABLE", "AVAILABLE"]})
    up.availability_override = FAILURES[failure]
    with pytest.raises(AvailabilityUnavailableError) as summary_exc:
        await _summary()
    with pytest.raises(AvailabilityUnavailableError) as draw_exc:
        await fetch_free_devices(TOKEN, template_id("sw"), 8, WINDOW, now=NOW)
    for exc in (summary_exc.value, draw_exc.value):
        assert "reservations:8000" not in str(exc)
        assert "refused" not in str(exc)


@pytest.mark.parametrize("code", [400, 422])
async def test_a_refusal_of_the_request_itself_is_its_own_error(monkeypatch, code):
    """A 400 or a 422 says the request is wrong, which a retry cannot mend: both reads
    raise AvailabilityWindowRefusedError, never AvailabilityUnavailableError (whose
    503 says to retry), with no upstream text, and count or draw nothing."""
    up = _upstream(monkeypatch, {"sw": ["AVAILABLE", "AVAILABLE"]})
    up.availability_override = _status(
        code, {"detail": [{"msg": "reservations:8000 says the window is too long"}]}
    )
    with pytest.raises(AvailabilityWindowRefusedError) as summary_exc:
        await _summary()
    with pytest.raises(AvailabilityWindowRefusedError) as draw_exc:
        await fetch_free_devices(TOKEN, template_id("sw"), 8, WINDOW, now=NOW)
    for exc in (summary_exc.value, draw_exc.value):
        assert not isinstance(exc, AvailabilityUnavailableError)
        assert exc.status_code == code
        assert "reservations:8000" not in str(exc)


async def test_a_failure_in_a_later_chunk_fails_the_whole_read(monkeypatch):
    """300 devices are two availability requests; the first answers, the second
    answers 500. The summary and the draw both fail closed: no count or candidate
    is taken from the chunk that did answer."""
    up = WindowUpstream(templates={"sw": ["AVAILABLE"] * 300})
    honest = up.handler
    seen = {"n": 0}

    def second_chunk_fails(request):
        if request.method == "POST":
            seen["n"] += 1
            if seen["n"] % 2 == 0:
                up.requests.append(request)
                return httpx.Response(500, json={"detail": "x"})
        return honest(request)

    up.install(monkeypatch, second_chunk_fails)
    for i in range(200):
        up.book(device_id("sw", i), START, END)
    with pytest.raises(AvailabilityUnavailableError):
        await _summary()
    # The draw wants more than the first chunk holds free (none), so it asks the
    # second chunk too, which fails.
    with pytest.raises(AvailabilityUnavailableError):
        await fetch_free_devices(TOKEN, template_id("sw"), 8, WINDOW, now=NOW)
    assert [len(b["device_ids"]) for b in up.availability_requests()] == [200, 100, 200, 100]


async def test_exactly_the_wanted_number_free_in_a_chunk_stops_the_asking(monkeypatch):
    """The first chunk of 200 holds exactly 8 free devices and 8 are wanted: one
    availability request, never a second."""
    up = _upstream(monkeypatch, {"sw": ["AVAILABLE"] * 300})
    for i in range(8, 300):
        up.book(device_id("sw", i), START, END)
    drawn = await fetch_free_devices(TOKEN, template_id("sw"), 8, WINDOW, now=NOW)
    assert [d["id"] for d in drawn] == [device_id("sw", i) for i in range(8)]
    assert [len(b["device_ids"]) for b in up.availability_requests()] == [200]


async def test_each_availability_request_carries_the_15_second_timeout(monkeypatch):
    """Every POST /availability is bounded by AVAILABILITY_TIMEOUT_SECONDS, 15 s, set
    on the request itself, so a hung reservations fails the read closed."""
    up = _upstream(monkeypatch, {"sw": ["AVAILABLE"] * 250})
    await _summary()
    await fetch_free_devices(TOKEN, template_id("sw"), 220, WINDOW, now=NOW)
    asked = [r for r in up.requests if r.method == "POST"]
    assert len(asked) == 4
    assert availability_module.AVAILABILITY_TIMEOUT_SECONDS == 15.0
    for request in asked:
        assert request.extensions["timeout"] == {
            "connect": 15.0,
            "read": 15.0,
            "write": 15.0,
            "pool": 15.0,
        }


async def test_an_inventory_failure_with_a_window_is_still_inventory_unavailable(monkeypatch):
    up = WindowUpstream(templates={"sw": ["AVAILABLE"]})

    def handler(request):
        if request.url.path.endswith("/devices"):
            up.requests.append(request)
            return httpx.Response(500)
        return up.handler(request)

    up.install(monkeypatch, handler)
    with pytest.raises(InventoryUnavailableError) as summary_exc:
        await _summary()
    assert summary_exc.value.operation == "summary"
    with pytest.raises(InventoryUnavailableError) as draw_exc:
        await fetch_free_devices(TOKEN, template_id("sw"), 8, WINDOW, now=NOW)
    assert draw_exc.value.operation == "candidates"
    assert up.availability_requests() == []


# --- The prompt -----------------------------------------------------------------


def test_a_windowed_block_says_what_available_means_and_keeps_each_line():
    summary = InventorySummary({"b-sw": 2, "a-fw": 0}, window=WINDOW)
    assert summary.to_prompt_block().splitlines() == [
        "Available means free for the whole requested window, "
        "2030-03-02T10:00:00+00:00 to 2030-03-02T14:00:00+00:00 (UTC).",
        "- a-fw: 0 available",
        "- b-sw: 2 available",
    ]
    assert InventorySummary({"b-sw": 2}).to_prompt_block() == "- b-sw: 2 available"


# --- Issue #2016: one deadline over the whole summary read (AI-GEN-21) ------------


def _slow_upstream(monkeypatch, delay: float, templates: int) -> WindowUpstream:
    """`templates` templates of one AVAILABLE device each, every request answered
    after `delay` seconds."""
    import asyncio

    up = WindowUpstream(templates={f"t{i:02d}": ["AVAILABLE"] for i in range(templates)})

    async def late(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(delay)
        return up.handler(request)

    up.install(monkeypatch, late)
    return up


def test_the_summary_deadline_is_one_hundred_twenty_seconds():
    """AI-GEN-21: the size its rule states, from the read's own cap: 2,001 requests at
    60 ms each."""
    from app.services import inventory_client

    assert inventory_client.SUMMARY_DEADLINE_SECONDS == 120.0
    assert inventory_client.TEMPLATES_PAGE_SIZE == 500
    assert inventory_client.WINDOW_SCAN_LIMIT == 500
    assert availability_module.AVAILABILITY_CHUNK == 200


@pytest.mark.parametrize("windowed", [True, False], ids=["window", "no-window"])
@pytest.mark.timeout(30)
async def test_a_summary_read_past_its_deadline_is_inventory_unavailable(monkeypatch, windowed):
    """AI-GEN-21 (issue #2016): thirty templates, every request answered after 20 ms;
    with the deadline set to 100 ms the read is cancelled after at most
    100 / 20 + 1 = 6 requests (the last one in flight; under load fewer) and raises
    InventoryUnavailableError for the summary, never a summary of the templates read so
    far. Without the deadline the read makes all its requests (31 without a window, 61
    with one) and returns thirty counts; a read run again after its deadline makes more
    than 6."""
    from app.services import inventory_client

    monkeypatch.setattr(inventory_client, "SUMMARY_DEADLINE_SECONDS", 0.1)
    up = _slow_upstream(monkeypatch, 0.02, templates=30)
    with pytest.raises(InventoryUnavailableError) as exc:
        if windowed:
            await _summary()
        else:
            await fetch_inventory_summary(TOKEN)
    assert (exc.value.operation, exc.value.error_class, exc.value.status_code) == (
        "summary",
        "TimeoutError",
        None,
    )
    assert 1 <= len(up.requests) <= 6


@pytest.mark.parametrize("windowed", [True, False], ids=["window", "no-window"])
@pytest.mark.timeout(30)
async def test_a_summary_read_under_its_deadline_is_unchanged(monkeypatch, windowed):
    """The control (issue #2016): the same thirty templates answered at once, under the
    default deadline, are all counted."""
    up = _slow_upstream(monkeypatch, 0, templates=30)
    summary = await _summary() if windowed else await fetch_inventory_summary(TOKEN)
    assert summary.template_counts == {f"t{i:02d}": 1 for i in range(30)}
    assert len(up.requests) == (61 if windowed else 31)
