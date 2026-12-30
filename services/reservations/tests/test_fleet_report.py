"""Fleet-utilization report tests (issue #292).

Covers the fleet section of the utilization report end to end at the unit
level: the aggregation math (denominator, idle devices, unclamped pct), the
per-section status filtering (fleet counts ACTIVE by default, the legacy
sections do not), the paginated inventory fetch with its degrade-to-None
contract, the fleet CSV section, and the route wiring including the 503 on
an unreachable inventory when the fleet CSV is requested.
"""

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import respx
from app.config import settings
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload, require_admin
from app.main import app
from app.models.reservation import Reservation, ReservationStatus
from app.routers.reservations import bearer_scheme
from app.schemas.reservation import FleetDeviceBucket, FleetSection, UtilizationReport
from app.services.activity_service import HOUR
from app.services.reporting_service import (
    _build_fleet_section,
    build_utilization_report,
    fetch_fleet_devices,
    report_to_csv,
)
from fastapi.security import HTTPAuthorizationCredentials
from herd_common.enums import TopologyType
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from tests._upstream_bodies import EVERY_BAD_BODY, answer, assert_nothing_leaked, objects

NOW = datetime(2026, 5, 1, 0, 0, tzinfo=timezone.utc)
WINDOW_START = NOW - timedelta(hours=24)
WINDOW_END = NOW

USER_A = uuid.uuid4()
DEVICE_X = uuid.uuid4()
DEVICE_Y = uuid.uuid4()
DEVICE_Z = uuid.uuid4()


def _inventory_device(device_id: uuid.UUID, name: str, status: str = "AVAILABLE") -> dict:
    return {"id": str(device_id), "name": name, "status": status}


def _reservation(
    device_ids: list[uuid.UUID],
    start: datetime,
    end: datetime,
    status: ReservationStatus = ReservationStatus.COMPLETED,
) -> Reservation:
    return Reservation(
        id=uuid.uuid4(),
        user_id=USER_A,
        owner_name="alice",
        device_ids=[str(d) for d in device_ids],
        topology_id=None,
        topology_type=TopologyType.PHYSICAL,
        start_time=start,
        end_time=end,
        status=status,
    )


@pytest.fixture
async def db_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        yield session
    await engine.dispose()


# --- aggregation math ---


@pytest.mark.asyncio
async def test_fleet_section_math_and_idle_devices(db_session):
    db_session.add(
        _reservation(
            [DEVICE_X], WINDOW_START + timedelta(hours=2), WINDOW_START + timedelta(hours=8)
        )
    )
    await db_session.commit()

    report = await build_utilization_report(
        db_session,
        WINDOW_START,
        WINDOW_END,
        [ReservationStatus.COMPLETED],
        fleet_status_filter=[ReservationStatus.ACTIVE, ReservationStatus.COMPLETED],
        fleet_devices=[
            _inventory_device(DEVICE_X, "sw-a"),
            _inventory_device(DEVICE_Y, "sw-b", status="MAINTENANCE"),
        ],
    )

    fleet = report.fleet
    assert fleet is not None
    assert fleet.device_count == 2
    assert fleet.idle_device_count == 1
    assert fleet.window_hours == pytest.approx(24.0)
    assert fleet.total_reserved_hours == pytest.approx(6.0)
    # 6 reserved device-hours over 2 devices x 24h = 12.5 percent fleet-wide.
    assert fleet.utilization_pct == pytest.approx(12.5)

    # Sorted by pct desc; the idle MAINTENANCE box is present with 0.0.
    assert fleet.devices[0].device_id == DEVICE_X
    assert fleet.devices[0].name == "sw-a"
    assert fleet.devices[0].hours == pytest.approx(6.0)
    assert fleet.devices[0].utilization_pct == pytest.approx(25.0)
    assert fleet.devices[0].reservation_count == 1
    assert fleet.devices[1].device_id == DEVICE_Y
    assert fleet.devices[1].status == "MAINTENANCE"
    assert fleet.devices[1].hours == 0.0
    assert fleet.devices[1].utilization_pct == 0.0


@pytest.mark.asyncio
async def test_fleet_counts_active_but_legacy_default_does_not(db_session):
    db_session.add(
        _reservation(
            [DEVICE_X],
            WINDOW_START + timedelta(hours=1),
            WINDOW_START + timedelta(hours=5),
            status=ReservationStatus.ACTIVE,
        )
    )
    await db_session.commit()

    report = await build_utilization_report(
        db_session,
        WINDOW_START,
        WINDOW_END,
        [ReservationStatus.COMPLETED],
        fleet_status_filter=[ReservationStatus.ACTIVE, ReservationStatus.COMPLETED],
        fleet_devices=[_inventory_device(DEVICE_X, "sw-a")],
    )

    # The in-flight reservation is invisible to the legacy sections...
    assert report.total_hours == 0.0
    assert report.by_user == []
    assert report.by_device == []
    # ...but counts toward fleet utilization.
    assert report.fleet is not None
    assert report.fleet.devices[0].hours == pytest.approx(4.0)
    assert report.fleet.idle_device_count == 0


@pytest.mark.asyncio
async def test_explicit_filter_applies_to_fleet_too(db_session):
    db_session.add(
        _reservation(
            [DEVICE_X],
            WINDOW_START + timedelta(hours=1),
            WINDOW_START + timedelta(hours=5),
            status=ReservationStatus.ACTIVE,
        )
    )
    await db_session.commit()

    # Caller explicitly asked for COMPLETED only: the route passes the same
    # filter to both sections, so the ACTIVE reservation counts nowhere.
    report = await build_utilization_report(
        db_session,
        WINDOW_START,
        WINDOW_END,
        [ReservationStatus.COMPLETED],
        fleet_status_filter=[ReservationStatus.COMPLETED],
        fleet_devices=[_inventory_device(DEVICE_X, "sw-a")],
    )

    assert report.fleet is not None
    assert report.fleet.total_reserved_hours == 0.0
    assert report.fleet.idle_device_count == 1


