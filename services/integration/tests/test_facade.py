"""Facade unit tests.

The reservations upstream is mocked at the transport: every test runs inside the
service's pooled client (`internal_client_lifespan`, issue #1346) opened on an
`httpx.MockTransport` that hands each request to a per-test handler, so the real
`call_service` builds every forwarded request and no real network is touched. The
handler also captures the forwarded request (method, URL without its query, headers,
JSON body, query parameters as sent) so we can assert that the caller's Authorization
header and the translated body reach the upstream. The test's own client drives the
ASGI app directly and is not routed through the pooled client.
"""

import json
import logging
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import jwt
import pytest
from app.main import app
from app.routers import reservations as facade
from herd_common.internal_client import internal_client_lifespan
from herd_common.json_depth import JSON_OBJECT_MAX_DEPTH
from herd_common.validation_errors import STRING_UNICODE_MSG
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel

from tests._fresh_process import run_fresh

SECRET = "3fcbb4bf16b0e162be24d2eb59065316c1e84194669ebf9270203280b18e18f7"

# Captured by the fake client for forwarding assertions.
CAPTURED: dict = {}


def _token(role: str = "user") -> str:
    return jwt.encode({"sub": str(uuid.uuid4()), "role": role}, SECRET, algorithm="HS256")


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _sample_internal(reservation_id: str | None = None) -> dict:
    """A reservations-service response payload (richer than the v1 view)."""
    now = datetime.now(timezone.utc)
    return {
        "id": reservation_id or str(uuid.uuid4()),
        "user_id": str(uuid.uuid4()),
        "owner_name": "alice",
        "device_ids": [str(uuid.uuid4()), str(uuid.uuid4())],
        "topology_id": None,
        "topology_type": "adhoc",
        "purpose": "test",
        "start_time": now.isoformat(),
        "end_time": (now + timedelta(hours=1)).isoformat(),
        "status": "PENDING",
        "created_at": now.isoformat(),
        "updated_at": now.isoformat(),
        "modified_by": None,
        "purpose_category": None,
    }


# The handler `_install_handler` set for the running test.
_HANDLER: dict = {}


@pytest.fixture(autouse=True)
async def _reservations_upstream():
    """Open the pooled client on a transport that answers as reservations."""

    def _dispatch(request: httpx.Request) -> httpx.Response:
        handler = _HANDLER.get("fn")
        assert handler is not None, "the test installed no reservations handler"
        captured = {
            "method": request.method,
            "url": str(request.url.copy_with(query=None)),
            "headers": request.headers,
            "json": json.loads(request.content) if request.content else None,
            "params": dict(request.url.params),
        }
        CAPTURED.clear()
        CAPTURED.update(captured)
        return handler(
            captured["method"],
            captured["url"],
            captured["headers"],
            captured["json"],
            captured["params"],
        )

    async with internal_client_lifespan(transport=httpx.MockTransport(_dispatch)):
        yield


def _install_handler(monkeypatch, handler):
    """Answer the test's forwarded requests with `handler`.

    `handler(method, url, headers, json, params)` returns an httpx.Response or raises
    an httpx.RequestError (to simulate an unreachable upstream).
    """
    monkeypatch.setitem(_HANDLER, "fn", handler)


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def test_create_forwards_jwt_and_translated_body(monkeypatch):
    internal = _sample_internal()

    def handler(method, url, headers, json, params):
        assert method == "POST"
        assert url.endswith("/")
        return httpx.Response(201, json=internal)

    _install_handler(monkeypatch, handler)
    token = _token()
    dev_ids = [str(uuid.uuid4())]
    now = datetime.now(timezone.utc)
    body = {
        "device_ids": dev_ids,
        "start_time": now.isoformat(),
        "end_time": (now + timedelta(hours=2)).isoformat(),
        "purpose": "lab work",
        "topology_id": None,
    }
    async with _client() as c:
        resp = await c.post("/reservations", json=body, headers=_auth(token))

    assert resp.status_code == 201
    # JWT forwarded verbatim to the upstream.
    assert CAPTURED["headers"]["Authorization"] == f"Bearer {token}"
    # Translated body reached the upstream.
    assert CAPTURED["json"]["device_ids"] == dev_ids
    assert CAPTURED["json"]["purpose"] == "lab work"
    # v1 response is the frozen subset, not the internal payload.
    data = resp.json()
    assert set(data.keys()) == {
        "id",
        "status",
        "device_ids",
        "topology_id",
        "start_time",
        "end_time",
        "created_at",
        "purpose_category",
    }
    assert data["id"] == internal["id"]
    assert data["status"] == "PENDING"


async def test_create_forwards_and_returns_purpose_category(monkeypatch):
    """purpose_category (issue #646 phase 1) round-trips through the facade
    both directions: forwarded on create, and echoed back in the v1 view."""
    internal = _sample_internal()
    internal["purpose_category"] = "qa_regression"

    def handler(method, url, headers, json, params):
        assert method == "POST"
        return httpx.Response(201, json=internal)

    _install_handler(monkeypatch, handler)
    now = datetime.now(timezone.utc)
    body = {
        "device_ids": [str(uuid.uuid4())],
        "start_time": now.isoformat(),
        "end_time": (now + timedelta(hours=2)).isoformat(),
        "purpose": "lab work",
        "purpose_category": "qa_regression",
    }
    async with _client() as c:
        resp = await c.post("/reservations", json=body, headers=_auth(_token()))

    assert resp.status_code == 201
    # Forwarded to the upstream create body.
    assert CAPTURED["json"]["purpose_category"] == "qa_regression"
    # Echoed back in the v1 response.
    assert resp.json()["purpose_category"] == "qa_regression"


async def test_create_purpose_category_defaults_to_none(monkeypatch):
    """Omitting purpose_category forwards None rather than a missing key, and
    the v1 response carries None back when the upstream reports unclassified."""
    internal = _sample_internal()

    def handler(method, url, headers, json, params):
        return httpx.Response(201, json=internal)

    _install_handler(monkeypatch, handler)
    now = datetime.now(timezone.utc)
    body = {
        "device_ids": [str(uuid.uuid4())],
        "start_time": now.isoformat(),
        "end_time": (now + timedelta(hours=2)).isoformat(),
    }
    async with _client() as c:
        resp = await c.post("/reservations", json=body, headers=_auth(_token()))

    assert resp.status_code == 201
    assert CAPTURED["json"]["purpose_category"] is None
    assert resp.json()["purpose_category"] is None


# One instant written the ways a v1 client can write it. "naive" carries no offset;
# reservations takes it as UTC (RES-CREATE-20), so the facade must forward it as
# written, neither dropped nor read in the host's zone.
_FORMS = {
    "-08:00": timezone(timedelta(hours=-8)),
    "+00:00": timezone.utc,
    "Z": timezone.utc,
    "+05:30": timezone(timedelta(hours=5, minutes=30)),
    "naive": None,
}


def _render(instant: datetime, form: str) -> str:
    tz = _FORMS[form]
    if tz is None:
        return instant.astimezone(timezone.utc).replace(tzinfo=None).isoformat()
    text = instant.astimezone(tz).isoformat()
    return text.replace("+00:00", "Z") if form == "Z" else text


def _instant(text: str) -> datetime:
    """The instant `text` names under reservations' rule: no offset means UTC."""
    value = datetime.fromisoformat(text)
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


