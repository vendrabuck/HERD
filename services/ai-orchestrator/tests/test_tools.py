"""Tests for the ROADMAP #16 iter 2 ToolDispatcher."""

import json
import uuid

import httpx
import pytest
from app.services.tools import NOT_APPLIED_NOTE, TOOL_DEFINITIONS, ToolDispatcher

RESERVATION_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
DEVICE_A = uuid.UUID("33333333-3333-3333-3333-333333333333")
DEVICE_B = uuid.UUID("44444444-4444-4444-4444-444444444444")
TEMPLATE_FW = "70000000-0000-4000-8000-000000000001"
TEMPLATE_PORT = "70000000-0000-4000-8000-000000000002"
VERSION_ID = "cccccccc-cccc-cccc-cccc-cccccccccccc"

TOKEN = "test-token"


@pytest.fixture(autouse=True)
def _reservation_holds_the_test_devices(monkeypatch):
    """dispatch() refuses a device id outside the reservation (issue #1054) after
    reading the reservation's device list. This module tests the handlers, so the
    list is stubbed to hold its devices; tests/test_tools_device_scope.py covers
    the scope check and the real read."""

    async def _devices(self):
        return frozenset({DEVICE_A, DEVICE_B})

    monkeypatch.setattr(ToolDispatcher, "_fetch_reservation_devices", _devices)


def _make_handler(routes):
    """Construct an httpx.MockTransport handler from a list of (predicate, response) pairs."""

    def handler(request: httpx.Request) -> httpx.Response:
        for predicate, response in routes:
            if predicate(request):
                if callable(response):
                    return response(request)
                return response
        return httpx.Response(404, json={"detail": f"unmocked: {request.method} {request.url}"})

    return handler


def _dispatcher_with(routes, *, char_cap: int = 8000) -> ToolDispatcher:
    transport = httpx.MockTransport(_make_handler(routes))
    client = httpx.AsyncClient(transport=transport)
    return ToolDispatcher(
        token=TOKEN,
        reservation_id=RESERVATION_ID,
        http_client=client,
        char_cap=char_cap,
    )


def _device_payload(device_id, name, template_id=TEMPLATE_FW, with_secret=True):
    field_data = {"management_ip": "10.0.0.1", "vlan": 100}
    if with_secret:
        field_data["admin_password"] = "DO-NOT-LEAK"
    return {
        "id": str(device_id),
        "name": name,
        "template_id": template_id,
        "template_name": "firewall",
        "topology_type": "PHYSICAL",
        "status": "RESERVED",
        "field_data": field_data,
        "exclusive": True,
        "connection_type": "Management",
    }


def _template_payload(template_id, password_keys=("admin_password",)):
    return {
        "id": template_id,
        "name": "firewall",
        "template_type": "device",
        "sections": [
            {
                "name": "Access",
                "fields": [
                    {"key": "management_ip", "label": "Mgmt IP", "type": "string"},
                    {"key": "vlan", "label": "VLAN", "type": "number"},
                    *({"key": k, "label": k, "type": "password"} for k in password_keys),
                ],
            },
        ],
    }


def _port_payload(port_id, name, template_id=TEMPLATE_PORT):
    return {
        "id": port_id,
        "name": name,
        "device_id": str(DEVICE_A),
        "template_id": template_id,
        "template_name": "ethernet-port",
        "exclusive": True,
        "field_data": {"speed_mbps": 1000, "snmp_community": "secret-string"},
    }


# --- Static checks ---


def test_tool_definitions_have_required_fields():
    names = {t["name"] for t in TOOL_DEFINITIONS}
    assert names == {
        "get_device",
        "get_device_ports",
        "get_device_current_config",
        "list_device_config_history",
        "get_device_config_schema",
        "find_path",
        "list_executions_for_reservation",
    }
    for t in TOOL_DEFINITIONS:
        assert "description" in t and t["description"]
        assert t["input_schema"]["type"] == "object"
        assert t["input_schema"].get("additionalProperties") is False


def test_list_executions_schema_has_no_reservation_id_property():
    """Critical safety invariant: model cannot supply a reservation_id."""
    [t] = [t for t in TOOL_DEFINITIONS if t["name"] == "list_executions_for_reservation"]
    assert "reservation_id" not in t["input_schema"]["properties"]


# --- Dispatcher behaviour ---


