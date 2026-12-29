"""Unit tests for reservation_service.py and expiration.py (service-layer, no router)."""

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from app.database import Base
from app.models.outbox import OutboxEvent
from app.models.reservation import (
    Reservation,
    ReservationDevice,
    ReservationStatus,
    TopologyType,
)
from app.schemas.reservation import ReservationCreate, ReservationUpdate
from app.services.fork_device_set import DeviceSet
from app.services.reservation_service import (
    ForkMembershipRefused,
    _acquire_device_locks,
    _check_conflicts,
    _create_reservation_fork,
    _create_reservation_fork_best_effort,
    _DeviceGoneFromInventory,
    _fetch_devices,
    _fetch_devices_best_effort,
    _fork_membership_refused,
    _release_exclusive_devices_best_effort,
    _update_device_statuses,
    cancel_reservation,
    create_reservation,
    get_reservation,
    is_fork_membership_refused,
    list_all_reservations,
    list_calendar_reservations,
    list_user_reservations,
    release_reservation,
)
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


async def _outbox(db, subject=None):
    """Return outbox rows (optionally filtered by subject) for assertions."""
    stmt = select(OutboxEvent)
    if subject is not None:
        stmt = stmt.where(OutboxEvent.subject == subject)
    return (await db.execute(stmt.order_by(OutboxEvent.created_at))).scalars().all()


TEST_DATABASE_URL = "sqlite+aiosqlite:///:memory:"
engine = create_async_engine(TEST_DATABASE_URL, echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

USER_ID = uuid.uuid4()
DEVICE_A = uuid.uuid4()
DEVICE_B = uuid.uuid4()


@pytest.fixture(autouse=True)
def _clock():
    """Read the clock when each test starts, never at import (#1561)."""
    global NOW
    NOW = datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


def _make_device(device_id, topology="PHYSICAL", status="AVAILABLE", exclusive=True):
    return {
        "id": str(device_id),
        "name": f"dev-{str(device_id)[:8]}",
        "topology_type": topology,
        "status": status,
        "exclusive": exclusive,
    }


async def _insert_reservation(
    db,
    user_id=None,
    device_ids=None,
    status=ReservationStatus.ACTIVE,
    start_offset_h=1,
    end_offset_h=3,
):
    if user_id is None:
        user_id = USER_ID
    if device_ids is None:
        device_ids = [DEVICE_A]
    res = Reservation(
        user_id=user_id,
        device_ids=[str(d) for d in device_ids],
        topology_type=TopologyType.PHYSICAL,
        purpose="test",
        start_time=NOW + timedelta(hours=start_offset_h),
        end_time=NOW + timedelta(hours=end_offset_h),
        status=status,
    )
    db.add(res)
    await db.commit()
    await db.refresh(res)
    return res


# --- _fetch_devices (issue #314: single POST /devices/batch call) ---


@pytest.mark.asyncio
async def test_fetch_devices_success():
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    # A full device record (issue #1577: every field the create and PATCH checks
    # read must be present and of its declared type).
    mock_resp.json.return_value = {"items": [{**_make_device(DEVICE_A), "name": "dev-a"}]}

    mock_client = AsyncMock()
    mock_client.post.return_value = mock_resp
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with patch("app.services.reservation_service.httpx.AsyncClient", return_value=mock_client):
        result = await _fetch_devices([DEVICE_A], "fake-token")
    assert len(result) == 1
    assert result[0]["name"] == "dev-a"
    mock_client.post.assert_called_once()
    call = mock_client.post.call_args
    assert call.args[0].endswith("/devices/batch")
    assert call.kwargs["json"] == {"device_ids": [str(DEVICE_A)]}
    assert call.kwargs["headers"] == {"Authorization": "Bearer fake-token"}


@pytest.mark.asyncio
async def test_fetch_devices_missing_from_batch_raises_value_error():
    """The batch endpoint omits missing/forbidden ids (issue #250); a
    requested id absent from the response must still reject the whole
    call, preserving the all-or-nothing semantics of the old per-id 404."""
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    # DEVICE_A was requested but is missing from the batch response.
    mock_resp.json.return_value = {"items": []}

    mock_client = AsyncMock()
    mock_client.post.return_value = mock_resp
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with patch("app.services.reservation_service.httpx.AsyncClient", return_value=mock_client):
        with pytest.raises(ValueError, match="not found"):
            await _fetch_devices([DEVICE_A], "fake-token")


@pytest.mark.asyncio
async def test_fetch_devices_partial_batch_result_raises_value_error():
    """One of two requested devices is missing from the batch response: the
    whole call is rejected, not just the missing device (all-or-nothing)."""
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"items": [_make_device(DEVICE_A)]}

    mock_client = AsyncMock()
    mock_client.post.return_value = mock_resp
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with patch("app.services.reservation_service.httpx.AsyncClient", return_value=mock_client):
        with pytest.raises(ValueError, match="not found"):
            await _fetch_devices([DEVICE_A, DEVICE_B], "fake-token")


@pytest.mark.asyncio
async def test_fetch_devices_server_error_raises():
    mock_resp = MagicMock()
    mock_resp.status_code = 500
    mock_resp.raise_for_status.side_effect = Exception("Server Error")

    mock_client = AsyncMock()
    mock_client.post.return_value = mock_resp
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with patch("app.services.reservation_service.httpx.AsyncClient", return_value=mock_client):
        with pytest.raises(Exception, match="Server Error"):
            await _fetch_devices([DEVICE_A], "fake-token")


# --- _check_conflicts ---


@pytest.mark.asyncio
async def test_check_conflicts_no_overlap():
    async with TestSessionLocal() as db:
        await _insert_reservation(db, start_offset_h=1, end_offset_h=3)
        # Check a non-overlapping window
        conflicts = await _check_conflicts(
            db,
            [DEVICE_A],
            NOW + timedelta(hours=5),
            NOW + timedelta(hours=7),
        )
        assert conflicts == []


@pytest.mark.asyncio
async def test_check_conflicts_with_overlap():
    async with TestSessionLocal() as db:
        await _insert_reservation(db, start_offset_h=1, end_offset_h=3)
        conflicts = await _check_conflicts(
            db,
            [DEVICE_A],
            NOW + timedelta(hours=2),
            NOW + timedelta(hours=4),
        )
        assert len(conflicts) == 1


@pytest.mark.asyncio
async def test_check_conflicts_exclude_id():
    async with TestSessionLocal() as db:
        res = await _insert_reservation(db, start_offset_h=1, end_offset_h=3)
        # Same window but excluding the reservation itself
        conflicts = await _check_conflicts(
            db,
            [DEVICE_A],
            NOW + timedelta(hours=1),
            NOW + timedelta(hours=3),
            exclude_id=res.id,
        )
        assert conflicts == []


@pytest.mark.asyncio
async def test_check_conflicts_exclusive_filter():
    async with TestSessionLocal() as db:
        await _insert_reservation(db, device_ids=[DEVICE_A], start_offset_h=1, end_offset_h=3)
        # Only check DEVICE_B as exclusive; DEVICE_A is not in the exclusive set
        conflicts = await _check_conflicts(
            db,
            [DEVICE_A],
            NOW + timedelta(hours=1),
            NOW + timedelta(hours=3),
            exclusive_device_ids={str(DEVICE_B)},
        )
        assert conflicts == []


@pytest.mark.asyncio
async def test_check_conflicts_cancelled_not_conflicting():
    async with TestSessionLocal() as db:
        await _insert_reservation(db, status=ReservationStatus.CANCELLED)
        conflicts = await _check_conflicts(
            db,
            [DEVICE_A],
            NOW + timedelta(hours=1),
            NOW + timedelta(hours=3),
        )
        assert conflicts == []


@pytest.mark.asyncio
async def test_check_conflicts_pending_provision_visible():
    """A PENDING_PROVISION reservation must be seen by a concurrent create's
    conflict check; this is the race-closing invariant the join rows preserve."""
    async with TestSessionLocal() as db:
        await _insert_reservation(
            db,
            device_ids=[DEVICE_A],
            status=ReservationStatus.PENDING_PROVISION,
            start_offset_h=1,
            end_offset_h=3,
        )
        conflicts = await _check_conflicts(
            db,
            [DEVICE_A],
            NOW + timedelta(hours=1),
            NOW + timedelta(hours=3),
            exclusive_device_ids={str(DEVICE_A)},
        )
        assert conflicts == [DEVICE_A]


@pytest.mark.asyncio
async def test_check_conflicts_distinct_devices_across_reservations():
    """Two overlapping reservations on different devices return each conflicting
    device once (the join query is DISTINCT)."""
    async with TestSessionLocal() as db:
        await _insert_reservation(db, device_ids=[DEVICE_A], start_offset_h=1, end_offset_h=3)
        await _insert_reservation(db, device_ids=[DEVICE_B], start_offset_h=1, end_offset_h=3)
        conflicts = await _check_conflicts(
            db,
            [DEVICE_A, DEVICE_B],
            NOW + timedelta(hours=1),
            NOW + timedelta(hours=3),
            exclusive_device_ids={str(DEVICE_A), str(DEVICE_B)},
        )
        assert sorted(str(d) for d in conflicts) == sorted([str(DEVICE_A), str(DEVICE_B)])


# --- reservation_devices join table / association proxy ---


@pytest.mark.asyncio
async def test_device_ids_proxy_construct_and_reassign():
    """device_ids round-trips through the join table; reassignment replaces the
    membership set via delete-orphan (no leftover rows)."""
    async with TestSessionLocal() as db:
        res = await _insert_reservation(db, device_ids=[DEVICE_A, DEVICE_B])
        count = (await db.execute(select(func.count()).select_from(ReservationDevice))).scalar()
        assert count == 2
        assert {str(d) for d in res.device_ids} == {str(DEVICE_A), str(DEVICE_B)}

        res.device_ids = [DEVICE_A]
        await db.commit()
        await db.refresh(res)
        count_after = (
            await db.execute(select(func.count()).select_from(ReservationDevice))
        ).scalar()
        assert count_after == 1
        assert [str(d) for d in res.device_ids] == [str(DEVICE_A)]


@pytest.mark.asyncio
async def test_device_ids_readable_after_session_close():
    """Regression for MissingGreenlet: selectin eager-loading + expire_on_commit
    False keeps device_ids readable after the loading session is committed and
    closed (the expiration task and response serialization depend on this)."""
    async with TestSessionLocal() as db:
        await _insert_reservation(db, device_ids=[DEVICE_A, DEVICE_B])

    async with TestSessionLocal() as db:
        loaded = (await db.execute(select(Reservation))).scalars().all()
        await db.commit()

    # Session is closed; reading the proxy must not trigger lazy IO.
    assert {str(d) for d in loaded[0].device_ids} == {str(DEVICE_A), str(DEVICE_B)}


# --- list_calendar_reservations device / visibility filters ---