@pytest.mark.parametrize("form", list(_FORMS))
async def test_create_forwards_the_instant_the_caller_wrote_in_every_form(monkeypatch, form):
    """Each time reaches reservations naming the instant the caller wrote, a naive one
    still naive, and the upstream's 201 is relayed with its times."""
    start = datetime(2031, 1, 1, 10, 0, 0, 5, tzinfo=timezone.utc)
    end = start + timedelta(hours=2)
    internal = _sample_internal()
    internal["start_time"] = start.isoformat()
    internal["end_time"] = end.isoformat()

    def handler(method, url, headers, json, params):
        return httpx.Response(201, json=internal)

    _install_handler(monkeypatch, handler)
    body = _create_body(start_time=_render(start, form), end_time=_render(end, form))
    async with _client() as c:
        resp = await c.post("/reservations", json=body, headers=_auth(_token()))

    assert resp.status_code == 201, resp.text
    forwarded = [CAPTURED["json"]["start_time"], CAPTURED["json"]["end_time"]]
    assert [_instant(t) for t in forwarded] == [start, end]
    assert [datetime.fromisoformat(t).tzinfo is None for t in forwarded] == [form == "naive"] * 2
    assert [_instant(resp.json()[k]) for k in ("start_time", "end_time")] == [start, end]


def _create_body(**extra) -> dict:
    now = datetime.now(timezone.utc)
    return {
        "device_ids": [str(uuid.uuid4())],
        "start_time": now.isoformat(),
        "end_time": (now + timedelta(hours=2)).isoformat(),
        **extra,
    }


async def test_an_unknown_purpose_category_relays_the_detail_without_the_value(monkeypatch):
    """Issue #1459: reservations names the field and the allowed values, never the
    submitted value, and the facade relays that string detail unchanged."""
    upstream = "Unknown purpose_category; allowed: qa_regression, other"

    def handler(method, url, headers, json, params):
        return httpx.Response(422, json={"detail": upstream})

    _install_handler(monkeypatch, handler)
    async with _client() as c:
        resp = await c.post(
            "/reservations",
            json=_create_body(purpose_category="not-a-category"),
            headers=_auth(_token()),
        )
    assert (resp.status_code, resp.json()) == (422, {"detail": upstream})
    assert CAPTURED["json"]["purpose_category"] == "not-a-category"


_SUR = chr(0xD800)  # built, so no source escape is decoded early


@pytest.mark.parametrize(
    ("extra", "loc"),
    [
        ({"purpose_category": "x" + _SUR}, ["body"]),
        ({"purpose": chr(0xDFFF) + "y"}, ["body"]),
        ({"unknown" + _SUR: 1}, ["body"]),
    ],
    ids=["purpose_category", "purpose", "unknown_key"],
)
async def test_a_lone_surrogate_in_a_facade_body_is_refused_before_the_upstream(
    monkeypatch, extra, loc
):
    """Issue #1459: httpx cannot encode a lone surrogate, so a forwarded create that
    held one failed in the facade itself (a 500). The shared body check refuses it
    first and nothing is forwarded."""

    def handler(method, url, headers, json, params):
        raise AssertionError("nothing may be forwarded")

    _install_handler(monkeypatch, handler)
    CAPTURED.clear()
    raw = json.dumps(_create_body(**extra), ensure_ascii=True).encode("ascii")
    async with _client() as c:
        resp = await c.post(
            "/reservations",
            content=raw,
            headers={**_auth(_token()), "content-type": "application/json"},
        )
    assert resp.status_code == 422, resp.text
    assert resp.json() == {
        "detail": [{"type": "string_unicode", "loc": loc, "msg": STRING_UNICODE_MSG}]
    }
    assert CAPTURED == {}


async def test_list_maps_to_v1_paginated(monkeypatch):
    items = [_sample_internal(), _sample_internal()]

    def handler(method, url, headers, json, params):
        assert method == "GET"
        return httpx.Response(200, json={"items": items, "total": 2, "skip": 0, "limit": 50})

    _install_handler(monkeypatch, handler)
    async with _client() as c:
        resp = await c.get("/reservations", headers=_auth(_token()))

    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 2
    assert len(data["items"]) == 2
    assert set(data["items"][0].keys()) == {
        "id",
        "status",
        "device_ids",
        "topology_id",
        "start_time",
        "end_time",
        "created_at",
        "purpose_category",
    }


async def test_list_does_not_pass_through_internal_filters(monkeypatch):
    """Issue #959 added search, status, purpose_category, and a time window to the
    internal list. The published v1 contract is unchanged by decision: the facade
    forwards only skip and limit, and an external caller's extra query parameters are
    ignored rather than relayed."""
    items = [_sample_internal()]

    def handler(method, url, headers, json, params):
        return httpx.Response(200, json={"items": items, "total": 1, "skip": 5, "limit": 10})

    _install_handler(monkeypatch, handler)
    async with _client() as c:
        resp = await c.get(
            "/reservations",
            params={
                "skip": 5,
                "limit": 10,
                "search": "lab",
                "status": "ACTIVE",
                "purpose_category": "none",
                "starts_after": "2030-01-01T00:00:00Z",
                "all": "true",
                "sort_by": "status",
            },
            headers=_auth(_token()),
        )

    assert resp.status_code == 200
    assert CAPTURED["params"] == {"skip": "5", "limit": "10"}
    v1_keys = (
        "id",
        "status",
        "device_ids",
        "topology_id",
        "start_time",
        "end_time",
        "created_at",
        "purpose_category",
    )
    data = resp.json()
    assert set(data) == {"items", "total", "skip", "limit"}
    assert (data["total"], data["skip"], data["limit"]) == (1, 5, 10)
    assert [set(item) for item in data["items"]] == [set(v1_keys)]
    assert data["items"][0]["id"] == items[0]["id"]


async def test_get_status_maps(monkeypatch):
    internal = _sample_internal()

    def handler(method, url, headers, json, params):
        assert method == "GET"
        assert url.endswith(f"/{internal['id']}")
        return httpx.Response(200, json=internal)

    _install_handler(monkeypatch, handler)
    async with _client() as c:
        resp = await c.get(f"/reservations/{internal['id']}", headers=_auth(_token()))

    assert resp.status_code == 200
    assert resp.json()["id"] == internal["id"]


async def test_cancel_returns_204(monkeypatch):
    rid = str(uuid.uuid4())

    def handler(method, url, headers, json, params):
        assert method == "DELETE"
        return httpx.Response(204)

    _install_handler(monkeypatch, handler)
    async with _client() as c:
        resp = await c.delete(f"/reservations/{rid}", headers=_auth(_token()))

    assert resp.status_code == 204
    assert resp.content == b""


async def test_a_cancel_answers_204_with_no_body_and_no_content_type(monkeypatch):
    """INTEG-FACADE-8: the 204 is an empty answer, so it names no media type; a
    `content-type: application/json` on a body-less 204 tells a client to parse
    a JSON document that is not there."""

    def handler(method, url, headers, json, params):
        return httpx.Response(204)

    _install_handler(monkeypatch, handler)
    async with _client() as c:
        resp = await c.delete(f"/reservations/{uuid.uuid4()}", headers=_auth(_token()))

    assert resp.status_code == 204
    assert resp.content == b""
    assert "content-type" not in resp.headers


async def test_release_maps(monkeypatch):
    internal = _sample_internal()
    internal["status"] = "COMPLETED"

    def handler(method, url, headers, json, params):
        assert method == "PUT"
        assert url.endswith(f"/{internal['id']}/release")
        return httpx.Response(200, json=internal)

    _install_handler(monkeypatch, handler)
    async with _client() as c:
        resp = await c.put(f"/reservations/{internal['id']}/release", headers=_auth(_token()))

    assert resp.status_code == 200
    assert resp.json()["status"] == "COMPLETED"