@pytest.mark.asyncio
async def test_device_missing_from_inventory_stays_in_legacy_section_only(db_session):
    db_session.add(
        _reservation(
            [DEVICE_Z], WINDOW_START + timedelta(hours=1), WINDOW_START + timedelta(hours=3)
        )
    )
    await db_session.commit()

    report = await build_utilization_report(
        db_session,
        WINDOW_START,
        WINDOW_END,
        [ReservationStatus.COMPLETED],
        fleet_status_filter=[ReservationStatus.COMPLETED],
        fleet_devices=[_inventory_device(DEVICE_X, "sw-a")],
    )

    # Deleted-from-inventory device: still in by_device, absent from fleet.
    assert [b.device_id for b in report.by_device] == [DEVICE_Z]
    assert report.fleet is not None
    assert [b.device_id for b in report.fleet.devices] == [DEVICE_X]
    assert report.fleet.total_reserved_hours == 0.0


@pytest.mark.asyncio
async def test_fleet_omitted_when_devices_none(db_session):
    report = await build_utilization_report(
        db_session,
        WINDOW_START,
        WINDOW_END,
        [ReservationStatus.COMPLETED],
        fleet_status_filter=[ReservationStatus.ACTIVE, ReservationStatus.COMPLETED],
        fleet_devices=None,
    )
    assert report.fleet is None


@pytest.mark.asyncio
async def test_fleet_pct_is_not_clamped_at_100(db_session):
    # Two full-window rows on one device. Conflict detection would prevent
    # this for live bookings, but a filter that includes FAILED can see
    # overlapping rows; the report shows the raw 200 percent rather than
    # clamping away the signal.
    for _ in range(2):
        db_session.add(_reservation([DEVICE_X], WINDOW_START, WINDOW_END))
    await db_session.commit()

    report = await build_utilization_report(
        db_session,
        WINDOW_START,
        WINDOW_END,
        [ReservationStatus.COMPLETED],
        fleet_status_filter=[ReservationStatus.COMPLETED],
        fleet_devices=[_inventory_device(DEVICE_X, "sw-a")],
    )

    assert report.fleet is not None
    assert report.fleet.devices[0].utilization_pct == pytest.approx(200.0)


@pytest.mark.asyncio
async def test_empty_inventory_yields_empty_fleet_section(db_session):
    report = await build_utilization_report(
        db_session,
        WINDOW_START,
        WINDOW_END,
        [ReservationStatus.COMPLETED],
        fleet_status_filter=[ReservationStatus.COMPLETED],
        fleet_devices=[],
    )
    fleet = report.fleet
    assert fleet is not None
    assert fleet.device_count == 0
    assert fleet.idle_device_count == 0
    assert fleet.utilization_pct == 0.0
    assert fleet.devices == []


def test_build_fleet_section_skips_device_with_unusable_id():
    section = _build_fleet_section(
        [{"name": "no-id"}, _inventory_device(DEVICE_X, "sw-a")],
        {},
        {},
        WINDOW_START,
        WINDOW_END,
    )
    assert section.device_count == 1
    assert section.devices[0].device_id == DEVICE_X


def test_fleet_devices_are_listed_busiest_first_then_by_name():
    """OPS-REPORT-10's order: `utilization_pct` highest first, then `name` in code point
    order. Inventory lists the idle device first, then the less busy one, then the
    five equally busy ones in the reverse of their expected order. `B` comes before
    `a` by code point, though not in a case-blind order, and `d10` comes before `d9`,
    though not in a length-first or a natural (digits as numbers) order."""
    idle, mid, zz, lower_a, upper_b, d9, d10 = (uuid.uuid4() for _ in range(7))
    section = _build_fleet_section(
        [
            _inventory_device(idle, "idle"),
            _inventory_device(mid, "mid"),
            _inventory_device(zz, "zz"),
            _inventory_device(d9, "d9"),
            _inventory_device(d10, "d10"),
            _inventory_device(lower_a, "a"),
            _inventory_device(upper_b, "B"),
        ],
        {**dict.fromkeys((zz, lower_a, upper_b, d9, d10), 6 * HOUR), mid: 3 * HOUR},
        {zz: 1, lower_a: 2, upper_b: 1, d9: 1, d10: 1, mid: 1},
        WINDOW_START,
        WINDOW_END,
    )
    assert [(d.name, d.utilization_pct) for d in section.devices] == [
        ("B", 25.0),
        ("a", 25.0),
        ("d10", 25.0),
        ("d9", 25.0),
        ("zz", 25.0),
        ("mid", 12.5),
        ("idle", 0.0),
    ]


def test_fleet_order_compares_the_rounded_pct_and_keeps_inventory_order_on_a_full_tie():
    """OPS-REPORT-10's order compares `utilization_pct` rounded to two decimals. Over
    the 24 hour window `ba` is 50 percent, `bb` 50.0042 before rounding, and `bc`
    50.01: rounded to two decimals `bc` (50.01) comes first and `bb` (50.0) follows `ba`
    by name, while rounding to one decimal would put all three at 50.0 (`ba`, `bb`,
    `bc`), and to three or more, or not at all, would put `bb` before `ba`. Three idle
    devices all named `twin` are equal in both keys and keep inventory's order, which
    is neither their ascending nor their descending id order."""
    ba, bb, bc = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    twins = sorted((uuid.uuid4() for _ in range(3)), key=str)
    section = _build_fleet_section(
        [
            _inventory_device(twins[1], "twin"),
            _inventory_device(bb, "bb"),
            _inventory_device(twins[0], "twin"),
            _inventory_device(ba, "ba"),
            _inventory_device(twins[2], "twin"),
            _inventory_device(bc, "bc"),
        ],
        {ba: 12 * HOUR, bb: 12.001 * HOUR, bc: 12.0024 * HOUR},
        {ba: 1, bb: 1, bc: 1},
        WINDOW_START,
        WINDOW_END,
    )
    assert [(d.device_id, d.name, d.utilization_pct) for d in section.devices] == [
        (bc, "bc", 50.01),
        (ba, "ba", 50.0),
        (bb, "bb", 50.0),
        (twins[1], "twin", 0.0),
        (twins[0], "twin", 0.0),
        (twins[2], "twin", 0.0),
    ]


# --- inventory fetch ---


@pytest.mark.asyncio
async def test_fetch_fleet_devices_none_without_auth_header():
    assert await fetch_fleet_devices(None) is None


