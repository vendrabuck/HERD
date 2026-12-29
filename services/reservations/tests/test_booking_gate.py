"""The one booking gate every writer that creates or widens a hold passes (issue #1952).

A create, a PATCH that adds a device, a PATCH that extends the end time, and a
provision result attaching instance devices (issue #1964) each take the per-device
advisory locks through `_claim_device_windows`: ONE sorted pass over
every device the write judges, after every inventory and cabling call, before the
first conflict read. Every PATCH that sets the end time or changes the device set
then locks its row and refuses when another edit of the same reservation committed a
different end or device set since it read the row. A scan of every module of the
reservations app pins that the lock helper, the window refusal, the gate, and the two
conflict readers are named only where ALLOWED lists them.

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


# Edits that create or widen no hold: no device lock and no conflict read. One that
# sets the end time or changes the device set still re-reads its row under the row's
# lock, since what it writes is judged against the row it read; one that writes
# neither (a purpose, the same device set) does not.
NARROWING = {
    "purpose-only": ({"purpose": "new purpose"}, []),
    "same-devices": ({"devices": [D2, D1]}, []),
    "shorten": ({"end": 1}, [("row",)]),
    "same-end": ({"end": 2}, [("row",)]),
    "remove-only": ({"devices": [D1]}, [("row",)]),
    "shorten-and-remove": ({"end": 1, "devices": [D2]}, [("row",)]),
}


@pytest.mark.parametrize("case", list(NARROWING))
async def test_an_edit_that_widens_no_hold_takes_no_lock(steps, case):
    rid = await _insert([D1, D2])
    spec, expected = NARROWING[case]
    body = _body(spec)
    if "purpose" in spec:
        body["purpose"] = spec["purpose"]

    assert isinstance(await _patch(rid, **body), Reservation)

    assert [s for s in steps if s[0] != "http"] == expected


@pytest.mark.parametrize("moved", ["end-moved", "device-added", "device-removed"])
@pytest.mark.parametrize("body", ["shorten", "remove"])
async def test_a_narrowing_edit_refuses_a_row_another_edit_changed_since_it_read_it(
    steps, caplog, moved, body
):
    """A shortening or a removal is judged against the row it read; when another edit
    committed a different end or device set before this one's re-read, it is refused
    and keeps nothing, and its transaction is over (no lock outlives the refusal)."""
    rid = await _insert([D1, D2])
    other = _second_edit(rid, moved)
    recorded_re_read = svc._assert_row_as_read

    async def other_edit_then_re_read(*args):
        await other()
        await recorded_re_read(*args)

    request = (
        {"end_time": (NOW + timedelta(hours=2)).isoformat()}
        if body == "shorten"
        else {"device_ids": [str(D1)]}
    )
    after_other = None
    with patch(f"{SVC}._assert_row_as_read", new=other_edit_then_re_read):
        async with Session() as s:
            with pytest.raises(ReservationChangedDuringEdit) as refused:
                await update_reservation(
                    s, rid, OWNER, ReservationUpdate.model_validate(request), token="t"
                )
            assert not s.in_transaction()
    after_other = await _row(rid)

    assert str(refused.value) == RESERVATION_CHANGED_DURING_EDIT
    assert [s for s in steps if s[0] not in ("http", "row")] == []
    if moved == "end-moved":
        assert after_other.end_time.replace(tzinfo=timezone.utc) == NOW + timedelta(hours=4)
    else:
        assert after_other.end_time.replace(tzinfo=timezone.utc) == NOW + timedelta(hours=3)
    expected_devices = {"end-moved": {D1, D2}, "device-added": {D1, D4}, "device-removed": set()}
    assert set(after_other.device_ids) == expected_devices[moved]
    async with Session() as s:
        assert (await s.execute(select(OutboxEvent))).scalars().all() == []
    assert [r.action for r in caplog.records if hasattr(r, "action")] == [
        "reservation_update_concurrent_edit"
    ]


# Every device a writer claims is locked, exclusive or not (RES-CONFLICT-4): only the
# exclusive ones are judged, but the lock pass covers them all.
EVERY_DEVICE = {
    "create": (None, _keys(D1, D2)),
    "extend": ([D1, D2], _keys(D1, D2)),
    "add": ([D1], _keys(D2)),
}


@pytest.mark.parametrize("writer", list(EVERY_DEVICE))
async def test_a_writer_locks_every_device_it_claims_exclusive_or_not(steps, writer):
    reservation_devices, lock = EVERY_DEVICE[writer]
    claimed: list = []
    real_gate = svc._claim_device_windows

    async def record(db, claims):
        claimed.extend(claims)
        await real_gate(db, claims)

    async def d2_shared(ids, token):
        steps.append(("http", "inventory"))
        return [{**_device(d), "exclusive": d != D2} for d in ids]

    with (
        patch(f"{SVC}._fetch_devices", new=d2_shared),
        patch(f"{SVC}._claim_device_windows", new=record),
    ):
        if writer == "create":
            body = ReservationCreate(
                device_ids=[D2, D1],
                start_time=NOW + timedelta(hours=1),
                end_time=NOW + timedelta(hours=2),
            )
            async with Session() as s:
                assert isinstance(await create_reservation(s, body, OWNER, "t"), Reservation)
        else:
            rid = await _insert(reservation_devices)
            spec = {"end": 3} if writer == "extend" else {"devices": [D1, D2]}
            assert isinstance(await _patch(rid, **_body(spec)), Reservation)

    assert [s for s in steps if s[0] == "lock"] == [("lock", lock)]
    # Not vacuous: inventory's answer reached the gate, so D2 was judged shared.
    [claim] = claimed
    assert str(D2) in {str(d) for d in claim.device_ids}
    assert str(D2) not in claim.exclusive_device_ids


def _second_edit(rid, what):
    """Commit, on a second session, what another edit of the row would have."""

    async def apply():
        async with Session() as other:
            if what in ("end-moved", "end-shortened"):
                hours = 4 if what == "end-moved" else 2
                await other.execute(
                    update(Reservation)
                    .where(Reservation.id == rid)
                    .values(end_time=NOW + timedelta(hours=hours))
                )
            elif what in ("status-moved", "status-moved-and-device-added"):
                await other.execute(
                    update(Reservation)
                    .where(Reservation.id == rid)
                    .values(status=ReservationStatus.PENDING_PROVISION)
                )
            if what not in ("end-moved", "end-shortened", "status-moved"):
                row = (
                    await other.execute(select(Reservation).where(Reservation.id == rid))
                ).scalar_one()
                row.device_ids = [] if what == "device-removed" else [D1, D4]
            await other.commit()

    return apply


MOVED = {
    "end-moved": (ReservationChangedDuringEdit, RESERVATION_CHANGED_DURING_EDIT),
    # Shorter than the end this edit read: the extension judged only the span past
    # the end it read, not the span the other edit freed.
    "end-shortened": (ReservationChangedDuringEdit, RESERVATION_CHANGED_DURING_EDIT),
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
    if moved in ("end-moved", "end-shortened"):
        hours = 4 if moved == "end-moved" else 2
        assert after_other.end_time.replace(tzinfo=timezone.utc) == NOW + timedelta(hours=hours)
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

APP = Path(svc.__file__).resolve().parents[1]
SERVICE = "app/services/reservation_service.py"
ROUTER = "app/routers/reservations.py"

# Every place in the reservations app allowed to name each watched helper, as
# "<module path>::<qualified scope>", the scope "<module>" for module level and
# "<scope>:import" for a `from ... import` of the name under its own name.
ALLOWED = {
    "_acquire_device_locks": {
        f"{SERVICE}::_claim_device_windows",
        # A release looks for holders and writes under the same locks, and a scheduled
        # activation waits on them; neither creates a hold (RES-HOLD-12).
        f"{SERVICE}::release_owed_devices",
        f"{SERVICE}::let_releases_under_way_end",
    },
    "_assert_no_window_conflicts": {f"{SERVICE}::_claim_device_windows"},
    "_claim_device_windows": {
        f"{SERVICE}::create_reservation",
        f"{SERVICE}::update_reservation",
        # Attaching a dynamic booking's instance devices (issue #1964).
        f"{SERVICE}::apply_provision_result",
    },
    # The readers. `_assert_no_window_conflicts` is the gate's own judgement; the rest
    # are the read-only callers, by name: the conflict predicate and the availability
    # route, which writes nothing.
    "device_holds": {
        f"{SERVICE}::_assert_no_window_conflicts",
        f"{SERVICE}::_check_conflicts",
        f"{ROUTER}::<module>:import",
        f"{ROUTER}::get_availability",
    },
    "_check_conflicts": set(),
}


class _References(ast.NodeVisitor):
    """Collects, for each watched name, the qualified scope of every node naming it."""

    def __init__(self, path: str, found: dict[str, set[str]]):
        self.path = path
        self.found = found
        self.scope: list[str] = []

    def _here(self) -> str:
        return f"{self.path}::{'.'.join(self.scope) or '<module>'}"

    def _enter(self, node):
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = _enter

    def visit_Name(self, node):
        if node.id in self.found:
            self.found[node.id].add(self._here())

    def visit_Attribute(self, node):
        if node.attr in self.found:
            self.found[node.attr].add(self._here())
        self.generic_visit(node)

    def visit_alias(self, node):
        name = node.name.rsplit(".", 1)[-1]
        if name in self.found:
            renamed = node.asname is not None and node.asname != name
            suffix = f" as {node.asname}" if renamed else ""
            self.found[name].add(f"{self._here()}:import{suffix}")


def _app_sources() -> dict[str, str]:
    return {
        str(p.relative_to(APP.parent)): p.read_text(encoding="utf-8")
        for p in sorted(APP.rglob("*.py"))
    }


def _references(sources: dict[str, str]) -> dict[str, set[str]]:
    found: dict[str, set[str]] = {name: set() for name in ALLOWED}
    for path, source in sources.items():
        _References(path, found).visit(ast.parse(source))
    return found


def _differences(sources: dict[str, str]) -> dict[str, dict[str, list[str]]]:
    """Each watched name whose references differ from ALLOWED: where it is named and
    not allowed ("extra"), and where it is allowed and no longer named ("missing")."""
    out = {}
    for name, places in _references(sources).items():
        extra, missing = places - ALLOWED[name], ALLOWED[name] - places
        if extra or missing:
            out[name] = {"extra": sorted(extra), "missing": sorted(missing)}
    return out


def test_only_the_gate_takes_device_locks_or_judges_a_window_for_a_write():
    """Every module of the reservations app (`app/**/*.py`) is parsed, and every node
    that names a watched helper is recorded with its module and qualified scope (class
    and function names joined by dots, `<module>` at module level): an `ast.Name` (a
    call, an alias assignment, a reference passed along), an `ast.Attribute` (a call
    through a module or an object), and an import alias (`<scope>:import`, plus
    `as <name>` when renamed). The watched helpers are the device lock pass
    `_acquire_device_locks`, the window refusal `_assert_no_window_conflicts`, the
    gate `_claim_device_windows`, and the two readers `device_holds` and
    `_check_conflicts`. The recorded places must equal ALLOWED exactly: a new place
    fails by name ("extra"), and so does an allowed place that no longer names the
    helper ("missing"), so moving a gate call into a helper is a deliberate edit of
    ALLOWED. Names built at run time (a string passed to getattr, a name bound
    outside the app package) are not seen.
    """
    assert _differences(_app_sources()) == {}


def _planted(path: str, old: str, new: str) -> dict[str, str]:
    sources = _app_sources()
    assert sources[path].count(old) == 1, old
    sources[path] = sources[path].replace(old, new)
    return sources


# The PATCH's own claims list (the provision result builds one too, unindented the same).
MARKER = "    # once every HTTP call below is done. Nothing on the row changes before then.\n"
EXPIRATION = "app/tasks/expiration.py"
EXPIRATION_IMPORT = "from app.services.reservation_service import (\n"

# Each plant: (module, the text it lands before or after, the new text, text appended to
# the module, the one place the scan must report as extra).
BYPASSES = {
    "a direct call inside a writer": (
        SERVICE,
        MARKER,
        MARKER + "    await _acquire_device_locks(db, [])\n",
        "",
        ("_acquire_device_locks", f"{SERVICE}::update_reservation"),
    ),
    "a module-level alias": (
        SERVICE,
        MARKER,
        MARKER + "    await _locks(db, [])\n",
        "\n\n_locks = _acquire_device_locks\n",
        ("_acquire_device_locks", f"{SERVICE}::<module>"),
    ),
    "a call from a class method": (
        SERVICE,
        MARKER,
        MARKER + "    await _Writer().write(db)\n",
        "\n\nclass _Writer:\n"
        "    async def write(self, db):\n"
        "        await _assert_no_window_conflicts(db, [], None, None)\n",
        ("_assert_no_window_conflicts", f"{SERVICE}::_Writer.write"),
    ),
    "an import into another module": (
        EXPIRATION,
        EXPIRATION_IMPORT,
        "from app.services.reservation_service import _acquire_device_locks as _l\n"
        + EXPIRATION_IMPORT,
        "",
        ("_acquire_device_locks", f"{EXPIRATION}::<module>:import as _l"),
    ),
    "a call through a module from another module": (
        EXPIRATION,
        EXPIRATION_IMPORT,
        EXPIRATION_IMPORT,
        "\n\nasync def _sweep_write(db, svc):\n    await svc._claim_device_windows(db, [])\n",
        ("_claim_device_windows", f"{EXPIRATION}::_sweep_write"),
    ),
    "a reader used by a writer": (
        SERVICE,
        MARKER,
        MARKER + "    await device_holds(db, [], None, None)\n",
        "",
        ("device_holds", f"{SERVICE}::update_reservation"),
    ),
    "the other reader used by a writer": (
        SERVICE,
        MARKER,
        MARKER + "    await _check_conflicts(db, [], None, None)\n",
        "",
        ("_check_conflicts", f"{SERVICE}::update_reservation"),
    ),
}


@pytest.mark.parametrize("case", list(BYPASSES))
def test_the_scan_fails_each_bypass_by_the_place_it_names(case):
    path, old, new, appended, (name, place) = BYPASSES[case]
    sources = _planted(path, old, new)
    sources[path] += appended
    assert _differences(sources) == {name: {"extra": [place], "missing": []}}


def test_an_honest_extraction_of_the_gate_call_fails_only_as_the_guard_says():
    """Moving the PATCH's gate call into a helper of its own is legitimate, and the
    guard fails it exactly as its docstring says: the helper is an extra place for
    `_claim_device_windows`, `update_reservation` a missing one, nothing else."""
    # The leading newline anchors the PATCH's call (eight spaces), not the provision
    # result's (inside a try, twelve).
    sources = _planted(
        SERVICE,
        "\n        await _claim_device_windows(db, claims)\n",
        "\n        await _judge_claims(db, claims)\n",
    )
    sources[SERVICE] += (
        "\n\nasync def _judge_claims(db, claims):\n    await _claim_device_windows(db, claims)\n"
    )
    assert _differences(sources) == {
        "_claim_device_windows": {
            "extra": [f"{SERVICE}::_judge_claims"],
            "missing": [f"{SERVICE}::update_reservation"],
        }
    }