async def test_wiring_status_relays_layered_payload_verbatim(monkeypatch):
    """GET /reservations/{id}/wiring-status forwards the JWT and relays the layered
    payload verbatim (ADR 0009 phase 8): rows keep their `layer` tags and
    layer-specific fields, and the reservation-level markers pass through untouched."""
    rid = str(uuid.uuid4())
    upstream = {
        "reservation_id": rid,
        "last_applied_fork_version": 3,
        "frozen": False,
        "connections": [
            {
                "id": str(uuid.uuid4()),
                "switch_device_id": str(uuid.uuid4()),
                "layer": "l1",
                "port_a": "0/0/1",
                "port_b": "0/0/2",
                "status": "ACTIVE",
                "intended": "ACTIVE",
                "attempts": 1,
                "last_error": None,
                "retryable": False,
            },
            {
                "id": str(uuid.uuid4()),
                "switch_device_id": str(uuid.uuid4()),
                "layer": "l2",
                "port": "p3",
                "vlan": 101,
                "status": "FAILED",
                "intended": "ACTIVE",
                "attempts": 2,
                "last_error": "add_to_vlan boom",
                "retryable": True,
            },
            {
                "id": str(uuid.uuid4()),
                "switch_device_id": str(uuid.uuid4()),
                "layer": "l3",
                "route_count": 2,
                "status": "ACTIVE",
                "intended": "ACTIVE",
                "attempts": 1,
                "last_error": None,
                "retryable": False,
            },
        ],
    }

    def handler(method, url, headers, json, params):
        assert method == "GET"
        assert url.endswith(f"/{rid}/wiring-status")
        return httpx.Response(200, json=upstream)

    _install_handler(monkeypatch, handler)
    token = _token()
    async with _client() as c:
        resp = await c.get(f"/reservations/{rid}/wiring-status", headers=_auth(token))

    assert resp.status_code == 200
    assert CAPTURED["headers"]["Authorization"] == f"Bearer {token}"
    assert resp.json() == upstream


async def test_wiring_status_requires_jwt(monkeypatch):
    async with _client() as c:
        resp = await c.get(f"/reservations/{uuid.uuid4()}/wiring-status")
    assert resp.status_code in (401, 403)


async def test_missing_jwt_is_rejected(monkeypatch):
    # Auth rejects before any upstream call. FastAPI's HTTPBearer (auto_error=True,
    # the router's default) emits exactly this status, body, and header; pin it so a
    # regression to a different auth dependency (or auto_error=False) is caught.
    async with _client() as c:
        resp = await c.get("/reservations")
    assert resp.status_code == 401
    assert resp.json() == {"detail": "Not authenticated"}
    assert resp.headers["www-authenticate"] == "Bearer"


async def test_validation_error_envelope_shape(monkeypatch):
    """A 422 from the facade's own request validation (never reaching the upstream)
    is the `{"detail": [...]}` envelope with each item exactly `{type, loc, msg}`:
    this is an external contract per docs/EXTERNAL_API.md, so pin its shape
    structurally rather than by example. Until issue #1455 each item also carried
    pydantic's `input` (FastAPI's default), which echoed the submitted body."""
    async with _client() as c:
        resp = await c.post("/reservations", json={}, headers=_auth(_token()))

    assert resp.status_code == 422
    body = resp.json()
    assert set(body.keys()) == {"detail"}
    assert isinstance(body["detail"], list)
    assert len(body["detail"]) > 0
    for item in body["detail"]:
        assert set(item.keys()) == {"type", "loc", "msg"}


async def test_invalid_jwt_is_401(monkeypatch):
    async with _client() as c:
        resp = await c.get("/reservations", headers=_auth("not-a-real-token"))
    assert resp.status_code == 401


# The service's app, in a fresh process with the environment given: a facade list
# (reservations stubbed to answer an empty page) and a webhook list (an empty SQLite
# database), each with an admin token signed with each algorithm named on the command
# line. Prints one `<route> <algorithm> <status> <body>` line per request.
_ALGORITHM_PROBE = """
import asyncio, json, os, sys, uuid
import httpx, jwt
from app.database import Base, get_db
from app.main import app
from herd_common.internal_client import internal_client_lifespan
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

def upstream(request):
    return httpx.Response(200, json={"items": [], "total": 0, "skip": 0, "limit": 50})

async def main():
    engine = create_async_engine("sqlite+aiosqlite:///probe.db", poolclass=NullPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = db
    claims = {"sub": str(uuid.uuid4()), "role": "admin"}
    async with internal_client_lifespan(transport=httpx.MockTransport(upstream)):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://t"
        ) as c:
            for route in ("/reservations", "/webhooks"):
                for algorithm in sys.argv[1:]:
                    token = jwt.encode(claims, os.environ["SECRET_KEY"], algorithm=algorithm)
                    resp = await c.get(route, headers={"Authorization": f"Bearer {token}"})
                    print(route, algorithm, resp.status_code, json.dumps(resp.json()))
    await engine.dispose()

asyncio.run(main())
"""


@pytest.mark.parametrize(
    "configured,accepted,refused",
    [(None, "HS256", "HS384"), ("HS384", "HS384", "HS256")],
    ids=["default", "HS384"],
)
def test_the_configured_algorithm_is_the_one_accepted(tmp_path, configured, accepted, refused):
    """INTEG-FACADE-1: the facade and the webhook routes verify a
    token with the algorithm the `ALGORITHM` setting names (HS256 when unset): a
    token signed with it is answered, one signed with another algorithm under the
    same key is 401. Run in a fresh process, since the setting is read when the
    service starts."""
    setting = {} if configured is None else {"ALGORITHM": configured}
    page = json.dumps({"items": [], "total": 0, "skip": 0, "limit": 50})
    refusal = json.dumps({"detail": "Could not validate credentials"})
    assert run_fresh(_ALGORITHM_PROBE, tmp_path, accepted, refused, **setting)[-4:] == [
        f"/reservations {accepted} 200 {page}",
        f"/reservations {refused} 401 {refusal}",
        f"/webhooks {accepted} 200 []",
        f"/webhooks {refused} 401 {refusal}",
    ]


@pytest.mark.parametrize("upstream_status", [403, 404, 409, 422])
async def test_upstream_error_is_propagated(monkeypatch, upstream_status):
    def handler(method, url, headers, json, params):
        return httpx.Response(upstream_status, json={"detail": "upstream says no"})

    _install_handler(monkeypatch, handler)
    async with _client() as c:
        resp = await c.get(f"/reservations/{uuid.uuid4()}", headers=_auth(_token()))

    assert resp.status_code == upstream_status
    assert resp.json()["detail"] == "upstream says no"


@pytest.mark.parametrize(
    "exc",
    [
        httpx.ConnectError("connection refused"),
        httpx.ReadTimeout("reservations slow"),
        httpx.PoolTimeout("no pooled connection free"),
    ],
    ids=["connect-error", "read-timeout", "pool-timeout"],
)
async def test_upstream_unreachable_is_503(monkeypatch, exc):
    """INTEG-FACADE-14: a transport error or a timeout, a wait for a pooled
    connection past it included (issue #1346), is 503."""

    def handler(method, url, headers, json, params):
        raise exc

    _install_handler(monkeypatch, handler)
    async with _client() as c:
        resp = await c.get(f"/reservations/{uuid.uuid4()}", headers=_auth(_token()))

    assert resp.status_code == 503
    assert resp.json() == {"detail": "Reservations service unavailable"}


