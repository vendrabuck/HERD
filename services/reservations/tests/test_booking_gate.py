"""The one booking gate every writer that creates or widens a hold passes (issue #1952).

A create, a PATCH that adds a device, and a PATCH that extends the end time each take
the per-device advisory locks through `_claim_device_windows`: ONE sorted pass over
every device the write judges, after every inventory and cabling call, before the
first conflict read. A PATCH then locks its row and refuses when another edit of the
same reservation committed a different end or device set since it read the row.

SQLite has no advisory locks and shares one connection between sessions, so this file
pins the ORDER of the steps and the refusals; the real concurrency is proven on
Postgres by test_reservation_booking_race_live_pg.py.
"""

import ast
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base, engine
from app.models.outbox import OutboxEvent
from app.models.reservation import Reservation, ReservationStatus, TopologyType
from app.schemas.reservation import ReservationCreate, ReservationUpdate
from app.services import reservation_service as svc
from app.services.reservation_service import (
    RESERVATION_CHANGED_DURING_EDIT,
    ReservationChangedDuringEdit,
    ReservationStatusChanged,
    create_reservation,
    update_reservation,
)
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

Session = async_sessionmaker(engine, expire_on_commit=False)

SVC = "app.services.reservation_service"
OWNER = uuid.uuid4()
D1, D2, D3, D4 = sorted((uuid.uuid4() for _ in range(4)), key=str)
TOPOLOGY = uuid.uuid4()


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


def _device(device_id):
    return {
        "id": str(device_id),
        "name": f"dev-{str(device_id)[:8]}",
        "topology_type": "PHYSICAL",
        "status": "AVAILABLE",
        "exclusive": True,
    }


async def _insert(device_ids, *, status=ReservationStatus.PENDING, topology_id=None):
    rid = uuid.uuid4()
    start = NOW + timedelta(hours=1)
    async with Session() as s:
        s.add(
            Reservation(
                id=rid,
                user_id=OWNER,
                device_ids=[str(d) for d in device_ids],
                topology_id=topology_id,
                topology_type=TopologyType.PHYSICAL,
                purpose="t",
                start_time=start,
                end_time=start + timedelta(hours=2),
                status=status,
            )
        )
        await s.commit()
    return rid


async def _row(rid):
    async with Session() as s:
        return (await s.execute(select(Reservation).where(Reservation.id == rid))).scalar_one()


@pytest.fixture
def steps():
    """Record, in order, every HTTP call, lock pass, conflict check, and row re-read of
    a write, each real step still running (the HTTP calls answer as inventory and
    cabling would)."""
    log: list[tuple] = []
    real_locks = svc._acquire_device_locks
    real_check = svc._assert_no_window_conflicts
    real_row = svc._assert_row_as_read

    async def fetch(ids, token):
        log.append(("http", "inventory"))
        return [_device(d) for d in ids]

    async def topology(topology_id, device_ids, **kwargs):
        log.append(("http", "cabling"))

    async def locks(db, device_ids):
        log.append(("lock", tuple(sorted({str(d) for d in device_ids}))))
        await real_locks(db, device_ids)

    async def check(db, device_ids, start, end, **kwargs):
        log.append(("check", kwargs.get("window_label", "requested window"), frozenset(device_ids)))
        await real_check(db, device_ids, start, end, **kwargs)

    async def row(*args):
        log.append(("row",))
        await real_row(*args)

    with (
        patch(f"{SVC}._fetch_devices", new=fetch),
        patch(f"{SVC}._validate_topology_connectivity", new=topology),
        patch(f"{SVC}._acquire_device_locks", new=locks),
        patch(f"{SVC}._assert_no_window_conflicts", new=check),
        patch(f"{SVC}._assert_row_as_read", new=row),
        patch(f"{SVC}._update_device_statuses", new=AsyncMock()),
    ):
        yield log


async def _patch(rid, **body):
    async with Session() as s:
        return await update_reservation(
            s, rid, OWNER, ReservationUpdate.model_validate(body), token="t"
        )