@pytest.mark.asyncio
async def test_fetch_fleet_devices_single_page():
    d = _inventory_device(DEVICE_X, "sw-a")
    resp = httpx.Response(200, json={"items": [d], "total": 1, "skip": 0, "limit": 500})
    with patch("httpx.AsyncClient") as mock_client_cls:
        instance = mock_client_cls.return_value.__aenter__.return_value
        instance.get = AsyncMock(return_value=resp)
        result = await fetch_fleet_devices("Bearer tok")

    assert result == [d]
    assert instance.get.await_count == 1
    called_params = instance.get.await_args.kwargs["params"]
    assert called_params == {"skip": 0, "limit": 500}


@pytest.mark.asyncio
async def test_fetch_fleet_devices_paginates_past_500():
    page1 = [_inventory_device(uuid.uuid4(), f"d{i}") for i in range(500)]
    page2 = [_inventory_device(uuid.uuid4(), f"d{500 + i}") for i in range(100)]
    responses = [
        httpx.Response(200, json={"items": page1, "total": 600, "skip": 0, "limit": 500}),
        httpx.Response(200, json={"items": page2, "total": 600, "skip": 500, "limit": 500}),
    ]
    with patch("httpx.AsyncClient") as mock_client_cls:
        instance = mock_client_cls.return_value.__aenter__.return_value
        instance.get = AsyncMock(side_effect=responses)
        result = await fetch_fleet_devices("Bearer tok")

    assert result is not None
    assert len(result) == 600
    assert instance.get.await_count == 2
    assert instance.get.await_args_list[1].kwargs["params"] == {"skip": 500, "limit": 500}


class _RunawayPaging(Exception):
    """Raised by the fake inventory past the request count the 100,000 stop allows."""


# OPS-REPORT-10 stops paging at 100,000 devices: 200 pages of 500.
MAX_PAGES = 100_000 // 500
CALLER_BEARER = "Bearer fleet-caller-token"
INVENTORY_DEVICES_URL = f"{settings.inventory_service_url}/devices"


def _fake_inventory(router, devices: list[dict], total) -> list[httpx.Request]:
    """Serve `devices` from inventory's GET /devices by `skip` and `limit`, reporting
    `total` (left out of the body when it is the string "absent"). Returns the list
    the requests are recorded in. A request past MAX_PAGES raises _RunawayPaging,
    which the fetch does not catch, so a loop whose stop is broken fails fast."""
    seen: list[httpx.Request] = []

    def _page(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if len(seen) > MAX_PAGES:
            raise _RunawayPaging(f"request {len(seen)} for the fleet")
        skip = int(request.url.params["skip"])
        limit = int(request.url.params["limit"])
        body = {"items": devices[skip : skip + limit], "skip": skip, "limit": limit}
        if total != "absent":
            body["total"] = total
        return httpx.Response(200, json=body)

    router.get(url__startswith=INVENTORY_DEVICES_URL).mock(side_effect=_page)
    return seen


def _assert_paged_by_500_with_the_callers_token(requests: list[httpx.Request]) -> None:
    for page, sent in enumerate(requests):
        assert sent.method == "GET"
        assert str(sent.url) == f"{INVENTORY_DEVICES_URL}?skip={page * 500}&limit=500"
        assert sent.headers["Authorization"] == CALLER_BEARER
        assert "X-Internal-Token" not in sent.headers
        assert sent.extensions["timeout"] == {
            "connect": 10.0,
            "read": 10.0,
            "write": 10.0,
            "pool": 10.0,
        }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("held", "total"),
    [
        (0, 0),
        (1, 1),
        (499, 499),
        (500, 500),
        (501, 501),
        (1000, 1000),
        (1001, 1001),
        (700, 1200),
        (700, "absent"),
    ],
    ids=[
        "empty",
        "one",
        "one-short-of-a-page",
        "exactly-one-page",
        "one-past-a-page",
        "exactly-two-pages",
        "one-past-two-pages",
        "total-larger-than-held",
        "total-absent",
    ],
)
async def test_fetch_fleet_devices_lists_every_device_inventory_returns(held, total):
    """OPS-REPORT-10: every device inventory returns, in its order, paged by 500 with
    the caller's token. The boundaries are an empty fleet, a page edge on each side,
    and an inventory whose `total` is larger than what it holds or absent: there a
    short page is the only sign the list is done (a `total` of any other kind is
    refused, as the next tests pin). A fetch that stopped
    early lists too few devices; one that never stopped reaches the 100,000 stop and
    returns no list, or, with that stop broken too, raises _RunawayPaging. Each request
    is also checked for a 10 second timeout and for no `X-Internal-Token` header; those
    two are pinned as built (the spec's upstream table lists the timeout), and no
    OPS-REPORT rule states them."""
    devices = [_inventory_device(uuid.uuid4(), f"dev-{i:04d}") for i in range(held)]
    with respx.mock(assert_all_called=False) as router:
        requests = _fake_inventory(router, devices, total)
        result = await fetch_fleet_devices(CALLER_BEARER)

    assert result == devices
    assert len(requests) >= max(1, -(-held // 500))
    _assert_paged_by_500_with_the_callers_token(requests)


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [500, 1000], ids=["one-page", "two-pages"])
async def test_fetch_fleet_devices_takes_no_extra_request_at_a_multiple_of_500_in_total(held):
    """OPS-REPORT-10: a fleet whose size is an exact multiple of 500, reported in
    `total`, takes no extra request. The request after the last full page would be
    answered 503, which nulls the fleet, so a fetch that asked for it lists nothing."""
    devices = [_inventory_device(uuid.uuid4(), f"dev-{i:04d}") for i in range(held)]
    answers = [
        httpx.Response(200, json={"items": devices[skip : skip + 500], "total": held})
        for skip in range(0, held, 500)
    ] + [httpx.Response(503, json={"detail": "down"})]
    with respx.mock(assert_all_called=False) as router:
        route = router.get(url__startswith=INVENTORY_DEVICES_URL).mock(side_effect=answers)
        result = await fetch_fleet_devices(CALLER_BEARER)

    assert result == devices
    assert route.call_count == held // 500


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("total", "pages", "listed"),
    [
        (300, 1, 500),
        (500, 1, 500),
        (501, 2, 1000),
        (0, 1, 500),
    ],
    ids=[
        "total-below-the-first-page",
        "total-at-the-first-page",
        "total-one-past",
        "total-zero",
    ],
)
async def test_fetch_fleet_devices_stops_once_the_devices_held_reach_an_integer_total(
    total, pages, listed
):
    """OPS-REPORT-10: with a JSON integer `total`, the fetch stops after the page that
    brings the devices held to at least `total`, even when inventory holds more (1,000
    here) and the page is full; the devices past that page are not asked for. Zero is
    a JSON integer too, so it stops the fetch after the first page."""
    devices = [_inventory_device(uuid.uuid4(), f"dev-{i:04d}") for i in range(1000)]
    with respx.mock(assert_all_called=False) as router:
        requests = _fake_inventory(router, devices, total)
        result = await fetch_fleet_devices(CALLER_BEARER)

    assert result == devices[:listed]
    assert len(requests) == pages
    _assert_paged_by_500_with_the_callers_token(requests)