async def test_every_forward_takes_its_timeout_from_reservations_timeout_seconds(monkeypatch):
    """Issue #1346: RESERVATIONS_TIMEOUT_SECONDS (default 10, the facade's former
    UPSTREAM_TIMEOUT) bounds every phase of a forward."""
    assert type(facade.settings).model_fields["reservations_timeout_seconds"].default == 10.0
    timeouts = []

    def handler(method, url, headers, json, params):
        return httpx.Response(200, json=_sample_internal())

    _install_handler(monkeypatch, handler)
    for seconds in (10.0, 3.5):
        monkeypatch.setattr(facade.settings, "reservations_timeout_seconds", seconds)

        def _record(request: httpx.Request) -> httpx.Response:
            timeouts.append(request.extensions["timeout"])
            return handler(request.method, str(request.url), request.headers, None, {})

        async with internal_client_lifespan(transport=httpx.MockTransport(_record)):
            async with _client() as c:
                resp = await c.get(f"/reservations/{uuid.uuid4()}", headers=_auth(_token()))
        assert resp.status_code == 200
    assert timeouts == [
        dict.fromkeys(("connect", "read", "write", "pool"), 10.0),
        dict.fromkeys(("connect", "read", "write", "pool"), 3.5),
    ]


# --- reservation id path segment (issue #1105) --------------------------------

_ID_ROUTES = [
    ("GET", "/reservations/{rid}"),
    ("DELETE", "/reservations/{rid}"),
    ("PUT", "/reservations/{rid}/release"),
    ("GET", "/reservations/{rid}/wiring-status"),
]

# Each spelling reaches the route as one path segment: a plain non-UUID, a
# percent-encoded "?" (decoded to "?x", which would move the rest of the
# upstream path into the query string), and percent-encoded dot segments
# (decoded to "..", which httpx would collapse upstream).
_BAD_IDS = ["not-a-uuid", "%3Fx", "%2E%2E", "12345"]


@pytest.mark.parametrize("method,template", _ID_ROUTES)
@pytest.mark.parametrize("bad_id", _BAD_IDS)
async def test_reservation_id_must_be_a_uuid(monkeypatch, method, template, bad_id):
    """Every facade route that puts the reservation id into the upstream path
    answers FastAPI's 422 for a non-UUID id and makes no upstream call, so the
    forwarded request always targets /<uuid>... (INTEG-FACADE-15)."""
    calls = []

    def handler(method_, url, headers, json, params):
        calls.append(url)
        return httpx.Response(200, json=[])

    _install_handler(monkeypatch, handler)
    async with _client() as c:
        resp = await c.request(method, template.format(rid=bad_id), headers=_auth(_token()))

    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert isinstance(detail, list)
    assert detail[0]["loc"] == ["path", "reservation_id"]
    assert detail[0]["type"] == "uuid_parsing"
    assert calls == []


@pytest.mark.parametrize("method,template", _ID_ROUTES)
async def test_reservation_id_is_forwarded_in_canonical_form(monkeypatch, method, template):
    """A valid id in any accepted spelling (here upper case) is forwarded as the
    canonical lower-case hyphenated UUID."""
    rid = uuid.uuid4()
    internal = _sample_internal(str(rid))
    seen = []

    def handler(method_, url, headers, json, params):
        seen.append(url)
        if method_ == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, json=internal)

    _install_handler(monkeypatch, handler)
    async with _client() as c:
        resp = await c.request(
            method, template.format(rid=str(rid).upper()), headers=_auth(_token())
        )

    assert resp.status_code in (200, 204), resp.text
    assert len(seen) == 1
    suffix = template.format(rid=str(rid)).removeprefix("/reservations")
    assert seen[0] == f"{facade.settings.reservations_service_url}{suffix}"


# --- every forwarding route relays an upstream error (INTEG-FACADE-12, -13) ----

# Every facade route that forwards to reservations, as (method, path template).
_FORWARDING_ROUTES = [
    ("POST", "/reservations"),
    ("GET", "/reservations"),
    ("GET", "/reservations/{rid}"),
    ("DELETE", "/reservations/{rid}"),
    ("PUT", "/reservations/{rid}/release"),
    ("GET", "/reservations/{rid}/wiring-status"),
]

# (upstream status, upstream body as raw bytes, the `detail` the facade answers).
_UPSTREAM_ERRORS = {
    "string-detail": (404, b'{"detail": "Reservation not found"}', "Reservation not found"),
    "object-detail": (
        409,
        b'{"detail": {"error": "conflict", "device_ids": ["d1"]}}',
        {"error": "conflict", "device_ids": ["d1"]},
    ),
    "list-detail": (422, b'{"detail": [{"msg": "bad"}]}', [{"msg": "bad"}]),
    "object-without-detail": (500, b'{"message": "boom"}', {"message": "boom"}),
    "json-list-body": (400, b'["a", "b"]', ["a", "b"]),
    "plain-text": (502, b"bad gateway from the proxy", "Upstream error"),
    "empty-body": (503, b"", "Upstream error"),
    "forbidden": (403, b'{"detail": "Not your reservation"}', "Not your reservation"),
}


@pytest.mark.parametrize(
    "method,template", _FORWARDING_ROUTES, ids=[f"{m} {t}" for m, t in _FORWARDING_ROUTES]
)
@pytest.mark.parametrize("case", list(_UPSTREAM_ERRORS))
async def test_every_route_answers_an_upstream_error_with_its_status_and_detail(
    monkeypatch, method, template, case
):
    """INTEG-FACADE-12 and -13 on every forwarding route: a non-2xx upstream answer
    is the same status, and the `detail` is the upstream JSON `detail` when the body
    is an object holding one, else the whole JSON body, else the fixed `Upstream error`
    for a body that is not JSON (its text is never answered) or is empty. No route
    answers a 2xx for it."""
    status, raw, detail = _UPSTREAM_ERRORS[case]

    def handler(method_, url, headers, json, params):
        return httpx.Response(status, content=raw)

    _install_handler(monkeypatch, handler)
    path = template.format(rid=uuid.uuid4())
    kwargs = {"json": _create_body()} if method == "POST" else {}
    async with _client() as c:
        resp = await c.request(method, path, headers=_auth(_token()), **kwargs)

    assert resp.status_code == status, resp.text
    assert resp.json() == {"detail": detail}


# The window-conflict 409 as reservations answers it since issue #1939: the sentence
# in `detail`, and a `conflicts` list beside it.
_WINDOW_CONFLICT_SENTENCE = (
    "Time conflict: devices ['5d1c7d62-0a43-4b52-9d52-0f6f1f0c9f3a'] already reserved "
    "in the requested window"
)
_WINDOW_CONFLICT_BODY = {
    "detail": _WINDOW_CONFLICT_SENTENCE,
    "conflicts": [
        {
            "device_id": "5d1c7d62-0a43-4b52-9d52-0f6f1f0c9f3a",
            "free_at": "2030-01-07T12:00:00Z",
            "busy": [{"start_time": "2030-01-07T10:00:00Z", "end_time": "2030-01-07T12:00:00Z"}],
        }
    ],
}


async def test_a_window_conflict_create_is_relayed_as_its_sentence_alone(monkeypatch):
    """Issue #1939: the `conflicts` key reservations adds beside the 409's `detail`
    does not reach a v1 client, whose 409 stays `{"detail": "<the sentence>"}`."""

    def handler(method, url, headers, json, params):
        return httpx.Response(409, json=_WINDOW_CONFLICT_BODY)

    _install_handler(monkeypatch, handler)
    async with _client() as c:
        resp = await c.post("/reservations", json=_create_body(), headers=_auth(_token()))

    assert resp.status_code == 409, resp.text
    assert resp.json() == {"detail": _WINDOW_CONFLICT_SENTENCE}