@pytest.mark.asyncio
async def test_dispatch_unknown_tool_returns_is_error():
    async with _dispatcher_with([]) as d:
        result = await d.dispatch("not_a_tool", {})
    assert result["is_error"] is True
    body = json.loads(result["content"])
    assert "unknown tool" in body["message"]
    assert d.call_log[0].name == "not_a_tool"
    assert d.call_log[0].error and "unknown tool" in d.call_log[0].error


@pytest.mark.asyncio
async def test_dispatch_records_duration_and_args_summary():
    routes = [
        (
            lambda r: r.url.path.endswith(f"/devices/{DEVICE_A}"),
            httpx.Response(200, json=_device_payload(DEVICE_A, "fw-a")),
        ),
        (
            lambda r: r.url.path.endswith(f"/templates/{TEMPLATE_FW}"),
            httpx.Response(200, json=_template_payload(TEMPLATE_FW)),
        ),
    ]
    async with _dispatcher_with(routes) as d:
        await d.dispatch("get_device", {"device_id": str(DEVICE_A)})
    record = d.call_log[0]
    assert record.name == "get_device"
    assert "device_id=" in record.arguments_summary
    assert record.duration_ms >= 0
    assert record.error is None


# --- get_device + password stripping ---


@pytest.mark.asyncio
async def test_get_device_strips_password_field_data():
    routes = [
        (
            lambda r: r.url.path.endswith(f"/devices/{DEVICE_A}"),
            httpx.Response(200, json=_device_payload(DEVICE_A, "fw-a")),
        ),
        (
            lambda r: r.url.path.endswith(f"/templates/{TEMPLATE_FW}"),
            httpx.Response(200, json=_template_payload(TEMPLATE_FW)),
        ),
    ]
    async with _dispatcher_with(routes) as d:
        result = await d.dispatch("get_device", {"device_id": str(DEVICE_A)})
    body = json.loads(result["content"])
    assert body["name"] == "fw-a"
    assert body["field_data"]["management_ip"] == "10.0.0.1"
    assert body["field_data"]["vlan"] == 100
    assert "admin_password" not in body["field_data"]
    assert "DO-NOT-LEAK" not in result["content"]


@pytest.mark.asyncio
async def test_get_device_closed_by_default_when_template_unfetchable():
    """If the template fetch fails, drop field_data wholesale rather than leak."""
    routes = [
        (
            lambda r: r.url.path.endswith(f"/devices/{DEVICE_A}"),
            httpx.Response(200, json=_device_payload(DEVICE_A, "fw-a")),
        ),
        (
            lambda r: r.url.path.endswith(f"/templates/{TEMPLATE_FW}"),
            httpx.Response(500, json={"detail": "boom"}),
        ),
    ]
    async with _dispatcher_with(routes) as d:
        result = await d.dispatch("get_device", {"device_id": str(DEVICE_A)})
    body = json.loads(result["content"])
    assert body["field_data"] == {}
    assert body.get("_field_data_stripped")
    assert "DO-NOT-LEAK" not in result["content"]


@pytest.mark.asyncio
async def test_get_device_missing_device_returns_tool_error():
    routes = [
        (
            lambda r: r.url.path.endswith(f"/devices/{DEVICE_A}"),
            httpx.Response(404),
        ),
    ]
    async with _dispatcher_with(routes) as d:
        result = await d.dispatch("get_device", {"device_id": str(DEVICE_A)})
    assert result["is_error"] is True
    assert "not found" in json.loads(result["content"])["message"]


@pytest.mark.asyncio
async def test_get_device_rejects_non_uuid_arg():
    async with _dispatcher_with([]) as d:
        result = await d.dispatch("get_device", {"device_id": "not-a-uuid"})
    assert result["is_error"] is True
    assert "UUID" in json.loads(result["content"])["message"]


# --- get_device_ports + per-port template cache ---


