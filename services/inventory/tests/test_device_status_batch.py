"""POST /devices/status/batch: one all-or-nothing status write for many devices
(issue #1351, INV-STATUS-10 to INV-STATUS-15).

Through the real route on the in-memory SQLite engine the other device tests use. The
invariant is that after any answer either every listed device is at the requested
status or none changed, and that a device no batch lists is never touched; each test
seeds a bystander device and asserts it unchanged. SQLite takes no row locks, so the
Postgres-only parts are in `test_device_status_batch_live_pg.py`: the row locks (two
overlapping batches both commit; a delete committed while a batch waits is seen),
a database refusal on the last row, and `updated_at`.
"""

import uuid

import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.device import Device, DeviceStatus, TopologyType
from app.models.template import DeviceTemplate
from app.routers.devices import DEVICE_BATCH_MAX_IDS
from app.services import inventory_service
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
Session = async_sessionmaker(engine, expire_on_commit=False)
TOKEN = "status-batch-token"
HEADERS = {"X-Internal-Token": TOKEN}
URL = "/devices/status/batch"
SENTINEL = "__herd_fault_status__"


@pytest.fixture(autouse=True)
async def setup_db(monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", TOKEN)
    monkeypatch.delenv("HERD_FAULT_INJECTION", raising=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
async def client():
    async def db():
        async with Session() as session:
            yield session

    app.dependency_overrides[get_db] = db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


async def _devices(*names: str, status: DeviceStatus = DeviceStatus.AVAILABLE) -> list[uuid.UUID]:
    async with Session() as s:
        template = DeviceTemplate(name=f"tpl-{uuid.uuid4().hex[:8]}", sections=[])
        s.add(template)
        await s.flush()
        rows = [
            Device(
                name=name,
                template_id=template.id,
                topology_type=TopologyType.PHYSICAL,
                status=status,
                field_data={},
            )
            for name in names
        ]
        s.add_all(rows)
        await s.commit()
        return [r.id for r in rows]


async def _statuses() -> dict[uuid.UUID, DeviceStatus]:
    async with Session() as s:
        return dict((await s.execute(select(Device.id, Device.status))).all())


def _body(ids, status="RESERVED") -> dict:
    return {"device_ids": [str(i) for i in ids], "status": status}


def _answer(status, ids, *, number=None, newer=None) -> dict:
    return {
        "status": status,
        "device_ids": sorted(str(i) for i in ids),
        "write_number": number,
        "newer_number": newer,
    }


async def _numbers() -> dict[uuid.UUID, int]:
    async with Session() as s:
        return dict((await s.execute(select(Device.id, Device.status_write_number))).all())


# --- applied: every listed device, nothing else ---------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [s.value for s in DeviceStatus])
@pytest.mark.parametrize("start", [s.value for s in DeviceStatus])
async def test_every_listed_device_takes_the_status_and_no_other_device_moves(
    client, start, target
):
    listed = await _devices("a", "b", "c", status=DeviceStatus(start))
    (bystander,) = await _devices("bystander", status=DeviceStatus(start))
    resp = await client.post(URL, json=_body(listed, target), headers=HEADERS)
    assert resp.status_code == 200, resp.text
    assert resp.json() == _answer(target, listed)
    after = await _statuses()
    assert {after[d] for d in listed} == {DeviceStatus(target)}
    assert after[bystander] == DeviceStatus(start)


@pytest.mark.asyncio
async def test_a_device_listed_twice_is_written_once_and_answered_once(client):
    a, b = await _devices("a", "b")
    resp = await client.post(URL, json=_body([a, b, a, a]), headers=HEADERS)
    assert resp.status_code == 200
    assert resp.json()["device_ids"] == sorted([str(a), str(b)])
    assert set((await _statuses()).values()) == {DeviceStatus.RESERVED}


@pytest.mark.asyncio
async def test_the_same_batch_sent_again_answers_the_same_and_changes_nothing(client):
    """A retry after an unknown outcome converges: the second send of a batch that
    already applied answers 200 with the same body and leaves the same statuses."""
    listed = await _devices("a", "b")
    (bystander,) = await _devices("bystander")
    first = await client.post(URL, json=_body(listed), headers=HEADERS)
    before = await _statuses()
    second = await client.post(URL, json=_body(listed), headers=HEADERS)
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert await _statuses() == before
    assert before[bystander] == DeviceStatus.AVAILABLE


# --- `only_from`: a device at another status keeps it (issue #2531, INV-STATUS-14) -------


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [s.value for s in DeviceStatus])
@pytest.mark.parametrize("only_from", [s.value for s in DeviceStatus])
async def test_only_from_changes_the_devices_at_that_status_and_no_other(client, only_from, target):
    """One device at each status. The answer names those now at the target."""
    at = {s.value: (await _devices(s.value, status=s))[0] for s in DeviceStatus}
    (bystander,) = await _devices("bystander", status=DeviceStatus(only_from))
    body = _body(at.values(), target) | {"only_from": only_from}
    resp = await client.post(URL, json=body, headers=HEADERS)
    assert resp.status_code == 200, resp.text
    assert resp.json() == _answer(target, {at[only_from], at[target]})
    after = await _statuses()
    for was, device in at.items():
        assert after[device] == DeviceStatus(target if was == only_from else was)
    assert after[bystander] == DeviceStatus(only_from)


@pytest.mark.asyncio
async def test_only_from_still_writes_nothing_when_an_id_is_unknown(client):
    (held,) = await _devices("held", status=DeviceStatus.RESERVED)
    unknown = uuid.uuid4()
    body = _body([held, unknown], "AVAILABLE") | {"only_from": "RESERVED"}
    resp = await client.post(URL, json=body, headers=HEADERS)
    assert resp.status_code == 404
    assert resp.json()["detail"]["device_ids"] == [str(unknown)]
    assert (await _statuses())[held] == DeviceStatus.RESERVED


@pytest.mark.asyncio
async def test_an_only_from_of_null_is_the_plain_write(client):
    listed = await _devices("a", status=DeviceStatus.OFFLINE)
    resp = await client.post(URL, json=_body(listed) | {"only_from": None}, headers=HEADERS)
    assert resp.json()["device_ids"] == [str(listed[0])]
    assert (await _statuses())[listed[0]] == DeviceStatus.RESERVED


# --- `write_number`: a late write changes nothing (issue #2533, INV-STATUS-15) ------------


def _numbered(ids, number, status="RESERVED", only_from=None) -> dict:
    return _body(ids, status) | {"write_number": number, "only_from": only_from}


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["RESERVED", "AVAILABLE"])
@pytest.mark.parametrize("newer_changes_it", [True, False])
async def test_a_write_that_arrives_after_a_newer_one_changes_nothing(
    client, first, newer_changes_it
):
    """Both directions: the late write is the hold's, or the release's. The newer one takes
    its number on a device whose status it does not change too, or the late one would land."""
    second = {"RESERVED": "AVAILABLE", "AVAILABLE": "RESERVED"}[first]
    was = first if newer_changes_it else second
    (device,) = await _devices("a", status=DeviceStatus(was))
    (bystander,) = await _devices("b", status=DeviceStatus(second))

    newer = await client.post(URL, json=_numbered([device], 8, second, first), headers=HEADERS)
    assert newer.json() == _answer(second, [device], number=8)
    late = await client.post(URL, json=_numbered([device], 7, first, second), headers=HEADERS)
    assert late.status_code == 200
    assert late.json() == _answer(first, [], number=7, newer=8)
    assert set((await _statuses()).values()) == {DeviceStatus(second)}
    assert await _numbers() == {device: 8, bystander: 0}