# --- topology_id in both directions (INTEG-FACADE-3, -5) ----------------------


@pytest.mark.parametrize("given", ["a topology", "none"])
async def test_a_create_forwards_the_topology_id_as_given_or_null(monkeypatch, given):
    """The create forwards `topology_id` as the canonical id the caller gave, and
    null (the key present) when the caller gave none."""
    topology_id = uuid.uuid4() if given == "a topology" else None

    def handler(method, url, headers, json, params):
        return httpx.Response(201, json=_sample_internal())

    _install_handler(monkeypatch, handler)
    body = _create_body(topology_id=str(topology_id).upper() if topology_id else None)
    async with _client() as c:
        resp = await c.post("/reservations", json=body, headers=_auth(_token()))

    assert resp.status_code == 201, resp.text
    assert "topology_id" in CAPTURED["json"]
    assert CAPTURED["json"]["topology_id"] == (str(topology_id) if topology_id else None)


# --- topology_revision (INTEG-FACADE-3, issue #2427) --------------------------


@pytest.mark.parametrize("given", [{}, {"topology_revision": None}, {"topology_revision": 0}])
async def test_a_create_forwards_the_topology_revision_as_given_or_null(monkeypatch, given):
    """0 is the revision of a topology nobody has saved, not a field left out."""

    def handler(method, url, headers, json, params):
        return httpx.Response(201, json=_sample_internal())

    _install_handler(monkeypatch, handler)
    body = _create_body(topology_id=str(uuid.uuid4()), **given)
    async with _client() as c:
        resp = await c.post("/reservations", json=body, headers=_auth(_token()))

    assert resp.status_code == 201, resp.text
    assert "topology_revision" in CAPTURED["json"]
    assert CAPTURED["json"]["topology_revision"] == given.get("topology_revision")


@pytest.mark.parametrize("error,revision", [("topology_changed", 6), ("topology_gone", None)])
async def test_a_topology_not_as_seen_is_relayed_whole(monkeypatch, error, revision):
    detail = {"error": error, "message": "words", "current_revision": revision}

    def handler(method, url, headers, json, params):
        return httpx.Response(409, json={"detail": detail})

    _install_handler(monkeypatch, handler)
    body = _create_body(topology_id=str(uuid.uuid4()), topology_revision=5)
    async with _client() as c:
        resp = await c.post("/reservations", json=body, headers=_auth(_token()))

    assert (resp.status_code, resp.json()) == (409, {"detail": detail})


@pytest.mark.parametrize("revision", [-1, 2_147_483_648, "five"])
async def test_a_topology_revision_no_topology_can_have_is_not_forwarded(monkeypatch, revision):
    def handler(method, url, headers, json, params):
        raise AssertionError("nothing may be forwarded")

    _install_handler(monkeypatch, handler)
    body = _create_body(topology_id=str(uuid.uuid4()), topology_revision=revision)
    async with _client() as c:
        resp = await c.post("/reservations", json=body, headers=_auth(_token()))

    assert resp.status_code == 422
    assert [item["loc"] for item in resp.json()["detail"]] == [["body", "topology_revision"]]


# The routes whose answer is a v1 reservation view, or a list of them.
_VIEW_ROUTES = [
    ("POST", "/reservations"),
    ("GET", "/reservations"),
    ("GET", "/reservations/{rid}"),
    ("PUT", "/reservations/{rid}/release"),
]


@pytest.mark.parametrize("method,template", _VIEW_ROUTES, ids=[f"{m} {t}" for m, t in _VIEW_ROUTES])
async def test_every_reservation_answer_carries_the_upstream_topology_id(
    monkeypatch, method, template
):
    """Every v1 view of a reservation (create, list, get, release) carries the
    upstream's `topology_id`; one with none carries null."""
    linked = _sample_internal()
    linked["topology_id"] = str(uuid.uuid4())
    unlinked = _sample_internal()

    def handler(method_, url, headers, json, params):
        if method_ == "GET" and url.endswith("/"):
            return httpx.Response(
                200, json={"items": [linked, unlinked], "total": 2, "skip": 0, "limit": 50}
            )
        return httpx.Response(201 if method_ == "POST" else 200, json=linked)

    _install_handler(monkeypatch, handler)
    path = template.format(rid=linked["id"])
    kwargs = {"json": _create_body()} if method == "POST" else {}
    async with _client() as c:
        resp = await c.request(method, path, headers=_auth(_token()), **kwargs)

    assert resp.is_success, resp.text
    data = resp.json()
    if "items" in data:
        assert [item["topology_id"] for item in data["items"]] == [linked["topology_id"], None]
    else:
        assert data["topology_id"] == linked["topology_id"]


# --- the list's skip and limit (INTEG-FACADE-6, -7) ----------------------------


@pytest.mark.parametrize(
    "query,forwarded",
    [
        ({}, {"skip": "0", "limit": "50"}),
        ({"skip": 0, "limit": 1}, {"skip": "0", "limit": "1"}),
        ({"skip": 1, "limit": 500}, {"skip": "1", "limit": "500"}),
        ({"limit": 499}, {"skip": "0", "limit": "499"}),
    ],
    ids=["defaults", "lowest", "highest-limit", "skip-default-only"],
)
async def test_the_list_forwards_skip_and_limit_inside_their_bounds(monkeypatch, query, forwarded):
    """`skip` is at least 0 (default 0) and `limit` 1 to 500 (default 50); a value
    on either edge is accepted and forwarded as given, an omitted one as its
    default."""

    def handler(method, url, headers, json, params):
        return httpx.Response(200, json={"items": [], "total": 0, "skip": 0, "limit": 50})

    _install_handler(monkeypatch, handler)
    async with _client() as c:
        resp = await c.get("/reservations", params=query, headers=_auth(_token()))

    assert resp.status_code == 200, resp.text
    assert CAPTURED["params"] == forwarded


@pytest.mark.parametrize(
    "query,item",
    [
        (
            {"skip": -1},
            {
                "type": "greater_than_equal",
                "loc": ["query", "skip"],
                "msg": "Input should be greater than or equal to 0",
            },
        ),
        (
            {"limit": 0},
            {
                "type": "greater_than_equal",
                "loc": ["query", "limit"],
                "msg": "Input should be greater than or equal to 1",
            },
        ),
        (
            {"limit": 501},
            {
                "type": "less_than_equal",
                "loc": ["query", "limit"],
                "msg": "Input should be less than or equal to 500",
            },
        ),
    ],
    ids=["skip-below-0", "limit-below-1", "limit-above-500"],
)
async def test_the_list_refuses_skip_and_limit_outside_their_bounds(monkeypatch, query, item):
    """One past either edge is the validation envelope naming the parameter, and
    nothing is forwarded."""

    def handler(method, url, headers, json, params):
        raise AssertionError("nothing may be forwarded")

    _install_handler(monkeypatch, handler)
    CAPTURED.clear()
    async with _client() as c:
        resp = await c.get("/reservations", params=query, headers=_auth(_token()))

    assert (resp.status_code, resp.json()) == (422, {"detail": [item]})
    assert CAPTURED == {}


async def test_the_list_falls_back_to_zero_and_the_callers_paging_when_upstream_omits_them(
    monkeypatch,
):
    """INTEG-FACADE-7: an upstream answer without `total`, `skip`, or `limit`
    answers `total` 0 and the caller's own `skip` and `limit`."""

    def handler(method, url, headers, json, params):
        return httpx.Response(200, json={"items": [_sample_internal()]})

    _install_handler(monkeypatch, handler)
    async with _client() as c:
        resp = await c.get("/reservations", params={"skip": 3, "limit": 7}, headers=_auth(_token()))

    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert (data["total"], data["skip"], data["limit"], len(data["items"])) == (0, 3, 7, 1)