@pytest.mark.asyncio
async def test_get_device_ports_strips_passwords_using_port_template_cache():
    template_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith(f"/devices/{DEVICE_A}/ports"):
            return httpx.Response(
                200,
                json=[
                    _port_payload("p1", "Gig0/0"),
                    _port_payload("p2", "Gig0/1"),
                ],
            )
        if path.endswith(f"/templates/{TEMPLATE_PORT}"):
            template_calls.append(path)
            return httpx.Response(
                200,
                json={
                    "id": str(TEMPLATE_PORT),
                    "sections": [
                        {
                            "fields": [
                                {"key": "speed_mbps", "type": "number"},
                                {"key": "snmp_community", "type": "password"},
                            ]
                        }
                    ],
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(transport=transport)
    async with ToolDispatcher(token=TOKEN, reservation_id=RESERVATION_ID, http_client=client) as d:
        result = await d.dispatch("get_device_ports", {"device_id": str(DEVICE_A)})

    body = json.loads(result["content"])
    assert isinstance(body, list) and len(body) == 2
    for port in body:
        assert "snmp_community" not in port["field_data"]
        assert port["field_data"]["speed_mbps"] == 1000
    # Template fetched once across the two ports.
    assert len(template_calls) == 1


# --- get_device_current_config (two-hop) ---


OLDER_VERSION_ID = "dddddddd-dddd-dddd-dddd-dddddddddddd"


def _version_meta(version_id: str, number: int) -> dict:
    return {
        "id": version_id,
        "device_id": str(DEVICE_A),
        "version_number": number,
        "connection_type": "ssh",
        "description": f"v{number}",
        "created_by": "u1",
        "author_name": "Jordan",
        "created_at": "2026-05-19T10:00:00Z",
    }


def _current_config_routes(listing: dict, details: dict[str, httpx.Response], seen: list):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        path = request.url.path
        if path.endswith(f"/devices/{DEVICE_A}/config-versions"):
            assert request.url.params.get("limit") == "1"
            return httpx.Response(200, json=listing)
        for version_id, response in details.items():
            if path.endswith(f"/devices/{DEVICE_A}/config-versions/{version_id}"):
                return response
        return httpx.Response(404, json={"detail": "unmocked"})

    return handler


async def _current_config(handler) -> dict:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async with ToolDispatcher(token=TOKEN, reservation_id=RESERVATION_ID, http_client=client) as d:
        return await d.dispatch("get_device_current_config", {"device_id": str(DEVICE_A)})


def _listing(pointer, *items, total=None) -> dict:
    return {
        "items": list(items),
        "total": len(items) if total is None else total,
        "skip": 0,
        "limit": 1,
        "current_config_version_id": pointer,
    }


@pytest.mark.asyncio
async def test_get_device_current_config_two_hop_returns_payload():
    seen: list = []
    detail = {**_version_meta(VERSION_ID, 3), "config": {"hostname": "fw-a", "vlans": [10, 20]}}
    result = await _current_config(
        _current_config_routes(
            _listing(VERSION_ID, _version_meta(VERSION_ID, 3)),
            {VERSION_ID: httpx.Response(200, json=detail)},
            seen,
        )
    )
    body = json.loads(result["content"])
    assert body["has_config"] is True
    assert body["config"]["hostname"] == "fw-a"
    assert body["version_number"] == 3


@pytest.mark.asyncio
async def test_get_device_current_config_answers_the_applied_version_not_the_newest():
    # Issue #2070: v3 is the newest saved version, v2 is what the device runs.
    seen: list = []
    older = {**_version_meta(OLDER_VERSION_ID, 2), "config": {"hostname": "applied"}}
    newer = {**_version_meta(VERSION_ID, 3), "config": {"hostname": "draft"}}
    result = await _current_config(
        _current_config_routes(
            _listing(OLDER_VERSION_ID, _version_meta(VERSION_ID, 3), total=3),
            {
                OLDER_VERSION_ID: httpx.Response(200, json=older),
                VERSION_ID: httpx.Response(200, json=newer),
            },
            seen,
        )
    )
    body = json.loads(result["content"])
    assert result["is_error"] is False
    assert (body["has_config"], body["version_number"], body["config"]) == (
        True,
        2,
        {"hostname": "applied"},
    )
    assert not any(path.endswith(VERSION_ID) for path in seen)


@pytest.mark.asyncio
async def test_get_device_current_config_no_versions_returns_has_config_false():
    seen: list = []
    result = await _current_config(_current_config_routes(_listing(None), {}, seen))
    body = json.loads(result["content"])
    assert body == {"has_config": False, "saved_versions": 0, "note": NOT_APPLIED_NOTE}


@pytest.mark.asyncio
async def test_get_device_current_config_never_offers_a_saved_version_as_applied():
    seen: list = []
    detail = {**_version_meta(VERSION_ID, 2), "config": {"hostname": "draft"}}
    result = await _current_config(
        _current_config_routes(
            _listing(None, _version_meta(VERSION_ID, 2), total=2),
            {VERSION_ID: httpx.Response(200, json=detail)},
            seen,
        )
    )
    assert result["is_error"] is False
    assert json.loads(result["content"]) == {
        "has_config": False,
        "saved_versions": 2,
        "note": NOT_APPLIED_NOTE,
    }
    assert NOT_APPLIED_NOTE == (
        "No configuration version has been applied to this device for real, so HERD does "
        "not know what configuration it runs. Any saved versions (saved_versions counts "
        "them) are drafts, not the device's configuration."
    )
    # Only the listing was read: no version detail.
    assert len(seen) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "listing",
    [
        # An inventory that does not answer the pointer (one older than issue #2070).
        {"items": [_version_meta(VERSION_ID, 3)], "total": 1, "skip": 0, "limit": 1},
        _listing("not-a-uuid", _version_meta(VERSION_ID, 3)),
        _listing(7, _version_meta(VERSION_ID, 3)),
        _listing(None, total="2"),
        _listing(None, total=-1),
        _listing(None, total=True),
        [_version_meta(VERSION_ID, 3)],
    ],
    ids=[
        "no-pointer",
        "pointer-text",
        "pointer-number",
        "total-text",
        "total-negative",
        "total-bool",
        "a-list",
    ],
)
async def test_get_device_current_config_refuses_a_listing_that_does_not_say(listing):
    seen: list = []
    detail = {**_version_meta(VERSION_ID, 3), "config": {"hostname": "draft"}}
    result = await _current_config(
        _current_config_routes(listing, {VERSION_ID: httpx.Response(200, json=detail)}, seen)
    )
    assert result["is_error"] is True
    assert json.loads(result["content"])["message"] == (
        "inventory did not say which configuration version was last applied to the device"
    )
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_get_device_current_config_pointer_to_a_version_that_is_gone():
    seen: list = []
    result = await _current_config(
        _current_config_routes(_listing(OLDER_VERSION_ID, _version_meta(VERSION_ID, 3)), {}, seen)
    )
    assert result["is_error"] is True
    assert json.loads(result["content"])["message"] == (
        f"the configuration version {OLDER_VERSION_ID} last applied to the device "
        "could not be found"
    )


@pytest.mark.asyncio
async def test_get_device_current_config_device_the_user_cannot_see():
    # Inventory answers 404 for a device outside the caller's visibility (CFG-AUTH-5).
    seen: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(404, json={"detail": "Device not found"})

    result = await _current_config(handler)
    assert result["is_error"] is True
    assert json.loads(result["content"])["message"] == f"device {DEVICE_A} not found"
    assert len(seen) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("on", ["listing", "detail"])
async def test_get_device_current_config_inventory_unreachable(on):
    def handler(request: httpx.Request) -> httpx.Response:
        if on == "listing" or request.url.path.endswith(VERSION_ID):
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200, json=_listing(VERSION_ID, _version_meta(VERSION_ID, 3)))

    result = await _current_config(handler)
    assert result["is_error"] is True
    assert json.loads(result["content"])["message"] == "upstream service unreachable (ConnectError)"