@pytest.mark.asyncio
async def test_a_late_write_names_a_device_that_is_at_its_status_already(client):
    """`device_ids` are the ones now at the status, whoever set it."""
    (device,) = await _devices("a", status=DeviceStatus.RESERVED)
    await client.post(URL, json=_numbered([device], 8, "RESERVED", "AVAILABLE"), headers=HEADERS)
    late = await client.post(
        URL, json=_numbered([device], 7, "RESERVED", "AVAILABLE"), headers=HEADERS
    )
    assert late.json() == _answer("RESERVED", [device], number=7, newer=8)


@pytest.mark.asyncio
async def test_a_failure_before_the_numbers_are_stored_changes_no_status(client, monkeypatch):
    """The rows that change and the ones that take the number alone are one transaction."""
    (changing,) = await _devices("a", status=DeviceStatus.AVAILABLE)
    (other,) = await _devices("b", status=DeviceStatus.OFFLINE)

    async def fails(*args):
        raise RuntimeError("the database is gone")

    monkeypatch.setattr(inventory_service, "_write_number_alone", fails)
    with pytest.raises(RuntimeError):
        await client.post(
            URL, json=_numbered([changing, other], 8, "RESERVED", "AVAILABLE"), headers=HEADERS
        )
    assert (await _statuses())[changing] == DeviceStatus.AVAILABLE
    assert set((await _numbers()).values()) == {0}