def _keys(*devices):
    return tuple(sorted(str(d) for d in devices))


# Each widening write: (reservation devices, topology?, PATCH body, the one lock pass,
# the checks in order, each its devices as a set). The extension claims the row's
# devices, the add the added ones.
WIDENING = {
    "extend": ([D3, D1], False, {"end": 3}, _keys(D1, D3), [("extended window", {D3, D1})]),
    "add": ([D3], False, {"devices": [D3, D2]}, _keys(D2), [("requested window", {D2})]),
    "extend-and-add": (
        [D4, D2],
        False,
        {"end": 3, "devices": [D4, D2, D3, D1]},
        _keys(D1, D2, D3, D4),
        [("extended window", {D4, D2}), ("requested window", {D3, D1})],
    ),
    "extend-and-add-on-a-topology": (
        [D4],
        True,
        {"end": 3, "devices": [D4, D1]},
        _keys(D1, D4),
        [("extended window", {D4}), ("requested window", {D1})],
    ),
    "extend-add-and-remove": (
        [D4, D2],
        False,
        {"end": 3, "devices": [D4, D1]},
        _keys(D1, D2, D4),
        [("extended window", {D4, D2}), ("requested window", {D1})],
    ),
}


def _body(spec):
    body = {}
    if "end" in spec:
        body["end_time"] = (NOW + timedelta(hours=1 + spec["end"])).isoformat()
    if "devices" in spec:
        body["device_ids"] = [str(d) for d in spec["devices"]]
    return body


@pytest.mark.parametrize("case", list(WIDENING))
async def test_a_widening_edit_locks_once_after_its_http_calls_and_before_its_checks(steps, case):
    devices, on_topology, spec, lock, checks = WIDENING[case]
    rid = await _insert(devices, topology_id=TOPOLOGY if on_topology else None)

    assert isinstance(await _patch(rid, **_body(spec)), Reservation)

    kinds = [s[0] for s in steps]
    assert [s for s in steps if s[0] == "lock"] == [("lock", lock)]
    at = kinds.index("lock")
    assert "http" in kinds and all(k == "http" for k in kinds[:at])
    assert [(s[1], s[2]) for s in steps[at + 1 : -1]] == checks
    assert steps[-1] == ("row",)
    if on_topology:
        assert ("http", "cabling") in steps[:at]


async def test_a_create_locks_its_devices_once_after_its_http_call_and_before_its_check(steps):
    body = ReservationCreate(
        device_ids=[D3, D1], start_time=NOW + timedelta(hours=1), end_time=NOW + timedelta(hours=2)
    )
    async with Session() as s:
        made = await create_reservation(s, body, OWNER, "t")
    assert made.status == ReservationStatus.PENDING
    assert steps == [
        ("http", "inventory"),
        ("lock", _keys(D1, D3)),
        ("check", "requested window", {D3, D1}),
    ]


async def test_a_request_refused_twice_answers_the_device_set_refusal_before_the_extension(
    steps,
):
    """Every HTTP call and the validation it feeds come before the gate, so an edit
    whose extension overlaps a booking and whose new device set mixes topology types
    is refused for the mix (400), with no lock taken and no window judged."""
    rid = await _insert([D1])
    async with Session() as s:
        s.add(
            Reservation(
                user_id=uuid.uuid4(),
                device_ids=[str(D1)],
                topology_type=TopologyType.PHYSICAL,
                purpose="t",
                start_time=NOW + timedelta(hours=3),
                end_time=NOW + timedelta(hours=4),
                status=ReservationStatus.PENDING,
            )
        )
        await s.commit()

    async def mixed(ids, token):
        steps.append(("http", "inventory"))
        return [{**_device(d), "topology_type": "CLOUD" if d == D2 else "PHYSICAL"} for d in ids]

    with patch(f"{SVC}._fetch_devices", new=mixed):
        with pytest.raises(ValueError, match="^All devices must share the same topology type"):
            await _patch(
                rid,
                end_time=(NOW + timedelta(hours=5)).isoformat(),
                device_ids=[str(D1), str(D2)],
            )
    assert [s for s in steps if s[0] != "http"] == []
    assert (await _row(rid)).end_time.replace(tzinfo=timezone.utc) == NOW + timedelta(hours=3)


