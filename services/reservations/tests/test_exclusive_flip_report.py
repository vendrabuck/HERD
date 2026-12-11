"""A booking writer that judged a device shared reads it again after its commit and
reports a hold over another reservation's when the device became exclusive meanwhile
(issue #1965, RES-CONFLICT-10).

Every booking writer reads which of its devices are exclusive before it takes their
locks (no HTTP call under the device locks, RES-CONFLICT-4), so a template made
exclusive inside that gap can leave the writer judging the device shared and
committing a window over another writer's. By decision (the issue's option 2) the
writer detects it after the fact: the devices it judged shared are read again after its
commit, and each one now exclusive that another holding reservation holds over the
claim's window is logged at WARNING as `reservation_exclusive_hold_overlap` with both
reservation ids. Nothing is undone, the answer is unchanged, and a device that stays
shared is never reported.

The fake inventory here answers shared on the first read and exclusive on the second,
which is what the writer sees when the flip lands between its read and its commit; the
other reservation is seeded as if another writer committed it in that gap. The real
interleaving is staged on Postgres in test_reservation_booking_race_live_pg.py.
"""

import logging
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base, engine, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.reservation import (
    Reservation,
    ReservationDynamicRequest,
    ReservationStatus,
    TopologyType,
)
from app.routers.reservations import bearer_scheme
from app.schemas.reservation import ReservationCreate, ReservationUpdate
from app.services import reservation_service as svc
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests._harness import override_bearer

Session = async_sessionmaker(engine, expire_on_commit=False)
SVC = "app.services.reservation_service"
OWNER = uuid.uuid4()
H = timedelta(hours=1)
FLIP = "reservation_exclusive_hold_overlap"
UNREAD = "reservation_exclusive_recheck_failed"


@pytest.fixture(autouse=True)
def _clock():
    """Read the clock when each test starts, never at import (#1561)."""
    global B
    B = datetime.now(timezone.utc).replace(microsecond=0) + 2 * H


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


D, E = sorted((uuid.uuid4() for _ in range(2)), key=str)


async def _insert(devices, start, end, *, status=ReservationStatus.PENDING, request=None):
    rid = uuid.uuid4()
    async with Session() as s:
        row = Reservation(
            id=rid,
            user_id=OWNER,
            device_ids=[str(d) for d in devices],
            topology_type=TopologyType.PHYSICAL,
            purpose="t",
            start_time=start,
            end_time=end,
            status=status,
        )
        if request is not None:
            row.dynamic_requests = [ReservationDynamicRequest(template_id=uuid.uuid4())]
        s.add(row)
        await s.commit()
    return rid


class Inventory:
    """`_fetch_devices` answering each device in `flips` shared on its first read and
    exclusive from then on, every device in `shared` always shared, the rest always
    exclusive; `fail_after` makes every read after that many fail."""

    def __init__(self, flips=(), shared=(), fail_after=None):
        self.flips, self.shared, self.fail_after = set(flips), set(shared), fail_after
        self.reads: list[list[uuid.UUID]] = []

    async def __call__(self, ids, token):
        self.reads.append(list(ids))
        if self.fail_after is not None and len(self.reads) > self.fail_after:
            raise RuntimeError("inventory unreachable")
        first = len(self.reads) == 1
        return [
            {
                "id": str(d),
                "name": f"dev-{str(d)[:8]}",
                "topology_type": "PHYSICAL",
                "status": "AVAILABLE",
                "exclusive": not (d in self.shared or (d in self.flips and first)),
            }
            for d in ids
        ]


def _reports(caplog, action=FLIP):
    return [r for r in caplog.records if getattr(r, "action", None) == action]


async def _create(devices, start, end):
    body = ReservationCreate(device_ids=list(devices), start_time=start, end_time=end)
    async with Session() as s:
        return await svc.create_reservation(s, body, OWNER, "t")


async def _patch(rid, **body):
    async with Session() as s:
        return await svc.update_reservation(
            s, rid, OWNER, ReservationUpdate.model_validate(body), token="t"
        )


@pytest.fixture(autouse=True)
def quiet_inventory_writes():
    with patch(f"{SVC}._update_device_statuses", new=AsyncMock()):
        yield


async def _write(writer, other_window=(2, 3)):
    """Seed the other holder of D over `other_window` (hours past B), then run
    `writer`; each writer's own claim on D covers [B + 2h, B + 3h)."""
    other = await _insert([D], B + other_window[0] * H, B + other_window[1] * H)
    if writer == "create":
        made = await _create([D], B + 2 * H, B + 3 * H)
    elif writer == "extend":
        mine = await _insert([D], B, B + 2 * H)
        made = await _patch(mine, end_time=(B + 3 * H).isoformat())
    else:
        mine = await _insert([E], B + 2 * H, B + 3 * H)
        made = await _patch(mine, device_ids=[str(E), str(D)])
    return other, made


WRITERS = ["create", "extend", "add"]


@pytest.mark.parametrize("writer", WRITERS)
async def test_a_writer_that_judged_a_device_shared_reports_it_once_it_reads_exclusive(
    writer, caplog
):
    inventory = Inventory(flips=[D])
    with patch(f"{SVC}._fetch_devices", new=inventory):
        with caplog.at_level(logging.WARNING, logger=svc.logger.name):
            other, made = await _write(writer)
    assert isinstance(made, Reservation)
    [report] = _reports(caplog)
    assert (report.reservation_id, report.other_reservation_id, report.device_id) == (
        str(made.id),
        str(other),
        str(D),
    )
    assert report.levelno == logging.WARNING
    assert report.getMessage() == (
        f"Reservation {made.id} and reservation {other} hold device {D} over overlapping "
        f"windows: the device became exclusive after reservation {made.id} judged it shared"
    )
    # The read again asks only for what was judged shared.
    assert inventory.reads[-1] == [D]