def test_get_device_current_config_description_matches_the_behavior():
    (definition,) = [t for t in TOOL_DEFINITIONS if t["name"] == "get_device_current_config"]
    text = definition["description"]
    assert "latest applied" not in text
    assert text.startswith(
        "Fetch the configuration version the last successful real apply pushed to "
        "the device (version metadata plus the config payload), which is not always "
        "the newest saved version; a failed apply, or a change made on the device "
        "outside HERD, can leave it running something else. Returns has_config "
        "false, with saved_versions and a note, when no version has ever been "
        "applied to the device for real; never treat a saved version as the one "
        "last applied then."
    )


# --- list_device_config_history ---


@pytest.mark.asyncio
async def test_list_device_config_history_passes_limit():
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(f"/devices/{DEVICE_A}/config-versions"):
            captured["limit"] = request.url.params.get("limit", "")
            return httpx.Response(
                200, json={"items": [{"id": "v1"}], "total": 1, "skip": 0, "limit": 5}
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(transport=transport)
    async with ToolDispatcher(token=TOKEN, reservation_id=RESERVATION_ID, http_client=client) as d:
        await d.dispatch(
            "list_device_config_history",
            {"device_id": str(DEVICE_A), "limit": 5},
        )
    assert captured["limit"] == "5"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answered", "relayed"),
    [
        (
            {"current_config_version_id": VERSION_ID.upper()},
            {"current_config_version_id": VERSION_ID},
        ),
        ({"current_config_version_id": None}, {"current_config_version_id": None}),
        ({}, {}),
        ({"current_config_version_id": "v2 is live"}, {}),
        ({"current_config_version_id": 12}, {}),
    ],
    ids=["an-id", "null", "absent", "text", "number"],
)
async def test_list_device_config_history_relays_only_a_pointer_it_can_read(answered, relayed):
    listing = {"items": [{"id": VERSION_ID}], "total": 1, "skip": 0, "limit": 10, **answered}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=listing)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async with ToolDispatcher(token=TOKEN, reservation_id=RESERVATION_ID, http_client=client) as d:
        result = await d.dispatch("list_device_config_history", {"device_id": str(DEVICE_A)})
    body = json.loads(result["content"])
    assert body == {"redacted": False, "items": [{"id": VERSION_ID}], **relayed}