@pytest.mark.asyncio
async def test_calendar_device_id_filter():
    async with TestSessionLocal() as db:
        await _insert_reservation(db, device_ids=[DEVICE_A])
        window = (NOW, NOW + timedelta(hours=10))
        assert await list_calendar_reservations(db, *window, device_id=DEVICE_B) == []
        match = await list_calendar_reservations(db, *window, device_id=DEVICE_A)
        assert len(match) == 1


@pytest.mark.asyncio
async def test_calendar_visibility_subset_and_empty_set():
    async with TestSessionLocal() as db:
        await _insert_reservation(db, device_ids=[DEVICE_A, DEVICE_B])
        window = (NOW, NOW + timedelta(hours=10))
        # Not every device is visible -> excluded.
        assert (
            await list_calendar_reservations(db, *window, visible_device_ids={str(DEVICE_A)}) == []
        )
        # All devices visible -> included.
        all_visible = await list_calendar_reservations(
            db, *window, visible_device_ids={str(DEVICE_A), str(DEVICE_B)}
        )
        assert len(all_visible) == 1
        # Empty visible set -> nothing is all-visible.
        assert await list_calendar_reservations(db, *window, visible_device_ids=set()) == []


# --- list_calendar_reservations: the half-open window, visibility, order (issue #1533) ---

# A fixed UTC window, far from "now", so nothing here depends on the clock.
_WIN_START = datetime(2031, 3, 10, 12, 0, tzinfo=timezone.utc)
_WIN_END = _WIN_START + timedelta(hours=10)
_US = timedelta(microseconds=1)
_OTHER_USER = uuid.uuid4()
DEVICE_C = uuid.uuid4()


async def _insert_window_row(db, start, end, *, status, user_id=USER_ID, device_ids=None):
    res = Reservation(
        user_id=user_id,
        device_ids=[str(d) for d in (device_ids if device_ids is not None else [DEVICE_A])],
        topology_type=TopologyType.PHYSICAL,
        purpose="window",
        start_time=start,
        end_time=end,
        status=status,
    )
    db.add(res)
    await db.commit()
    await db.refresh(res)
    return res.id


# (label, start, end, overlaps [_WIN_START, _WIN_END)). Every start differs, so the
# expected order is total.
_WINDOW_CASES = [
    ("contains_the_window", _WIN_START - timedelta(hours=5), _WIN_END + timedelta(hours=5), True),
    ("ends_one_us_after_range_start", _WIN_START - timedelta(hours=3), _WIN_START + _US, True),
    (
        "straddles_range_start",
        _WIN_START - timedelta(hours=1),
        _WIN_START + timedelta(hours=1),
        True,
    ),
    ("starts_at_range_start", _WIN_START, _WIN_START + timedelta(hours=2), True),
    ("inside", _WIN_START + timedelta(hours=3), _WIN_START + timedelta(hours=4), True),
    ("ends_at_range_end", _WIN_START + timedelta(hours=7), _WIN_END, True),
    ("straddles_range_end", _WIN_END - timedelta(hours=1), _WIN_END + timedelta(hours=1), True),
    ("starts_one_us_before_range_end", _WIN_END - _US, _WIN_END + timedelta(hours=2), True),
    ("ends_at_range_start", _WIN_START - timedelta(hours=2), _WIN_START, False),
    ("starts_at_range_end", _WIN_END, _WIN_END + timedelta(hours=2), False),
    ("entirely_before", _WIN_START - timedelta(hours=8), _WIN_START - timedelta(hours=6), False),
    ("entirely_after", _WIN_END + timedelta(hours=3), _WIN_END + timedelta(hours=4), False),
]


@pytest.mark.asyncio
async def test_calendar_returns_exactly_the_rows_overlapping_the_half_open_window():
    """RES-CAL-1: a row is returned exactly when start_time < range_end and
    end_time > range_start, whatever its status or owner. A row ending exactly at
    range_start and one starting exactly at range_end are outside; rows one
    microsecond inside either bound, straddling either bound, inside, and
    containing the window are in. Every status appears among the overlapping rows
    and two users own them. The answer is compared as a multiset of ids, with no
    status filter and with a filter naming every status; RES-CAL-1 states no
    order, so `test_calendar_orders_by_start_time_under_every_filter` owns it."""
    statuses = list(ReservationStatus)
    ids = {}
    status_of = {}
    async with TestSessionLocal() as db:
        ordered = sorted(_WINDOW_CASES, key=lambda case: case[1], reverse=True)
        for i, (label, start, end, _) in enumerate(ordered):
            status_of[label] = statuses[i % len(statuses)]
            ids[label] = await _insert_window_row(
                db,
                start,
                end,
                status=status_of[label],
                user_id=USER_ID if i % 2 else _OTHER_USER,
            )
        expected_labels = [label for label, _, _, overlaps in _WINDOW_CASES if overlaps]
        expected = [ids[label] for label in expected_labels]
        # Every status is held by at least one row that must come back.
        assert {status_of[label] for label in expected_labels} == set(ReservationStatus)

        unfiltered = await list_calendar_reservations(db, _WIN_START, _WIN_END)
        assert sorted(r.id for r in unfiltered) == sorted(expected)
        every_status = await list_calendar_reservations(
            db, _WIN_START, _WIN_END, status_filter=list(ReservationStatus)
        )
        assert sorted(r.id for r in every_status) == sorted(expected)


@pytest.mark.asyncio
async def test_calendar_visibility_keeps_a_row_only_when_all_its_devices_are_visible():
    """RES-CAL-3 at the query: with DEVICE_A and DEVICE_B visible, a row is kept
    only when every one of its own devices is in the visible set. A row whose
    several devices include exactly one invisible device is dropped, and a row on
    the invisible DEVICE_C alone is dropped without hiding any other row. An
    all-visible row outside the window stays out. The answer is compared as a
    multiset of ids; the order test owns the order. A reservation with no devices
    is left out of this test on purpose: no decision covers whether a non-admin
    sees one."""
    visible = {str(DEVICE_A), str(DEVICE_B)}
    start = _WIN_START + timedelta(hours=1)
    async with TestSessionLocal() as db:
        # Inserted latest start first; each row starts one hour after the previous.
        rows = [
            ("a_and_b", [DEVICE_A, DEVICE_B], True),
            ("a_b_and_invisible_c", [DEVICE_A, DEVICE_B, DEVICE_C], False),
            ("a_only", [DEVICE_A], True),
            ("invisible_c_only", [DEVICE_C], False),
            ("b_only", [DEVICE_B], True),
            ("a_and_invisible_c", [DEVICE_A, DEVICE_C], False),
        ]
        ids = {}
        for offset, (label, devices, _) in reversed(list(enumerate(rows))):
            ids[label] = await _insert_window_row(
                db,
                start + timedelta(hours=offset),
                start + timedelta(hours=offset, minutes=30),
                status=ReservationStatus.ACTIVE,
                device_ids=devices,
            )
        outside = await _insert_window_row(
            db,
            _WIN_END,
            _WIN_END + timedelta(hours=1),
            status=ReservationStatus.ACTIVE,
            device_ids=[DEVICE_A],
        )

        result = await list_calendar_reservations(
            db, _WIN_START, _WIN_END, visible_device_ids=visible
        )
        assert sorted(r.id for r in result) == sorted(ids[label] for label, _, keep in rows if keep)
        assert outside not in {r.id for r in result}
        # The six rows above are in the window: without the visibility filter all come back.
        unfiltered = await list_calendar_reservations(db, _WIN_START, _WIN_END)
        assert sorted(r.id for r in unfiltered) == sorted(ids[label] for label, _, _ in rows)


@pytest.mark.asyncio
async def test_calendar_orders_by_start_time_under_every_filter():
    """The calendar comes back in ascending start_time under each filter shape (no
    filter, a status filter, a device filter, a visibility filter, and all three
    together). No rule states this order, so the test is cited under none.

    Rows are inserted latest start first. On SQLite, with the ORDER BY dropped,
    only the status-filter shape and the all-three shape come back out of
    start_time order; the other three plans happen to return start_time order
    anyway, so they do not discriminate there. Postgres plan order is not
    exercised."""
    statuses = [
        ReservationStatus.PENDING,
        ReservationStatus.ACTIVE,
        ReservationStatus.COMPLETED,
        ReservationStatus.ACTIVE,
        ReservationStatus.PENDING,
        ReservationStatus.CANCELLED,
    ]
    devices = [[DEVICE_A], [DEVICE_A, DEVICE_B], [DEVICE_B], [DEVICE_A], [DEVICE_C], [DEVICE_A]]
    async with TestSessionLocal() as db:
        by_start = []
        for i in reversed(range(len(statuses))):
            rid = await _insert_window_row(
                db,
                _WIN_START + timedelta(hours=i),
                _WIN_START + timedelta(hours=i, minutes=45),
                status=statuses[i],
                device_ids=devices[i],
            )
            by_start.insert(0, (rid, statuses[i], devices[i]))

        def expect(keep):
            return [rid for rid, st, devs in by_start if keep(st, devs)]

        live = [ReservationStatus.ACTIVE, ReservationStatus.PENDING]
        visible = {str(DEVICE_A), str(DEVICE_B)}
        cases = [
            ({}, lambda st, devs: True),
            ({"status_filter": live}, lambda st, devs: st in live),
            ({"device_id": DEVICE_A}, lambda st, devs: DEVICE_A in devs),
            (
                {"visible_device_ids": visible},
                lambda st, devs: {str(d) for d in devs} <= visible,
            ),
            (
                {"status_filter": live, "device_id": DEVICE_A, "visible_device_ids": visible},
                lambda st, devs: (
                    st in live and DEVICE_A in devs and {str(d) for d in devs} <= visible
                ),
            ),
        ]
        for kwargs, keep in cases:
            result = await list_calendar_reservations(db, _WIN_START, _WIN_END, **kwargs)
            expected = expect(keep)
            assert len(expected) >= 2, kwargs
            assert [r.id for r in result] == expected, kwargs


# --- outbox enqueue (issue #21) ---


@pytest.mark.asyncio
async def test_create_reservation_exclusive_enqueues_created_event_in_txn():
    """An immediate exclusive create lands ACTIVE and stages exactly one
    reservation.created outbox row, unpublished, carrying the reservation id and
    an event_id, in the same transaction as the ACTIVE row (issue #21)."""
    async with TestSessionLocal() as db:
        devices = [_make_device(DEVICE_A)]
        data = ReservationCreate(
            device_ids=[DEVICE_A],
            start_time=NOW,
            end_time=NOW + timedelta(hours=3),
        )
        with (
            patch(
                "app.services.reservation_service._fetch_devices",
                new=AsyncMock(return_value=devices),
            ),
            patch("app.services.reservation_service._update_device_statuses", new=AsyncMock()),
            patch(
                "app.services.reservation_service._create_reservation_fork_best_effort",
                new=AsyncMock(),
            ),
        ):
            res = await create_reservation(db, data, USER_ID, "token")
        assert res.status == ReservationStatus.ACTIVE
        rows = await _outbox(db, "herd.reservations.created")
        assert len(rows) == 1
        row = rows[0]
        assert row.published_at is None
        assert row.payload["reservation_id"] == str(res.id)
        assert row.payload["event_id"] == str(row.id)


