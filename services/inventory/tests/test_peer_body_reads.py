"""Every read of another HERD service's JSON body in inventory takes its documented
failure path on a body it cannot use (issue #2032); auth's group lists for a request are
INV-GRP's own tests (`test_device_groups.py`).

The space per site: a body nested past the decoder's recursion limit, a body that is not
JSON, each wrong top-level type, and a wrong-typed field. Each bad body that can hold text
holds MARKER, and no answer or log line may hold it.
"""

import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from app.config import settings
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.device import Device
from app.models.device_config_apply_job import DeviceConfigApplyJob
from app.models.device_config_version import DeviceConfigVersion
from app.models.port import Port
from app.models.template import DeviceTemplate
from app.routers import apply_jobs
from app.services import (
    apply_outcome,
    apply_scheduler,
    device_visibility,
    manage_guard,
    published_schema,
)
from app.services.device_delete_guard import UNVERIFIABLE_DETAIL
from app.services.port_cabling_guard import PORT_UNVERIFIABLE_DETAIL
from fastapi import HTTPException
from herd_common.acl import AuthorityNotKnown
from httpx import ASGITransport
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

MARKER = "peer-body-marker-2032"
# Far past every interpreter's limit: the depth at which the decoder raises differs.
DEEP = b"[" * 100_000 + b"]" * 100_000
A = str(uuid.UUID(int=1))
B = str(uuid.UUID(int=2))
RESTORE_UNPARSEABLE = (
    "reservations service returned an unparseable body while checking active reservations"
)

UNPARSED = {"too_deep": (DEEP, "too_deep"), "html": (f"<p>{MARKER}".encode(), "not_json")}
TOP = {
    "object": json.dumps({MARKER: MARKER}).encode(),
    "list": json.dumps([MARKER]).encode(),
    "string": json.dumps(MARKER).encode(),
    "number": b"5",
    "null": b"null",
}
NOT_AN_OBJECT = {
    **UNPARSED,
    **{name: (body, "wrong_type") for name, body in TOP.items() if name != "object"},
}
NOT_A_LIST = {
    **UNPARSED,
    **{name: (body, "wrong_type") for name, body in TOP.items() if name != "list"},
}


def _with_fields(table: dict, *bodies) -> list:
    fields = {f"field_{i}": (json.dumps(b).encode(), "wrong_field") for i, b in enumerate(bodies)}
    return [pytest.param(*case, id=name) for name, case in {**table, **fields}.items()]


@pytest.fixture
def peers(monkeypatch):
    """Answer the code's own HTTP requests by path; the test's client is not touched (it
    is given its transport)."""
    answers: dict[str, bytes] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        for part, body in answers.items():
            if part in request.url.path:
                headers = {"content-type": "application/json"}
                return httpx.Response(200, content=body, headers=headers)
        return httpx.Response(404, json={"detail": "unmocked"})

    real = httpx.AsyncClient

    class _Client(real):
        def __init__(self, *args, **kwargs):
            kwargs.setdefault("transport", httpx.MockTransport(handler))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    monkeypatch.setattr(settings, "internal_api_token", "test-token")
    return answers


