"""The assistant's device and port tools and stored keys the template does not define (AI-TOOL-4).

`get_device` and `get_device_ports` drop from a row's `field_data` every key
`herd_common.field_masking.keys_treated_as_password` names for the row's template: a
`password` field's key, and a key the template does not define as a field of another
type (a field renamed, re-cased, or removed after the value was stored, or a key never
in any template). On a dynamic template an undefined key is the recipe's returned
instance attribute and is kept, unless it equals a password field's key in another
case. The tool result is what the conversation stores and what the model reads.

The matrix compares each key with main's rule (drop the template's `password` keys,
exactly as spelled): nothing main dropped is kept, every untyped key outside a dynamic
template is dropped, and a key the template defines as another type is kept as stored.
"""

import json
import uuid

import httpx
import pytest
from app.services.tools import ToolDispatcher

TOKEN = "user-jwt"
RESERVATION_ID = uuid.uuid4()
# Fixed ids no sentinel below can spell: a random id's hex digits can (#1921).
DEVICE = uuid.UUID("dddddddd-dddd-4ddd-8ddd-dddddddddddd")
TEMPLATE = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
ROW_ID = "00000000-0000-4000-8000-000000000000"

SECTIONS = [
    {
        "name": "Access",
        "fields": [
            {"key": "admin_password", "type": "password"},
            {"key": "host", "type": "string"},
            {"key": "retyped", "type": "string"},
            {"key": "vlan", "type": "number"},
        ],
    }
]
# key: (history, value, dropped on a device or port template, dropped on a dynamic one).
# On a dynamic template a renamed-away or removed password field is refused while
# instances exist (INV-TPL-31 in inventory.md): there such a key is a recipe attribute or
# a row stored before that rule, and the read rule keeps it.
KEYS = {
    "admin_password": ("current password field", "v-admin", True, True),
    "host": ("current text field", "v-host", False, False),
    "vlan": ("current number field", 100, False, False),
    "retyped": ("retyped from password to text", "v-retyped", False, False),
    "password": ("renamed away (dynamic: a row before INV-TPL-31)", "v-renamed", True, False),
    "Admin_Password": ("re-cased", "v-recased", True, True),
    "legacy": ("removed (dynamic: a row before INV-TPL-31)", "v-removed", True, False),
    "never_typed": ("never in any template", "v-never", True, False),
    "mgmt_address": ("a recipe's returned attribute", "10.1.1.1", True, False),
}
STORED = {key: value for key, (_, value, _, _) in KEYS.items()}


def _main_rule(stored: dict) -> dict:
    password_keys = {f["key"] for s in SECTIONS for f in s["fields"] if f.get("type") == "password"}
    return {k: v for k, v in stored.items() if k not in password_keys}