# --- _update_device_statuses ---


@pytest.mark.asyncio
async def test_update_device_statuses_no_token():
    with patch("app.services.reservation_service.settings") as mock_settings:
        mock_settings.internal_api_token = ""
        await _update_device_statuses([DEVICE_A], "RESERVED")
        # Should return immediately, no httpx calls


@pytest.mark.asyncio
async def test_update_device_statuses_success():
    """One POST to the status batch carries every device (issue #1351)."""
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.raise_for_status = MagicMock(return_value=None)

    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = AsyncMock(return_value=mock_resp)

    with patch("app.services.reservation_service.httpx.AsyncClient", return_value=mock_client):
        await _update_device_statuses([DEVICE_A, DEVICE_B], "RESERVED")
    mock_client.post.assert_awaited_once()
    (url,), kwargs = mock_client.post.call_args
    assert url.endswith("/devices/status/batch")
    assert kwargs["json"] == {"device_ids": [str(DEVICE_A), str(DEVICE_B)], "status": "RESERVED"}


@pytest.mark.asyncio
async def test_update_device_statuses_failure_logged():
    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post.side_effect = Exception("Connection refused")

    with patch("app.services.reservation_service.httpx.AsyncClient", return_value=mock_client):
        # Default behavior: best-effort, does not raise.
        await _update_device_statuses([DEVICE_A], "RESERVED")


@pytest.mark.asyncio
async def test_update_device_statuses_raises_when_requested():
    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post.side_effect = Exception("Connection refused")

    with patch("app.services.reservation_service.httpx.AsyncClient", return_value=mock_client):
        with pytest.raises(RuntimeError, match="inventory status update failed"):
            await _update_device_statuses([DEVICE_A], "RESERVED", raise_on_failure=True)


def _gone(*device_ids) -> httpx.Response:
    """Inventory's status-batch refusal naming devices it has no row for."""
    return httpx.Response(
        404,
        json={
            "detail": {
                "error": "devices_not_found",
                "device_ids": sorted(str(d) for d in device_ids),
            }
        },
        request=httpx.Request("POST", "http://inventory/devices/status/batch"),
    )


def _batch_client(*responses) -> AsyncMock:
    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = AsyncMock(side_effect=list(responses))
    return mock_client


@pytest.mark.asyncio
async def test_update_device_statuses_404_on_release_is_success(caplog):
    """Issue #716: releasing a device inventory no longer has (execution's teardown
    already deleted it, e.g. a dynamic-only booking's materialized device) counts as
    success: no retry-triggering failure, no ERROR log, no second call when every
    listed device is gone."""
    mock_client = _batch_client(_gone(DEVICE_A))
    with (
        patch("app.services.reservation_service.httpx.AsyncClient", return_value=mock_client),
        caplog.at_level("INFO", logger="app.services.reservation_service"),
    ):
        await _update_device_statuses([DEVICE_A], "AVAILABLE", raise_on_failure=True)

    assert mock_client.post.call_count == 1
    assert not [rec for rec in caplog.records if rec.levelname == "ERROR"]


@pytest.mark.asyncio
async def test_update_device_statuses_404_on_reserved_still_raises():
    """A 404 on the RESERVED (booking) direction is a real failure: inventory
    not recognizing a device we are trying to reserve must not be swallowed."""
    mock_resp = MagicMock()
    mock_resp.status_code = 404
    mock_resp.raise_for_status = MagicMock(side_effect=Exception("404 Not Found"))

    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.post = AsyncMock(return_value=mock_resp)

    with patch("app.services.reservation_service.httpx.AsyncClient", return_value=mock_client):
        with pytest.raises(RuntimeError, match="inventory status update failed"):
            await _update_device_statuses([DEVICE_A], "RESERVED", raise_on_failure=True)


@pytest.mark.asyncio
async def test_update_device_statuses_mixed_batch_404_flips_others_once():
    """A release batch naming one device inventory no longer has: inventory refuses
    the whole batch naming it, and the rest is sent once more without it; the 404
    triggers no retry of the whole call."""
    ok = httpx.Response(
        200,
        json={"status": "AVAILABLE", "device_ids": [str(DEVICE_B)]},
        request=httpx.Request("POST", "http://inventory/devices/status/batch"),
    )
    mock_client = _batch_client(_gone(DEVICE_A), ok)
    with patch("app.services.reservation_service.httpx.AsyncClient", return_value=mock_client):
        await _update_device_statuses([DEVICE_A, DEVICE_B], "AVAILABLE", raise_on_failure=True)

    sent = [call.kwargs["json"]["device_ids"] for call in mock_client.post.call_args_list]
    assert sent == [[str(DEVICE_A), str(DEVICE_B)], [str(DEVICE_B)]]


# --- _acquire_device_locks ---


@pytest.mark.asyncio
async def test_acquire_device_locks_sqlite_noop():
    async with TestSessionLocal() as db:
        # Should be no-op on SQLite (no pg_advisory_xact_lock)
        await _acquire_device_locks(db, [DEVICE_A, DEVICE_B])


# --- create_reservation ---


@pytest.mark.asyncio
async def test_create_reservation_success():
    async with TestSessionLocal() as db:
        devices = [_make_device(DEVICE_A)]
        data = ReservationCreate(
            device_ids=[DEVICE_A],
            start_time=NOW,
            end_time=NOW + timedelta(hours=3),
        )
        with (
            patch(
                "app.services.reservation_service._fetch_devices",
                new=AsyncMock(return_value=devices),
            ),
            patch("app.services.reservation_service._update_device_statuses", new=AsyncMock()),
        ):
            res = await create_reservation(db, data, USER_ID, "token", username="testuser")
        assert res.status == ReservationStatus.ACTIVE
        assert res.owner_name == "testuser"
        assert res.topology_type == TopologyType.PHYSICAL


@pytest.mark.asyncio
async def test_create_reservation_future_is_pending_and_defers_provisioning():
    """A booking more than the start-grace ahead is created PENDING with no
    immediate provisioning: no inventory flip, no fork, no reservation.created
    (issue #132). The expiration task provisions it at start_time."""
    async with TestSessionLocal() as db:
        devices = [_make_device(DEVICE_A)]
        data = ReservationCreate(
            device_ids=[DEVICE_A],
            start_time=NOW + timedelta(hours=1),
            end_time=NOW + timedelta(hours=3),
        )
        update_mock = AsyncMock()
        fork_mock = AsyncMock()
        with (
            patch(
                "app.services.reservation_service._fetch_devices",
                new=AsyncMock(return_value=devices),
            ),
            patch("app.services.reservation_service._update_device_statuses", new=update_mock),
            patch(
                "app.services.reservation_service._create_reservation_fork_best_effort",
                new=fork_mock,
            ),
        ):
            res = await create_reservation(db, data, USER_ID, "token")
        assert res.status == ReservationStatus.PENDING
        update_mock.assert_not_called()
        fork_mock.assert_not_awaited()
        # A deferred PENDING booking stages no event: emission semantics unchanged.
        assert await _outbox(db) == []


@pytest.mark.asyncio
async def test_create_reservation_future_skips_now_availability_check():
    """A future booking is gated by conflict detection, not current device status:
    a device that is RESERVED right now can still be scheduled for a later window
    (issue #132)."""
    async with TestSessionLocal() as db:
        devices = [_make_device(DEVICE_A, status="RESERVED")]
        data = ReservationCreate(
            device_ids=[DEVICE_A],
            start_time=NOW + timedelta(hours=1),
            end_time=NOW + timedelta(hours=3),
        )
        with patch(
            "app.services.reservation_service._fetch_devices", new=AsyncMock(return_value=devices)
        ):
            res = await create_reservation(db, data, USER_ID, "token")
        assert res.status == ReservationStatus.PENDING


@pytest.mark.asyncio
async def test_create_reservation_inventory_unreachable():
    async with TestSessionLocal() as db:
        data = ReservationCreate(
            device_ids=[DEVICE_A],
            start_time=NOW + timedelta(hours=1),
            end_time=NOW + timedelta(hours=3),
        )
        with patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(side_effect=RuntimeError("Connection refused")),
        ):
            with pytest.raises(RuntimeError, match="Failed to contact"):
                await create_reservation(db, data, USER_ID, "token")


@pytest.mark.asyncio
async def test_create_reservation_device_not_found():
    async with TestSessionLocal() as db:
        data = ReservationCreate(
            device_ids=[DEVICE_A],
            start_time=NOW + timedelta(hours=1),
            end_time=NOW + timedelta(hours=3),
        )
        with patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(side_effect=ValueError("Device not found")),
        ):
            with pytest.raises(ValueError, match="not found"):
                await create_reservation(db, data, USER_ID, "token")


@pytest.mark.asyncio
async def test_create_reservation_mixed_topology():
    async with TestSessionLocal() as db:
        devices = [
            _make_device(DEVICE_A, topology="PHYSICAL"),
            _make_device(DEVICE_B, topology="CLOUD"),
        ]
        data = ReservationCreate(
            device_ids=[DEVICE_A, DEVICE_B],
            start_time=NOW + timedelta(hours=1),
            end_time=NOW + timedelta(hours=3),
        )
        with patch(
            "app.services.reservation_service._fetch_devices", new=AsyncMock(return_value=devices)
        ):
            with pytest.raises(ValueError, match="topology type"):
                await create_reservation(db, data, USER_ID, "token")


@pytest.mark.asyncio
async def test_create_reservation_device_unavailable():
    async with TestSessionLocal() as db:
        devices = [_make_device(DEVICE_A, status="RESERVED")]
        data = ReservationCreate(
            device_ids=[DEVICE_A],
            start_time=NOW,
            end_time=NOW + timedelta(hours=3),
        )
        with patch(
            "app.services.reservation_service._fetch_devices", new=AsyncMock(return_value=devices)
        ):
            with pytest.raises(ValueError, match="not available"):
                await create_reservation(db, data, USER_ID, "token")


@pytest.mark.asyncio
async def test_create_reservation_non_exclusive_reserved_ok():
    """Non-exclusive device with RESERVED status should be allowed."""
    async with TestSessionLocal() as db:
        devices = [_make_device(DEVICE_A, status="RESERVED", exclusive=False)]
        data = ReservationCreate(
            device_ids=[DEVICE_A],
            start_time=NOW,
            end_time=NOW + timedelta(hours=3),
        )
        with (
            patch(
                "app.services.reservation_service._fetch_devices",
                new=AsyncMock(return_value=devices),
            ),
            patch("app.services.reservation_service._update_device_statuses", new=AsyncMock()),
        ):
            res = await create_reservation(db, data, USER_ID, "token")
        assert res.status == ReservationStatus.ACTIVE