@pytest.fixture
async def lab(peers):
    """A device with one port, one config version, and one finished dry run of it behind
    the real routes."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with sessions() as db:
        template = DeviceTemplate(
            name="t", template_type="device", vendor="v", model="m", sections=[]
        )
        db.add(template)
        await db.flush()
        device = Device(name="sw", template_id=template.id, topology_type="PHYSICAL")
        db.add(device)
        await db.flush()
        port = Port(name="p1", device_id=device.id, template_id=template.id)
        version = DeviceConfigVersion(
            device_id=device.id,
            version_number=1,
            connection_type="Management Port Only",
            config={},
            created_by=uuid.UUID(A),
        )
        db.add_all([port, version])
        await db.flush()
        job = DeviceConfigApplyJob(
            device_id=device.id,
            version_id=version.id,
            scheduled_for=datetime.now(timezone.utc),
            dry_run=True,
            status="success",
            created_by=uuid.UUID(A),
        )
        db.add(job)
        await db.commit()

    async def _db():
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": A,
        "username": "admin",
        "role": "admin",
    }
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        yield SimpleNamespace(
            client=client, device=device.id, port=port.id, version=version.id, job=job.id
        )
    app.dependency_overrides.clear()
    await engine.dispose()


def _no_leak(caplog, *texts):
    for text in [r.getMessage() for r in caplog.records] + list(texts):
        assert MARKER not in text
        assert "recursion" not in text and "Expecting value" not in text


FORKS = {"reservation_ids": [], "connection_count": 0, "connection_ids": []}
PORT = {"connection_count": 0, "connection_ids": []}
BAD_COUNTS = [True, "0", 0.0, 5.9, -1, None]
BAD_IDS = [None, MARKER, {}, [5], [MARKER], [int("1" * 32)]]
HOLDER = {"id": B, "status": "ACTIVE", "user_id": B}
BAD_HOLDERS = [
    [MARKER],
    [{"id": B, "user_id": B}],
    [{**HOLDER, "status": None}],
    [{**HOLDER, "status": ["ACTIVE"]}],
    [{**HOLDER, "id": 5}],
    [{**HOLDER, "id": MARKER}],
    [HOLDER, {**HOLDER, "status": 1}],
]


# --- the guards, through the real routes ------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body,reason",
    _with_fields(
        NOT_AN_OBJECT,
        {},
        *({**FORKS, "connection_count": c} for c in BAD_COUNTS),
        *({**FORKS, "connection_ids": i} for i in BAD_IDS),
        *({**FORKS, "reservation_ids": i} for i in BAD_IDS),
    ),
)
async def test_a_device_delete_answers_503_on_an_unusable_cabling_body(
    lab, peers, caplog, body, reason
):
    peers.update({"/internal/by-device/": b"[]", "/internal/forks/by-device/": body})
    resp = await lab.client.delete(f"/devices/{lab.device}")
    assert (resp.status_code, resp.json()) == (503, {"detail": UNVERIFIABLE_DETAIL})
    assert f"({reason})" in caplog.text
    _no_leak(caplog, resp.text)
    assert (await lab.client.get(f"/devices/{lab.device}")).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("body,reason", _with_fields(NOT_A_LIST, *BAD_HOLDERS))
async def test_a_device_delete_and_a_restore_answer_503_on_an_unusable_reservations_body(
    lab, peers, caplog, body, reason
):
    """A holder whose status cannot be read is not "not blocking"."""
    peers.update(
        {
            "/internal/forks/by-device/": json.dumps(FORKS).encode(),
            "/internal/by-device/": body,
        }
    )
    deleted = await lab.client.delete(f"/devices/{lab.device}")
    assert (deleted.status_code, deleted.json()) == (503, {"detail": UNVERIFIABLE_DETAIL})
    restored = await lab.client.post(
        f"/devices/{lab.device}/config-versions/{lab.version}/restore", json={}
    )
    assert (restored.status_code, restored.json()) == (503, {"detail": RESTORE_UNPARSEABLE})
    assert caplog.text.count(f"({reason})") == 2
    _no_leak(caplog, deleted.text, restored.text)
    versions = await lab.client.get(f"/devices/{lab.device}/config-versions")
    assert versions.json()["total"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body,reason",
    _with_fields(
        NOT_AN_OBJECT,
        {},
        *({**PORT, "connection_count": c} for c in BAD_COUNTS),
        *({**PORT, "connection_ids": i} for i in BAD_IDS),
    ),
)
async def test_a_port_delete_and_a_rename_answer_503_on_an_unusable_cabling_body(
    lab, peers, caplog, body, reason
):
    peers["/connections/internal/by-port"] = body
    path = f"/ports/{lab.port}"
    for resp in (
        await lab.client.delete(path),
        await lab.client.put(path, json={"name": "renamed"}),
    ):
        assert (resp.status_code, resp.json()) == (503, {"detail": PORT_UNVERIFIABLE_DETAIL})
        _no_leak(caplog, resp.text)
    assert caplog.text.count(f"({reason})") == 2
    assert (await lab.client.get(path)).json()["name"] == "p1"


@pytest.mark.asyncio
async def test_usable_empty_answers_let_the_writes_through(lab, peers):
    """The honest direction: the shape HERD's services send still passes every guard."""
    peers.update(
        {
            "/internal/forks/by-device/": json.dumps(FORKS).encode(),
            "/internal/by-device/": json.dumps([{**HOLDER, "status": "COMPLETED"}]).encode(),
            "/connections/internal/by-port": json.dumps(PORT).encode(),
        }
    )
    base = f"/devices/{lab.device}"
    restored = await lab.client.post(f"{base}/config-versions/{lab.version}/restore", json={})
    assert restored.status_code == 201
    assert (await lab.client.delete(f"/ports/{lab.port}")).status_code == 204
    assert (await lab.client.delete(base)).status_code == 204