@pytest.mark.asyncio
async def test_fetch_fleet_devices_takes_its_bound_from_the_shared_constant(monkeypatch):
    """Issue #1991: the fleet fetch's page bound is herd_common's `LIST_WALK_MAX_PAGES`,
    the one place it is set. With it set to 3, an inventory answering full pages with
    no `total` gets exactly 3 requests and the fleet is None; a bound of the site's own
    (a local `range(200)`) makes request 4, which raises _RunawayPaging."""
    from herd_common import upstream_body

    monkeypatch.setattr(upstream_body, "LIST_WALK_MAX_PAGES", 3)
    page = [_inventory_device(uuid.uuid4(), f"dev-{i:03d}") for i in range(500)]
    with respx.mock(assert_all_called=False) as router:
        requests: list[httpx.Request] = []

        def _full_page(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if len(requests) > 3:
                raise _RunawayPaging(f"request {len(requests)} past the shared bound of 3")
            return httpx.Response(200, json={"items": page})

        router.get(url__startswith=INVENTORY_DEVICES_URL).mock(side_effect=_full_page)
        result = await fetch_fleet_devices(CALLER_BEARER)

    assert result is None
    assert len(requests) == 3
    _assert_paged_by_500_with_the_callers_token(requests)


@pytest.mark.asyncio
async def test_fetch_fleet_devices_stops_at_100_000_devices():
    """OPS-REPORT-10's "stopping at 100,000": an inventory that answers a full page to
    every request and never reports a total gets exactly 200 requests, the last at
    skip 99,500. What the fetch then returns is pinned by the test below. Each request
    is checked as in the test above, its 10 second timeout and the absence of
    `X-Internal-Token` pinned as built, with no OPS-REPORT rule stating them."""
    page = [_inventory_device(uuid.uuid4(), f"dev-{i:03d}") for i in range(500)]
    with respx.mock(assert_all_called=False) as router:
        requests: list[httpx.Request] = []

        def _full_page(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if len(requests) > MAX_PAGES + 1:
                raise _RunawayPaging(f"request {len(requests)} for the fleet")
            return httpx.Response(200, json={"items": page})

        router.get(url__startswith=INVENTORY_DEVICES_URL).mock(side_effect=_full_page)
        await fetch_fleet_devices(CALLER_BEARER)

    assert len(requests) == MAX_PAGES
    _assert_paged_by_500_with_the_callers_token(requests)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("last_page_size", "total", "nulled"),
    [
        (500, "absent", True),
        (500, 100_001, True),
        (500, 100_000, False),
        (499, "absent", False),
    ],
    ids=[
        "full-no-total",
        "full-short-of-total",
        "full-reaches-total",
        "short-no-total",
    ],
)
async def test_the_200th_page_nulls_the_fleet_only_when_full_and_short_of_an_integer_total(
    last_page_size, total, nulled
):
    """OPS-REPORT-10's cap: inventory answers 199 full pages, then a 200th of
    `last_page_size` devices, with the given `total` (left out when "absent"). When the
    200th page is full and does not reach a JSON integer `total` the fetch returns None,
    the value it returns when inventory cannot answer; when the 200th page is short, or
    reaches `total`, it returns every device. Either way it makes exactly 200 requests
    (a 201st raises _RunawayPaging)."""
    held = (MAX_PAGES - 1) * 500 + last_page_size
    devices = [_inventory_device(uuid.UUID(int=i + 1), f"dev-{i}") for i in range(held)]
    with respx.mock(assert_all_called=False) as router:
        requests: list[httpx.Request] = []

        def _page(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if len(requests) > MAX_PAGES:
                raise _RunawayPaging(f"request {len(requests)} for the fleet")
            skip = int(request.url.params["skip"])
            body: dict = {"items": devices[skip : skip + 500]}
            if total != "absent":
                body["total"] = total
            return httpx.Response(200, json=body)

        router.get(url__startswith=INVENTORY_DEVICES_URL).mock(side_effect=_page)
        result = await fetch_fleet_devices(CALLER_BEARER)

    assert len(requests) == MAX_PAGES
    if nulled:
        assert result is None
    else:
        assert result == devices


# --- issue #2021: the walk counts distinct devices ---


@pytest.mark.asyncio
@pytest.mark.parametrize("total", [1000, "absent"], ids=["two-pages", "absent"])
async def test_an_inventory_that_repeats_its_first_page_is_a_null_fleet(caplog, total):
    """OPS-REPORT-10: an inventory that ignores `skip` and answers page 1 again, with a
    `total` of two pages, used to end the walk with page 1 listed twice and page 2 never
    read. A repeat is dropped and never counted toward `total`, so the walk never ends
    by it, and the fleet is None at the page bound."""
    page = [_inventory_device(uuid.uuid4(), f"dev-{i:03d}") for i in range(500)]
    body: dict = {"items": page}
    if total != "absent":
        body["total"] = total
    with respx.mock(assert_all_called=False) as router:
        route = router.get(url__startswith=INVENTORY_DEVICES_URL).mock(
            return_value=httpx.Response(200, json=body)
        )
        assert await fetch_fleet_devices(CALLER_BEARER) is None
    assert route.call_count == MAX_PAGES
    assert "aborted after 500 devices" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [700, 1000, 1200], ids=["short-page", "two-full", "three-pages"])
@pytest.mark.parametrize("created", [1, 3, 500], ids=["one", "three", "a-whole-page"])
async def test_devices_created_during_the_walk_repeat_none_and_hide_none(held, created):
    """Why a repeat is dropped, not refused: inventory lists newest first, so devices
    created between two pages push the rest back and the next page repeats rows. Every
    device held when the walk began is listed, once, in order; before issue #2021 the
    pushed ones were listed twice."""
    devices = [_inventory_device(uuid.uuid4(), f"dev-{i:04d}") for i in range(held)]
    newer = [_inventory_device(uuid.uuid4(), f"new-{i:04d}") for i in range(created)]
    asked = 0

    def _page(request: httpx.Request) -> httpx.Response:
        nonlocal asked
        asked += 1
        assert asked <= 6, "the walk did not end"
        now = devices if asked == 1 else newer + devices
        skip = int(request.url.params["skip"])
        return httpx.Response(200, json={"items": now[skip : skip + 500], "total": len(now)})

    with respx.mock(assert_all_called=False) as router:
        router.get(url__startswith=INVENTORY_DEVICES_URL).mock(side_effect=_page)
        assert await fetch_fleet_devices(CALLER_BEARER) == devices


@pytest.mark.asyncio
async def test_an_entry_without_a_usable_id_is_kept_but_not_counted_toward_total():
    """OPS-REPORT-10's lenient entries: 499 devices and one entry with no usable id are a
    full page with a `total` of 500. The walk has read 499 distinct ids, so it asks once
    more, and hands every entry on for the section to skip and warn about."""
    devices = [_inventory_device(uuid.uuid4(), f"dev-{i:04d}") for i in range(499)]
    devices.insert(7, {"id": None, "name": "odd"})
    with respx.mock(assert_all_called=False) as router:
        requests = _fake_inventory(router, devices, 500)
        assert await fetch_fleet_devices(CALLER_BEARER) == devices
    assert len(requests) == 2


# Issue #1977: a `total` that is present but is not a non-negative JSON integer. Each
# would have ended the walk after the first full page (a boolean reads as 1 or 0, a
# negative number is below any count) or been ignored; now each makes the page
# unusable, like a missing `items` list.
UNUSABLE_TOTALS = {
    "true": True,
    "false": False,
    "minus-one": -1,
    "with-a-fraction": 500.0,
    "string": "500",
    "null": None,
    "list": [500],
    "object": {"total": 500},
}


def _unusable_answer_reasons(caplog) -> list[str]:
    return [
        r.__dict__.get("reason")
        for r in caplog.records
        if r.__dict__.get("action") == "fleet_inventory_answer_unusable"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("total", UNUSABLE_TOTALS.values(), ids=UNUSABLE_TOTALS.keys())
async def test_a_total_that_is_not_a_non_negative_integer_makes_the_fleet_unusable(caplog, total):
    """OPS-REPORT-10 and OPS-REPORT-11: inventory holds 1,000 devices and answers a
    full first page with this `total`. The fetch returns None after that one request
    (no second page asked for, no partial fleet) and logs the unusable-answer warning
    with reason `wrong_field`."""
    caplog.set_level("DEBUG")
    devices = [_inventory_device(uuid.uuid4(), f"dev-{i:04d}") for i in range(1000)]
    with respx.mock(assert_all_called=False) as router:
        requests = _fake_inventory(router, devices, total)
        result = await fetch_fleet_devices(CALLER_BEARER)

    assert result is None
    assert len(requests) == 1
    assert _unusable_answer_reasons(caplog) == ["wrong_field"]


@pytest.mark.asyncio
@pytest.mark.parametrize("total", [True, -1], ids=["true", "minus-one"])
async def test_a_later_page_with_an_unusable_total_makes_the_fleet_unusable(caplog, total):
    """Every page's `total` is checked, not only the first: a first page with an
    honest `total` of 1,000 and a second page with this one returns None after the
    two requests, never the 1,000 devices the two pages held."""
    caplog.set_level("DEBUG")
    devices = [_inventory_device(uuid.uuid4(), f"dev-{i:04d}") for i in range(1000)]
    answers = [
        httpx.Response(200, json={"items": devices[:500], "total": 1000}),
        httpx.Response(200, json={"items": devices[500:], "total": total}),
    ]
    with respx.mock(assert_all_called=False) as router:
        route = router.get(url__startswith=INVENTORY_DEVICES_URL).mock(side_effect=answers)
        result = await fetch_fleet_devices(CALLER_BEARER)

    assert result is None
    assert route.call_count == 2
    assert _unusable_answer_reasons(caplog) == ["wrong_field"]


@pytest.mark.asyncio
async def test_fetch_fleet_devices_none_on_non_200():
    with patch("httpx.AsyncClient") as mock_client_cls:
        instance = mock_client_cls.return_value.__aenter__.return_value
        instance.get = AsyncMock(return_value=httpx.Response(503, text="down"))
        assert await fetch_fleet_devices("Bearer tok") is None


@pytest.mark.asyncio
async def test_fetch_fleet_devices_none_on_unreachable():
    with patch("httpx.AsyncClient") as mock_client_cls:
        instance = mock_client_cls.return_value.__aenter__.return_value
        instance.get = AsyncMock(side_effect=httpx.ConnectError("boom"))
        assert await fetch_fleet_devices("Bearer tok") is None


# --- CSV ---


def _report_with_fleet(fleet: FleetSection | None) -> UtilizationReport:
    return UtilizationReport(
        window_start=WINDOW_START,
        window_end=WINDOW_END,
        total_hours=0.0,
        total_reservations=0,
        by_user=[],
        by_device=[],
        fleet=fleet,
    )


def test_report_to_csv_fleet_section():
    fleet = FleetSection(
        device_count=2,
        idle_device_count=1,
        window_hours=24.0,
        total_reserved_hours=6.0,
        utilization_pct=12.5,
        devices=[
            FleetDeviceBucket(
                device_id=DEVICE_X,
                name="sw, with comma",
                status="AVAILABLE",
                reservation_count=1,
                hours=6.0,
                utilization_pct=25.0,
            ),
            FleetDeviceBucket(
                device_id=DEVICE_Y,
                name="sw-b",
                status="MAINTENANCE",
                reservation_count=0,
                hours=0.0,
                utilization_pct=0.0,
            ),
        ],
    )
    body = report_to_csv(_report_with_fleet(fleet), "fleet")
    lines = body.splitlines()
    assert lines[0] == "device_id,name,status,hours,utilization_pct,reservation_count"
    assert lines[1] == f'{DEVICE_X},"sw, with comma",AVAILABLE,6.0000,25.00,1'
    assert lines[2] == f"{DEVICE_Y},sw-b,MAINTENANCE,0.0000,0.00,0"


def test_report_to_csv_fleet_requires_populated_section():
    with pytest.raises(ValueError, match="fleet section is not populated on this report"):
        report_to_csv(_report_with_fleet(None), "fleet")


def test_report_to_csv_fleet_section_neutralizes_formula_trigger_in_device_name():
    """issue #910: name is the admin-written device name (free text); status
    is a fixed enumeration and stays unquoted."""
    fleet = FleetSection(
        device_count=1,
        idle_device_count=0,
        window_hours=24.0,
        total_reserved_hours=6.0,
        utilization_pct=25.0,
        devices=[
            FleetDeviceBucket(
                device_id=DEVICE_X,
                name='=HYPERLINK("http://evil")',
                status="AVAILABLE",
                reservation_count=1,
                hours=6.0,
                utilization_pct=25.0,
            ),
        ],
    )
    body = report_to_csv(_report_with_fleet(fleet), "fleet")
    lines = body.splitlines()
    assert lines[1] == f'{DEVICE_X},"\'=HYPERLINK(""http://evil"")",AVAILABLE,6.0000,25.00,1'


# --- routes ---

TEST_DATABASE_URL = "sqlite+aiosqlite:///:memory:"
route_engine = create_async_engine(TEST_DATABASE_URL, echo=False)
RouteSessionLocal = async_sessionmaker(route_engine, expire_on_commit=False)


async def override_get_db():
    async with RouteSessionLocal() as session:
        yield session


def override_bearer():
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials="fake-token")


@pytest.fixture
async def route_db():
    async with route_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with route_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
async def admin_client(route_db):
    admin_payload = {"sub": str(USER_A), "username": "adminuser", "role": "admin"}
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user_payload] = lambda: admin_payload
    app.dependency_overrides[require_admin] = lambda: admin_payload
    app.dependency_overrides[bearer_scheme] = override_bearer
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