# Edits that create or widen no hold: no lock, no conflict read, no row re-read.
NARROWING = {
    "purpose-only": {"purpose": "new purpose"},
    "shorten": {"end": 1},
    "same-end": {"end": 2},
    "remove-only": {"devices": [D1]},
    "same-devices": {"devices": [D2, D1]},
    "shorten-and-remove": {"end": 1, "devices": [D2]},
}


@pytest.mark.parametrize("case", list(NARROWING))
async def test_an_edit_that_widens_no_hold_takes_no_lock(steps, case):
    rid = await _insert([D1, D2])
    spec = NARROWING[case]
    body = _body(spec)
    if "purpose" in spec:
        body["purpose"] = spec["purpose"]

    assert isinstance(await _patch(rid, **body), Reservation)

    assert [s for s in steps if s[0] != "http"] == []


def _second_edit(rid, what):
    """Commit, on a second session, what another edit of the row would have."""

    async def apply():
        async with Session() as other:
            if what == "end-moved":
                await other.execute(
                    update(Reservation)
                    .where(Reservation.id == rid)
                    .values(end_time=NOW + timedelta(hours=4))
                )
            elif what in ("status-moved", "status-moved-and-device-added"):
                await other.execute(
                    update(Reservation)
                    .where(Reservation.id == rid)
                    .values(status=ReservationStatus.PENDING_PROVISION)
                )
            if what not in ("end-moved", "status-moved"):
                row = (
                    await other.execute(select(Reservation).where(Reservation.id == rid))
                ).scalar_one()
                row.device_ids = [] if what == "device-removed" else [D1, D4]
            await other.commit()

    return apply


MOVED = {
    "end-moved": (ReservationChangedDuringEdit, RESERVATION_CHANGED_DURING_EDIT),
    "device-added": (ReservationChangedDuringEdit, RESERVATION_CHANGED_DURING_EDIT),
    "device-removed": (ReservationChangedDuringEdit, RESERVATION_CHANGED_DURING_EDIT),
    "status-moved": (
        ReservationStatusChanged,
        "Reservation changed status during the update (PENDING to PENDING_PROVISION); "
        "nothing was changed",
    ),
    # A moved status is named first, whatever else moved with it (activation attaches
    # instance devices as it moves the row).
    "status-moved-and-device-added": (
        ReservationStatusChanged,
        "Reservation changed status during the update (PENDING to PENDING_PROVISION); "
        "nothing was changed",
    ),
}


@pytest.mark.parametrize("body", ["extend", "add"])
@pytest.mark.parametrize("moved", list(MOVED))
async def test_a_widening_edit_refuses_a_row_another_edit_changed_since_it_read_it(
    steps, caplog, moved, body
):
    """The other edit commits while this one is inside the gate, after its checks and
    before its row re-read (nothing of this edit is flushed yet)."""
    rid = await _insert([D1])
    before = await _row(rid)
    real_gate = svc._claim_device_windows
    other = _second_edit(rid, moved)

    async def gate_then_other_edit(db, claims):
        await real_gate(db, claims)
        await other()

    request = (
        {"end_time": (NOW + timedelta(hours=5)).isoformat()}
        if body == "extend"
        else {"device_ids": [str(D1), str(D2)]}
    )
    with patch(f"{SVC}._claim_device_windows", new=gate_then_other_edit):
        with pytest.raises(LookupError) as refused:
            await _patch(rid, **request)
    after_other = await _row(rid)

    error, sentence = MOVED[moved]
    assert type(refused.value) is error
    assert str(refused.value) == sentence
    # Nothing of this edit was kept: the row is exactly what the other edit left.
    assert after_other.purpose == before.purpose
    if moved == "end-moved":
        assert after_other.end_time.replace(tzinfo=timezone.utc) == NOW + timedelta(hours=4)
    else:
        assert after_other.end_time == before.end_time
    if moved in ("device-added", "status-moved-and-device-added"):
        assert set(after_other.device_ids) == {D1, D4}
    elif moved == "device-removed":
        assert list(after_other.device_ids) == []
    else:
        assert list(after_other.device_ids) == [D1]
    async with Session() as s:
        assert (await s.execute(select(OutboxEvent))).scalars().all() == []
    action = (
        "reservation_update_lost_race"
        if moved.startswith("status-moved")
        else "reservation_update_concurrent_edit"
    )
    assert [r.action for r in caplog.records if hasattr(r, "action")] == [action]