# --- the scheduled apply's reservation reads --------------------------------------------

BAD_STATUS_READS = _with_fields(
    NOT_AN_OBJECT, *({"is_active": v} for v in (None, "true", "false", 1, 0, [True])), {}
)


@pytest.mark.asyncio
@pytest.mark.parametrize("body,reason", BAD_STATUS_READS)
async def test_scheduling_and_firing_fail_closed_on_an_unusable_status_body(
    peers, caplog, body, reason
):
    """The schedule answers its 503; the fire-time gate says not known, so the job is
    neither fired nor recorded as tied to an inactive reservation (issue #2254)."""
    peers["/internal/"] = body
    with pytest.raises(HTTPException) as failed:
        await apply_jobs._validate_reservation_for_job(
            reservation_id=uuid.UUID(A), device_id=uuid.UUID(B), payload={"role": "admin", "sub": A}
        )
    assert (failed.value.status_code, failed.value.detail) == (
        503,
        apply_jobs.RESERVATION_UNAVAILABLE_ERROR,
    )
    async with httpx.AsyncClient() as client:
        with pytest.raises(apply_scheduler._ReservationNotKnown):
            await apply_scheduler._reservation_active(client, uuid.UUID(A))
    assert caplog.text.count(reason) == 2
    _no_leak(caplog)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body,reason",
    _with_fields(NOT_A_LIST, [MARKER], [{"id": A}], [{"id": A, "user_id": 5}]),
)
async def test_scheduling_fails_closed_on_an_unusable_by_device_body(peers, caplog, body, reason):
    peers.update({"/internal/by-device/": body, "/internal/": b'{"is_active": true}'})
    with pytest.raises(HTTPException) as failed:
        await apply_jobs._validate_reservation_for_job(
            reservation_id=uuid.UUID(A), device_id=uuid.UUID(B), payload={"role": "admin", "sub": A}
        )
    assert failed.value.status_code == 503
    assert reason in caplog.text
    _no_leak(caplog)


# --- execution's answers ----------------------------------------------------------------


def _resp(body: bytes, status: int = 200) -> httpx.Response:
    return httpx.Response(status, content=body)


@pytest.mark.parametrize("name", list(NOT_AN_OBJECT))
def test_an_apply_answer_that_cannot_be_read_is_a_failure(caplog, name):
    body, reason = NOT_AN_OBJECT[name]
    outcome = apply_outcome.judge_success_answer(_resp(body))
    assert outcome == apply_outcome.ApplyOutcome(
        False, "failed", None, apply_outcome.MALFORMED_ANSWER_ERROR
    )
    assert f"({reason})" in caplog.text
    _no_leak(caplog)
    assert apply_outcome.refusal_error(_resp(body, 500)) == "execution answered HTTP 500"


@pytest.mark.parametrize("status", [True, 5, ["SUCCESS"], {"SUCCESS": 1}, None])
def test_an_apply_status_that_is_not_a_string_is_never_a_success(status):
    body = json.dumps({"id": int("1" * 32), "status": status}).encode()
    assert apply_outcome.judge_success_answer(_resp(body)) == apply_outcome.ApplyOutcome(
        False, "failed", None, apply_outcome.NON_SUCCESS_ERROR
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body,reason",
    _with_fields(
        NOT_AN_OBJECT,
        {},
        {"has_schema": "true", "schema": {}},
        {"has_schema": 1, "schema": {}},
        {"has_schema": True, "schema": [MARKER]},
        {"has_schema": True},
    ),
)
async def test_an_unusable_schema_answer_falls_back_to_the_registry(peers, caplog, body, reason):
    peers["/config-schema"] = body
    published_schema._invalidate_memo()
    driver = SimpleNamespace(id=A, sha256="s", filename="f", connection_type="c")
    assert await published_schema.published_schema_for_driver(driver) is None
    published_schema._invalidate_memo()
    assert f"({reason}); using registry" in caplog.text
    _no_leak(caplog)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body,reason", _with_fields(NOT_AN_OBJECT, {}, *({"device_ids": i} for i in BAD_IDS))
)
async def test_an_unusable_held_devices_answer_grants_nothing(peers, caplog, body, reason):
    peers["/internal/held-devices"] = body
    assert await device_visibility._fetch_held_device_ids(uuid.UUID(A)) == set()
    record = next(r for r in caplog.records if hasattr(r, "action"))
    assert (record.action, record.reason) == ("instance_device_grant_unavailable", "body")
    assert f"({reason})" in record.getMessage()
    _no_leak(caplog)