@pytest.mark.asyncio
async def test_list_device_config_history_rejects_bad_limit():
    async with _dispatcher_with([]) as d:
        result = await d.dispatch(
            "list_device_config_history",
            {"device_id": str(DEVICE_A), "limit": 999},
        )
    assert result["is_error"] is True
    assert "1 and 50" in json.loads(result["content"])["message"]


# --- get_device_config_schema (Branch 2: schema discovery) ---


DRIVER_ID = "55555555-5555-5555-5555-555555555555"

# The {commands, command} vocabulary that a Management driver like frr_mgmt
# publishes, which the registry Management schema ({vlan, ip, hostname,
# description}) does not describe (issue #147).
_FRR_PUBLISHED_SCHEMA = {
    "type": "object",
    "properties": {
        "commands": {"type": "array", "items": {"type": "string"}},
        "command": {"type": "string"},
    },
    "additionalProperties": False,
}


def _schema_routes(
    template_id=TEMPLATE_FW,
    connection_type="Management",
    driver_id=None,
    config_schema_response=None,
):
    """Build routes that resolve device -> template (with connection_type and
    optional driver_id) so get_device_config_schema can do its full lookup chain.

    When driver_id is set, also mock inventory's /drivers/{id}/config-schema
    proxy with config_schema_response (an httpx.Response factory or Response).
    Returns the list plus a mutable counter so tests can assert call counts.
    """
    counters = {"device": 0, "template": 0, "config_schema": 0}

    def device_handler(request: httpx.Request) -> httpx.Response:
        counters["device"] += 1
        return httpx.Response(200, json=_device_payload(DEVICE_A, "fw-a", template_id=template_id))

    def template_handler(request: httpx.Request) -> httpx.Response:
        counters["template"] += 1
        body = _template_payload(template_id)
        body["connection_type"] = connection_type
        body["driver_id"] = driver_id
        return httpx.Response(200, json=body)

    routes = [
        (lambda r: r.url.path.endswith(f"/devices/{DEVICE_A}"), device_handler),
        (lambda r: r.url.path.endswith(f"/templates/{template_id}"), template_handler),
    ]
    if driver_id is not None:

        def config_schema_handler(request: httpx.Request) -> httpx.Response:
            counters["config_schema"] += 1
            if callable(config_schema_response):
                return config_schema_response(request)
            return config_schema_response

        routes.append(
            (
                lambda r: r.url.path.endswith(f"/drivers/{driver_id}/config-schema"),
                config_schema_handler,
            )
        )
    return routes, counters


@pytest.mark.asyncio
async def test_get_device_config_schema_returns_schema_for_known_connection_type():
    routes, _ = _schema_routes(connection_type="Management")
    async with _dispatcher_with(routes) as d:
        result = await d.dispatch("get_device_config_schema", {"device_id": str(DEVICE_A)})

    body = json.loads(result["content"])
    assert result["is_error"] is False
    assert body["connection_type"] == "Management"
    assert isinstance(body["schema"], dict)
    assert body["schema"]["type"] == "object"
    # No driver_id on the template, so we fall back to the registry vocabulary.
    assert body["source"] == "registry"
    assert set(body["allowed_keys"]) == {"vlan", "ip", "hostname", "description"}
    assert "note" not in body


@pytest.mark.asyncio
async def test_get_device_config_schema_null_schema_for_unregistered_connection_type():
    routes, _ = _schema_routes(connection_type="MadeUpProtocol")
    async with _dispatcher_with(routes) as d:
        result = await d.dispatch("get_device_config_schema", {"device_id": str(DEVICE_A)})

    body = json.loads(result["content"])
    assert result["is_error"] is False
    assert body["connection_type"] == "MadeUpProtocol"
    assert body["schema"] is None
    assert body["allowed_keys"] == []
    assert body["source"] == "none"
    assert "no schema is registered" in body["note"]