# --- the create body's own bounds (INTEG-FACADE-4) -----------------------------


def _device_ids(count: int) -> list[str]:
    return [str(uuid.uuid4()) for _ in range(count)]


@pytest.mark.parametrize(
    "extra",
    [
        {"device_ids": _device_ids(1)},
        {"device_ids": _device_ids(200)},
        {"purpose": "p" * 2000},
    ],
    ids=["one-device", "200-devices", "2000-character-purpose"],
)
async def test_a_create_on_the_edge_of_its_bounds_is_forwarded(monkeypatch, extra):
    def handler(method, url, headers, json, params):
        return httpx.Response(201, json=_sample_internal())

    _install_handler(monkeypatch, handler)
    body = _create_body(**extra)
    async with _client() as c:
        resp = await c.post("/reservations", json=body, headers=_auth(_token()))

    assert resp.status_code == 201, resp.text
    assert CAPTURED["json"]["device_ids"] == body["device_ids"]
    assert CAPTURED["json"]["purpose"] == body.get("purpose")


@pytest.mark.parametrize(
    "extra,item",
    [
        (
            {"device_ids": []},
            {
                "type": "too_short",
                "loc": ["body", "device_ids"],
                "msg": "List should have at least 1 item after validation, not 0",
            },
        ),
        (
            {"device_ids": _device_ids(201)},
            {
                "type": "too_long",
                "loc": ["body", "device_ids"],
                "msg": "List should have at most 200 items after validation, not 201",
            },
        ),
        (
            {"purpose": "p" * 2001},
            {
                "type": "too_long",
                "loc": ["body", "purpose"],
                "msg": "Value should have at most 2000 items after validation, not 2001",
            },
        ),
    ],
    ids=["no-device", "201-devices", "2001-character-purpose"],
)
async def test_a_create_one_past_its_bounds_is_refused_before_any_forward(monkeypatch, extra, item):
    def handler(method, url, headers, json, params):
        raise AssertionError("nothing may be forwarded")

    _install_handler(monkeypatch, handler)
    CAPTURED.clear()
    async with _client() as c:
        resp = await c.post("/reservations", json=_create_body(**extra), headers=_auth(_token()))

    assert (resp.status_code, resp.json()) == (422, {"detail": [item]})
    assert CAPTURED == {}


# --- a 2xx body the facade cannot use (INTEG-FACADE-16, issues #1990 and #2023) ---

# Every route that reads reservations' 2xx body, with the status reservations answers.
_READING_ROUTES = [
    ("POST", "/reservations", 201),
    ("GET", "/reservations", 200),
    ("GET", "/reservations/{rid}", 200),
    ("PUT", "/reservations/{rid}/release", 200),
    ("GET", "/reservations/{rid}/wiring-status", 200),
]
_READING_IDS = [f"{m} {t}" for m, t, _ in _READING_ROUTES]

# Upstream text a test can look for in the answer and in the log.
_MARKER = "upstream-body-marker-2023"
_DEPTH = 100_000

# (raw 2xx body, the reason the facade logs it by).
_UNUSABLE_BODIES = {
    "empty": (b"", "not_json"),
    "not-json": (f"<html>{_MARKER} proxy page</html>".encode(), "not_json"),
    "not-utf8": (b'{"id": "' + _MARKER.encode() + b'\xff"}', "not_json"),
    "huge-integer": (b"9" * 5_000, "not_json"),
    "nan": (b'{"a": NaN}', "not_json"),
    "lone-surrogate": (b'{"a": "\\ud800"}', "not_json"),
    "deep-array": (b"[" * _DEPTH + b"]" * _DEPTH, "too_deep"),
    "list": (json.dumps([_MARKER]).encode(), "wrong_type"),
    "string": (json.dumps(_MARKER).encode(), "wrong_type"),
    "integer": (b"5", "wrong_type"),
    "boolean": (b"true", "wrong_type"),
    "null": (b"null", "wrong_type"),
}


async def _call(method: str, template: str):
    path = template.format(rid=uuid.uuid4())
    kwargs = {"json": _create_body()} if method == "POST" else {}
    async with _client() as c:
        return await c.request(method, path, headers=_auth(_token()), **kwargs)


def _unusable_reasons(caplog) -> list[str]:
    """The reasons of the facade's unusable-body log lines, each a WARNING."""
    records = [
        r for r in caplog.records if getattr(r, "action", None) == "v1_reservations_body_unusable"
    ]
    assert [r.levelno for r in records] == [logging.WARNING] * len(records)
    return [r.reason for r in records]


def _assert_the_503(resp, caplog) -> None:
    assert (resp.status_code, resp.json()) == (503, {"detail": "Reservations service unavailable"})
    assert _MARKER not in resp.text
    assert _MARKER not in caplog.text
    for fragment in ("Expecting value", "validation error", "KeyError", "Traceback"):
        assert fragment not in caplog.text, fragment


@pytest.mark.parametrize("method,template,ok", _READING_ROUTES, ids=_READING_IDS)
@pytest.mark.parametrize("case", list(_UNUSABLE_BODIES))
async def test_every_route_answers_a_2xx_body_it_cannot_read_with_the_503(
    monkeypatch, caplog, method, template, ok, case
):
    """INTEG-FACADE-16: a 2xx whose body is not JSON, cannot be rendered again, is too
    deep, or is not an object answers 503 `Reservations service unavailable`, the
    same as an unreachable reservations, and is logged by its reason alone; before
    issue #2023 each was a 500."""
    raw, reason = _UNUSABLE_BODIES[case]
    caplog.set_level("DEBUG")

    def handler(method_, url, headers, json, params):
        return httpx.Response(ok, content=raw, headers={"content-type": "application/json"})

    _install_handler(monkeypatch, handler)
    resp = await _call(method, template)

    _assert_the_503(resp, caplog)
    assert _unusable_reasons(caplog) == [reason]
    assert CAPTURED["method"] == method


def _broken_views() -> dict[str, dict]:
    """Reservation payloads `_to_v1` cannot use, each one field away from usable."""
    cases: dict[str, dict] = {}
    for key in ("id", "status", "device_ids", "start_time", "end_time", "created_at"):
        cases[f"no-{key}"] = {"drop": key}
        cases[f"{key}-null"] = {key: None}
        cases[f"{key}-number"] = {key: 5}
    for key in ("id", "status", "start_time", "end_time", "created_at"):
        cases[f"{key}-list"] = {key: [_MARKER]}
    for key in ("topology_id", "purpose_category"):
        cases[f"{key}-number"] = {key: 5}
        cases[f"{key}-list"] = {key: [_MARKER]}
    cases["device_ids-string"] = {"device_ids": _MARKER}
    cases["device_ids-holding-a-number"] = {"device_ids": [str(uuid.uuid4()), 5]}
    cases["device_ids-holding-a-non-uuid"] = {"device_ids": [_MARKER]}
    cases["id-not-a-uuid"] = {"id": _MARKER}
    cases["topology_id-not-a-uuid"] = {"topology_id": _MARKER}
    cases["start_time-not-a-time"] = {"start_time": _MARKER}
    cases["created_at-not-a-time"] = {"created_at": _MARKER}
    # Strings the v1 model would read as a Unix time or a naive datetime: never a
    # time as reservations renders one (an ISO 8601 time with an offset).
    cases["start_time-digits"] = {"start_time": "1700000000"}
    cases["end_time-digits-with-fraction"] = {"end_time": "1700000000.5"}
    cases["created_at-no-offset"] = {"created_at": "2026-01-01T00:00:00"}
    cases["start_time-date-only"] = {"start_time": "2026-01-01"}
    return cases