@pytest.mark.asyncio
async def test_create_reservation_conflict():
    async with TestSessionLocal() as db:
        # Pre-existing reservation
        await _insert_reservation(db, start_offset_h=1, end_offset_h=3)
        devices = [_make_device(DEVICE_A)]
        data = ReservationCreate(
            device_ids=[DEVICE_A],
            start_time=NOW + timedelta(hours=2),
            end_time=NOW + timedelta(hours=4),
        )
        with patch(
            "app.services.reservation_service._fetch_devices", new=AsyncMock(return_value=devices)
        ):
            with pytest.raises(LookupError, match="Time conflict"):
                await create_reservation(db, data, USER_ID, "token")


@pytest.mark.asyncio
async def test_create_reservation_nats_event_enqueued():
    async with TestSessionLocal() as db:
        devices = [_make_device(DEVICE_A)]
        data = ReservationCreate(
            device_ids=[DEVICE_A],
            start_time=NOW,
            end_time=NOW + timedelta(hours=3),
        )
        with (
            patch(
                "app.services.reservation_service._fetch_devices",
                new=AsyncMock(return_value=devices),
            ),
            patch("app.services.reservation_service._update_device_statuses", new=AsyncMock()),
        ):
            await create_reservation(db, data, USER_ID, "token")
        rows = await _outbox(db, "herd.reservations.created")
        assert len(rows) == 1


@pytest.mark.asyncio
async def test_create_reservation_non_exclusive_skips_pending_provision():
    """Non-exclusive devices need no inventory flip, so status goes straight to ACTIVE."""
    async with TestSessionLocal() as db:
        devices = [_make_device(DEVICE_A, exclusive=False)]
        data = ReservationCreate(
            device_ids=[DEVICE_A],
            start_time=NOW,
            end_time=NOW + timedelta(hours=3),
        )
        mock_update = AsyncMock()
        with (
            patch(
                "app.services.reservation_service._fetch_devices",
                new=AsyncMock(return_value=devices),
            ),
            patch("app.services.reservation_service._update_device_statuses", new=mock_update),
        ):
            res = await create_reservation(db, data, USER_ID, "token")
        assert res.status == ReservationStatus.ACTIVE
        mock_update.assert_not_called()


@pytest.mark.asyncio
async def test_create_reservation_fails_when_inventory_exhausts_retries():
    """Retries exhausted -> reservation persists as FAILED, a reservation.failed event is
    staged in the same transaction (issue #33), RuntimeError raised."""
    async with TestSessionLocal() as db:
        devices = [_make_device(DEVICE_A)]
        data = ReservationCreate(
            device_ids=[DEVICE_A],
            start_time=NOW,
            end_time=NOW + timedelta(hours=3),
        )
        mock_update = AsyncMock(side_effect=RuntimeError("inventory down"))
        with (
            patch(
                "app.services.reservation_service._fetch_devices",
                new=AsyncMock(return_value=devices),
            ),
            patch("app.services.reservation_service._update_device_statuses", new=mock_update),
            # Collapse backoff delays so the test runs fast.
            patch("herd_common.retry.asyncio.sleep", new=AsyncMock()),
        ):
            with pytest.raises(RuntimeError, match="Failed to reserve devices"):
                await create_reservation(db, data, USER_ID, "token")

        # _update_device_statuses was retried 3 times (default attempts), then the
        # whole batch was released once (issue #1351).
        assert [c.args[1] for c in mock_update.await_args_list] == ["RESERVED"] * 3 + ["AVAILABLE"]
        # A reservation.failed event is staged atomically with the FAILED commit
        # (issue #33), so the failure is delivered to webhooks/notifications.
        rows = await _outbox(db)
        assert len(rows) == 1
        assert rows[0].subject == "herd.reservations.failed"
        assert rows[0].payload["event"] == "reservation.failed"
        assert rows[0].payload["reservation_id"]
        assert rows[0].published_at is None

        # Reservation row persists in FAILED state for audit.
        from sqlalchemy import select

        rows = (await db.execute(select(Reservation))).scalars().all()
        assert len(rows) == 1
        assert rows[0].status == ReservationStatus.FAILED


@pytest.mark.asyncio
async def test_create_reservation_flip_failure_releases_the_whole_batch():
    """Issue #1351: the RESERVED write is one all-or-nothing batch, so no attempt
    leaves a partial flip; after the attempts are exhausted the row is FAILED and the
    whole batch is released once, holder-aware, since an attempt whose outcome was
    unknown (a timeout after inventory committed) may have reserved every device.

    Every attempt and the release are one call each, and every call carries both
    devices: there is no per-device write left to compensate."""
    async with TestSessionLocal() as db:
        devices = [_make_device(DEVICE_A), _make_device(DEVICE_B)]
        data = ReservationCreate(
            device_ids=[DEVICE_A, DEVICE_B],
            start_time=NOW,
            end_time=NOW + timedelta(hours=3),
        )

        posts: list[tuple[list[str], str]] = []

        async def fake_post(url, json=None, headers=None, timeout=None):
            assert url.endswith("/devices/status/batch")
            posts.append((json["device_ids"], json["status"]))
            resp = MagicMock()
            resp.status_code = 503 if json["status"] == "RESERVED" else 200
            resp.raise_for_status = MagicMock(
                side_effect=Exception("inventory 503") if json["status"] == "RESERVED" else None
            )
            return resp

        mock_client = AsyncMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.post = AsyncMock(side_effect=fake_post)

        with (
            patch(
                "app.services.reservation_service._fetch_devices",
                new=AsyncMock(return_value=devices),
            ),
            patch("app.services.reservation_service.httpx.AsyncClient", return_value=mock_client),
            # Collapse backoff delays so the test runs fast.
            patch("herd_common.retry.asyncio.sleep", new=AsyncMock()),
        ):
            with pytest.raises(RuntimeError, match="Failed to reserve devices"):
                await create_reservation(db, data, USER_ID, "token")

        rows = (await db.execute(select(Reservation))).scalars().all()
        assert len(rows) == 1
        assert rows[0].status == ReservationStatus.FAILED

    both = [str(DEVICE_A), str(DEVICE_B)]
    assert posts == [(both, "RESERVED")] * 3 + [(both, "AVAILABLE")]


@pytest.mark.asyncio
async def test_create_reservation_pending_provision_blocks_concurrent_create():
    """A PENDING_PROVISION row must conflict with a second create for the same device."""
    async with TestSessionLocal() as db:
        # Simulate a reservation currently mid-provisioning.
        await _insert_reservation(
            db,
            device_ids=[DEVICE_A],
            status=ReservationStatus.PENDING_PROVISION,
            start_offset_h=1,
            end_offset_h=3,
        )
        devices = [_make_device(DEVICE_A)]
        data = ReservationCreate(
            device_ids=[DEVICE_A],
            start_time=NOW + timedelta(hours=2),
            end_time=NOW + timedelta(hours=4),
        )
        with patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(return_value=devices),
        ):
            with pytest.raises(LookupError, match="Time conflict"):
                await create_reservation(db, data, USER_ID, "token")


# --- list_user_reservations ---


@pytest.mark.asyncio
async def test_list_user_reservations_empty():
    async with TestSessionLocal() as db:
        items, total = await list_user_reservations(db, USER_ID)
        assert items == []
        assert total == 0


@pytest.mark.asyncio
async def test_list_user_reservations_pagination():
    async with TestSessionLocal() as db:
        for _ in range(3):
            await _insert_reservation(db)
        items, total = await list_user_reservations(db, USER_ID, skip=1, limit=1)
        assert len(items) == 1
        assert total == 3


# --- list_all_reservations (issue #340 admin view) ---


@pytest.mark.asyncio
async def test_list_all_reservations_spans_every_user():
    other_user = uuid.uuid4()
    async with TestSessionLocal() as db:
        await _insert_reservation(db, user_id=USER_ID)
        await _insert_reservation(db, user_id=other_user, device_ids=[DEVICE_B])
        items, total = await list_all_reservations(db)
        assert total == 2
        owners = {r.user_id for r in items}
        assert owners == {USER_ID, other_user}
        # The owner-scoped view still sees only its own row.
        _, own_total = await list_user_reservations(db, USER_ID)
        assert own_total == 1


@pytest.mark.asyncio
async def test_list_all_reservations_pagination():
    other_user = uuid.uuid4()
    async with TestSessionLocal() as db:
        await _insert_reservation(db, user_id=USER_ID)
        await _insert_reservation(db, user_id=other_user, device_ids=[DEVICE_B])
        await _insert_reservation(db, user_id=other_user, device_ids=[DEVICE_B])
        items, total = await list_all_reservations(db, skip=1, limit=1)
        assert len(items) == 1
        assert total == 3


# --- list_calendar_reservations ---


@pytest.mark.asyncio
async def test_list_calendar_all():
    async with TestSessionLocal() as db:
        await _insert_reservation(db, start_offset_h=1, end_offset_h=3)
        results = await list_calendar_reservations(
            db,
            NOW,
            NOW + timedelta(hours=5),
        )
        assert len(results) == 1


@pytest.mark.asyncio
async def test_list_calendar_status_filter():
    async with TestSessionLocal() as db:
        await _insert_reservation(db, status=ReservationStatus.ACTIVE)
        results = await list_calendar_reservations(
            db,
            NOW,
            NOW + timedelta(hours=5),
            status_filter=[ReservationStatus.PENDING],
        )
        assert results == []


@pytest.mark.asyncio
async def test_list_calendar_device_filter():
    async with TestSessionLocal() as db:
        await _insert_reservation(db, device_ids=[DEVICE_A])
        results = await list_calendar_reservations(
            db,
            NOW,
            NOW + timedelta(hours=5),
            device_id=DEVICE_B,
        )
        assert results == []


@pytest.mark.asyncio
async def test_list_calendar_visible_device_ids():
    async with TestSessionLocal() as db:
        await _insert_reservation(db, device_ids=[DEVICE_A])
        # DEVICE_A not in visible set
        results = await list_calendar_reservations(
            db,
            NOW,
            NOW + timedelta(hours=5),
            visible_device_ids={str(DEVICE_B)},
        )
        assert results == []
        # DEVICE_A in visible set
        results2 = await list_calendar_reservations(
            db,
            NOW,
            NOW + timedelta(hours=5),
            visible_device_ids={str(DEVICE_A)},
        )
        assert len(results2) == 1


@pytest.mark.asyncio
async def test_list_calendar_span_over_max_raises(monkeypatch):
    """A window wider than calendar_max_span_days raises ValueError (issue #315)."""
    from app.services import reservation_service as svc

    monkeypatch.setattr(svc.settings, "calendar_max_span_days", 30)
    async with TestSessionLocal() as db:
        with pytest.raises(ValueError, match="30 days"):
            await list_calendar_reservations(db, NOW, NOW + timedelta(days=31))


@pytest.mark.asyncio
async def test_list_calendar_span_at_max_succeeds(monkeypatch):
    """A window exactly at calendar_max_span_days does not raise."""
    from app.services import reservation_service as svc

    monkeypatch.setattr(svc.settings, "calendar_max_span_days", 30)
    async with TestSessionLocal() as db:
        results = await list_calendar_reservations(db, NOW, NOW + timedelta(days=30))
        assert results == []


