"""A dynamic template keeps its driver and hypervisor, and neither it nor the hypervisor
a live ledger row names can be deleted, while execution tracks a live instance of it,
device or no device (issues #2004 and #2005; INV-TPL-33, INV-TPL-19, INV-HYP-7).

Execution is stubbed at the HTTP layer (an httpx MockTransport behind
`GET /internal/dynamic-instances/live-count`), so the real ask, its fail-closed judging,
and the real routes run. The space, for each of the three writes (a driver or
hypervisor change of a dynamic template, a dynamic template delete, a hypervisor
delete):

- execution's answer: 0, 1, and every unusable answer (no connection, a timeout, a 5xx,
  a 503, a 404, a 403, a body that is not JSON, a list, an object without the count, a
  count that is a boolean, negative, a float, a string, or null);
- what makes the write ask at all: a dynamic template with no instance device whose
  driver or hypervisor actually changes; never a device template, an unchanged value, a
  body naming neither field, a sections-only edit, or a template that the local counts
  already refuse (an instance device, a device or port reference, a template naming the
  hypervisor), which answer first with no call.

A refused or unanswered write changes nothing. The hold read route (DYN-HOLD-3) answers
the template's recipe and whether the named hypervisor exists; its locks are proven on
Postgres in `test_dynamic_template_instance_lock_live_pg.py`.
"""

import io
import json
import logging
import uuid
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.device_group import DeviceGroup
from app.services import live_ledger
from app.services.live_ledger import (
    DRIVER_LIVE_ROWS_DETAIL,
    HYPERVISOR_DELETE_LIVE_ROWS_DETAIL,
    HYPERVISOR_LIVE_ROWS_DETAIL,
    LIVE_ROWS_UNKNOWN_DETAIL,
    RECIPE_HOLD_BUSY_DETAIL,
    ROW_BUSY_DETAIL,
    TEMPLATE_LIVE_ROWS_DETAIL,
    refuse_lock_timeout,
)
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

_SECRET_GET = "app.services.hypervisor_service.httpx.AsyncClient.get"
_UNMANAGED = {"managed_by": None}
_TOKEN = {"X-Internal-Token": "test-token"}
_LIVE_COUNT_PATH = "/internal/dynamic-instances/live-count"

# The texts as the specification states them (inventory.md, INV-TPL-33, INV-TPL-19,
# INV-HYP-7, and the error table).
DRIVER_TEXT = (
    "The driver of a dynamic template cannot be changed while execution still tracks an "
    "instance of the template (one being created, or one whose teardown has not "
    "finished); wait for it to be torn down, then edit the template"
)
HYPERVISOR_TEXT = (
    "The hypervisor of a dynamic template cannot be changed while execution still tracks "
    "an instance of the template (one being created, or one whose teardown has not "
    "finished); wait for it to be torn down, then edit the template"
)
TEMPLATE_DELETE_TEXT = (
    "Cannot delete template: execution still tracks an instance of it (one being "
    "created, or one whose teardown has not finished)"
)
HYPERVISOR_DELETE_TEXT = (
    "Cannot delete hypervisor: execution still tracks an instance on it (one being "
    "created, or one whose teardown has not finished)"
)
UNKNOWN_TEXT = (
    "The execution service could not say whether a dynamic instance still depends on "
    "this; nothing was changed. Try again once the execution service answers"
)
BUSY_TEXT = (
    "Another change to this template or hypervisor is in progress; nothing was changed. Try again"
)
HOLD_BUSY_TEXT = "The template or the hypervisor is held by a change in progress; try again"
DEVICE_DRIVER_TEXT = (
    "The driver of a dynamic template cannot be changed while instance devices of the "
    "template exist; wait for those instances to be torn down, or end the reservations "
    "that hold them, then edit the template"
)

SECTIONS = [{"name": "Access", "fields": [{"key": "image", "label": "Image", "type": "string"}]}]

