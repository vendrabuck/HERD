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
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import jwt
import pytest
from app.main import app
from app.routers import reservations as facade
from herd_common.internal_client import internal_client_lifespan
from herd_common.validation_errors import STRING_UNICODE_MSG
from httpx import ASGITransport, AsyncClient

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