@pytest.mark.asyncio
async def test_list_calendar_span_guard_disabled_when_zero(monkeypatch):
    """calendar_max_span_days=0 disables the cap entirely."""
    from app.services import reservation_service as svc

    monkeypatch.setattr(svc.settings, "calendar_max_span_days", 0)
    async with TestSessionLocal() as db:
        results = await list_calendar_reservations(db, NOW, NOW + timedelta(days=3650))
        assert results == []


# --- get_reservation ---


@pytest.mark.asyncio
async def test_get_reservation_found():
    async with TestSessionLocal() as db:
        res = await _insert_reservation(db)
        found = await get_reservation(db, res.id, USER_ID)
        assert found is not None
        assert found.id == res.id


@pytest.mark.asyncio
async def test_get_reservation_wrong_user():
    async with TestSessionLocal() as db:
        res = await _insert_reservation(db)
        found = await get_reservation(db, res.id, uuid.uuid4())
        assert found is None


# --- cancel_reservation ---


@pytest.mark.asyncio
async def test_cancel_reservation_success():
    async with TestSessionLocal() as db:
        res = await _insert_reservation(db)
        with (
            patch(
                "app.services.reservation_service._fetch_devices",
                new=AsyncMock(return_value=[_make_device(DEVICE_A)]),
            ),
            patch("app.services.reservation_service._update_device_statuses", new=AsyncMock()),
        ):
            cancelled = await cancel_reservation(db, res.id, USER_ID, "token")
        assert cancelled.status == ReservationStatus.CANCELLED
        # The cancel commits with exactly one staged reservation.cancelled event.
        rows = await _outbox(db, "herd.reservations.cancelled")
        assert len(rows) == 1
        assert rows[0].published_at is None
        assert rows[0].payload["reservation_id"] == str(res.id)


@pytest.mark.asyncio
async def test_cancel_reservation_self_cancel_leaves_cancelled_by_null():
    """Owner self-cancel must not populate the admin-attribution field (#340)."""
    async with TestSessionLocal() as db:
        res = await _insert_reservation(db)
        with (
            patch(
                "app.services.reservation_service._fetch_devices_best_effort",
                new=AsyncMock(return_value=[_make_device(DEVICE_A)]),
            ),
            patch("app.services.reservation_service._update_device_statuses", new=AsyncMock()),
        ):
            cancelled = await cancel_reservation(db, res.id, USER_ID, "token", is_admin=True)
        assert cancelled.status == ReservationStatus.CANCELLED
        # Admin cancelling their OWN reservation is still a self-cancel: no override.
        assert cancelled.cancelled_by is None
        assert cancelled.modified_by == USER_ID
        # The event carries the owner's id (owner == caller here).
        rows = await _outbox(db, "herd.reservations.cancelled")
        assert rows[0].payload["user_id"] == str(USER_ID)


@pytest.mark.asyncio
async def test_admin_cancel_any_records_canceller():
    """An admin cancelling another user's reservation records cancelled_by (#340)."""
    owner = uuid.uuid4()
    admin_id = uuid.uuid4()
    async with TestSessionLocal() as db:
        res = await _insert_reservation(db, user_id=owner)
        with (
            patch(
                "app.services.reservation_service._fetch_devices_best_effort",
                new=AsyncMock(return_value=[_make_device(DEVICE_A)]),
            ),
            patch("app.services.reservation_service._update_device_statuses", new=AsyncMock()),
        ):
            cancelled = await cancel_reservation(db, res.id, admin_id, "token", is_admin=True)
        assert cancelled.status == ReservationStatus.CANCELLED
        # The acting admin is recorded; the owner is untouched.
        assert cancelled.cancelled_by == admin_id
        assert cancelled.user_id == owner
        # Same cancelled event as the owner path, and it notifies the OWNER.
        rows = await _outbox(db, "herd.reservations.cancelled")
        assert len(rows) == 1
        assert rows[0].payload["user_id"] == str(owner)
        assert rows[0].payload["reservation_id"] == str(res.id)


@pytest.mark.asyncio
async def test_non_admin_cannot_cancel_other_users_reservation():
    """Without the admin flag, a non-owner cancel still misses (router -> 404)."""
    owner = uuid.uuid4()
    stranger = uuid.uuid4()
    async with TestSessionLocal() as db:
        res = await _insert_reservation(db, user_id=owner)
        result = await cancel_reservation(db, res.id, stranger, "token", is_admin=False)
        assert result is None
        # The reservation is untouched: still ACTIVE, no event staged.
        await db.refresh(res)
        assert res.status == ReservationStatus.ACTIVE
        assert await _outbox(db, "herd.reservations.cancelled") == []


@pytest.mark.asyncio
async def test_cancel_reservation_not_found():
    async with TestSessionLocal() as db:
        result = await cancel_reservation(db, uuid.uuid4(), USER_ID, "token")
        assert result is None


@pytest.mark.asyncio
async def test_cancel_already_cancelled():
    async with TestSessionLocal() as db:
        res = await _insert_reservation(db, status=ReservationStatus.CANCELLED)
        result = await cancel_reservation(db, res.id, USER_ID, "token")
        assert result.status == ReservationStatus.CANCELLED


@pytest.mark.asyncio
async def test_cancel_completed():
    async with TestSessionLocal() as db:
        res = await _insert_reservation(db, status=ReservationStatus.COMPLETED)
        result = await cancel_reservation(db, res.id, USER_ID, "token")
        assert result.status == ReservationStatus.COMPLETED


@pytest.mark.asyncio
async def test_cancel_failed_is_terminal_no_release_no_event():
    """Regression: cancelling a FAILED reservation must be a no-op.

    A FAILED reservation holds no devices (the provisioning failure reverted
    them), and those devices may since have been RESERVED by another user's
    ACTIVE reservation. The old guard let FAILED through, which (a) flipped the
    devices to AVAILABLE in inventory and (b) emitted reservation.cancelled,
    causing the execution consumer to disconnect L1 ports and tear down VLANs
    on wiring owned by the newer reservation.
    """
    async with TestSessionLocal() as db:
        res = await _insert_reservation(db, status=ReservationStatus.FAILED)
        fetch_mock = AsyncMock(return_value=[_make_device(DEVICE_A)])
        update_mock = AsyncMock()
        with (
            patch(
                "app.services.reservation_service._fetch_devices_best_effort",
                new=fetch_mock,
            ),
            patch(
                "app.services.reservation_service._update_device_statuses",
                new=update_mock,
            ),
        ):
            result = await cancel_reservation(db, res.id, USER_ID, "token")
        # Terminal cancel is a no-op: no event is staged.
        assert await _outbox(db) == []

    assert result is not None
    assert result.status == ReservationStatus.FAILED, "FAILED must stay FAILED for audit"
    update_mock.assert_not_awaited()
    fetch_mock.assert_not_awaited()


# --- release_reservation ---


@pytest.mark.asyncio
async def test_release_reservation_success():
    async with TestSessionLocal() as db:
        res = await _insert_reservation(db)
        with (
            patch(
                "app.services.reservation_service._fetch_devices",
                new=AsyncMock(return_value=[_make_device(DEVICE_A)]),
            ),
            patch("app.services.reservation_service._update_device_statuses", new=AsyncMock()),
        ):
            released = await release_reservation(db, res.id, USER_ID, "token")
        assert released.status == ReservationStatus.COMPLETED
        # The release commits with exactly one staged reservation.completed event.
        rows = await _outbox(db, "herd.reservations.completed")
        assert len(rows) == 1
        assert rows[0].published_at is None
        assert rows[0].payload["reservation_id"] == str(res.id)


@pytest.mark.asyncio
async def test_release_reservation_not_found():
    async with TestSessionLocal() as db:
        result = await release_reservation(db, uuid.uuid4(), USER_ID, "token")
        assert result is None


@pytest.mark.asyncio
async def test_release_non_active():
    async with TestSessionLocal() as db:
        res = await _insert_reservation(db, status=ReservationStatus.PENDING)
        result = await release_reservation(db, res.id, USER_ID, "token")
        assert result.status == ReservationStatus.PENDING


# --- cancel/release reliability (Branch 1 fix) ---


@pytest.mark.asyncio
async def test_cancel_reservation_retries_and_logs_when_release_fails(caplog):
    """Repro for the state-leak bug: when inventory keeps failing the AVAILABLE
    write during cancel, we want a bounded retry, a structured failure log so
    ops can see it, and the reservation still flipped to CANCELLED (the booking
    is cancelled from the user's POV; the inventory leak is a separate problem
    a future sweeper will reconcile).
    """
    async with TestSessionLocal() as db:
        res = await _insert_reservation(db)
        update_mock = AsyncMock(side_effect=RuntimeError("inventory 503"))
        with (
            patch(
                "app.services.reservation_service._fetch_devices",
                new=AsyncMock(return_value=[_make_device(DEVICE_A)]),
            ),
            patch(
                "app.services.reservation_service._update_device_statuses",
                new=update_mock,
            ),
            caplog.at_level("ERROR", logger="app.services.reservation_service"),
        ):
            cancelled = await cancel_reservation(db, res.id, USER_ID, "token")

    assert cancelled.status == ReservationStatus.CANCELLED
    assert update_mock.await_count == 3, "expected retry_with_backoff(attempts=3)"
    release_failed = [
        rec
        for rec in caplog.records
        if getattr(rec, "action", None) == "reservation_cancel_release_failed"
    ]
    assert release_failed, "expected structured log action=reservation_cancel_release_failed"
    assert str(res.id) in release_failed[0].getMessage() or getattr(
        release_failed[0], "reservation_id", None
    ) == str(res.id)


@pytest.mark.asyncio
async def test_cancel_reservation_release_succeeds_after_one_retry(caplog):
    """Transient inventory failure: first attempt fails, second succeeds. The
    reservation cancels normally and NO failure log is emitted.
    """
    async with TestSessionLocal() as db:
        res = await _insert_reservation(db)
        update_mock = AsyncMock(side_effect=[RuntimeError("inventory 503"), None])
        with (
            patch(
                "app.services.reservation_service._fetch_devices",
                new=AsyncMock(return_value=[_make_device(DEVICE_A)]),
            ),
            patch(
                "app.services.reservation_service._update_device_statuses",
                new=update_mock,
            ),
            caplog.at_level("ERROR", logger="app.services.reservation_service"),
        ):
            cancelled = await cancel_reservation(db, res.id, USER_ID, "token")

    assert cancelled.status == ReservationStatus.CANCELLED
    assert update_mock.await_count == 2
    release_failed = [
        rec
        for rec in caplog.records
        if getattr(rec, "action", None) == "reservation_cancel_release_failed"
    ]
    assert not release_failed, "transient failure should not emit the failure log"