# Every answer that is not a usable count: (id, how the stub answers).
UNUSABLE = [
    ("no connection", httpx.ConnectError("refused")),
    ("500", (500, {"detail": "boom"})),
    ("503", (503, {"detail": "down"})),
    ("404", (404, {"detail": "Not Found"})),
    ("403", (403, {"detail": "Invalid internal token"})),
    ("a 404 holding a count", (404, {"live_rows": 0})),
    ("a 500 holding a count", (500, {"live_rows": 0})),
    ("a 201 holding a count", (201, {"live_rows": 0})),
    ("not json", (200, b"<html>upstream text</html>")),
    ("a list", (200, [0])),
    ("no count", (200, {"rows": 0})),
    ("true", (200, {"live_rows": True})),
    ("false", (200, {"live_rows": False})),
    ("negative", (200, {"live_rows": -1})),
    ("float", (200, {"live_rows": 0.0})),
    ("string", (200, {"live_rows": "0"})),
    ("null", (200, {"live_rows": None})),
]


async def _override_get_db():
    async with TestSessionLocal() as session:
        yield session


def _admin():
    return {"sub": "00000000-0000-0000-0000-000000000001", "username": "a", "role": "admin"}


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with TestSessionLocal() as session:
        session.add(DeviceGroup(name="No Pool", description="Default group"))
        await session.commit()
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture(autouse=True)
def _mock_minio():
    with patch("app.services.driver_service.upload_object", side_effect=lambda *a, **k: None):
        yield


@pytest.fixture
async def client(real_live_ledger_ask):
    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user_payload] = _admin
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@contextmanager
def _execution(answer):
    """Execution's live-count route answers `answer` (a count, a (status, body) pair, or
    an exception raised as the transport's); yields the requests it received."""
    sent: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, int):
            return httpx.Response(200, json={"live_rows": answer})
        status, body = answer
        if isinstance(body, bytes):
            return httpx.Response(status, content=body)
        return httpx.Response(status, json=body)

    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    with patch(
        "app.services.live_ledger.httpx.AsyncClient",
        new=lambda *a, **kw: real_client(transport=transport, **kw),
    ):
        yield sent


