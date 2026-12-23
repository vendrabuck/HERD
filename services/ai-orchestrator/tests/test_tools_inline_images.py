"""Issue #2088 (AI-TOOL-15): no assistant tool result carries a template icon or
another inline image to the model.

Inventory gives a device and a port record its template's icon as `template_icon`,
free text that is usually an inline `data:` URL with no length limit of its own.
Before the fix the record went to the model whole and was cut at the char cap, so an
icon longer than the cap filled the result and the cut dropped the device's
`field_data`. Every case asserts on what dispatch() returns, which is exactly the text
the provider receives and the route stores.
"""

import json
import uuid

import httpx
import pytest
from app.config import settings
from app.services.tools import (
    DOCS_TOOL_NAMES,
    INLINE_IMAGE_MARKER_REFUSAL,
    INLINE_IMAGE_PLACEHOLDER,
    TOOL_DEFINITIONS,
    WRITE_TOOL_DEFINITIONS,
    ToolDispatcher,
    mask_replayed_tool_result,
    without_inline_images,
)

RESERVATION_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
DEVICE_A = uuid.UUID("33333333-3333-3333-3333-333333333333")
DEVICE_B = uuid.UUID("44444444-4444-4444-4444-444444444444")
VERSION_ID = "cccccccc-cccc-cccc-cccc-cccccccccccc"
TEMPLATE_ID = "70000000-0000-4000-8000-000000000001"
PORT_TEMPLATE_ID = "70000000-0000-4000-8000-000000000002"
TOKEN = "test-token"
CAP = 8000

# An uploaded icon well past the cap on its own.
BIG_ICON = "data:image/png;base64," + "A" * (3 * CAP)
# The shape the seeded templates use (PR #2087): an SVG in a data URL, with spaces
# and quotes in it.
SVG_ICON = "data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' width=\"8\"></svg>"

FIELDS = {"management_ip": "10.0.0.1", "vlan": 100, "site": "lab-3", "rack": "R12"}


@pytest.fixture(autouse=True)
def _reservation_holds_the_test_devices(monkeypatch):
    async def _devices(self):
        return frozenset({DEVICE_A, DEVICE_B})

    monkeypatch.setattr(ToolDispatcher, "_fetch_reservation_devices", _devices)


def _template(template_id: str, keys) -> dict:
    return {
        "id": template_id,
        "name": "firewall",
        "template_type": "device",
        "icon": BIG_ICON,
        "connection_type": "Management",
        "driver_id": None,
        "sections": [
            {"name": "s", "fields": [{"key": k, "label": k, "type": "string"} for k in keys]}
        ],
    }


def _device(device_id, icon=BIG_ICON) -> dict:
    # template_icon before field_data, the order inventory's DeviceResponse uses.
    return {
        "id": str(device_id),
        "name": "fw-a",
        "template_id": TEMPLATE_ID,
        "template_name": "firewall",
        "template_icon": icon,
        "status": "RESERVED",
        "field_data": dict(FIELDS),
    }


def _port(n: int) -> dict:
    return {
        "id": f"port-{n}",
        "name": f"eth{n}",
        "device_id": str(DEVICE_A),
        "template_id": PORT_TEMPLATE_ID,
        "template_name": "ethernet-port",
        "template_icon": BIG_ICON,
        "field_data": {"speed_mbps": 1000 + n},
    }


def _dispatcher(handler, *, cap: int = CAP) -> ToolDispatcher:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return ToolDispatcher(
        token=TOKEN, reservation_id=RESERVATION_ID, http_client=client, char_cap=cap
    )