@pytest.mark.asyncio
@pytest.mark.parametrize("number", [8, 9, 2**63 - 1])
async def test_a_write_with_the_newest_number_or_a_higher_one_is_taken(client, number):
    """The same number is the same write sent again."""
    (device,) = await _devices("a")
    await client.post(URL, json=_numbered([device], 8, "MAINTENANCE"), headers=HEADERS)
    resp = await client.post(URL, json=_numbered([device], number), headers=HEADERS)
    assert resp.json() == _answer("RESERVED", [device], number=number)
    assert (await _statuses())[device] == DeviceStatus.RESERVED
    assert (await _numbers())[device] == number


@pytest.mark.asyncio
async def test_a_batch_is_judged_device_by_device(client):
    """The devices a newer write has listed are left alone, the others take the write, and
    the answer has the highest of the newer numbers."""
    fresh, low, high = await _devices("fresh", "low", "high")
    await client.post(URL, json=_numbered([low], 5, "OFFLINE"), headers=HEADERS)
    await client.post(URL, json=_numbered([high], 6, "MAINTENANCE"), headers=HEADERS)
    resp = await client.post(URL, json=_numbered([fresh, low, high], 4), headers=HEADERS)
    assert resp.json() == _answer("RESERVED", [fresh], number=4, newer=6)
    assert await _statuses() == {
        fresh: DeviceStatus.RESERVED,
        low: DeviceStatus.OFFLINE,
        high: DeviceStatus.MAINTENANCE,
    }
    assert await _numbers() == {fresh: 4, low: 5, high: 6}


@pytest.mark.asyncio
async def test_a_write_without_a_number_is_judged_by_none_and_leaves_it(client):
    """The caller of an earlier release, beside this inventory during an upgrade."""
    (device,) = await _devices("a")
    await client.post(URL, json=_numbered([device], 8), headers=HEADERS)
    resp = await client.post(URL, json=_body([device], "AVAILABLE"), headers=HEADERS)
    assert resp.json() == _answer("AVAILABLE", [device])
    assert ((await _statuses())[device], (await _numbers())[device]) == (DeviceStatus.AVAILABLE, 8)


@pytest.mark.asyncio
async def test_a_numbered_write_an_unknown_id_refuses_takes_no_number(client):
    (device,) = await _devices("a")
    body = _numbered([device, uuid.uuid4()], 8)
    assert (await client.post(URL, json=body, headers=HEADERS)).status_code == 404
    assert (await _numbers())[device] == 0