async def _driver(client, connection_type: str = "Hypervisor") -> dict:
    resp = await client.post(
        "/drivers",
        data={"name": f"D {uuid.uuid4()}", "connection_type": connection_type},
        files={"file": ("driver.zip", io.BytesIO(b"PK\x03\x04test"), "application/zip")},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _hypervisor(client) -> dict:
    body = {
        "name": f"HV-{uuid.uuid4()}",
        "endpoint": "https://pve.example:8006",
        "hypervisor_type": "proxmox",
        "secret_id": str(uuid.uuid4()),
    }
    with patch(_SECRET_GET, new=AsyncMock(return_value=httpx.Response(200, json=_UNMANAGED))):
        resp = await client.post("/hypervisors", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _template(client, kind="dynamic", driver_id=None, hypervisor_id=None) -> dict:
    body = {"name": f"T-{uuid.uuid4()}", "sections": SECTIONS}
    if kind == "dynamic":
        body |= {"template_type": "dynamic", "driver_id": driver_id, "hypervisor_id": hypervisor_id}
    elif kind == "device":
        body |= {"template_type": "device", "driver_id": driver_id, "vendor": "V", "model": "M"}
    else:
        body |= {"template_type": "port", "vendor": "V", "model": "M"}
    resp = await client.post("/templates", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _instance(client, template_id: str) -> dict:
    resp = await client.post(
        "/devices/internal",
        headers=_TOKEN,
        json={
            "template_id": template_id,
            "reservation_id": str(uuid.uuid4()),
            "request_id": str(uuid.uuid4()),
            "field_data": {"image": "debian"},
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _lab(client) -> dict:
    hv, other_hv = await _hypervisor(client), await _hypervisor(client)
    driver, other_driver = await _driver(client), await _driver(client)
    template = await _template(client, "dynamic", driver["id"], hv["id"])
    return {
        "template": template,
        "hypervisor": hv["id"],
        "other_hypervisor": other_hv["id"],
        "other_driver": other_driver["id"],
    }


async def _templates(client) -> list[dict]:
    resp = await client.get("/templates", params={"limit": 500})
    assert resp.status_code == 200
    return sorted(resp.json()["items"], key=lambda t: t["id"])


async def _hypervisors(client) -> list[dict]:
    resp = await client.get("/hypervisors", params={"limit": 500})
    assert resp.status_code == 200
    return sorted(resp.json()["items"], key=lambda h: h["id"])


def _change(lab: dict, field: str) -> dict:
    body = {"name": "renamed", "description": "edited", "exclusive": False}
    if field in ("driver", "both"):
        body["driver_id"] = lab["other_driver"]
    if field in ("hypervisor", "both"):
        body["hypervisor_id"] = lab["other_hypervisor"]
    return body


def _asked(sent: list[httpx.Request], key: str, value: str) -> None:
    """One ask, of the live-count route, for exactly that key, with the token."""
    [request] = sent
    assert request.method == "GET"
    assert request.url.path == _LIVE_COUNT_PATH
    assert dict(request.url.params) == {key: value}
    assert request.headers["X-Internal-Token"] == "test-token"


def test_the_texts_are_the_ones_the_specification_states():
    assert DRIVER_LIVE_ROWS_DETAIL == DRIVER_TEXT
    assert HYPERVISOR_LIVE_ROWS_DETAIL == HYPERVISOR_TEXT
    assert TEMPLATE_LIVE_ROWS_DETAIL == TEMPLATE_DELETE_TEXT
    assert HYPERVISOR_DELETE_LIVE_ROWS_DETAIL == HYPERVISOR_DELETE_TEXT
    assert LIVE_ROWS_UNKNOWN_DETAIL == UNKNOWN_TEXT
    assert ROW_BUSY_DETAIL == BUSY_TEXT
    assert RECIPE_HOLD_BUSY_DETAIL == HOLD_BUSY_TEXT


def test_a_write_holds_its_row_for_less_than_a_hold_read_waits():
    """The bound arithmetic (DYN-HOLD-2): a write holds its row for at most the ask's
    timeout plus two lock waits (its UPDATE's or DELETE's foreign key checks) plus its
    own statements; the hold read waits longer than that for its locks, so a hold read
    that meets a write waits it out instead of answering 503."""
    held_ms = (
        live_ledger.LIVE_ROWS_ASK_TIMEOUT_SECONDS * 1000 + 2 * live_ledger.ADMIN_LOCK_TIMEOUT_MS
    )
    assert held_ms == 5000
    assert live_ledger.RECIPE_HOLD_LOCK_TIMEOUT_MS == 8000
    assert held_ms < live_ledger.RECIPE_HOLD_LOCK_TIMEOUT_MS


# --- the driver or hypervisor change (INV-TPL-33) ------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field, detail",
    [("driver", DRIVER_TEXT), ("hypervisor", HYPERVISOR_TEXT), ("both", DRIVER_TEXT)],
)
async def test_a_recipe_change_is_refused_while_execution_counts_a_live_row(client, field, detail):
    """No instance device, one live ledger row: 409 with that field's text (the driver's
    when both change), and nothing changes, other fields of the body included."""
    lab = await _lab(client)
    before = await _templates(client)
    with _execution(1) as sent:
        resp = await client.put(f"/templates/{lab['template']['id']}", json=_change(lab, field))
    assert (resp.status_code, resp.json()) == (409, {"detail": detail})
    _asked(sent, "template_id", lab["template"]["id"])
    assert await _templates(client) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["driver", "hypervisor", "both"])
async def test_a_recipe_change_goes_through_when_execution_counts_no_live_row(client, field):
    lab = await _lab(client)
    with _execution(0) as sent:
        resp = await client.put(f"/templates/{lab['template']['id']}", json=_change(lab, field))
    assert resp.status_code == 200, resp.text
    _asked(sent, "template_id", lab["template"]["id"])
    stored = resp.json()
    assert stored["name"] == "renamed"
    if field in ("driver", "both"):
        assert stored["driver_id"] == lab["other_driver"]
    if field in ("hypervisor", "both"):
        assert stored["hypervisor_id"] == lab["other_hypervisor"]


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [a for _, a in UNUSABLE], ids=[i for i, _ in UNUSABLE])
async def test_a_recipe_change_fails_closed_when_execution_cannot_answer(client, answer, caplog):
    """Every answer that is not a usable count is 503 with the fixed text, nothing
    changed; the log line names the problem's code, never the upstream's text."""
    lab = await _lab(client)
    before = await _templates(client)
    with caplog.at_level(logging.WARNING), _execution(answer) as sent:
        resp = await client.put(f"/templates/{lab['template']['id']}", json=_change(lab, "driver"))
    assert (resp.status_code, resp.json()) == (503, {"detail": UNKNOWN_TEXT})
    assert len(sent) == 1
    assert await _templates(client) == before
    [record] = [
        r for r in caplog.records if getattr(r, "action", None) == "live_ledger_rows_unknown"
    ]
    assert record.template_id == lab["template"]["id"]
    assert "upstream text" not in record.getMessage()
    assert "boom" not in record.getMessage() and "down" not in record.getMessage()


@pytest.mark.asyncio
async def test_an_ask_past_its_timeout_fails_closed(client, monkeypatch):
    """The whole ask is bounded by LIVE_ROWS_ASK_TIMEOUT_SECONDS: an answer that comes
    later is never waited for, and the write answers 503 with nothing changed."""
    import asyncio

    lab = await _lab(client)
    before = await _templates(client)
    monkeypatch.setattr(live_ledger, "LIVE_ROWS_ASK_TIMEOUT_SECONDS", 0.05)

    class _Slow(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            await asyncio.sleep(5)
            return httpx.Response(200, json={"live_rows": 0})

    real_client = httpx.AsyncClient
    with patch(
        "app.services.live_ledger.httpx.AsyncClient",
        new=lambda *a, **kw: real_client(transport=_Slow()),
    ):
        resp = await client.put(f"/templates/{lab['template']['id']}", json=_change(lab, "driver"))
    assert (resp.status_code, resp.json()) == (503, {"detail": UNKNOWN_TEXT})
    assert await _templates(client) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["device template", "same values", "neither field", "sections only", "name only"]
)
async def test_a_write_that_changes_no_recipe_makes_no_call(client, case):
    lab = await _lab(client)
    template = lab["template"]
    if case == "device template":
        driver = await _driver(client, "Management")
        template = await _template(client, "device", driver["id"])
        body = {"driver_id": (await _driver(client, "Management"))["id"]}
    elif case == "same values":
        body = {"driver_id": template["driver_id"], "hypervisor_id": template["hypervisor_id"]}
    elif case == "neither field":
        body = {"description": "edited", "exclusive": False}
    elif case == "sections only":
        body = {"sections": SECTIONS}
    else:
        body = {"name": "renamed"}
    with _execution(1) as sent:
        resp = await client.put(f"/templates/{template['id']}", json=body)
    assert resp.status_code == 200, resp.text
    assert sent == []


@pytest.mark.asyncio
async def test_an_instance_device_answers_first_with_no_call(client):
    """INV-TPL-33's device count comes first: with an instance device the answer is
    its text, whatever execution would say, and execution is not asked."""
    lab = await _lab(client)
    await _instance(client, lab["template"]["id"])
    with _execution(0) as sent:
        resp = await client.put(f"/templates/{lab['template']['id']}", json=_change(lab, "driver"))
    assert (resp.status_code, resp.json()) == (409, {"detail": DEVICE_DRIVER_TEXT})
    assert sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("answer, reason", [(1, DRIVER_TEXT), (UNUSABLE[0][1], UNKNOWN_TEXT)])
async def test_a_template_import_row_that_changes_the_driver_is_rejected(client, answer, reason):
    """The import updates through `update_template`, so a row that moves the driver of
    a template execution still tracks an instance of is rejected with the same words,
    and with the 503's words when execution cannot answer; the template is unchanged."""
    lab = await _lab(client)
    drivers = (await client.get("/drivers", params={"limit": 500})).json()["items"]
    other_name = next(d["name"] for d in drivers if d["id"] == lab["other_driver"])
    before = await _templates(client)
    row = {"name": lab["template"]["name"], "template_type": "dynamic", "driver_name": other_name}
    with _execution(answer):
        resp = await client.post(
            "/templates/import",
            files={"file": ("t.json", io.BytesIO(json.dumps([row]).encode()), "application/json")},
        )
    assert resp.status_code == 200, resp.text
    [result] = resp.json()["rows"]
    assert (result["action"], result["reason"]) == ("reject", reason)
    assert await _templates(client) == before


# --- the template delete (INV-TPL-19) -------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer, status, detail",
    [(1, 409, TEMPLATE_DELETE_TEXT), (0, 204, None)]
    + [(a, 503, UNKNOWN_TEXT) for _, a in UNUSABLE],
    ids=["one live row", "none"] + [i for i, _ in UNUSABLE],
)
async def test_a_dynamic_template_delete_asks_execution(client, answer, status, detail):
    lab = await _lab(client)
    before = await _templates(client)
    with _execution(answer) as sent:
        resp = await client.delete(f"/templates/{lab['template']['id']}")
    assert resp.status_code == status
    assert len(sent) == 1 and sent[0].url.path == _LIVE_COUNT_PATH
    if status == 204:
        _asked(sent, "template_id", lab["template"]["id"])
        assert lab["template"]["id"] not in {t["id"] for t in await _templates(client)}
    else:
        assert resp.json() == {"detail": detail}
        assert await _templates(client) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["device", "port"])