@pytest.mark.asyncio
async def test_release_reservation_retries_and_logs_when_inventory_fails(caplog):
    """Same shape as the cancel test, applied to release_reservation."""
    async with TestSessionLocal() as db:
        res = await _insert_reservation(db)
        update_mock = AsyncMock(side_effect=RuntimeError("inventory 503"))
        with (
            patch(
                "app.services.reservation_service._fetch_devices",
                new=AsyncMock(return_value=[_make_device(DEVICE_A)]),
            ),
            patch(
                "app.services.reservation_service._update_device_statuses",
                new=update_mock,
            ),
            caplog.at_level("ERROR", logger="app.services.reservation_service"),
        ):
            released = await release_reservation(db, res.id, USER_ID, "token")

    assert released.status == ReservationStatus.COMPLETED
    assert update_mock.await_count == 3
    release_failed = [
        rec
        for rec in caplog.records
        if getattr(rec, "action", None) == "reservation_release_inventory_failed"
    ]
    assert release_failed, "expected structured log action=reservation_release_inventory_failed"


@pytest.mark.asyncio
async def test_cancel_reservation_logs_per_device_fetch_failure_warning(caplog):
    """When the best-effort device fetch raises for one device, cancel logs a
    per-device warning naming that device and the "cancel" context, and the
    device is still counted exclusive (its release is attempted)."""
    async with TestSessionLocal() as db:
        res = await _insert_reservation(db, device_ids=[DEVICE_A, DEVICE_B])
        order = [uuid.UUID(str(d)) for d in res.device_ids]
        fetch_results = [
            RuntimeError("inventory unreachable")
            if d == DEVICE_A
            else _make_device(d, exclusive=False)
            for d in order
        ]
        update_mock = AsyncMock()
        with (
            patch(
                "app.services.reservation_service._fetch_devices_best_effort",
                new=AsyncMock(return_value=fetch_results),
            ),
            patch("app.services.reservation_service._update_device_statuses", new=update_mock),
            caplog.at_level("WARNING", logger="app.services.reservation_service"),
        ):
            cancelled = await cancel_reservation(db, res.id, USER_ID, "token")

    assert cancelled.status == ReservationStatus.CANCELLED
    warnings = [
        rec
        for rec in caplog.records
        if rec.levelname == "WARNING" and str(DEVICE_A) in rec.getMessage()
    ]
    assert warnings, "expected a per-device fetch-failure warning naming the device"
    assert "cancel" in warnings[0].getMessage()
    # The device whose fetch failed is still counted exclusive, so its release
    # is attempted.
    assert update_mock.await_count == 1
    assert update_mock.call_args[0][0] == [DEVICE_A]


@pytest.mark.asyncio
async def test_release_reservation_logs_per_device_fetch_failure_warning(caplog):
    """Same shape as the cancel test, applied to release_reservation: the
    warning names the "release" context instead."""
    async with TestSessionLocal() as db:
        res = await _insert_reservation(db, device_ids=[DEVICE_A, DEVICE_B])
        order = [uuid.UUID(str(d)) for d in res.device_ids]
        fetch_results = [
            RuntimeError("inventory unreachable")
            if d == DEVICE_B
            else _make_device(d, exclusive=False)
            for d in order
        ]
        update_mock = AsyncMock()
        with (
            patch(
                "app.services.reservation_service._fetch_devices_best_effort",
                new=AsyncMock(return_value=fetch_results),
            ),
            patch("app.services.reservation_service._update_device_statuses", new=update_mock),
            caplog.at_level("WARNING", logger="app.services.reservation_service"),
        ):
            released = await release_reservation(db, res.id, USER_ID, "token")

    assert released.status == ReservationStatus.COMPLETED
    warnings = [
        rec
        for rec in caplog.records
        if rec.levelname == "WARNING" and str(DEVICE_B) in rec.getMessage()
    ]
    assert warnings, "expected a per-device fetch-failure warning naming the device"
    assert "release" in warnings[0].getMessage()
    assert update_mock.await_count == 1
    assert update_mock.call_args[0][0] == [DEVICE_B]


@pytest.mark.asyncio
async def test_fetch_devices_best_effort_returns_mixed_results():
    """One device fetch failing should not cause the whole list to be treated as
    a hard error on the cancel/release path. The best-effort helper returns
    successes as dicts and per-device failures as exception entries so the
    caller can decide policy (cancel/release: assume exclusive for failed ones).
    The strict _fetch_devices stays as-is for create/update which want
    all-or-nothing semantics.
    """
    bad_id = uuid.uuid4()

    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    async def fake_get(url, **_):
        resp = MagicMock()
        if str(bad_id) in url:
            resp.status_code = 503
            resp.raise_for_status = MagicMock(side_effect=Exception("503"))
        else:
            resp.status_code = 200
            resp.raise_for_status = MagicMock(return_value=None)
            # URL is /devices/<uuid>/internal; the uuid is the second-to-last segment.
            device_id = url.rstrip("/").rsplit("/", 2)[-2]
            resp.json = MagicMock(return_value=_make_device(device_id))
        return resp

    mock_client.get = fake_get
    with (
        patch("app.services.reservation_service.httpx.AsyncClient", return_value=mock_client),
        patch("app.services.reservation_service.settings") as mock_settings,
    ):
        mock_settings.internal_api_token = "test-internal-token"
        mock_settings.inventory_service_url = "http://inv"
        results = await _fetch_devices_best_effort([DEVICE_A, bad_id, DEVICE_B])

    # Successful fetches are returned, the failing one is an exception entry.
    successes = [r for r in results if isinstance(r, dict)]
    failures = [r for r in results if isinstance(r, BaseException)]
    assert len(successes) == 2
    assert len(failures) == 1
    assert {d["id"] for d in successes} == {str(DEVICE_A), str(DEVICE_B)}


@pytest.mark.asyncio
async def test_fetch_devices_best_effort_404_excludes_id():
    """Issue #716: a 404 from inventory is a distinct _DeviceGoneFromInventory
    result, not a generic exception, so the caller can drop the id instead of
    assuming exclusive."""
    gone_id = uuid.uuid4()

    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    async def fake_get(url, **_):
        resp = MagicMock()
        if str(gone_id) in url:
            resp.status_code = 404
        else:
            resp.status_code = 200
            resp.raise_for_status = MagicMock(return_value=None)
            device_id = url.rstrip("/").rsplit("/", 2)[-2]
            resp.json = MagicMock(return_value=_make_device(device_id))
        return resp

    mock_client.get = fake_get
    with (
        patch("app.services.reservation_service.httpx.AsyncClient", return_value=mock_client),
        patch("app.services.reservation_service.settings") as mock_settings,
    ):
        mock_settings.internal_api_token = "test-internal-token"
        mock_settings.inventory_service_url = "http://inv"
        results = await _fetch_devices_best_effort([DEVICE_A, gone_id])

    by_id = dict(zip([DEVICE_A, gone_id], results))
    assert isinstance(by_id[DEVICE_A], dict)
    assert isinstance(by_id[gone_id], _DeviceGoneFromInventory)


@pytest.mark.asyncio
async def test_release_exclusive_devices_drops_404_fetch_result(caplog):
    """_release_exclusive_devices_best_effort must drop a _DeviceGoneFromInventory
    result from the release set (logging INFO, not the "assuming exclusive"
    WARNING) instead of re-POSTing a status update for a device inventory
    already reports gone, and must still release the other exclusive device."""
    fetch_results = [
        _DeviceGoneFromInventory(f"Device {DEVICE_A} not found in inventory"),
        _make_device(DEVICE_B, exclusive=True),
    ]
    update_mock = AsyncMock()
    with (
        patch(
            "app.services.reservation_service._fetch_devices_best_effort",
            new=AsyncMock(return_value=fetch_results),
        ),
        patch("app.services.reservation_service._update_device_statuses", new=update_mock),
        caplog.at_level("INFO", logger="app.services.reservation_service"),
    ):
        await _release_exclusive_devices_best_effort(
            uuid.uuid4(), [DEVICE_A, DEVICE_B], "test_release", context_label="release"
        )

    update_mock.assert_awaited_once()
    assert update_mock.call_args[0][0] == [DEVICE_B]
    info_logs = [
        rec
        for rec in caplog.records
        if rec.levelname == "INFO" and str(DEVICE_A) in rec.getMessage()
    ]
    assert info_logs, "expected an INFO log naming the dropped device"
    assert not [
        rec
        for rec in caplog.records
        if rec.levelname == "WARNING" and str(DEVICE_A) in rec.getMessage()
    ]


# --- expiration ---


@pytest.mark.asyncio
async def test_expiration_cycle_activates_pending():
    from app.tasks.expiration import _run_expiration_cycle

    async with TestSessionLocal() as db:
        res = await _insert_reservation(
            db,
            status=ReservationStatus.PENDING,
            start_offset_h=-2,
            end_offset_h=1,
        )
        res_id = res.id

    with (
        patch("app.tasks.expiration.AsyncSessionLocal", TestSessionLocal),
        patch("app.tasks.expiration._update_device_statuses", new=AsyncMock()),
        patch(
            "app.tasks.expiration._fetch_devices_best_effort",
            new=AsyncMock(return_value=[]),
        ),
    ):
        await _run_expiration_cycle()

    async with TestSessionLocal() as db:
        from sqlalchemy import select

        result = await db.execute(select(Reservation).where(Reservation.id == res_id))
        updated = result.scalar_one()
        assert updated.status == ReservationStatus.ACTIVE


@pytest.mark.asyncio
async def test_expiration_cycle_completes_expired():
    from app.tasks.expiration import _run_expiration_cycle

    async with TestSessionLocal() as db:
        res = await _insert_reservation(
            db,
            status=ReservationStatus.ACTIVE,
            start_offset_h=-3,
            end_offset_h=-1,
        )
        res_id = res.id

    mock_update = AsyncMock()
    with (
        patch("app.tasks.expiration.AsyncSessionLocal", TestSessionLocal),
        patch("app.services.reservation_service._update_device_statuses", new=mock_update),
        patch(
            "app.services.reservation_service._fetch_devices_best_effort",
            new=AsyncMock(return_value=[_make_device(DEVICE_A)]),
        ),
    ):
        await _run_expiration_cycle()
        mock_update.assert_called_once()

    async with TestSessionLocal() as db:
        from sqlalchemy import select

        result = await db.execute(select(Reservation).where(Reservation.id == res_id))
        updated = result.scalar_one()
        assert updated.status == ReservationStatus.COMPLETED


# --- update_reservation service-level tests ---


@pytest.mark.asyncio
async def test_update_reservation_no_changes():
    """Empty update body (no fields set) should succeed without changes."""
    from app.services.reservation_service import update_reservation

    async with TestSessionLocal() as db:
        res = await _insert_reservation(db, device_ids=[DEVICE_A])
        original_end = res.end_time
        original_purpose = res.purpose

        result = await update_reservation(db, res.id, USER_ID, ReservationUpdate())
        assert result is not None
        assert result.end_time == original_end
        assert result.purpose == original_purpose