_BROKEN_VIEWS = _broken_views()


def _broken(case: str) -> dict:
    view = _sample_internal()
    change = dict(_BROKEN_VIEWS[case])
    dropped = change.pop("drop", None)
    if dropped:
        del view[dropped]
    view.update(change)
    return view


def test_to_v1_refuses_every_field_it_cannot_use_with_wrong_field():
    """Unit: `_to_v1` raises the helper's `wrong_field` for each broken payload, and
    the raised exception carries no upstream text, neither in its message nor as its
    cause or context (the refused value would be quoted there)."""
    from herd_common.upstream_body import UpstreamBodyUnusable

    for case in _BROKEN_VIEWS:
        with pytest.raises(UpstreamBodyUnusable) as info:
            facade._to_v1(_broken(case))
        assert info.value.reason == "wrong_field", case
        assert info.value.__cause__ is None and info.value.__context__ is None, case
        assert _MARKER not in str(info.value), case
    for not_an_object in ([], "x", 5, None):
        with pytest.raises(UpstreamBodyUnusable):
            facade._to_v1(not_an_object)


@pytest.mark.parametrize(
    "absent",
    [(), ("topology_id",), ("purpose_category",), ("both",)],
    ids=["none", "topology_id", "purpose_category", "both"],
)
def test_to_v1_keeps_a_view_whose_optional_fields_are_null_or_absent(absent):
    """Unit, the other side of the boundary: `topology_id` and `purpose_category`
    may be null or absent; every required field present in its type is a view."""
    view = _sample_internal()
    view["topology_id"] = str(uuid.uuid4())
    for key in ("topology_id", "purpose_category") if absent == ("both",) else absent:
        del view[key]
    result = facade._to_v1(view)
    assert str(result.id) == view["id"]
    assert result.topology_id == (uuid.UUID(view["topology_id"]) if "topology_id" in view else None)
    assert result.purpose_category is None


@pytest.mark.parametrize(
    "method,template,ok", [r for r in _READING_ROUTES if "wiring" not in r[1]], ids=_READING_IDS[:4]
)
@pytest.mark.parametrize("case", list(_BROKEN_VIEWS))
async def test_a_reservation_the_facade_cannot_use_answers_the_503(
    monkeypatch, caplog, method, template, ok, case
):
    """INTEG-FACADE-16 through every route that answers a v1 view: a reservation
    missing a field `_to_v1` reads, holding one in another type, or holding a value
    the v1 model refuses is the 503, logged as `wrong_field`; before issue #2023 a
    KeyError or a pydantic error answered 500. On the create the reservation was
    already booked when the 503 is answered."""
    caplog.set_level("DEBUG")
    view = _broken(case)

    def handler(method_, url, headers, json, params):
        if method_ == "GET" and url.endswith("/"):
            body = {"items": [_sample_internal(), view], "total": 2, "skip": 0, "limit": 50}
            return httpx.Response(ok, json=body)
        return httpx.Response(ok, json=view)

    _install_handler(monkeypatch, handler)
    resp = await _call(method, template)

    _assert_the_503(resp, caplog)
    assert _unusable_reasons(caplog) == ["wrong_field"]
    assert CAPTURED["method"] == method


# Values of a list answer's `total`, `skip`, or `limit` that are not a JSON integer at
# or above 0 (`is_page_total`): pydantic coerced the first three, or kept the
# negative, before issue #1990.
_NOT_A_COUNT = {
    "true": True,
    "false": False,
    "string": "5",
    "float": 5.0,
    "fraction": 5.9,
    "negative": -1,
    "null": None,
    "list": [5],
}


@pytest.mark.parametrize("key", ["total", "skip", "limit"])
@pytest.mark.parametrize("case", list(_NOT_A_COUNT))
async def test_a_list_count_that_is_not_a_json_integer_at_or_above_zero_answers_the_503(
    monkeypatch, caplog, key, case
):
    """INTEG-FACADE-7 and -16: a present `total`, `skip`, or `limit` is used only when
    `is_page_total` holds for it; any other value is the 503, never a count the
    facade made up."""
    caplog.set_level("DEBUG")
    body = {"items": [_sample_internal()], "total": 1, "skip": 0, "limit": 50}
    body[key] = _NOT_A_COUNT[case]

    def handler(method, url, headers, json, params):
        return httpx.Response(200, json=body)

    _install_handler(monkeypatch, handler)
    resp = await _call("GET", "/reservations")

    _assert_the_503(resp, caplog)
    assert _unusable_reasons(caplog) == ["wrong_field"]


@pytest.mark.parametrize("value", [0, 3, 10**12])
async def test_a_list_count_at_or_above_zero_is_answered_as_sent(monkeypatch, caplog, value):
    """The other side of the boundary: 0 and any larger JSON integer is kept as
    `total`, `skip`, and `limit` alike."""
    caplog.set_level("DEBUG")

    def handler(method, url, headers, json, params):
        return httpx.Response(
            200, json={"items": [], "total": value, "skip": value, "limit": value}
        )

    _install_handler(monkeypatch, handler)
    resp = await _call("GET", "/reservations")

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"items": [], "total": value, "skip": value, "limit": value}
    assert _unusable_reasons(caplog) == []


@pytest.mark.parametrize(
    "items", ["absent", None, "x", 5, {"id": "x"}], ids=["absent", "null", "string", "int", "obj"]
)
async def test_a_list_answer_without_an_items_array_answers_the_503(monkeypatch, caplog, items):
    """INTEG-FACADE-16: the list's `items` must be an array; before issue #2023 an
    absent one answered an empty list and any other type a 500."""
    caplog.set_level("DEBUG")
    body: dict = {"total": 0, "skip": 0, "limit": 50}
    if items != "absent":
        body["items"] = items

    def handler(method, url, headers, json, params):
        return httpx.Response(200, json=body)

    _install_handler(monkeypatch, handler)
    resp = await _call("GET", "/reservations")

    _assert_the_503(resp, caplog)
    assert _unusable_reasons(caplog) == ["wrong_field"]


def test_v1_list_refuses_each_count_and_keeps_the_fallbacks():
    """Unit: `_v1_list` refuses every value `is_page_total` refuses, for each key,
    and falls back to 0 and the caller's `skip` and `limit` only for an absent key."""
    from herd_common.upstream_body import UpstreamBodyUnusable

    for key in ("total", "skip", "limit"):
        for value in _NOT_A_COUNT.values():
            data = {"items": [], "total": 0, "skip": 0, "limit": 1, key: value}
            with pytest.raises(UpstreamBodyUnusable) as info:
                facade._v1_list(data, 4, 9)
            assert info.value.reason == "wrong_field"
    kept = facade._v1_list({"items": [_sample_internal()]}, 4, 9)
    assert (kept.total, kept.skip, kept.limit, len(kept.items)) == (0, 4, 9, 1)


# The times as reservations renders them: its three time columns are timezone aware,
# and pydantic writes UTC as `Z`, keeps microseconds, and keeps another offset as it
# is. These literals are what `ReservationResponse` rendered for such values.
_HONEST_TIMES = [
    "2026-01-01T00:00:00Z",
    "2026-01-01T00:00:00.000005Z",
    "2026-01-01T02:30:00.123456+05:30",
    "2026-01-01T00:00:00+00:00",
    "2025-12-31T16:00:00-08:00",
]