async def test_a_device_or_port_template_is_deleted_without_a_call(client, kind):
    driver = await _driver(client, "Management") if kind == "device" else None
    template = await _template(client, kind, driver["id"] if driver else None)
    with _execution(1) as sent:
        resp = await client.delete(f"/templates/{template['id']}")
    assert resp.status_code == 204
    assert sent == []


@pytest.mark.asyncio
async def test_the_device_count_of_a_dynamic_template_delete_answers_first(client):
    lab = await _lab(client)
    await _instance(client, lab["template"]["id"])
    with _execution(0) as sent:
        resp = await client.delete(f"/templates/{lab['template']['id']}")
    assert (resp.status_code, resp.json()) == (
        409,
        {"detail": "Cannot delete template: devices still reference it"},
    )
    assert sent == []


# --- the hypervisor delete (INV-HYP-7) ------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer, status, detail",
    [(1, 409, HYPERVISOR_DELETE_TEXT), (0, 204, None)]
    + [(a, 503, UNKNOWN_TEXT) for _, a in UNUSABLE],
    ids=["one live row", "none"] + [i for i, _ in UNUSABLE],
)
async def test_a_hypervisor_delete_asks_execution(client, answer, status, detail):
    """A hypervisor no template names: the live rows that name it decide, since a row
    keeps the hypervisor it was created on whatever its template names now."""
    lab = await _lab(client)
    before = await _hypervisors(client)
    with _execution(answer) as sent:
        resp = await client.delete(f"/hypervisors/{lab['other_hypervisor']}")
    assert resp.status_code == status
    assert len(sent) == 1
    if status == 204:
        _asked(sent, "hypervisor_id", lab["other_hypervisor"])
        assert lab["other_hypervisor"] not in {h["id"] for h in await _hypervisors(client)}
    else:
        assert resp.json() == {"detail": detail}
        assert await _hypervisors(client) == before