@pytest.mark.asyncio
async def test_get_device_config_schema_caches_per_dispatcher():
    routes, counters = _schema_routes()
    async with _dispatcher_with(routes) as d:
        first = await d.dispatch("get_device_config_schema", {"device_id": str(DEVICE_A)})
        second = await d.dispatch("get_device_config_schema", {"device_id": str(DEVICE_A)})

    assert first["content"] == second["content"]
    # Two dispatches, one set of network round-trips.
    assert counters["device"] == 1
    assert counters["template"] == 1


@pytest.mark.asyncio
async def test_get_device_config_schema_names_no_template_id_when_the_template_is_missing():
    """The model is handed no id it has no name for, in an error either (issue #2178)."""
    template_id = "99999999-9999-9999-9999-999999999999"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(f"/devices/{DEVICE_A}"):
            return httpx.Response(200, json={"id": str(DEVICE_A), "template_id": template_id})
        if request.url.path.endswith(f"/{RESERVATION_ID}"):
            return httpx.Response(
                200, json={"id": str(RESERVATION_ID), "device_ids": [str(DEVICE_A)]}
            )
        return httpx.Response(404, json={"detail": "Template not found"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async with ToolDispatcher(token=TOKEN, reservation_id=RESERVATION_ID, http_client=client) as d:
        result = await d.dispatch("get_device_config_schema", {"device_id": str(DEVICE_A)})
    assert result["is_error"] is True
    assert json.loads(result["content"])["message"] == "the device's template could not be found"
    assert template_id not in result["content"]


@pytest.mark.asyncio
async def test_get_device_config_schema_returns_tool_error_when_device_missing():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(f"/devices/{DEVICE_A}"):
            return httpx.Response(404, json={"detail": "Device not found"})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(transport=transport)
    async with ToolDispatcher(token=TOKEN, reservation_id=RESERVATION_ID, http_client=client) as d:
        result = await d.dispatch("get_device_config_schema", {"device_id": str(DEVICE_A)})

    body = json.loads(result["content"])
    assert result["is_error"] is True
    assert "not found" in body["message"].lower()


@pytest.mark.asyncio
async def test_get_device_config_schema_null_when_template_has_no_connection_type():
    """Template without a bound driver returns null schema with a note."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(f"/devices/{DEVICE_A}"):
            return httpx.Response(200, json=_device_payload(DEVICE_A, "fw-a"))
        if request.url.path.endswith(f"/templates/{TEMPLATE_FW}"):
            body = _template_payload(TEMPLATE_FW)
            body["connection_type"] = None  # no driver bound
            return httpx.Response(200, json=body)
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(transport=transport)
    async with ToolDispatcher(token=TOKEN, reservation_id=RESERVATION_ID, http_client=client) as d:
        result = await d.dispatch("get_device_config_schema", {"device_id": str(DEVICE_A)})

    body = json.loads(result["content"])
    assert result["is_error"] is False
    assert body["connection_type"] is None
    assert body["schema"] is None
    assert body["source"] == "none"
    assert "no driver bound" in body["note"]


@pytest.mark.asyncio
async def test_get_device_config_schema_returns_driver_published_schema():
    """When the driver publishes a config schema, the tool returns THAT shape
    (issue #147), not the generic registry connection_type vocabulary."""
    routes, counters = _schema_routes(
        connection_type="Management",
        driver_id=DRIVER_ID,
        config_schema_response=httpx.Response(
            200,
            json={
                "driver_id": DRIVER_ID,
                "connection_type": "Management",
                "schema": _FRR_PUBLISHED_SCHEMA,
                "source": "driver",
            },
        ),
    )
    async with _dispatcher_with(routes) as d:
        result = await d.dispatch("get_device_config_schema", {"device_id": str(DEVICE_A)})

    body = json.loads(result["content"])
    assert result["is_error"] is False
    assert body["connection_type"] == "Management"
    assert body["source"] == "driver"
    assert body["schema"] == _FRR_PUBLISHED_SCHEMA
    # The published frr_mgmt vocabulary, NOT the registry {vlan, ip, ...}.
    assert set(body["allowed_keys"]) == {"commands", "command"}
    assert counters["config_schema"] == 1


@pytest.mark.asyncio
async def test_get_device_config_schema_falls_back_to_registry_when_source_not_driver():
    """When inventory reports a non-driver source (no published schema), the tool
    falls back to the in-process registry vocabulary for the connection_type."""
    routes, _ = _schema_routes(
        connection_type="Management",
        driver_id=DRIVER_ID,
        config_schema_response=httpx.Response(
            200,
            json={
                "driver_id": DRIVER_ID,
                "connection_type": "Management",
                "schema": {"type": "object"},
                "source": "registry",
            },
        ),
    )
    async with _dispatcher_with(routes) as d:
        result = await d.dispatch("get_device_config_schema", {"device_id": str(DEVICE_A)})

    body = json.loads(result["content"])
    assert result["is_error"] is False
    assert body["source"] == "registry"
    # Registry Management vocabulary, resolved locally.
    assert set(body["allowed_keys"]) == {"vlan", "ip", "hostname", "description"}


@pytest.mark.asyncio
async def test_get_device_config_schema_falls_back_to_registry_when_proxy_errors():
    """A failing published-schema lookup (non-2xx) must never break the tool; it
    degrades to the registry vocabulary."""
    routes, _ = _schema_routes(
        connection_type="Management",
        driver_id=DRIVER_ID,
        config_schema_response=httpx.Response(500, json={"detail": "execution down"}),
    )
    async with _dispatcher_with(routes) as d:
        result = await d.dispatch("get_device_config_schema", {"device_id": str(DEVICE_A)})

    body = json.loads(result["content"])
    assert result["is_error"] is False
    assert body["source"] == "registry"
    assert set(body["allowed_keys"]) == {"vlan", "ip", "hostname", "description"}


def test_get_device_config_schema_in_active_tool_set_unconditionally():
    """Schema discovery must ship in the read set whether write tools are on
    or off; the model needs schema info even for read-only diagnostic work.
    """
    from app.services.tools import get_active_tool_definitions

    # Names in the read-only tool list (no write tools).
    read_names = {t["name"] for t in get_active_tool_definitions()}
    assert "get_device_config_schema" in read_names


# --- find_path ---


@pytest.mark.asyncio
async def test_find_path_posts_both_uuids():
    captured: dict[str, dict] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/pathfind"):
            captured["body"] = json.loads(request.content)
            return httpx.Response(
                200,
                json={"reachable": True, "hop_count": 1, "paths": [[]]},
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(transport=transport)
    async with ToolDispatcher(token=TOKEN, reservation_id=RESERVATION_ID, http_client=client) as d:
        result = await d.dispatch(
            "find_path",
            {"source_device_id": str(DEVICE_A), "target_device_id": str(DEVICE_B)},
        )
    assert json.loads(result["content"])["reachable"] is True
    assert captured["body"]["source_device_id"] == str(DEVICE_A)
    assert captured["body"]["target_device_id"] == str(DEVICE_B)


# --- list_executions_for_reservation: reservation_id injection ---


@pytest.mark.asyncio
async def test_list_executions_injects_reservation_id_ignoring_model_input():
    """Critical safety invariant: dispatcher injects the constructor-bound
    reservation_id no matter what the model supplies.
    """
    captured: dict[str, dict] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/runs"):
            captured["params"] = dict(request.url.params)
            return httpx.Response(200, json={"items": [], "total": 0, "skip": 0, "limit": 20})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(transport=transport)
    other_reservation = str(uuid.uuid4())
    async with ToolDispatcher(token=TOKEN, reservation_id=RESERVATION_ID, http_client=client) as d:
        # Model sneakily includes a reservation_id arg; dispatcher must ignore it.
        await d.dispatch(
            "list_executions_for_reservation",
            {"reservation_id": other_reservation, "limit": 5},
        )
    assert captured["params"]["reservation_id"] == str(RESERVATION_ID)
    assert captured["params"]["limit"] == "5"


@pytest.mark.asyncio
async def test_list_executions_forwards_device_id_and_status_filters():
    captured: dict[str, dict] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/runs"):
            captured["params"] = dict(request.url.params)
            return httpx.Response(200, json={"items": [], "total": 0, "skip": 0, "limit": 20})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(transport=transport)
    async with ToolDispatcher(token=TOKEN, reservation_id=RESERVATION_ID, http_client=client) as d:
        await d.dispatch(
            "list_executions_for_reservation",
            {"device_id": str(DEVICE_A), "status": "FAILED"},
        )
    assert captured["params"]["device_id"] == str(DEVICE_A)
    assert captured["params"]["status"] == "FAILED"


@pytest.mark.asyncio
async def test_list_executions_translates_403_to_friendly_tool_error():
    routes = [(lambda r: r.url.path.endswith("/runs"), httpx.Response(403))]
    async with _dispatcher_with(routes) as d:
        result = await d.dispatch("list_executions_for_reservation", {})
    assert result["is_error"] is True
    assert "ownership" in json.loads(result["content"])["message"]


# --- truncation + JWT forwarding ---


@pytest.mark.asyncio
async def test_tool_result_truncation():
    huge = "X" * 50_000
    routes = [
        (
            lambda r: (
                r.url.path.endswith(f"/devices/{DEVICE_A}/config-versions")
                and r.url.params.get("limit") == "1"
            ),
            httpx.Response(
                200,
                json=_listing(VERSION_ID, {"id": VERSION_ID}),
            ),
        ),
        (
            lambda r: r.url.path.endswith(f"/devices/{DEVICE_A}/config-versions/{VERSION_ID}"),
            httpx.Response(200, json={"id": VERSION_ID, "config": {"blob": huge}}),
        ),
    ]
    dispatcher = _dispatcher_with(routes, char_cap=500)
    async with dispatcher as d:
        result = await d.dispatch("get_device_current_config", {"device_id": str(DEVICE_A)})
    assert "truncated" in result["content"]
    assert len(result["content"]) <= 600  # cap + truncation marker


@pytest.mark.asyncio
async def test_dispatcher_forwards_bearer_token():
    captured_auth: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured_auth["header"] = request.headers.get("authorization", "")
        if request.url.path.endswith(f"/devices/{DEVICE_A}"):
            return httpx.Response(200, json=_device_payload(DEVICE_A, "fw-a"))
        if request.url.path.endswith(f"/templates/{TEMPLATE_FW}"):
            return httpx.Response(200, json=_template_payload(TEMPLATE_FW))
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(transport=transport)
    async with ToolDispatcher(
        token="forward-me", reservation_id=RESERVATION_ID, http_client=client
    ) as d:
        await d.dispatch("get_device", {"device_id": str(DEVICE_A)})
    assert captured_auth["header"] == "Bearer forward-me"


@pytest.mark.asyncio
async def test_dispatcher_handles_httpx_failure():
    class _FailingTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            raise httpx.ConnectError("no network")

    client = httpx.AsyncClient(transport=_FailingTransport())
    async with ToolDispatcher(token=TOKEN, reservation_id=RESERVATION_ID, http_client=client) as d:
        result = await d.dispatch("get_device", {"device_id": str(DEVICE_A)})
    assert result["is_error"] is True
    # Issue #1036: a fixed message keyed on the class, never str(exc).
    expected = "upstream service unreachable (ConnectError)"
    assert json.loads(result["content"])["message"] == expected
    assert d.call_log[0].error == expected
    assert "no network" not in result["content"]


@pytest.mark.asyncio
async def test_dispatcher_http_status_error_carries_no_url(caplog):
    """Issue #1036: an upstream 5xx becomes a fixed tool error keyed on the
    status. The internal URL that str(HTTPStatusError) carries reaches neither
    the tool result (sent to the provider), tool_calls[].error, nor the log."""
    from herd_common.logging import JSONFormatter

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"detail": "inventory db down"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with caplog.at_level("WARNING", logger="app.services.tools"):
        async with ToolDispatcher(
            token=TOKEN, reservation_id=RESERVATION_ID, http_client=client
        ) as d:
            result = await d.dispatch("get_device", {"device_id": str(DEVICE_A)})

    assert result["is_error"] is True
    message = json.loads(result["content"])["message"]
    assert message == "upstream service answered HTTP 503"
    assert d.call_log[0].error == message
    for text in (result["content"], d.call_log[0].error):
        assert "http://" not in text
        assert "inventory db down" not in text

    logged = [r for r in caplog.records if r.getMessage() == "ai_tool_call_failed"]
    assert len(logged) == 1
    formatted = JSONFormatter("ai-orchestrator").format(logged[0])
    assert "http://" not in formatted
    assert '"status_code": 503' in formatted
    assert '"tool": "get_device"' in formatted


@pytest.mark.asyncio
async def test_dispatcher_unexpected_exception_carries_only_the_class(monkeypatch):
    secret = "internal detail http://inventory:8000/devices"
    async with ToolDispatcher(token=TOKEN, reservation_id=RESERVATION_ID) as d:

        async def boom(_args):
            raise ValueError(secret)

        monkeypatch.setattr(d, "_tool_get_device", boom)
        result = await d.dispatch("get_device", {"device_id": str(DEVICE_A)})
    assert json.loads(result["content"])["message"] == "tool failed (ValueError)"
    assert d.call_log[0].error == "tool failed (ValueError)"
    assert secret not in result["content"]