# --- all or nothing: an unknown id anywhere writes nothing ------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("position", ["first", "middle", "last"])
async def test_an_unknown_id_anywhere_writes_nothing_and_is_named(client, position):
    a, b = await _devices("a", "b")
    (bystander,) = await _devices("bystander")
    unknown = uuid.uuid4()
    ids = {"first": [unknown, a, b], "middle": [a, unknown, b], "last": [a, b, unknown]}[position]
    resp = await client.post(URL, json=_body(ids), headers=HEADERS)
    assert resp.status_code == 404
    assert resp.json() == {"detail": {"error": "devices_not_found", "device_ids": [str(unknown)]}}
    after = await _statuses()
    assert after[a] == after[b] == after[bystander] == DeviceStatus.AVAILABLE


@pytest.mark.asyncio
async def test_every_unknown_id_is_named_sorted_once(client):
    (a,) = await _devices("a")
    unknown = sorted((uuid.uuid4() for _ in range(3)), key=str)
    ids = [unknown[2], a, unknown[0], unknown[2], unknown[1]]
    resp = await client.post(URL, json=_body(ids), headers=HEADERS)
    assert resp.status_code == 404
    assert resp.json()["detail"]["device_ids"] == [str(u) for u in unknown]
    assert (await _statuses())[a] == DeviceStatus.AVAILABLE


# --- bounded: a fixed number of statements, a fixed cap -----------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [1, 40])
@pytest.mark.parametrize("numbered", [False, True])
async def test_one_select_and_one_update_for_each_kind_of_row_whatever_the_batch_size(
    client, count, numbered
):
    """A numbered write sends a second UPDATE, for the rows that take the number alone."""
    listed = await _devices(*(f"d{i}" for i in range(count)))
    body = _body(listed)
    if numbered:
        listed += await _devices(*(f"r{i}" for i in range(count)), status=DeviceStatus.RESERVED)
        body = _numbered(listed, 3)
    statements: list[str] = []

    def record(conn, cursor, statement, *args):
        statements.append(statement.split()[0].upper())

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        resp = await client.post(URL, json=body, headers=HEADERS)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)
    assert resp.status_code == 200
    assert statements == ["SELECT", "UPDATE"] + ["UPDATE"] * numbered


@pytest.mark.asyncio
async def test_rows_already_at_the_status_are_not_written(client):
    """Only the rows whose status differs are in the UPDATE; a batch whose rows all
    hold the status runs the SELECT alone."""
    at, other = await _devices("at", "other")
    await client.post(URL, json=_body([at]), headers=HEADERS)
    params: list = []

    def record(conn, cursor, statement, parameters, *args):
        if statement.split()[0].upper() == "UPDATE":
            params.append(parameters)

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        assert (await client.post(URL, json=_body([at, other]), headers=HEADERS)).is_success
        assert (await client.post(URL, json=_body([at, other]), headers=HEADERS)).is_success
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)
    (only,) = params
    assert other.hex in str(only) and at.hex not in str(only)