async def test_a_widening_edit_of_an_unchanged_row_passes_the_re_read(steps):
    rid = await _insert([D1])
    made = await _patch(rid, end_time=(NOW + timedelta(hours=5)).isoformat())
    assert made.end_time.replace(tzinfo=timezone.utc) == NOW + timedelta(hours=5)
    assert steps[-1] == ("row",)


async def test_the_route_answers_the_concurrent_edit_refusal_as_a_plain_409(steps):
    from app.database import get_db
    from app.dependencies.auth import get_current_user_payload
    from app.main import app
    from app.routers.reservations import bearer_scheme
    from httpx import ASGITransport, AsyncClient

    from tests._harness import override_bearer

    rid = await _insert([D1])
    real_gate = svc._claim_device_windows
    other = _second_edit(rid, "end-moved")

    async def gate_then_other_edit(db, claims):
        await real_gate(db, claims)
        await other()

    async def pg_db():
        async with Session() as s:
            yield s

    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": str(OWNER),
        "username": "u",
        "role": "admin",
    }
    app.dependency_overrides[bearer_scheme] = override_bearer
    app.dependency_overrides[get_db] = pg_db
    try:
        with patch(f"{SVC}._claim_device_windows", new=gate_then_other_edit):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as ac:
                resp = await ac.patch(f"/{rid}", json={"device_ids": [str(D1), str(D2)]})
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 409
    assert json.loads(resp.text) == {"detail": RESERVATION_CHANGED_DURING_EDIT}


# --- the gate is the only path to the locks and the conflict check ---------------


def _calls_by_function(source: str) -> dict[str, set[str]]:
    """For each top-level function of `source` (reservation_service.py's text), the
    names it calls."""
    tree = ast.parse(source)
    found: dict[str, set[str]] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            found[node.name] = {
                c.func.id
                for c in ast.walk(node)
                if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)
            }
    return found


def test_only_the_gate_takes_device_locks_or_judges_a_window_for_a_write():
    """`_acquire_device_locks` and `_assert_no_window_conflicts` are called by
    `_claim_device_windows` alone, and the gate by create and the PATCH alone, so no
    booking writer can judge a window without the locks or lock in a second pass."""
    calls = _calls_by_function(Path(svc.__file__).read_text())
    names = ("_acquire_device_locks", "_assert_no_window_conflicts", "_claim_device_windows")
    callers = {name: sorted(fn for fn, called in calls.items() if name in called) for name in names}
    assert callers == {
        "_acquire_device_locks": ["_claim_device_windows"],
        "_assert_no_window_conflicts": ["_claim_device_windows"],
        "_claim_device_windows": ["create_reservation", "update_reservation"],
    }


def test_the_scan_sees_a_direct_call_inside_a_writer():
    """The scan is not vacuous: a writer that calls the lock helper itself is found."""
    source = Path(svc.__file__).read_text()
    marker = "    claims: list[WindowClaim] = []\n"
    assert source.count(marker) == 1
    planted = source.replace(marker, marker + "    await _acquire_device_locks(db, [])\n")
    assert "update_reservation" in {
        fn
        for fn, called in _calls_by_function(planted).items()
        if "_acquire_device_locks" in called
    }