@pytest.mark.asyncio
async def test_the_template_count_of_a_hypervisor_delete_answers_first(client):
    lab = await _lab(client)
    with _execution(0) as sent:
        resp = await client.delete(f"/hypervisors/{lab['hypervisor']}")
    assert (resp.status_code, resp.json()) == (
        409,
        {"detail": "Cannot delete hypervisor: templates still reference it"},
    )
    assert sent == []


# --- the hold read route (DYN-HOLD-3) -------------------------------------------------


@pytest.mark.asyncio
async def test_the_hold_read_answers_the_recipe_and_whether_the_hypervisor_exists(client):
    lab = await _lab(client)
    template_id = lab["template"]["id"]
    for hypervisor_id, found in (
        (lab["hypervisor"], True),
        (lab["other_hypervisor"], True),
        (str(uuid.uuid4()), False),
    ):
        resp = await client.get(
            f"/templates/{template_id}/recipe-hold/{hypervisor_id}/internal", headers=_TOKEN
        )
        assert resp.status_code == 200, resp.text
        assert resp.json() == {
            "template_found": True,
            "driver_id": lab["template"]["driver_id"],
            "hypervisor_id": lab["hypervisor"],
            "hypervisor_found": found,
        }


@pytest.mark.asyncio
async def test_the_hold_read_of_a_gone_template_says_so_in_a_200(client):
    """A deleted template, and one that never existed, answer 200 with `template_found`
    false and both ids null, never a 404: execution reads only this answer as "gone"
    and any 404 as a route that is not there. Whether the hypervisor exists is still
    answered."""
    lab = await _lab(client)
    with _execution(0):
        assert (await client.delete(f"/templates/{lab['template']['id']}")).status_code == 204
    for template_id in (lab["template"]["id"], str(uuid.uuid4())):
        for hypervisor_id, found in ((lab["hypervisor"], True), (str(uuid.uuid4()), False)):
            resp = await client.get(
                f"/templates/{template_id}/recipe-hold/{hypervisor_id}/internal",
                headers=_TOKEN,
            )
            assert (resp.status_code, resp.json()) == (
                200,
                {
                    "template_found": False,
                    "driver_id": None,
                    "hypervisor_id": None,
                    "hypervisor_found": found,
                },
            )