async def _seed_route_reservation(status: ReservationStatus) -> None:
    async with RouteSessionLocal() as session:
        session.add(
            _reservation(
                [DEVICE_X],
                WINDOW_START + timedelta(hours=1),
                WINDOW_START + timedelta(hours=5),
                status=status,
            )
        )
        await session.commit()


def _window_params(**extra) -> dict:
    return {"start": WINDOW_START.isoformat(), "end": WINDOW_END.isoformat(), **extra}


@pytest.mark.asyncio
async def test_report_route_fleet_defaults_count_active(admin_client):
    await _seed_route_reservation(ReservationStatus.ACTIVE)
    devices = [_inventory_device(DEVICE_X, "sw-a"), _inventory_device(DEVICE_Y, "sw-b")]
    with patch(
        "app.routers.reservations.fetch_fleet_devices",
        new=AsyncMock(return_value=devices),
    ):
        resp = await admin_client.get("/reports/utilization", params=_window_params())
    assert resp.status_code == 200
    data = resp.json()
    # Legacy default (COMPLETED only) sees nothing; fleet default counts ACTIVE.
    assert data["total_hours"] == 0.0
    fleet = data["fleet"]
    assert fleet["device_count"] == 2
    assert fleet["idle_device_count"] == 1
    assert fleet["devices"][0]["device_id"] == str(DEVICE_X)
    assert fleet["devices"][0]["hours"] == pytest.approx(4.0)