@pytest.mark.asyncio
async def test_update_reservation_cancelled_rejected():
    """Cannot update a CANCELLED reservation."""
    from app.services.reservation_service import update_reservation

    async with TestSessionLocal() as db:
        res = await _insert_reservation(db, status=ReservationStatus.CANCELLED)

        with pytest.raises(ValueError, match="CANCELLED"):
            await update_reservation(db, res.id, USER_ID, ReservationUpdate(purpose="nope"))


@pytest.mark.asyncio
async def test_update_reservation_failed_rejected():
    """Cannot update a FAILED reservation."""
    from app.services.reservation_service import update_reservation

    async with TestSessionLocal() as db:
        res = await _insert_reservation(db, status=ReservationStatus.FAILED)

        with pytest.raises(ValueError, match="FAILED"):
            await update_reservation(db, res.id, USER_ID, ReservationUpdate(purpose="nope"))


@pytest.mark.asyncio
async def test_update_reservation_pending_provision_rejected():
    """Cannot update a PENDING_PROVISION reservation (avoids mid-provisioning changes)."""
    from app.services.reservation_service import update_reservation

    async with TestSessionLocal() as db:
        res = await _insert_reservation(db, status=ReservationStatus.PENDING_PROVISION)

        with pytest.raises(ValueError, match="PENDING_PROVISION"):
            await update_reservation(db, res.id, USER_ID, ReservationUpdate(purpose="nope"))


@pytest.mark.asyncio
async def test_update_reservation_extend_non_exclusive_skips_conflict():
    """Non-exclusive devices are not checked for conflicts during extension.

    A second reservation holds DEVICE_A over hours 4 to 6, inside the extended
    window, so only the non-exclusive skip lets the extension through: were the
    device conflict-checked, the PATCH would raise LookupError (issue #1136).
    """
    from app.services.reservation_service import update_reservation

    async with TestSessionLocal() as db:
        res = await _insert_reservation(db, device_ids=[DEVICE_A], start_offset_h=1, end_offset_h=3)
        await _insert_reservation(
            db,
            device_ids=[DEVICE_A],
            status=ReservationStatus.PENDING,
            start_offset_h=4,
            end_offset_h=6,
        )

        new_end = NOW + timedelta(hours=5)
        non_excl_device = _make_device(DEVICE_A, exclusive=False)

        with (
            patch(
                "app.services.reservation_service._fetch_devices",
                new=AsyncMock(return_value=[non_excl_device]),
            ),
        ):
            result = await update_reservation(
                db,
                res.id,
                USER_ID,
                ReservationUpdate(end_time=new_end),
                token="fake",
            )
        assert result is not None
        assert result.end_time.replace(tzinfo=None) == new_end.replace(tzinfo=None)


@pytest.mark.asyncio
async def test_update_reservation_remove_non_exclusive_no_status_change():
    """Removing a non-exclusive device should not try to set it AVAILABLE."""
    from app.services.reservation_service import update_reservation

    async with TestSessionLocal() as db:
        res = await _insert_reservation(db, device_ids=[DEVICE_A, DEVICE_B])

        mock_fetch = AsyncMock(return_value=[_make_device(DEVICE_A)])  # new device set
        # The removal reads exclusivity through the shared release helper's
        # best-effort fetch (issue #994): the removed DEVICE_B is non-exclusive.
        mock_best_effort = AsyncMock(return_value=[_make_device(DEVICE_B, exclusive=False)])
        mock_update_statuses = AsyncMock()

        with (
            patch(
                "app.services.reservation_service._fetch_devices",
                new=mock_fetch,
            ),
            patch(
                "app.services.reservation_service._fetch_devices_best_effort",
                new=mock_best_effort,
            ),
            patch(
                "app.services.reservation_service._update_device_statuses",
                new=mock_update_statuses,
            ),
        ):
            result = await update_reservation(
                db,
                res.id,
                USER_ID,
                ReservationUpdate(device_ids=[DEVICE_A]),
                token="fake",
            )
        assert result is not None
        # No AVAILABLE call since removed device is non-exclusive
        available_calls = [c for c in mock_update_statuses.call_args_list if c[0][1] == "AVAILABLE"]
        assert len(available_calls) == 0


# --- reservation.updated payload honesty (issue #79) ---


@pytest.mark.asyncio
async def test_update_reservation_metadata_only_omits_end_time():
    """A purpose-only edit must not advertise an unchanged end time.

    The staged reservation.updated payload should flag end_time_changed=False
    and carry a null end_time so the notifications consumer suppresses the
    misleading "ends <time>" notification.
    """
    from app.services.reservation_service import update_reservation

    async with TestSessionLocal() as db:
        res = await _insert_reservation(db, device_ids=[DEVICE_A])
        original_end = res.end_time

        result = await update_reservation(
            db, res.id, USER_ID, ReservationUpdate(purpose="new purpose")
        )

        assert result is not None
        assert result.end_time == original_end
        rows = await _outbox(db, "herd.reservations.updated")
        assert len(rows) == 1
        payload = rows[0].payload
        assert payload["event"] == "reservation.updated"
        assert payload["end_time_changed"] is False
        assert payload["end_time"] is None
        assert payload["added_device_ids"] == []
        assert payload["removed_device_ids"] == []


@pytest.mark.asyncio
async def test_update_reservation_same_end_time_not_flagged_changed():
    """Re-sending the existing end_time is not a change; flag stays False."""
    from app.services.reservation_service import update_reservation

    async with TestSessionLocal() as db:
        res = await _insert_reservation(db, device_ids=[DEVICE_A])
        same_end = res.end_time

        result = await update_reservation(db, res.id, USER_ID, ReservationUpdate(end_time=same_end))

        assert result is not None
        rows = await _outbox(db, "herd.reservations.updated")
        assert len(rows) == 1
        payload = rows[0].payload
        assert payload["end_time_changed"] is False
        assert payload["end_time"] is None


@pytest.mark.asyncio
async def test_update_reservation_changed_end_time_is_flagged_and_carried():
    """Extending the reservation flags the change and carries the new end_time."""
    from app.services.reservation_service import update_reservation

    async with TestSessionLocal() as db:
        res = await _insert_reservation(db, device_ids=[DEVICE_A])
        new_end = NOW + timedelta(hours=6)
        non_excl_device = _make_device(DEVICE_A, exclusive=False)

        with (
            patch(
                "app.services.reservation_service._fetch_devices",
                new=AsyncMock(return_value=[non_excl_device]),
            ),
        ):
            result = await update_reservation(
                db,
                res.id,
                USER_ID,
                ReservationUpdate(end_time=new_end),
                token="fake",
            )

        assert result is not None
        rows = await _outbox(db, "herd.reservations.updated")
        assert len(rows) == 1
        payload = rows[0].payload
        assert payload["end_time_changed"] is True
        # The event is staged pre-commit from the new end_time the user set, so it
        # carries the tz-aware value (preserved by the Postgres tz column; the
        # SQLite unit backend drops tz on the roundtripped result).
        assert payload["end_time"] == new_end.isoformat()


# --- fork-on-activation (issue #25) ---


@pytest.fixture
def device_set_read(monkeypatch):
    """The set each create below is sent for: its reservation is not stored."""
    found = DeviceSet(3, (uuid.uuid4(), uuid.uuid4()), ReservationStatus.ACTIVE)
    monkeypatch.setattr(
        "app.services.fork_device_set.device_set_to_send", AsyncMock(return_value=found)
    )
    return found


@pytest.mark.asyncio
async def test_create_reservation_fork_skips_when_no_topology():
    """No parent topology means no fork at activation (Decision 3 Case A skip).

    The cabling client must not even be constructed.
    """
    with patch("app.services.reservation_service.httpx.AsyncClient") as mock_client:
        await _create_reservation_fork(uuid.uuid4(), None)
    mock_client.assert_not_called()


@pytest.mark.asyncio
async def test_create_reservation_fork_posts_to_cabling(device_set_read):
    """With a topology, we POST /internal/forks with parent_version_id null so
    cabling pins the parent's current version itself (Decision 3 Case B)."""
    reservation_id = uuid.uuid4()
    topology_id = uuid.uuid4()

    mock_resp = MagicMock()
    mock_resp.status_code = 201
    mock_resp.json.return_value = {"fork_id": str(uuid.uuid4()), "version_number": 1}
    mock_client = AsyncMock()
    mock_client.post.return_value = mock_resp
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with (
        patch("app.services.reservation_service.settings") as mock_settings,
        patch("app.services.reservation_service.httpx.AsyncClient", return_value=mock_client),
    ):
        mock_settings.internal_api_token = "tok"
        mock_settings.cabling_service_url = "http://cabling:8000"
        # Returns the fresh fork's version_number so the caller can stage the
        # initial wiring_changed reconcile (ADR 0009 phase 7).
        assert await _create_reservation_fork(reservation_id, topology_id) == 1

    mock_client.post.assert_awaited_once()
    _, kwargs = mock_client.post.call_args
    assert kwargs["json"]["reservation_id"] == str(reservation_id)
    assert kwargs["json"]["parent_topology_id"] == str(topology_id)
    assert kwargs["json"]["parent_version_id"] is None
    assert kwargs["json"]["device_set_number"] == device_set_read.number
    assert kwargs["json"]["member_device_ids"] == [str(d) for d in device_set_read.device_ids]
    # No booking user supplied: created_by rides as null and cabling defaults it.
    assert kwargs["json"]["created_by"] is None
    assert kwargs["headers"]["X-Internal-Token"] == "tok"


@pytest.mark.asyncio
async def test_create_reservation_fork_threads_created_by(device_set_read):
    """The booking user is forwarded as created_by in the fork-create body so
    cabling stamps it onto fork_connections instead of "system" (issue #134)."""
    booking_user = str(uuid.uuid4())

    mock_resp = MagicMock()
    mock_resp.status_code = 201
    mock_resp.json.return_value = {"fork_id": str(uuid.uuid4()), "version_number": 1}
    mock_client = AsyncMock()
    mock_client.post.return_value = mock_resp
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with (
        patch("app.services.reservation_service.settings") as mock_settings,
        patch("app.services.reservation_service.httpx.AsyncClient", return_value=mock_client),
    ):
        mock_settings.internal_api_token = "tok"
        mock_settings.cabling_service_url = "http://cabling:8000"
        await _create_reservation_fork(uuid.uuid4(), uuid.uuid4(), created_by=booking_user)

    _, kwargs = mock_client.post.call_args
    assert kwargs["json"]["created_by"] == booking_user


@pytest.mark.asyncio
async def test_create_reservation_fork_no_token_skips():
    with patch("app.services.reservation_service.settings") as mock_settings:
        mock_settings.internal_api_token = ""
        # Should return without raising and without an HTTP client.
        with patch("app.services.reservation_service.httpx.AsyncClient") as mock_client:
            await _create_reservation_fork(uuid.uuid4(), uuid.uuid4())
        mock_client.assert_not_called()