@pytest.mark.asyncio
async def test_the_cap_is_the_read_batch_cap_counted_before_deduplication(client):
    (a,) = await _devices("a")
    assert DEVICE_BATCH_MAX_IDS == 500
    at_cap = await client.post(URL, json=_body([a] * DEVICE_BATCH_MAX_IDS), headers=HEADERS)
    assert at_cap.status_code == 200
    assert at_cap.json()["device_ids"] == [str(a)]
    over = await client.post(URL, json=_body([a] * (DEVICE_BATCH_MAX_IDS + 1)), headers=HEADERS)
    assert over.status_code == 422
    (item,) = over.json()["detail"]
    assert item["loc"] == ["body", "device_ids"]
    assert item["type"] == "too_long"
    assert (await _statuses())[a] == DeviceStatus.RESERVED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "loc", "kind"),
    [
        ({"device_ids": [], "status": "RESERVED"}, ["body", "device_ids"], "too_short"),
        ({"status": "RESERVED"}, ["body", "device_ids"], "missing"),
        ({"device_ids": ["{a}"], "status": "HELD"}, ["body", "status"], "enum"),
        ({"device_ids": ["{a}"]}, ["body", "status"], "missing"),
        (
            {"device_ids": ["{a}"], "status": "RESERVED", "only_from": "HELD"},
            ["body", "only_from"],
            "enum",
        ),
        (
            {"device_ids": ["{a}"], "status": "RESERVED", "write_number": 0},
            ["body", "write_number"],
            "greater_than_equal",
        ),
        (
            {"device_ids": ["{a}"], "status": "RESERVED", "write_number": 2**63},
            ["body", "write_number"],
            "less_than_equal",
        ),
        (
            {"device_ids": ["not-a-uuid"], "status": "RESERVED"},
            ["body", "device_ids", 0],
            "uuid_parsing",
        ),
    ],
    ids=[
        "empty",
        "no-ids",
        "bad-status",
        "no-status",
        "bad-only-from",
        "number-zero",
        "number-past-the-column",
        "bad-id",
    ],
)
async def test_a_body_the_schema_refuses_answers_422_and_writes_nothing(client, body, loc, kind):
    (a,) = await _devices("a")
    sent = {
        k: ([str(a) if v == "{a}" else v for v in val] if isinstance(val, list) else val)
        for k, val in body.items()
    }
    resp = await client.post(URL, json=sent, headers=HEADERS)
    assert resp.status_code == 422
    (item,) = resp.json()["detail"]
    assert item["loc"] == loc
    assert item["type"] == kind
    assert (await _statuses())[a] == DeviceStatus.AVAILABLE


# --- auth: the per-device route's internal token, nothing else ---------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("headers", "code"),
    [
        ({"X-Internal-Token": "wrong"}, 403),
        ({"X-Internal-Token": ""}, 403),
        ({"Authorization": "Bearer anything"}, 422),
        ({}, 422),
    ],
    ids=["wrong-token", "empty-token", "bearer-only", "no-header"],
)
async def test_without_the_internal_token_nothing_is_written(client, headers, code):
    listed = await _devices("a", "b")
    resp = await client.post(URL, json=_body(listed), headers=headers)
    assert resp.status_code == code
    if code == 403:
        assert resp.json() == {"detail": "Invalid internal token"}
    assert set((await _statuses()).values()) == {DeviceStatus.AVAILABLE}


@pytest.mark.asyncio
async def test_an_unconfigured_token_refuses_every_caller(client, monkeypatch):
    listed = await _devices("a")
    monkeypatch.setattr(settings, "internal_api_token", "")
    resp = await client.post(URL, json=_body(listed), headers={"X-Internal-Token": ""})
    assert resp.status_code == 403
    assert (await _statuses())[listed[0]] == DeviceStatus.AVAILABLE


# --- the fault seam, for the batch as a whole (INV-STATUS-6) ------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["RESERVED", "AVAILABLE"])
async def test_the_fault_seam_refuses_a_batch_holding_a_sentinel_device_whole(
    client, monkeypatch, target
):
    monkeypatch.setenv("HERD_FAULT_INJECTION", "1")
    start = DeviceStatus.RESERVED if target == "AVAILABLE" else DeviceStatus.AVAILABLE
    listed = await _devices("normal", f"x-{SENTINEL}-1", status=start)
    resp = await client.post(URL, json=_body(listed, target), headers=HEADERS)
    assert resp.status_code == 503
    assert resp.json() == {"detail": "fault injection: simulated inventory status-update failure"}
    assert set((await _statuses()).values()) == {start}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("env", "names"),
    [("1", ["normal-a", "normal-b"]), (None, ["normal", f"x-{SENTINEL}-2"])],
    ids=["seam-on-no-sentinel", "seam-off-with-sentinel"],
)
async def test_the_fault_seam_needs_both_the_variable_and_the_name(client, monkeypatch, env, names):
    if env is not None:
        monkeypatch.setenv("HERD_FAULT_INJECTION", env)
    listed = await _devices(*names)
    resp = await client.post(URL, json=_body(listed), headers=HEADERS)
    assert resp.status_code == 200
    assert set((await _statuses()).values()) == {DeviceStatus.RESERVED}