@pytest.mark.asyncio
async def test_report_route_fleet_null_when_inventory_unreachable(admin_client):
    with patch(
        "app.routers.reservations.fetch_fleet_devices",
        new=AsyncMock(return_value=None),
    ):
        resp = await admin_client.get("/reports/utilization", params=_window_params())
    assert resp.status_code == 200
    assert resp.json()["fleet"] is None


@pytest.mark.asyncio
async def test_csv_route_fleet_section(admin_client):
    await _seed_route_reservation(ReservationStatus.COMPLETED)
    with patch(
        "app.routers.reservations.fetch_fleet_devices",
        new=AsyncMock(return_value=[_inventory_device(DEVICE_X, "sw-a")]),
    ):
        resp = await admin_client.get(
            "/reports/utilization.csv", params=_window_params(section="fleet")
        )
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/csv")
    assert "utilization-fleet-" in resp.headers["content-disposition"]
    lines = resp.text.splitlines()
    assert lines[0] == "device_id,name,status,hours,utilization_pct,reservation_count"
    assert lines[1].startswith(f"{DEVICE_X},sw-a,AVAILABLE,4.0000,")


@pytest.mark.asyncio
async def test_csv_route_fleet_503_when_inventory_unreachable(admin_client):
    with patch(
        "app.routers.reservations.fetch_fleet_devices",
        new=AsyncMock(return_value=None),
    ):
        resp = await admin_client.get(
            "/reports/utilization.csv", params=_window_params(section="fleet")
        )
    assert resp.status_code == 503
    assert resp.json()["detail"] == "Inventory service is unreachable"


@pytest.mark.asyncio
async def test_csv_route_other_sections_skip_inventory_fetch(admin_client):
    await _seed_route_reservation(ReservationStatus.COMPLETED)
    fetch = AsyncMock(return_value=None)
    with patch("app.routers.reservations.fetch_fleet_devices", new=fetch):
        resp = await admin_client.get(
            "/reports/utilization.csv", params=_window_params(section="user")
        )
    assert resp.status_code == 200
    fetch.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["json", "csv"])