@pytest.mark.asyncio
async def test_a_hold_read_past_its_lock_wait_is_503(client):
    lab = await _lab(client)
    exc = OperationalError("SELECT", {}, MagicMock(sqlstate="55P03"))
    with patch("app.routers.templates.hold_recipe", new=AsyncMock(side_effect=exc)):
        resp = await client.get(
            f"/templates/{lab['template']['id']}/recipe-hold/{lab['hypervisor']}/internal",
            headers=_TOKEN,
        )
    assert (resp.status_code, resp.json()) == (503, {"detail": HOLD_BUSY_TEXT})


# --- the lock timeout of the admin writes ----------------------------------------------


@pytest.mark.asyncio
async def test_a_lock_wait_past_the_timeout_answers_409_busy_after_a_rollback():
    db = MagicMock()
    db.rollback = AsyncMock()
    busy = OperationalError("SELECT", {}, MagicMock(sqlstate="55P03"))
    with pytest.raises(HTTPException) as excinfo:
        await refuse_lock_timeout(db, busy)
    assert (excinfo.value.status_code, excinfo.value.detail) == (409, BUSY_TEXT)
    db.rollback.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("sqlstate", ["40P01", "57014", None])
async def test_another_database_error_is_left_to_the_caller(sqlstate):
    db = MagicMock()
    db.rollback = AsyncMock()
    other = OperationalError("SELECT", {}, MagicMock(sqlstate=sqlstate))
    await refuse_lock_timeout(db, other)
    db.rollback.assert_not_awaited()