# --- the flag reads of herd_common.acl (CFG-AUTH-4) -------------------------------------

BAD_FLAGS = _with_fields(
    NOT_AN_OBJECT,
    {},
    *({"allowed": v, "owns_active": v} for v in (None, "true", "false", 1, 0, [True])),
)
MANAGE_REFUSED = "manage permission required on this device (or active reservation ownership)"


def _config_writes(lab) -> dict:
    """Each config write that asks for the caller's grant: (path, body, its 403)."""
    versions = f"/devices/{lab.device}/config-versions"
    at = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    return {
        "create": (versions, {"config": {}}, MANAGE_REFUSED),
        "restore": (f"{versions}/{lab.version}/restore", {}, MANAGE_REFUSED),
        "apply": (
            f"{versions}/{lab.version}/apply",
            None,
            manage_guard.IMMEDIATE_APPLY_FORBIDDEN_DETAIL,
        ),
        "schedule": (f"{versions}/{lab.version}/schedule", {"scheduled_for": at}, MANAGE_REFUSED),
        "confirm": (f"/apply-jobs/{lab.job}/confirm", None, MANAGE_REFUSED),
    }


def _answer_flags(peers, body: bytes) -> None:
    """Acl and reservations answer `body`; auth answers for an active account."""
    peers.update({"/check": body, "/internal/active": body, "/internal/users/": b"[]"})


@pytest.mark.asyncio
@pytest.mark.parametrize("body,_reason", BAD_FLAGS)
async def test_every_config_write_answers_its_403_on_an_unusable_flag_answer(
    lab, peers, body, _reason
):
    """Through the real routes, as when acl and reservations cannot be reached."""
    app.dependency_overrides[get_current_user_payload] = lambda: {"sub": B, "role": "user"}
    _answer_flags(peers, body)
    for path, sent, detail in _config_writes(lab).values():
        resp = await lab.client.post(path, json=sent, headers={"Authorization": "Bearer t"})
        assert (resp.status_code, resp.json()) == (403, {"detail": detail}), path


@pytest.mark.asyncio
@pytest.mark.parametrize("body,_reason", BAD_FLAGS)
async def test_a_due_jobs_creator_check_is_not_known_on_an_unusable_flag_answer(
    peers, body, _reason
):
    """`fire_job` then keeps the job for a later tick (CFG-SCHED-11, issue #2254)."""
    _answer_flags(peers, body)
    job = SimpleNamespace(created_by=uuid.UUID(A), device_id=uuid.UUID(B))
    with pytest.raises(AuthorityNotKnown):
        await apply_scheduler._creator_still_authorized(job)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body,_reason", _with_fields(NOT_A_LIST, [MARKER], [{"name": MARKER}], [{"id": MARKER}])
)
async def test_a_due_jobs_creator_check_is_not_known_on_an_unusable_account_answer(
    peers, caplog, body, _reason
):
    """Auth's answer about the creator's account, with acl and reservations both saying
    yes: not known, and no log line holds what auth sent."""
    caplog.set_level("INFO")
    _answer_flags(peers, json.dumps({"allowed": True, "owns_active": True}).encode())
    peers["/internal/users/"] = body
    job = SimpleNamespace(created_by=uuid.UUID(A), device_id=uuid.UUID(B))
    with pytest.raises(AuthorityNotKnown):
        await apply_scheduler._creator_still_authorized(job)
    [line] = [r for r in caplog.records if r.getMessage() == "account_state_unusable"]
    assert line.reason == _reason
    assert MARKER not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", [True, False])
async def test_a_json_boolean_decides_each_grant_check(peers, flag):
    _answer_flags(peers, json.dumps({"allowed": flag, "owns_active": flag}).encode())
    job = SimpleNamespace(created_by=uuid.UUID(A), device_id=uuid.UUID(B))
    assert await apply_scheduler._creator_still_authorized(job) is flag
    for check in (manage_guard._user_can_manage_device, manage_guard._user_has_explicit_manage):
        assert await check(A, uuid.UUID(B), "Bearer t") is flag