async def test_a_fleet_past_the_200_page_cap_is_null_like_an_unreachable_inventory(
    admin_client, route
):
    """OPS-REPORT-10's cap through both routes, with respx as inventory: every request
    gets a full page and no `total`. After 200 requests the JSON report answers 200
    with `fleet` null (OPS-REPORT-11) and the fleet CSV answers 503 `Inventory service
    is unreachable` (OPS-REPORT-14), as when inventory cannot answer. A request past
    the 200th raises _RunawayPaging, so a fetch with no stop fails fast."""
    page = [_inventory_device(uuid.uuid4(), f"dev-{i:03d}") for i in range(500)]
    with respx.mock(assert_all_called=False) as router:
        requests: list[httpx.Request] = []

        def _full_page(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if len(requests) > MAX_PAGES:
                raise _RunawayPaging(f"request {len(requests)} for the fleet")
            return httpx.Response(200, json={"items": page})

        inventory = router.get(url__startswith=INVENTORY_DEVICES_URL).mock(side_effect=_full_page)
        router.get(url__startswith=f"{settings.execution_service_url}/runs").mock(
            return_value=httpx.Response(200, json={"total": 0})
        )
        if route == "json":
            resp = await admin_client.get(
                "/reports/utilization",
                params=_window_params(),
                headers={"Authorization": CALLER_BEARER},
            )
        else:
            resp = await admin_client.get(
                "/reports/utilization.csv",
                params=_window_params(section="fleet"),
                headers={"Authorization": CALLER_BEARER},
            )

    assert inventory.call_count == MAX_PAGES
    if route == "json":
        assert resp.status_code == 200, resp.text
        assert resp.json()["fleet"] is None
    else:
        assert resp.status_code == 503
        assert resp.json()["detail"] == "Inventory service is unreachable"


# --- Issue #1577: a 200 whose body the report cannot use -----------------------------

EXECUTION_RUNS_URL = f"{settings.execution_service_url}/runs"

# Inventory bodies that are not an object holding an `items` list
# (`PaginatedDeviceResponse`): each was a 500, or a fleet of 0 devices (`null`, an
# `items` string), before #1577.
BAD_FLEET_PAGES = {
    **EVERY_BAD_BODY,
    **objects({}, {"items": None}, {"items": "ab"}, {"items": 5}, {"items": {"id": "x"}}),
}
# Execution bodies that are not an object, each a 500 before #1577, and objects whose
# `total` is not a JSON integer at or above 0, a negative one counted before #1990.
BAD_RUN_COUNTS = {
    **EVERY_BAD_BODY,
    **objects({"total": -1}, {"total": True}, {"total": "5"}, {"total": 5.0}, {}),
}


async def _report(admin_client, route: str):
    if route == "json":
        return await admin_client.get(
            "/reports/utilization",
            params=_window_params(),
            headers={"Authorization": CALLER_BEARER},
        )
    return await admin_client.get(
        "/reports/utilization.csv",
        params=_window_params(section="fleet"),
        headers={"Authorization": CALLER_BEARER},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["json", "csv"])
@pytest.mark.parametrize("body", BAD_FLEET_PAGES.values(), ids=BAD_FLEET_PAGES.keys())
async def test_an_inventory_page_the_report_cannot_use_is_like_an_unreachable_inventory(
    admin_client, caplog, route, body
):
    """OPS-REPORT-11 and OPS-REPORT-14: the JSON report answers 200 with `fleet` null
    and the fleet CSV answers 503 `Inventory service is unreachable`."""
    caplog.set_level("DEBUG")
    with respx.mock(assert_all_called=False) as router:
        inventory = router.get(url__startswith=INVENTORY_DEVICES_URL).mock(
            return_value=answer(200, body)
        )
        router.get(url__startswith=EXECUTION_RUNS_URL).mock(
            return_value=httpx.Response(200, json={"total": 3})
        )
        resp = await _report(admin_client, route)
    assert inventory.call_count == 1
    if route == "json":
        assert resp.status_code == 200, resp.text
        assert resp.json()["fleet"] is None
        assert resp.json()["execution_run_count"] == 3
    else:
        assert resp.status_code == 503
        assert resp.json()["detail"] == "Inventory service is unreachable"
    assert_nothing_leaked(resp.text, caplog.text)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["json", "csv"])
@pytest.mark.parametrize("total", [True, False, -1], ids=["true", "false", "minus-one"])
async def test_a_full_page_with_an_unusable_total_nulls_the_fleet_through_the_routes(
    admin_client, route, total
):
    """Issue #1977 through both routes, with respx as inventory: a full first page of
    a 1,000-device inventory with this `total` gives the JSON report `fleet` null
    (OPS-REPORT-11) and the fleet CSV 503 `Inventory service is unreachable`
    (OPS-REPORT-14), never a fleet of the first 500 devices."""
    devices = [_inventory_device(uuid.uuid4(), f"dev-{i:04d}") for i in range(1000)]
    with respx.mock(assert_all_called=False) as router:
        requests = _fake_inventory(router, devices, total)
        router.get(url__startswith=EXECUTION_RUNS_URL).mock(
            return_value=httpx.Response(200, json={"total": 0})
        )
        resp = await _report(admin_client, route)
    assert len(requests) == 1
    if route == "json":
        assert resp.status_code == 200, resp.text
        assert resp.json()["fleet"] is None
    else:
        assert resp.status_code == 503
        assert resp.json()["detail"] == "Inventory service is unreachable"


@pytest.mark.asyncio
@pytest.mark.parametrize("body", BAD_RUN_COUNTS.values(), ids=BAD_RUN_COUNTS.keys())
async def test_an_execution_answer_the_report_cannot_use_is_a_null_run_count(
    admin_client, caplog, body
):
    """OPS-REPORT-12: `execution_run_count` is null, and the rest of the report,
    the fleet included, is unaffected."""
    caplog.set_level("DEBUG")
    with respx.mock(assert_all_called=False) as router:
        _fake_inventory(router, [_inventory_device(DEVICE_X, "sw-a")], 1)
        runs = router.get(url__startswith=EXECUTION_RUNS_URL).mock(return_value=answer(200, body))
        resp = await _report(admin_client, "json")
    assert runs.call_count == 2
    assert resp.status_code == 200, resp.text
    assert resp.json()["execution_run_count"] is None
    assert resp.json()["health_poll_run_count"] is None
    assert resp.json()["fleet"]["device_count"] == 1
    assert_nothing_leaked(resp.text, caplog.text)


# --- Issue #1937: the run count leaves out HERD's own polls and device checks --------

RUN_COUNT_TOTAL = 5
POLL_COUNT_TOTAL = 1440


def _runs_by_initiator_filter(seen: list[httpx.Request], fail: str | None = None, how=None):
    """Answer execution's GET /runs by which initiator filter the request carries:
    `exclude` (the headline count) or `polls` (the health-poll count). The one named in
    `fail` answers `how` (an httpx.Response, or an exception to raise)."""

    def _answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        params = request.url.params
        kind = "polls" if params.get_list("initiator") else "exclude"
        if kind == fail:
            if isinstance(how, Exception):
                raise how
            return how
        total = POLL_COUNT_TOTAL if kind == "polls" else RUN_COUNT_TOTAL
        return httpx.Response(200, json={"items": [], "total": total, "skip": 0, "limit": 1})

    return _answer