@pytest.mark.parametrize("writer", WRITERS)
async def test_a_device_that_stays_shared_is_never_reported(writer, caplog):
    inventory = Inventory(shared=[D])
    with patch(f"{SVC}._fetch_devices", new=inventory):
        with caplog.at_level(logging.WARNING, logger=svc.logger.name):
            _, made = await _write(writer)
    assert isinstance(made, Reservation)
    assert _reports(caplog) == []
    assert inventory.reads[-1] == [D]


@pytest.mark.parametrize("writer", WRITERS)
async def test_a_writer_that_judged_every_device_exclusive_reads_nothing_again(writer, caplog):
    inventory = Inventory()
    with patch(f"{SVC}._fetch_devices", new=inventory):
        with caplog.at_level(logging.WARNING, logger=svc.logger.name):
            _, made = await _write(writer, other_window=(5, 6))
    assert isinstance(made, Reservation)
    assert len(inventory.reads) == 1
    assert _reports(caplog) == [] and _reports(caplog, UNREAD) == []


@pytest.mark.parametrize("window", [(3, 4), (1, 2)], ids=["after", "before"])
@pytest.mark.parametrize("writer", WRITERS)
async def test_a_flipped_device_with_no_overlapping_holder_is_not_reported(writer, window, caplog):
    """The other holder touches the claim's window on one side only (half-open)."""
    with patch(f"{SVC}._fetch_devices", new=Inventory(flips=[D])):
        with caplog.at_level(logging.WARNING, logger=svc.logger.name):
            if writer == "extend" and window == (1, 2):
                window = (0, 1)  # the extension's claim is [B + 2h, B + 3h) only
            _, made = await _write(writer, other_window=window)
    assert isinstance(made, Reservation)
    assert _reports(caplog) == []


@pytest.mark.parametrize("status", [ReservationStatus.CANCELLED, ReservationStatus.COMPLETED])
async def test_an_ended_reservation_is_not_a_holder(status, caplog):
    await _insert([D], B + 2 * H, B + 3 * H, status=status)
    with patch(f"{SVC}._fetch_devices", new=Inventory(flips=[D])):
        with caplog.at_level(logging.WARNING, logger=svc.logger.name):
            made = await _create([D], B + 2 * H, B + 3 * H)
    assert isinstance(made, Reservation)
    assert _reports(caplog) == []


@pytest.mark.parametrize("writer", WRITERS)
async def test_a_failed_read_again_is_logged_and_the_write_stands(writer, caplog):
    inventory = Inventory(flips=[D], fail_after=1)
    with patch(f"{SVC}._fetch_devices", new=inventory):
        with caplog.at_level(logging.WARNING, logger=svc.logger.name):
            _, made = await _write(writer)
    assert isinstance(made, Reservation)
    assert _reports(caplog) == []
    [unread] = _reports(caplog, UNREAD)
    assert (unread.reservation_id, unread.device_ids) == (str(made.id), [str(D)])


async def test_the_provision_result_reads_again_through_the_internal_route(caplog, monkeypatch):
    """The provision result judges its reported devices as the system does; a device it
    read shared and reads exclusive after its commit is reported like any writer's."""
    a = await _insert([E], B, B + 5 * H, status=ReservationStatus.PENDING_PROVISION, request=True)
    other = await _insert([D], B + H, B + 2 * H)
    reads = []

    async def system(ids):
        reads.append(list(ids))
        return [{"id": str(d), "exclusive": len(reads) > 1} for d in ids]

    with (
        patch(f"{SVC}._fetch_devices_best_effort", new=system),
        patch(f"{SVC}._create_reservation_fork_best_effort", new=AsyncMock()),
        caplog.at_level(logging.WARNING, logger=svc.logger.name),
    ):
        async with Session() as s:
            row, applied = await svc.apply_provision_result(s, a, succeeded=True, device_ids=[D])
    assert applied and row.status == ReservationStatus.ACTIVE
    [report] = _reports(caplog)
    assert (report.reservation_id, report.other_reservation_id) == (str(a), str(other))
    assert reads == [[D], [D]]


async def test_the_routes_keep_their_answers_when_they_report(caplog):
    async def db():
        async with Session() as s:
            yield s

    app.dependency_overrides[get_db] = db
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": str(OWNER),
        "username": "u",
        "role": "admin",
    }
    app.dependency_overrides[bearer_scheme] = override_bearer
    other = await _insert([D], B + 2 * H, B + 3 * H)
    mine = await _insert([D], B, B + 2 * H)
    try:
        with caplog.at_level(logging.WARNING, logger=svc.logger.name):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as ac:
                with patch(f"{SVC}._fetch_devices", new=Inventory(flips=[D])):
                    created = await ac.post(
                        "/",
                        json={
                            "device_ids": [str(D)],
                            "start_time": (B + 2 * H).isoformat(),
                            "end_time": (B + 3 * H).isoformat(),
                            "purpose": "t",
                        },
                    )
                with patch(f"{SVC}._fetch_devices", new=Inventory(flips=[D])):
                    patched = await ac.patch(f"/{mine}", json={"end_time": (B + 3 * H).isoformat()})
    finally:
        app.dependency_overrides.clear()
    assert created.status_code == 201, created.text
    assert patched.status_code == 200, patched.text
    pairs = {(r.reservation_id, r.other_reservation_id) for r in _reports(caplog)}
    made = created.json()["id"]
    assert (made, str(other)) in pairs
    assert (str(mine), str(other)) in pairs and (str(mine), made) in pairs