def _dispatcher(
    template_type: str | None,
    *,
    sections: list | None = None,
    stored: dict | None = None,
    template_id: str | None = TEMPLATE,
) -> ToolDispatcher:
    template = {"id": TEMPLATE, "sections": SECTIONS if sections is None else sections}
    if template_type is not None:
        template["template_type"] = template_type
    row = {
        "id": ROW_ID,
        "name": "r",
        "template_id": template_id,
        "field_data": STORED if stored is None else stored,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith(f"/devices/{DEVICE}/ports"):
            return httpx.Response(200, json=[row])
        if path.endswith(f"/devices/{DEVICE}"):
            return httpx.Response(200, json=row)
        if path.endswith(f"/templates/{TEMPLATE}"):
            return httpx.Response(200, json=template)
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    dispatcher = ToolDispatcher(token=TOKEN, reservation_id=RESERVATION_ID, http_client=client)
    # The device scope check reads the reservation's device list; this file is about
    # the field_data a tool returns, so the device is in scope.
    dispatcher._reservation_device_ids = frozenset({DEVICE})
    return dispatcher


async def _tool_field_data(template_type: str | None, tool: str, **row) -> tuple[dict, str]:
    async with _dispatcher(template_type, **row) as d:
        result = await d.dispatch(tool, {"device_id": str(DEVICE)})
    assert result.get("is_error") is not True, result
    body = json.loads(result["content"])
    rows = body if tool == "get_device_ports" else [body]
    assert len(rows) == 1, rows
    return rows[0]["field_data"], result["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["get_device", "get_device_ports"])
@pytest.mark.parametrize("template_type", ["device", "port", "dynamic", None])
async def test_each_tool_drops_every_key_the_rule_names_and_keeps_typed_fields(tool, template_type):
    field_data, content = await _tool_field_data(template_type, tool)
    dynamic = template_type == "dynamic"
    expected = {
        key: value
        for key, (_, value, dropped, dropped_dynamic) in KEYS.items()
        if not (dropped_dynamic if dynamic else dropped)
    }
    assert field_data == expected
    for key, (_, value, dropped, dropped_dynamic) in KEYS.items():
        if dropped_dynamic if dynamic else dropped:
            assert json.dumps(value) not in content, key


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["get_device", "get_device_ports"])
@pytest.mark.parametrize("template_type", ["device", "port", "dynamic"])
async def test_against_main_each_tool_only_drops_more_and_keeps_typed_fields(tool, template_type):
    field_data, _ = await _tool_field_data(template_type, tool)
    main = _main_rule(STORED)
    defined = {f["key"]: f["type"] for s in SECTIONS for f in s["fields"]}
    problems = []
    for key, (history, value, _, _) in KEYS.items():
        if key not in main and key in field_data:
            problems.append(f"{key} ({history}): main dropped it, now kept")
        if key in defined and defined[key] != "password" and field_data.get(key) != value:
            problems.append(f"{key} ({history}): a typed field changed")
        if key not in defined and template_type != "dynamic" and key in field_data:
            problems.append(f"{key} ({history}): an untyped key is kept")
    assert problems == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["get_device", "get_device_ports"])
async def test_a_row_with_no_template_id_has_every_key_dropped(tool):
    """A row with no template has no field of any type, so every stored key is treated
    as password-typed and dropped, a dynamic template's exception included."""
    field_data, content = await _tool_field_data("dynamic", tool, template_id=None)
    assert field_data == {}
    for value in STORED.values():
        assert json.dumps(value) not in content


# A spelling of a password field's key that one fold joins to it and the other keeps
# apart: `str.upper` joins a dotless i (U+0131) to `i`, `str.casefold` joins the Kelvin
# sign (U+212A) to `k`. `herd_common.field_masking.any_case_match` matches under either.
OTHER_SPELLINGS = {
    "dotless i, joined by upper": ("pin", "p\u0131n"),
    "Kelvin sign, joined by casefold": ("key", "\u212aey"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["get_device", "get_device_ports"])
@pytest.mark.parametrize("case", list(OTHER_SPELLINGS))
async def test_a_recipe_attribute_either_fold_joins_to_a_password_key_is_dropped(tool, case):
    """On a dynamic template a stored key the template does not define is dropped when
    it is a password field's key in another case under `str.upper` or `str.casefold`,
    as inventory masks it and execution withholds it."""
    field, spelling = OTHER_SPELLINGS[case]
    sections = [{"name": "S", "fields": [{"key": field, "type": "password"}]}]
    stored = {field: "1234", spelling: "5678", "mgmt": "10.0.0.9"}
    field_data, _ = await _tool_field_data("dynamic", tool, sections=sections, stored=stored)
    assert field_data == {"mgmt": "10.0.0.9"}


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["get_device", "get_device_ports"])
@pytest.mark.parametrize("field_type", [None, "secret", "password"])
async def test_a_field_whose_type_is_missing_or_unknown_is_dropped_like_a_password(
    tool, field_type
):
    field = {"key": "token"}
    if field_type is not None:
        field["type"] = field_type
    sections = [{"name": "S", "fields": [field, {"key": "host", "type": "string"}]}]
    stored = {"token": "v-token", "host": "h"}
    field_data, _ = await _tool_field_data("device", tool, sections=sections, stored=stored)
    assert field_data == {"host": "h"}