@pytest.mark.asyncio
async def test_create_reservation_fork_raises_on_4xx(device_set_read):
    mock_resp = MagicMock()
    mock_resp.status_code = 500
    mock_resp.text = "boom"
    mock_client = AsyncMock()
    mock_client.post.return_value = mock_resp
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with (
        patch("app.services.reservation_service.settings") as mock_settings,
        patch("app.services.reservation_service.httpx.AsyncClient", return_value=mock_client),
    ):
        mock_settings.internal_api_token = "tok"
        mock_settings.cabling_service_url = "http://cabling:8000"
        with pytest.raises(RuntimeError, match="500"):
            await _create_reservation_fork(uuid.uuid4(), uuid.uuid4())


@pytest.mark.asyncio
async def test_create_reservation_fork_raises_membership_refused_on_any_409(device_set_read):
    """Issue #721: ANY 409 from cabling's fork-create route raises
    ForkMembershipRefused now, not just the fork_device_not_member shape. A
    cross-reservation port-claim conflict (ADR 0006 Decision 4's activation-path
    check) carries no device_ids at all, so device_ids comes back empty, but the
    raw detail body is still carried on the exception for the caller to log."""
    conflict_detail = {
        "message": "One or more ports are already claimed by another active reservation",
        "conflicts": [
            {"reservation_id": str(uuid.uuid4()), "device_id": str(uuid.uuid4()), "port": "eth5"}
        ],
    }
    mock_resp = MagicMock()
    mock_resp.status_code = 409
    mock_resp.json.return_value = {"detail": conflict_detail}
    mock_client = AsyncMock()
    mock_client.post.return_value = mock_resp
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with (
        patch("app.services.reservation_service.settings") as mock_settings,
        patch("app.services.reservation_service.httpx.AsyncClient", return_value=mock_client),
    ):
        mock_settings.internal_api_token = "tok"
        mock_settings.cabling_service_url = "http://cabling:8000"
        with pytest.raises(ForkMembershipRefused) as excinfo:
            await _create_reservation_fork(uuid.uuid4(), uuid.uuid4())

    assert excinfo.value.device_ids == []
    assert excinfo.value.detail == conflict_detail
    assert excinfo.value.status_code == 409
    # The message is fixed text and the status, never cabling's detail.
    assert str(excinfo.value) == "Cabling refused the fork create with 409"


@pytest.mark.asyncio
async def test_create_reservation_fork_raises_membership_refused_on_422(device_set_read):
    """S2 review fix, round 2 on 2ade362c: the definitive-refusal set is exactly
    {409, 422}. A 422 (a request-shape refusal unrelated to L3, which ADR 0014
    phase 1 removed from fork create entirely) is still cabling's definitive
    refusal, not a transient failure, and must not be retried."""
    detail = {"error": "some_shape_refusal"}
    mock_resp = MagicMock()
    mock_resp.status_code = 422
    mock_resp.json.return_value = {"detail": detail}
    mock_client = AsyncMock()
    mock_client.post.return_value = mock_resp
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with (
        patch("app.services.reservation_service.settings") as mock_settings,
        patch("app.services.reservation_service.httpx.AsyncClient", return_value=mock_client),
    ):
        mock_settings.internal_api_token = "tok"
        mock_settings.cabling_service_url = "http://cabling:8000"
        with pytest.raises(ForkMembershipRefused) as excinfo:
            await _create_reservation_fork(uuid.uuid4(), uuid.uuid4())

    assert excinfo.value.device_ids == []
    assert excinfo.value.detail == detail


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [403, 404])
async def test_create_reservation_fork_403_and_404_raise_runtime_error(
    status_code, device_set_read
):
    """S2 review fix, round 2 on 2ade362c: every 4xx OTHER than {409, 422} stays a
    plain RuntimeError (retried, then healed by the sweep backstop), because a
    rotated internal token (403) or a mid-deploy route gap (404) can resolve
    itself and must not permanently disable fork creation for the process
    lifetime the way ForkMembershipRefused would."""
    mock_resp = MagicMock()
    mock_resp.status_code = status_code
    mock_resp.text = "boom"
    mock_client = AsyncMock()
    mock_client.post.return_value = mock_resp
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with (
        patch("app.services.reservation_service.settings") as mock_settings,
        patch("app.services.reservation_service.httpx.AsyncClient", return_value=mock_client),
    ):
        mock_settings.internal_api_token = "tok"
        mock_settings.cabling_service_url = "http://cabling:8000"
        with pytest.raises(RuntimeError):
            await _create_reservation_fork(uuid.uuid4(), uuid.uuid4())


@pytest.mark.asyncio
async def test_fork_best_effort_swallows_exhausted_retries():
    """A fork-create that fails every retry is logged and swallowed: it must NOT
    raise out and strand the provisioned reservation."""
    with patch(
        "app.services.reservation_service._create_reservation_fork",
        new=AsyncMock(side_effect=RuntimeError("cabling down")),
    ):
        # No exception escapes.
        result = await _create_reservation_fork_best_effort(uuid.uuid4(), uuid.uuid4())
    # Exhausted-retries is the one genuine failure the bool contract reports (issue
    # #448 item 1: the sweep's give-up counter relies on this).
    assert result is False


@pytest.mark.asyncio
async def test_fork_best_effort_membership_refused_is_not_retried(caplog):
    """D3 of the 2026-09-04 fork endpoint-membership fix: a cabling 409
    (ForkMembershipRefused) is treated as definitive, not transient. No retry (the
    mocked create is awaited exactly once), a WARNING is logged with the offending
    device ids, no fork is created, and the reservation is marked so the backstop
    will not retry it either (True is returned: this is a settled outcome, not the
    retry-exhausted failure)."""
    refused_ids = [str(uuid.uuid4())]
    mock_create = AsyncMock(side_effect=ForkMembershipRefused(refused_ids))
    reservation_id = uuid.uuid4()
    # The first refusal is written to the row (RES-FORK-21), which is what makes it
    # a WARNING; tests/test_wiring_refusal.py pins the write itself.
    record = AsyncMock(return_value="written")
    with (
        patch("app.services.reservation_service._create_reservation_fork", new=mock_create),
        patch("app.services.reservation_service._record_wiring_refusal", new=record),
        caplog.at_level("WARNING", logger="app.services.reservation_service"),
    ):
        result = await _create_reservation_fork_best_effort(reservation_id, uuid.uuid4())

    assert result is True
    mock_create.assert_awaited_once()
    record.assert_awaited_once_with(
        reservation_id, {"reason": "other", "ports": [], "ports_omitted": 0}
    )
    warning_records = [
        r
        for r in caplog.records
        if getattr(r, "action", None) == "reservation_fork_membership_refused"
    ]
    assert len(warning_records) == 1
    assert warning_records[0].device_ids == refused_ids
    assert is_fork_membership_refused(reservation_id) is True
    _fork_membership_refused.discard(reservation_id)


@pytest.mark.asyncio
async def test_fork_best_effort_port_claim_409_is_not_retried_and_left_for_the_sweep(caplog):
    """Issue #721 made a cross-reservation port-claim 409 (no device_ids, just a
    conflicts list) as final as the fork_device_not_member shape above. The
    2026-12-16 change keeps half of that: within this call it is still not retried
    (one create, a WARNING logged, no fork, True returned, a settled outcome and
    not the retry-exhausted failure), but it is no longer final: the reservation
    is NOT marked, so the sweep's backstop asks cabling again every tick until the
    other booking lets the port go (RES-FORK-2), and the refusal is recorded on the
    reservation with its port (RES-FORK-21)."""
    device_id = str(uuid.uuid4())
    conflict_detail = {
        "message": "One or more ports are already claimed by another active reservation",
        "conflicts": [
            {"reservation_id": str(uuid.uuid4()), "device_id": device_id, "port": "eth5"}
        ],
    }
    mock_create = AsyncMock(side_effect=ForkMembershipRefused([], conflict_detail, status_code=409))
    reservation_id = uuid.uuid4()
    record = AsyncMock(return_value="written")
    with (
        patch("app.services.reservation_service._create_reservation_fork", new=mock_create),
        patch("app.services.reservation_service._record_wiring_refusal", new=record),
        caplog.at_level("WARNING", logger="app.services.reservation_service"),
    ):
        result = await _create_reservation_fork_best_effort(reservation_id, uuid.uuid4())

    assert result is True
    mock_create.assert_awaited_once()
    record.assert_awaited_once_with(
        reservation_id,
        {
            "reason": "port_claimed",
            "ports": [{"device_id": device_id, "port": "eth5"}],
            "ports_omitted": 0,
        },
    )
    warning_records = [
        r
        for r in caplog.records
        if getattr(r, "action", None) == "reservation_fork_membership_refused"
    ]
    assert len(warning_records) == 1
    assert warning_records[0].device_ids == []
    assert warning_records[0].status_code == 409
    # Cabling's detail is not logged, in the message or as an extra.
    assert not hasattr(warning_records[0], "detail")
    assert "already claimed" not in caplog.text
    assert "eth5" not in caplog.text
    assert warning_records[0].reason == "port_claimed"
    assert warning_records[0].final is False
    assert is_fork_membership_refused(reservation_id) is False


@pytest.mark.asyncio
async def test_fork_best_effort_skips_no_topology():
    """No topology means the best-effort wrapper short-circuits without retrying."""
    with patch(
        "app.services.reservation_service._create_reservation_fork",
        new=AsyncMock(),
    ) as mock_fork:
        result = await _create_reservation_fork_best_effort(uuid.uuid4(), None)
    mock_fork.assert_not_called()
    # A null topology is a deliberate skip, not a failure: the bool contract reports
    # True (issue #448 item 1).
    assert result is True


@pytest.mark.asyncio
async def test_create_reservation_invokes_fork_when_topology_present():
    """End-to-end: an ACTIVE reservation with a topology fires fork creation once."""
    topology_id = uuid.uuid4()
    async with TestSessionLocal() as db:
        devices = [_make_device(DEVICE_A, exclusive=False)]
        data = ReservationCreate(
            device_ids=[DEVICE_A],
            topology_id=topology_id,
            start_time=NOW,
            end_time=NOW + timedelta(hours=3),
        )
        fork_mock = AsyncMock()
        with (
            patch(
                "app.services.reservation_service._fetch_devices",
                new=AsyncMock(return_value=devices),
            ),
            patch(
                "app.services.reservation_service._validate_topology_connectivity",
                new=AsyncMock(),
            ),
            patch("app.services.reservation_service._update_device_statuses", new=AsyncMock()),
            patch(
                "app.services.reservation_service._create_reservation_fork_best_effort",
                new=fork_mock,
            ),
        ):
            res = await create_reservation(db, data, USER_ID, "token")
        assert res.status == ReservationStatus.ACTIVE
        fork_mock.assert_awaited_once()
        called_args = fork_mock.call_args.args
        assert called_args[0] == res.id
        assert called_args[1] == topology_id
        # The booking user is threaded through as created_by (issue #134).
        assert fork_mock.call_args.kwargs["created_by"] == str(USER_ID)