class _RenderedTimes(BaseModel):
    """A stand-in with reservations' time field type, rendered by the same pydantic
    serializer its routes use."""

    start_time: datetime
    end_time: datetime
    created_at: datetime


def _rendered_times() -> list[dict]:
    ist = timezone(timedelta(hours=5, minutes=30))
    pst = timezone(timedelta(hours=-8))
    instants = [
        datetime(2026, 1, 1, tzinfo=timezone.utc),
        datetime(2026, 1, 1, 0, 0, 0, 5, tzinfo=timezone.utc),
        datetime(2026, 1, 1, 2, 30, 0, 123456, tzinfo=ist),
        datetime(2025, 12, 31, 16, tzinfo=pst),
    ]
    return [
        json.loads(_RenderedTimes(start_time=t, end_time=t, created_at=t).model_dump_json())
        for t in instants
    ]


def test_to_v1_keeps_every_time_form_reservations_renders():
    """Unit, the honest side of the offset check: each literal form, and each form
    pydantic renders for a timezone-aware time (UTC as `Z`, microseconds, a positive
    and a negative offset), is a usable time and keeps its instant."""
    rendered = _rendered_times()
    assert {r["start_time"] for r in rendered} >= {
        "2026-01-01T00:00:00Z",
        "2026-01-01T02:30:00.123456+05:30",
    }
    forms = _HONEST_TIMES + [r["start_time"] for r in rendered]
    for form in forms:
        view = _sample_internal()
        view.update(start_time=form, end_time=form, created_at=form)
        result = facade._to_v1(view)
        assert result.start_time == datetime.fromisoformat(form), form
        assert result.start_time.tzinfo is not None, form


@pytest.mark.parametrize("form", _HONEST_TIMES)
async def test_a_reservation_with_an_honest_time_form_is_answered(monkeypatch, form):
    """The same through the get route: an honest time form answers 200."""
    view = _sample_internal()
    view.update(start_time=form, end_time=form, created_at=form)

    def handler(method, url, headers, json, params):
        return httpx.Response(200, json=view)

    _install_handler(monkeypatch, handler)
    resp = await _call("GET", "/reservations/{rid}")

    assert resp.status_code == 200, resp.text
    assert datetime.fromisoformat(resp.json()["start_time"]) == datetime.fromisoformat(form)


def _nested(depth: int) -> dict:
    """A JSON object nested `depth` levels deep, itself being level 1."""
    body: dict = {"leaf": 1}
    for _ in range(depth - 1):
        body = {"a": body}
    return body


@pytest.mark.parametrize("depth", [JSON_OBJECT_MAX_DEPTH + 1, 1000])
async def test_a_wiring_status_nested_past_the_bound_answers_the_503(monkeypatch, caplog, depth):
    """INTEG-FACADE-16: the wiring status is answered whole, and FastAPI's encoder
    recurses, so a body nested deeper than `JSON_OBJECT_MAX_DEPTH` levels (64, the
    first one refused, and 1000, which parses but answered 500 before) is the 503,
    logged as `too_deep`."""
    caplog.set_level("DEBUG")
    raw = json.dumps(_nested(depth)).encode()

    def handler(method, url, headers, json, params):
        return httpx.Response(200, content=raw, headers={"content-type": "application/json"})

    _install_handler(monkeypatch, handler)
    resp = await _call("GET", "/reservations/{rid}/wiring-status")

    _assert_the_503(resp, caplog)
    assert _unusable_reasons(caplog) == ["too_deep"]


async def test_a_wiring_status_at_the_bound_is_relayed_verbatim(monkeypatch, caplog):
    """The other side of the bound: a body nested exactly `JSON_OBJECT_MAX_DEPTH`
    levels is relayed as sent."""
    caplog.set_level("DEBUG")
    body = _nested(JSON_OBJECT_MAX_DEPTH)

    def handler(method, url, headers, json, params):
        return httpx.Response(200, json=body)

    _install_handler(monkeypatch, handler)
    resp = await _call("GET", "/reservations/{rid}/wiring-status")

    assert resp.status_code == 200, resp.text
    assert resp.json() == body
    assert _unusable_reasons(caplog) == []


# --- an upstream error body the facade cannot render again (INTEG-FACADE-13, issue #2033) ---

# (raw error body, the reason the facade logs it by). A body holding text carries _MARKER.
_UNRELAYABLE_ERRORS = {
    "past-the-decoder": (b'{"detail": ' + b"[" * _DEPTH + b"]" * _DEPTH + b"}", "too_deep"),
    "a-thousand-levels": (json.dumps({"detail": _nested(1000)}).encode(), "too_deep"),
    "one-past-the-bound": (
        json.dumps({"detail": _nested(JSON_OBJECT_MAX_DEPTH), "x": _MARKER}).encode(),
        "too_deep",
    ),
    "lone-surrogate": (f'{{"detail": "{_MARKER} \\ud800"}}'.encode(), "not_json"),
    "lone-surrogate-key": (f'{{"detail": {{"\\udc00": "{_MARKER}"}}}}'.encode(), "not_json"),
    "nan": (f'{{"detail": {{"a": NaN, "b": "{_MARKER}"}}}}'.encode(), "not_json"),
    "infinity": (f'{{"detail": [-Infinity, 1e999, "{_MARKER}"]}}'.encode(), "not_json"),
    "not-json": (f"<html>{_MARKER} proxy page</html>".encode(), "not_json"),
    "not-utf8": (b'{"detail": "' + _MARKER.encode() + b'\xff"}', "not_json"),
}


@pytest.mark.parametrize(
    "method,template", _FORWARDING_ROUTES, ids=[f"{m} {t}" for m, t in _FORWARDING_ROUTES]
)
@pytest.mark.parametrize("case", list(_UNRELAYABLE_ERRORS))
async def test_every_route_answers_an_error_body_it_cannot_relay_with_the_fixed_detail(
    monkeypatch, caplog, method, template, case
):
    """INTEG-FACADE-13: a non-2xx whose body does not parse, or parses to a value no
    response can render again, keeps its status with `Upstream error`. A too-deep body, a
    lone surrogate, and `NaN` each answered 500 before issue #2033. Nothing upstream sent
    is in the answer or the log, which names the fixed reason."""
    raw, reason = _UNRELAYABLE_ERRORS[case]
    caplog.set_level("DEBUG")

    def handler(method_, url, headers, json, params):
        return httpx.Response(409, content=raw, headers={"content-type": "application/json"})

    _install_handler(monkeypatch, handler)
    resp = await _call(method, template)

    assert (resp.status_code, resp.json()) == (409, {"detail": "Upstream error"})
    assert _MARKER not in caplog.text
    [record] = [
        r
        for r in caplog.records
        if getattr(r, "action", None) == "v1_reservations_error_body_unusable"
    ]
    assert (record.levelno, record.reason) == (logging.WARNING, reason)


async def test_an_error_body_at_the_bound_is_relayed_unchanged(monkeypatch):
    """The other side of the bound: an error body nested exactly `JSON_OBJECT_MAX_DEPTH`
    levels (its `detail` one fewer) is relayed as sent."""
    detail = _nested(JSON_OBJECT_MAX_DEPTH - 1)

    def handler(method, url, headers, json, params):
        return httpx.Response(409, json={"detail": detail})

    _install_handler(monkeypatch, handler)
    resp = await _call("GET", "/reservations/{rid}")
    assert (resp.status_code, resp.json()) == (409, {"detail": detail})