@pytest.mark.asyncio
async def test_the_report_counts_runs_without_the_polls_and_the_polls_on_their_own(
    admin_client,
):
    """OPS-REPORT-12: `execution_run_count` is execution's total for the window with
    `exclude_initiator=health_poll&exclude_initiator=device_check`, and
    `health_poll_run_count` its total with `initiator=health_poll`, both asked with the
    caller's token over the window in UTC, one run per page."""
    seen: list[httpx.Request] = []
    with respx.mock(assert_all_called=False) as router:
        _fake_inventory(router, [_inventory_device(DEVICE_X, "sw-a")], 1)
        router.get(url__startswith=EXECUTION_RUNS_URL).mock(
            side_effect=_runs_by_initiator_filter(seen)
        )
        resp = await _report(admin_client, "json")
    assert resp.status_code == 200, resp.text
    assert resp.json()["execution_run_count"] == RUN_COUNT_TOTAL
    assert resp.json()["health_poll_run_count"] == POLL_COUNT_TOTAL
    sent = sorted((sorted(r.url.params.multi_items()) for r in seen), key=lambda items: len(items))
    window = [
        ("created_after", WINDOW_START.isoformat()),
        ("created_before", WINDOW_END.isoformat()),
        ("limit", "1"),
    ]
    assert sent == [
        sorted([*window, ("initiator", "health_poll")]),
        sorted(
            [*window, ("exclude_initiator", "health_poll"), ("exclude_initiator", "device_check")]
        ),
    ]
    assert all(r.headers["Authorization"] == CALLER_BEARER for r in seen)
    assert all(str(r.url).startswith(f"{EXECUTION_RUNS_URL}?") for r in seen)


FAILED_COUNT_ANSWERS = {
    "transport": httpx.ConnectError("refused"),
    "non_200": httpx.Response(503, text="down"),
    "not_an_object": httpx.Response(200, json=[1]),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["exclude", "polls"])
@pytest.mark.parametrize("how", FAILED_COUNT_ANSWERS.values(), ids=FAILED_COUNT_ANSWERS.keys())
async def test_each_run_count_is_null_on_its_own_when_execution_cannot_answer_it(
    admin_client, failing, how
):
    """OPS-REPORT-12: each count is null when its own read fails, the other count and
    the rest of the report unaffected."""
    seen: list[httpx.Request] = []
    with respx.mock(assert_all_called=False) as router:
        _fake_inventory(router, [_inventory_device(DEVICE_X, "sw-a")], 1)
        router.get(url__startswith=EXECUTION_RUNS_URL).mock(
            side_effect=_runs_by_initiator_filter(seen, failing, how)
        )
        resp = await _report(admin_client, "json")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert len(seen) == 2
    assert (body["execution_run_count"], body["health_poll_run_count"]) == (
        (None, POLL_COUNT_TOTAL) if failing == "exclude" else (RUN_COUNT_TOTAL, None)
    )
    assert body["fleet"]["device_count"] == 1


# --- issue #2016: one deadline over every page of the fleet walk ---


def _slow_inventory(router, delay: float, full_pages: int) -> list[httpx.Request]:
    """inventory's GET /devices answering every page after `delay` seconds:
    `full_pages` full pages with no `total`, then a short page of one device."""
    import asyncio

    seen: list[httpx.Request] = []
    last = [_inventory_device(uuid.UUID(int=10**9), "dev-last")]

    async def _page(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        await asyncio.sleep(delay)
        index = int(request.url.params["skip"]) // 500
        page = [
            _inventory_device(uuid.UUID(int=index * 500 + i + 1), f"dev-{index}-{i:03d}")
            for i in range(500)
        ]
        return httpx.Response(200, json={"items": page if index < full_pages else last})

    router.get(url__startswith=INVENTORY_DEVICES_URL).mock(side_effect=_page)
    return seen


def test_the_fleet_walk_deadline_is_twenty_seconds():
    """OPS-REPORT-10 (issue #2016): the page bound's 200 pages at 100 ms each."""
    from app.services import reporting_service

    assert reporting_service.FLEET_DEVICE_WALK_DEADLINE_SECONDS == 20.0


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_fleet_walk_past_its_deadline_is_null_never_the_pages_read(monkeypatch, caplog):
    """OPS-REPORT-10 (issue #2016): inventory answers every page, each after 20 ms, and
    the list ends on page 31; with the deadline set to 100 ms the walk is cancelled
    after at most 100 / 20 + 1 = 6 pages (the last one in flight; under load fewer) and
    the fleet is None, as for any other failed read, never the devices of the pages
    read. Without the deadline the walk reads all 31 pages and lists 15,001 devices; a
    walk run again after its deadline reads more than 6."""
    import logging

    from app.services import reporting_service

    monkeypatch.setattr(reporting_service, "FLEET_DEVICE_WALK_DEADLINE_SECONDS", 0.1)
    with caplog.at_level(logging.WARNING), respx.mock(assert_all_called=False) as router:
        requests = _slow_inventory(router, 0.02, full_pages=30)
        result = await fetch_fleet_devices(CALLER_BEARER)

    assert result is None
    assert 1 <= len(requests) <= 6
    assert "was not read within 0.1 seconds" in caplog.text


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_fleet_walk_under_its_deadline_is_unchanged():
    """The control (issue #2016): the same 31 pages answered at once, under the default
    deadline, list every device."""
    with respx.mock(assert_all_called=False) as router:
        requests = _slow_inventory(router, 0, full_pages=30)
        result = await fetch_fleet_devices(CALLER_BEARER)

    assert result is not None and len(result) == 30 * 500 + 1
    assert len(requests) == 31


def test_a_large_fleet_over_every_representable_day_has_its_percentage():
    """With `UTILIZATION_MAX_SPAN_DAYS` 0 a window may be as long as the calendar; that times
    300 devices is longer than a timedelta holds."""
    start = datetime(1, 1, 1, tzinfo=timezone.utc)
    end = datetime(9999, 12, 31, tzinfo=timezone.utc)
    devices = [_inventory_device(uuid.UUID(int=n), f"d{n}") for n in range(300)]
    used = {uuid.UUID(int=n): end - start for n in range(150)}
    section = _build_fleet_section(devices, used, dict.fromkeys(used, 1), start, end)
    assert (section.device_count, section.utilization_pct) == (300, 50.0)