def _inventory(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path.endswith(f"/templates/{TEMPLATE_ID}"):
        return httpx.Response(200, json=_template(TEMPLATE_ID, FIELDS))
    if path.endswith(f"/templates/{PORT_TEMPLATE_ID}"):
        return httpx.Response(200, json=_template(PORT_TEMPLATE_ID, ["speed_mbps"]))
    if path.endswith("/ports"):
        return httpx.Response(200, json=[_port(n) for n in range(3)])
    if path.endswith(f"/devices/{DEVICE_A}"):
        return httpx.Response(200, json=_device(DEVICE_A))
    return httpx.Response(404, json={"detail": f"unmocked {request.method} {path}"})


def _assert_no_image(text: str) -> None:
    assert "template_icon" not in text
    assert "data:image" not in text.lower()
    assert "[truncated" not in text


async def test_a_device_whose_icon_is_longer_than_the_cap_keeps_every_field():
    async with _dispatcher(_inventory) as d:
        result = await d.dispatch("get_device", {"device_id": str(DEVICE_A)})
    assert result["is_error"] is False
    _assert_no_image(result["content"])
    body = json.loads(result["content"])
    assert body["field_data"] == FIELDS
    assert body["name"] == "fw-a"
    assert body["template_name"] == "firewall"


async def test_ports_on_one_template_with_a_large_icon_keep_every_field():
    async with _dispatcher(_inventory) as d:
        result = await d.dispatch("get_device_ports", {"device_id": str(DEVICE_A)})
    assert result["is_error"] is False
    _assert_no_image(result["content"])
    body = json.loads(result["content"])
    assert [p["name"] for p in body] == ["eth0", "eth1", "eth2"]
    assert [p["field_data"] for p in body] == [{"speed_mbps": 1000 + n} for n in range(3)]


async def test_a_short_icon_is_left_out_too():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(f"/devices/{DEVICE_A}"):
            return httpx.Response(200, json=_device(DEVICE_A, icon="router"))
        return _inventory(request)

    async with _dispatcher(handler) as d:
        result = await d.dispatch("get_device", {"device_id": str(DEVICE_A)})
    body = json.loads(result["content"])
    assert "template_icon" not in body
    assert body["field_data"] == FIELDS


# --- the rule itself ---


@pytest.mark.parametrize(
    "image",
    [
        BIG_ICON,
        SVG_ICON,
        "DATA:IMAGE/PNG;base64,AAAA",
        "  \n data:image/gif;base64,R0lGOD",
    ],
)
def test_an_inline_image_under_any_key_and_at_any_depth_becomes_the_placeholder(image):
    record = {
        "field_data": {"logo": image, "site": "lab-3"},
        "items": [{"nested": [image, "kept"]}],
        "config": {"banner": image},
        "tuple": (image,),
    }
    assert without_inline_images(record) == {
        "field_data": {"logo": INLINE_IMAGE_PLACEHOLDER, "site": "lab-3"},
        "items": [{"nested": [INLINE_IMAGE_PLACEHOLDER, "kept"]}],
        "config": {"banner": INLINE_IMAGE_PLACEHOLDER},
        "tuple": [INLINE_IMAGE_PLACEHOLDER],
    }


@pytest.mark.parametrize(
    "honest",
    [
        "see data:image/png;base64,AAAA in the manual",
        "data:text/plain;base64,aGVsbG8=",
        "data:image",
        "image/png",
        "",
    ],
)
def test_text_that_only_mentions_an_image_is_kept(honest):
    record = {"description": honest, "icon_name": "router", "n": 3, "ok": True, "none": None}
    assert without_inline_images(record) == record


def test_only_the_icon_key_is_left_out_and_order_is_kept():
    record = {"has_config": True, "redacted": False, "template_icon": "x", "a": 1, "b": 2}
    out = without_inline_images(record)
    assert list(out) == ["has_config", "redacted", "a", "b"]


# --- every tool, in one place ---


def _everything_carries_an_icon(request: httpx.Request) -> httpx.Response:
    """Every upstream answer a tool can relay, each carrying a template icon and an
    inline image somewhere a stored record could hold one."""
    path = request.url.path
    if path.endswith("/pathfind"):
        return httpx.Response(
            200,
            json={
                "reachable": True,
                "hop_count": 1,
                "paths": [[{"device_id": str(DEVICE_A), "template_icon": BIG_ICON}]],
            },
        )
    if path.endswith("/runs"):
        row = {"id": "run-1", "output": BIG_ICON, "input_params": {"icon": SVG_ICON}}
        return httpx.Response(200, json={"items": [row], "total": 1, "skip": 0, "limit": 20})
    if path.endswith("/schedule"):
        return httpx.Response(
            201,
            json={
                "id": "job-1",
                "dry_run": True,
                "scheduled_for": "2026-12-17T00:00:00Z",
                "status": "PENDING",
            },
        )
    if path.endswith("/config-versions") and request.method == "POST":
        return httpx.Response(201, json={"id": VERSION_ID, "version_number": 2})
    version = {
        "id": VERSION_ID,
        "version_number": 1,
        "template_icon": BIG_ICON,
        "description": SVG_ICON,
    }
    if path.endswith(f"/config-versions/{VERSION_ID}"):
        return httpx.Response(200, json={**version, "config": {"banner": BIG_ICON}})
    if path.endswith("/config-versions"):
        return httpx.Response(
            200,
            json={
                "items": [version],
                "total": 1,
                "skip": 0,
                "limit": 1,
                "current_config_version_id": VERSION_ID,
            },
        )
    return _inventory(request)


_TOOL_ARGS = {
    "get_device": {"device_id": str(DEVICE_A)},
    "get_device_ports": {"device_id": str(DEVICE_A)},
    "get_device_current_config": {"device_id": str(DEVICE_A)},
    "list_device_config_history": {"device_id": str(DEVICE_A)},
    "find_path": {"source_device_id": str(DEVICE_A), "target_device_id": str(DEVICE_B)},
    "get_device_config_schema": {"device_id": str(DEVICE_A)},
    "list_executions_for_reservation": {},
    "propose_config_change": {
        "device_id": str(DEVICE_A),
        "config_payload": {"hostname": "fw-a"},
        "description": "d",
    },
    "schedule_config_apply": {"device_id": str(DEVICE_A), "version_id": VERSION_ID},
}


def test_every_device_tool_is_covered_by_the_sweep():
    # A tool added later is added to the sweep below, or this fails.
    names = {t["name"] for t in TOOL_DEFINITIONS + WRITE_TOOL_DEFINITIONS} - DOCS_TOOL_NAMES
    assert names == set(_TOOL_ARGS)


@pytest.mark.parametrize("tool", sorted(_TOOL_ARGS))
async def test_no_tool_result_carries_an_icon_or_an_inline_image(tool, monkeypatch):
    monkeypatch.setattr(settings, "ai_write_tools_enabled", True)
    async with _dispatcher(_everything_carries_an_icon) as d:
        result = await d.dispatch(tool, dict(_TOOL_ARGS[tool]))
    assert result["is_error"] is False, result["content"]
    _assert_no_image(result["content"])


# --- a result stored before the fix, resent on a later turn ---


def test_a_stored_result_is_resent_without_its_icon_or_image():
    stored = json.dumps(_device(DEVICE_A) | {"field_data": {"logo": SVG_ICON, "site": "x"}})
    resent = mask_replayed_tool_result("get_device", stored)
    _assert_no_image(resent)
    body = json.loads(resent)
    assert body["field_data"] == {"logo": INLINE_IMAGE_PLACEHOLDER, "site": "x"}
    assert body["name"] == "fw-a"


def test_a_stored_result_with_no_image_is_resent_as_stored():
    stored = json.dumps({"name": "fw-a", "field_data": {"site": "x"}}, indent=1)
    assert mask_replayed_tool_result("get_device", stored) == stored


def test_a_stored_result_the_cap_cut_inside_an_image_is_resent_without_it():
    whole = json.dumps({"name": "fw-a", "template_icon": BIG_ICON, "field_data": FIELDS})
    cut = whole[:CAP] + "\n... [truncated: 99 chars omitted]"
    resent = mask_replayed_tool_result("get_device", cut)
    assert "data:image" not in resent
    assert resent.startswith('{"name": "fw-a", "template_icon": "[inline image omitted]')


def test_a_cut_stored_result_keeps_the_text_after_an_svg_image():
    # The image runs to the next unescaped quote; escaped quotes inside it do not end it.
    whole = json.dumps({"logo": SVG_ICON, "site": "lab-3", "rack": "R12"})
    cut = whole[:-5]
    resent = mask_replayed_tool_result("get_device", cut)
    assert "svg" not in resent
    assert f'"logo": "{INLINE_IMAGE_PLACEHOLDER}", "site": "lab-3"' in resent


# --- the placeholder is never written back ---


async def test_propose_config_change_refuses_a_payload_holding_the_placeholder(monkeypatch):
    monkeypatch.setattr(settings, "ai_write_tools_enabled", True)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.method} {request.url.path}")
        return httpx.Response(500)

    async with _dispatcher(handler) as d:
        result = await d.dispatch(
            "propose_config_change",
            {
                "device_id": str(DEVICE_A),
                "config_payload": {"banner": INLINE_IMAGE_PLACEHOLDER},
                "description": "copy",
            },
        )
    assert result["is_error"] is True
    assert json.loads(result["content"])["message"] == INLINE_IMAGE_MARKER_REFUSAL
    assert INLINE_IMAGE_MARKER_REFUSAL == (
        "config_payload contains [inline image omitted], a placeholder from a tool "
        "result, not the device's real text; leave out every line or key that holds it, "
        "and tell the user the image will be missing from the new version"
    )
    assert seen == []
