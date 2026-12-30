"""What each assistant tool answers when another HERD service's body cannot be used
(issue #2249, AI-TOOL-18, AI-WRITE-2, AI-WRITE-5, AI-WRITE-6, AI-WRITE-7).

Every case goes through the real `ToolDispatcher.dispatch` over a mock transport that
answers every read usably except the one under test. The space per read: a body that is
not JSON, one nested past the decoder's limit here, each wrong top-level type with `null`
among them, and an object without the fields the tool uses. Every bad body that can hold
text holds MARKER, and no tool result, call record, or log line may hold it.
"""

import asyncio
import json
import ssl
import time
import uuid
from types import SimpleNamespace

import httpx
import pytest
from app.config import settings
from app.services import tools
from app.services.tools import DEVICE_SET_UNAVAILABLE_ERROR, WRITE_TOOL_NAMES, ToolDispatcher
from herd_common.logging import JSONFormatter

from tests._json_depth import deep_object, past_the_parser_here

MARKER = "peer-answer-marker-2249"


def _id(n: int) -> str:
    return str(uuid.UUID(int=n))


RESERVATION, DEVICE, TEMPLATE, VERSION, JOB, DRIVER, PORT, RUN, OTHER = map(_id, range(1, 10))
SECTIONS = [
    {
        "name": "a",
        "fields": [{"key": "pw", "type": "password"}, {"key": "vlan", "type": "number"}],
    }
]
SCHEDULED_FOR = "2027-01-01T00:00:00Z"

DEVICE_ROW = {
    "id": DEVICE,
    "name": "sw-a",
    "template_id": TEMPLATE,
    "field_data": {"pw": "stored", "vlan": 1},
}
PORT_ROW = {**DEVICE_ROW, "id": PORT, "name": "p1"}
TEMPLATE_ROW = {
    "id": TEMPLATE,
    "template_type": "device",
    "connection_type": "Management",
    "driver_id": DRIVER,
    "sections": SECTIONS,
}
JOB_ROW = {"id": JOB, "dry_run": True, "scheduled_for": SCHEDULED_FOR, "status": "pending"}
PATH = {
    "reachable": True,
    "hop_count": 1,
    "paths": [[{"device_id": DEVICE, "port_in": None, "port_out": "p1", "hidden": False}]],
}

ANSWERS = {
    "reservation": {"id": RESERVATION, "device_ids": [DEVICE]},
    "device": DEVICE_ROW,
    "ports": [PORT_ROW],
    "listing": {"items": [{"id": VERSION}], "total": 1, "current_config_version_id": VERSION},
    "version": {"id": VERSION, "version_number": 1, "config": {"vlan": 1}},
    "template": TEMPLATE_ROW,
    "schema": {"source": "driver", "schema": {"properties": {"commands": {}}}},
    "path": PATH,
    "runs": {"items": [{"id": RUN, "device_id": DEVICE}], "total": 1},
    "names": {"items": [{"id": DEVICE, "name": "sw-a"}]},
    "create": {"id": VERSION, "version_number": 2},
    "schedule": JOB_ROW,
}
WRITES = ("create", "schedule")

DEVICE_ARG = {"device_id": DEVICE}
CALLS = {
    "get_device": DEVICE_ARG,
    "get_device_ports": DEVICE_ARG,
    "get_device_current_config": DEVICE_ARG,
    "list_device_config_history": DEVICE_ARG,
    "get_device_config_schema": DEVICE_ARG,
    "find_path": {"source_device_id": DEVICE, "target_device_id": DEVICE},
    "list_executions_for_reservation": {},
    "propose_config_change": {
        **DEVICE_ARG,
        "config_payload": {"vlan": 3},
        "description": "d",
    },
    "schedule_config_apply": {**DEVICE_ARG, "version_id": VERSION},
}


def _read_of(request: httpx.Request) -> str:
    path = request.url.path
    if path.endswith("/config-versions"):
        return "create" if request.method == "POST" else "listing"
    for part, read in (
        ("/schedule", "schedule"),
        ("/config-versions/", "version"),
        ("/ports", "ports"),
        ("/config-schema", "schema"),
        ("/devices/batch", "names"),
        ("/pathfind", "path"),
        ("/runs", "runs"),
        ("/templates/", "template"),
        ("/devices/", "device"),
    ):
        if part in path:
            return read
    return "reservation"


class Peers:
    """Every peer, usable but for the reads a test puts in `bad`."""

    def __init__(self, **bad) -> None:
        self.bad = bad
        self.seen: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        read = _read_of(request)
        self.seen.append(read)
        answer = self.bad.get(read)
        if isinstance(answer, type) and issubclass(answer, Exception):
            raise answer(f"{MARKER} http://inventory", request=request)
        if isinstance(answer, httpx.Response):
            return answer
        content = json.dumps(ANSWERS[read]).encode() if answer is None else answer
        return httpx.Response(201 if read in WRITES else 200, content=content)

    @property
    def writes(self) -> list[str]:
        return [read for read in self.seen if read in WRITES]


@pytest.fixture(autouse=True)
def _write_tools_on(monkeypatch):
    monkeypatch.setattr(settings, "ai_write_tools_enabled", True)


@pytest.fixture(autouse=True)
def _no_body_text_in_a_log(caplog):
    yield
    formatter = JSONFormatter("ai-orchestrator")
    for record in caplog.get_records("call"):
        text = formatter.format(record)
        assert MARKER not in text
        assert "recursion" not in text and "Expecting value" not in text


async def _call(peers: Peers, tool: str, **changed) -> tuple[dict, ToolDispatcher]:
    """The tool's result with `content` parsed, checked to hold nothing of a bad body."""
    async with ToolDispatcher(
        token="t",
        reservation_id=uuid.UUID(RESERVATION),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(peers)),
    ) as dispatcher:
        result = await dispatcher.dispatch(tool, {**CALLS[tool], **changed})
    assert MARKER not in result["content"]
    assert MARKER not in str(dispatcher.call_log)
    return {**result, "content": json.loads(result["content"])}, dispatcher


def _without(row: dict, key: str) -> dict:
    return {k: v for k, v in row.items() if k != key}


# Bytes, or the word for a body built where the test runs, with the reader's reason.
DEEP = "too_deep"
NOT_AN_OBJECT = [
    pytest.param(f"<p>{MARKER}".encode(), "not_json", id="html"),
    pytest.param(DEEP, "too_deep", id="deep"),
    pytest.param(json.dumps([MARKER]).encode(), "wrong_type", id="list"),
    pytest.param(json.dumps(MARKER).encode(), "wrong_type", id="string"),
    pytest.param(b"5", "wrong_type", id="number"),
    pytest.param(b"null", "wrong_type", id="null"),
]


def _bodies(*fields) -> list:
    """The unusable bodies of a read that takes an object, and `fields`, objects without
    what the tool uses."""
    return NOT_AN_OBJECT + [
        pytest.param(json.dumps(body).encode(), "wrong_field", id=f"field-{i}")
        for i, body in enumerate(({}, *fields))
    ]


def _body(body: bytes | str) -> bytes:
    return past_the_parser_here(deep_object).encode() if body == DEEP else body


@pytest.mark.parametrize("tool", list(CALLS))
async def test_every_tool_works_on_the_answers_the_services_send(tool):
    """The control: a failure below is the bad body's, not the harness's."""
    result, dispatcher = await _call(Peers(), tool)
    assert result["is_error"] is False, result
    assert "answer_unreadable" not in result["content"]
    assert dispatcher.call_log[0].error is None


def test_the_table_names_every_tool():
    names = {d["name"] for d in tools.TOOL_DEFINITIONS + tools.WRITE_TOOL_DEFINITIONS}
    assert set(CALLS) == names


# --- a read tool whose answer cannot be used (AI-TOOL-18) ---------------------------------

BAD_DEVICES = ({"id": OTHER, "name": MARKER}, {"id": 5}, {"name": MARKER})


def _wrong_ids(row: dict) -> tuple[dict, ...]:
    """An otherwise usable record with another id, an id of another type, or no id."""
    return ({**row, "id": OTHER}, {**row, "id": 5}, {**row, "id": [row["id"]]}, _without(row, "id"))


BAD_READS = [
    ("get_device", "device", BAD_DEVICES),
    ("get_device_config_schema", "device", BAD_DEVICES),
    (
        "get_device_config_schema",
        "device",
        (_without(DEVICE_ROW, "template_id"), {**DEVICE_ROW, "template_id": 5}),
    ),
    (
        "get_device_config_schema",
        "template",
        (
            _without(TEMPLATE_ROW, "connection_type"),
            {**TEMPLATE_ROW, "connection_type": [MARKER]},
            *_wrong_ids(TEMPLATE_ROW),
        ),
    ),
    ("list_device_config_history", "listing", ({"items": None}, {"items": MARKER})),
    ("list_executions_for_reservation", "runs", ({"items": None}, {"items": {MARKER: 1}})),
    (
        "find_path",
        "path",
        (
            _without(PATH, "reachable"),
            {**PATH, "reachable": "true"},
            _without(PATH, "hop_count"),
            {**PATH, "hop_count": True},
            {**PATH, "paths": MARKER},
            {**PATH, "paths": [MARKER]},
            {**PATH, "paths": [[MARKER]]},
        ),
    ),
]
BAD_READ_CASES = [
    pytest.param(tool, read, *case.values, id=f"{i}-{tool}-{read}-{case.id}")
    for i, (tool, read, fields) in enumerate(BAD_READS)
    for case in _bodies(*fields)
] + [
    pytest.param("get_device_ports", "ports", body, reason, id=f"ports-{name}")
    for name, body, reason in (
        ("html", f"<p>{MARKER}".encode(), "not_json"),
        ("deep", DEEP, "too_deep"),
        ("null", b"null", "wrong_type"),
        ("string", json.dumps(MARKER).encode(), "wrong_type"),
        ("empty-object", b"{}", "wrong_type"),
        ("object", json.dumps({"items": [PORT_ROW]}).encode(), "wrong_type"),
        ("item", json.dumps([PORT_ROW, MARKER]).encode(), "wrong_field"),
    )
]


@pytest.mark.parametrize("tool,read,body,reason", BAD_READ_CASES)
async def test_a_read_that_cannot_be_used_is_one_fixed_sentence(caplog, tool, read, body, reason):
    """Never `tool failed`, never an empty list or record, never "not found"."""
    result, dispatcher = await _call(Peers(**{read: _body(body)}), tool)
    text = (
        f"{tool} could not read what another HERD service answered ({reason}); what was asked "
        "is not known, so never report it as empty, missing, or not found"
    )
    assert result == {"content": {"is_error": True, "message": text}, "is_error": True}
    assert dispatcher.call_log[0].error == text
    (record,) = [r for r in caplog.records if r.getMessage() == "ai_tool_call_failed"]
    assert (record.tool, record.error_class, record.reason) == (
        tool,
        "UpstreamBodyUnusable",
        reason,
    )


@pytest.mark.parametrize(
    "body,reason",
    _bodies(
        *(
            {**ANSWERS["reservation"], "device_ids": device_ids}
            for device_ids in (None, [5], [MARKER])
        ),
        *_wrong_ids(ANSWERS["reservation"]),
    ),
)
@pytest.mark.parametrize("tool", ["get_device", "propose_config_change", "schedule_config_apply"])
async def test_an_unreadable_device_list_refuses_the_call(caplog, tool, body, reason):
    """AI-TOOL-11: no request follows the device list's."""
    peers = Peers(reservation=_body(body))
    result, dispatcher = await _call(peers, tool)
    assert result["content"] == {"is_error": True, "message": DEVICE_SET_UNAVAILABLE_ERROR}
    assert peers.seen == ["reservation"]
    assert dispatcher.side_effects == []
    (record,) = [r for r in caplog.records if r.getMessage() == "ai_tool_device_scope_unavailable"]
    assert record.reason == reason


async def test_a_device_id_sent_as_a_number_is_no_device_of_the_reservation():
    """`str()` of an integer of 32 digits reads as a UUID; a JSON number is not one."""
    number = 10**31
    peers = Peers(reservation=json.dumps({"id": RESERVATION, "device_ids": [number]}).encode())
    result, _ = await _call(peers, "get_device", device_id=str(uuid.UUID(str(number))))
    assert result["content"]["message"] == DEVICE_SET_UNAVAILABLE_ERROR


@pytest.mark.parametrize("body,reason", _bodies())
async def test_an_unreadable_listing_does_not_say_what_was_applied(caplog, body, reason):
    """AI-TOOL-5: its own fixed sentence, for a body of any shape."""
    result, _ = await _call(Peers(listing=_body(body)), "get_device_current_config")
    assert result["content"] == {
        "is_error": True,
        "message": tools.CURRENT_VERSION_UNKNOWN_ERROR,
    }
    if body != b"{}":
        assert [r.reason for r in caplog.records if hasattr(r, "read")] == [reason]


@pytest.mark.parametrize(
    "body,reason", _bodies({"config": MARKER}, *_wrong_ids(ANSWERS["version"]))
)
async def test_an_unreadable_version_is_the_withheld_result(body, reason):
    """AI-TOOL-12: the version's metadata from the listing, and no configuration."""
    result, _ = await _call(Peers(version=_body(body)), "get_device_current_config")
    assert result["is_error"] is False
    assert result["content"] == {
        "has_config": True,
        "redacted": True,
        "note": tools.CONFIG_WITHHELD_NOTE,
        "config_withheld": True,
        "id": VERSION,
    }


@pytest.mark.parametrize(
    "body,reason",
    _bodies(
        {"source": "driver", "schema": MARKER},
        {"source": "driver", "schema": {"properties": [MARKER]}},
    ),
)
async def test_an_unreadable_published_schema_is_the_built_in_one(body, reason):
    """AI-TOOL-7: the read fails open by its rule."""
    result, _ = await _call(Peers(schema=_body(body)), "get_device_config_schema")
    assert result["is_error"] is False
    assert result["content"]["source"] == "registry"
    assert "hostname" in result["content"]["allowed_keys"]


@pytest.mark.parametrize("driver_id", [None, 5, MARKER])
async def test_a_driver_id_that_is_no_uuid_asks_for_no_schema(driver_id):
    peers = Peers(template=json.dumps({**TEMPLATE_ROW, "driver_id": driver_id}).encode())
    result, _ = await _call(peers, "get_device_config_schema")
    assert result["content"]["source"] == "registry"
    assert "schema" not in peers.seen


async def test_a_template_with_no_driver_is_an_answer():
    template = {**TEMPLATE_ROW, "connection_type": None, "driver_id": None}
    result, _ = await _call(
        Peers(template=json.dumps(template).encode()), "get_device_config_schema"
    )
    assert result["is_error"] is False
    assert result["content"]["source"] == "none"


# --- the template a field_data or a payload is checked against -----------------------------

BAD_SECTIONS = [
    None,
    {},
    MARKER,
    [MARKER],
    [{"name": "a"}],
    [{"name": "a", "fields": None}],
    [{"name": "a", "fields": {MARKER: 1}}],
    [{"name": "a", "fields": [MARKER]}],
    [{"name": "a", "fields": [{"type": "password"}]}],
    [{"name": "a", "fields": [{"key": "", "type": "password"}]}],
    [{"name": "a", "fields": [{"key": 5, "type": "password"}]}],
    [*SECTIONS, {"name": "b"}],
]


def _bad_templates(template_type: str) -> list:
    row = {**TEMPLATE_ROW, "template_type": template_type}
    return _bodies(
        {"template_type": template_type},
        _without(row, "sections"),
        *({**row, "sections": sections} for sections in BAD_SECTIONS),
        *_wrong_ids(row),
    )


@pytest.mark.parametrize("tool", ["get_device", "get_device_ports"])
@pytest.mark.parametrize("body,reason", _bad_templates("device") + _bad_templates("dynamic"))
async def test_a_template_that_cannot_be_read_empties_field_data(caplog, tool, body, reason):
    """AI-TOOL-4, on either type of template; the rest of the record is answered."""
    result, _ = await _call(Peers(template=_body(body)), tool)
    assert result["is_error"] is False
    row = result["content"][0] if tool == "get_device_ports" else result["content"]
    assert row["field_data"] == {}
    assert row["name"] in ("sw-a", "p1")
    (record,) = [r for r in caplog.records if r.getMessage() == "tools_template_fetch_failed"]
    assert (record.error_class, record.reason) == ("UpstreamBodyUnusable", reason)


@pytest.mark.parametrize("tool", ["get_device", "get_device_ports"])
@pytest.mark.parametrize("template_type", ["device", "dynamic"])
async def test_a_template_without_a_section_empties_field_data(tool, template_type):
    """AI-TOOL-4: an answer whose `sections` is `[]` is not one the tool can check a key
    against."""
    template = {**TEMPLATE_ROW, "template_type": template_type, "sections": []}
    result, _ = await _call(Peers(template=json.dumps(template).encode()), tool)
    assert result["is_error"] is False
    row = result["content"][0] if tool == "get_device_ports" else result["content"]
    assert row["field_data"] == {}


@pytest.mark.parametrize("tool,read", [("get_device", "device"), ("get_device_ports", "ports")])
@pytest.mark.parametrize("changed", [{"template_id": 5}, {"field_data": [{"pw": MARKER}]}])
async def test_a_row_that_cannot_be_checked_has_its_field_data_emptied(tool, read, changed):
    row = {**(DEVICE_ROW if read == "device" else PORT_ROW), **changed}
    peers = Peers(**{read: json.dumps([row] if read == "ports" else row).encode()})
    result, _ = await _call(peers, tool)
    assert result["is_error"] is False
    answered = result["content"][0] if read == "ports" else result["content"]
    assert answered["field_data"] == {}
    assert "template" not in peers.seen


UNREADABLE = "could not load device template; refusing to write"


async def _refused_before_the_write(peers: Peers, payload: dict) -> str:
    result, dispatcher = await _call(peers, "propose_config_change", config_payload=payload)
    assert result["is_error"] is True
    assert peers.writes == []
    assert dispatcher.side_effects == []
    return result["content"]["message"]


@pytest.mark.parametrize("payload", [{"vlan": 3}, {"pw": "x"}, {}])
@pytest.mark.parametrize("body,reason", _bad_templates("device"))
async def test_no_write_without_a_template_to_check_the_fields_against(body, reason, payload):
    """AI-WRITE-2: refused whatever the payload holds, with no write request."""
    peers = Peers(template=_body(body))
    assert await _refused_before_the_write(peers, payload) == UNREADABLE


@pytest.mark.parametrize("payload", [{"vlan": 3}, {"pw": "x"}, {}])
@pytest.mark.parametrize("template_type", ["device", "dynamic"])
async def test_a_template_without_a_section_refuses_with_no_write_request(template_type, payload):
    """AI-WRITE-2: an answer whose `sections` is `[]` is not one the tool can check fields
    against."""
    template = {**TEMPLATE_ROW, "template_type": template_type, "sections": []}
    peers = Peers(template=json.dumps(template).encode())
    assert await _refused_before_the_write(peers, payload) == UNREADABLE
    assert "template" in peers.seen


@pytest.mark.parametrize(
    "body,reason",
    _bodies(
        *BAD_DEVICES,
        _without(DEVICE_ROW, "template_id"),
        {**DEVICE_ROW, "template_id": ""},
        {**DEVICE_ROW, "template_id": 5},
        {**DEVICE_ROW, "template_id": MARKER},
    ),
)
async def test_no_write_when_the_device_does_not_name_its_template(body, reason):
    peers = Peers(device=_body(body))
    assert await _refused_before_the_write(peers, {"vlan": 3}) == UNREADABLE
    assert "template" not in peers.seen


async def test_no_write_for_a_device_without_a_template():
    peers = Peers(device=json.dumps({**DEVICE_ROW, "template_id": None}).encode())
    message = await _refused_before_the_write(peers, {"vlan": 3})
    assert message == "the device has no template to check the payload against; refusing to write"


@pytest.mark.parametrize(
    "sections",
    [
        [{"name": "a", "fields": []}],
        [{"name": "a", "fields": [{"key": "vlan", "type": "number"}]}],
    ],
    ids=["a section without fields", "no password field"],
)
async def test_a_template_that_was_read_and_refuses_nothing_lets_the_write_through(sections):
    """The honest path of AI-WRITE-2."""
    template = {**TEMPLATE_ROW, "sections": sections}
    peers = Peers(template=json.dumps(template).encode())
    result, dispatcher = await _call(peers, "propose_config_change")
    assert result["content"]["validation"] == "ok"
    assert peers.writes == ["create"]
    assert len(dispatcher.side_effects) == 1


# A template field key and a payload key that differ only by case, by either comparison
# of `any_case_match`: `str.upper` joins the dotless i, `str.casefold` the Kelvin sign.
SAME_KEY = [("pw", "PW"), ("Pw", "pW"), ("pin", "p\u0131n"), ("key", "\u212aey")]


def _password_template(key: str) -> bytes:
    fields = [{"key": key, "type": "password"}, {"key": "vlan", "type": "number"}]
    return json.dumps({**TEMPLATE_ROW, "sections": [{"name": "a", "fields": fields}]}).encode()


@pytest.mark.parametrize("field_key,payload_key", SAME_KEY)
@pytest.mark.parametrize(
    "nest",
    [
        lambda part: part,
        lambda part: {"vlan": 3, "snmp": part},
        lambda part: {"users": [{"list": [part]}]},
    ],
    ids=["top level", "nested", "in lists"],
)
async def test_a_payload_key_is_compared_without_regard_to_case(field_key, payload_key, nest):
    """AI-WRITE-2: refused, naming the key as the payload has it, with no write request."""
    peers = Peers(template=_password_template(field_key))
    message = await _refused_before_the_write(peers, nest({payload_key: "x"}))
    assert message == f"refusing to write password-typed fields: {[payload_key]}"


@pytest.mark.parametrize("payload_key", ["pw2", "p_w", "p", "Vlan", "xPW"])
async def test_a_payload_key_that_differs_by_more_than_case_is_written(payload_key):
    peers = Peers(template=_password_template("pw"))
    payload = {payload_key: 1, "nested": [{payload_key: 1}]}
    result, _ = await _call(peers, "propose_config_change", config_payload=payload)
    assert result["content"]["validation"] == "ok"
    assert peers.writes == ["create"]


# --- the text of a refusal (AI-WRITE-6) ---------------------------------------------------

REFUSALS = [("propose_config_change", "create", 422)] + [
    ("schedule_config_apply", "schedule", status) for status in (403, 409, 422)
]


async def _refusal(tool: str, write: str, status: int, content: bytes) -> str:
    peers = Peers(**{write: httpx.Response(status, content=content)})
    result, dispatcher = await _call(peers, tool)
    assert dispatcher.side_effects == []
    if tool == "propose_config_change":
        assert result["is_error"] is False
        assert result["content"]["validation"] == "errors"
        return result["content"]["detail"]
    assert result["is_error"] is True
    return result["content"]["message"]


@pytest.mark.parametrize("tool,write,status", REFUSALS)
@pytest.mark.parametrize(
    "detail,text",
    [
        ("vlan must be at most 4094", "vlan must be at most 4094"),
        ({"error": "code", "message": "in words"}, "in words"),
        (
            [
                {"type": "t", "loc": ["body", "config"], "msg": "too deep", "input": MARKER},
                {"type": "t", "loc": ["body", 0], "msg": "bad", "ctx": {"x": MARKER}},
            ],
            "body.config: too deep; body.0: bad",
        ),
    ],
    ids=["text", "message", "validation-list"],
)
async def test_a_refusal_is_relayed_in_the_words_written_for_a_person(
    tool, write, status, detail, text
):
    assert await _refusal(tool, write, status, json.dumps({"detail": detail}).encode()) == text


@pytest.mark.parametrize("tool,write,status", REFUSALS)
@pytest.mark.parametrize(
    "form",
    [
        lambda text: text,
        lambda text: {"message": text},
        lambda text: [{"loc": ["b"], "msg": text[3:]}],
    ],
    ids=["text", "message", "validation-list"],
)
async def test_a_refusal_is_cut_to_the_bound(tool, write, status, form):
    """AI-WRITE-6: 1000 characters are relayed whole, and one more is cut to 1000."""
    whole = "b: " + "x" * 997
    for text, shown in ((whole, whole), (whole + "x", whole[:997] + "...")):
        body = json.dumps({"detail": form(text)}).encode()
        assert await _refusal(tool, write, status, body) == shown


@pytest.mark.parametrize("tool,write,status", REFUSALS)
@pytest.mark.parametrize(
    "body,reason",
    _bodies(
        {"detail": None},
        {"detail": "  "},
        {"detail": 5},
        {"detail": {"error": MARKER}},
        {"detail": {"message": [MARKER]}},
        {"detail": []},
        {"detail": [MARKER]},
        {"detail": [{"loc": MARKER, "msg": "m"}]},
        {"detail": [{"loc": ["body"], "msg": {MARKER: 1}}]},
        {"detail": [{"loc": ["body", {"input": "RAW"}], "msg": "m"}]},
        {"detail": [{"loc": ["body", True], "msg": "m"}]},
    ),
)
async def test_a_refusal_that_cannot_be_read_is_fixed_words_and_the_status(
    caplog, tool, write, status, body, reason
):
    assert await _refusal(tool, write, status, _body(body)) == (
        f"inventory refused this (HTTP {status}) and its reason could not be read ({reason})"
    )
    (record,) = [r for r in caplog.records if r.getMessage() == "ai_tool_answer_unreadable"]
    assert (record.read, record.reason, record.status_code) == ("refusal", reason, status)


# --- a write whose answer cannot be read (AI-WRITE-5) -------------------------------------


@pytest.mark.parametrize(
    "body,reason",
    _bodies(
        {"version_number": 2},
        {"id": VERSION},
        {"id": 5, "version_number": 2},
        {"id": MARKER, "version_number": 2},
        {"id": VERSION, "version_number": MARKER},
        {"id": VERSION, "version_number": True},
        {"id": VERSION, "version_number": 0},
    ),
)
async def test_a_stored_version_whose_answer_cannot_be_read_is_reported_as_done(
    caplog, body, reason
):
    peers = Peers(create=_body(body))
    result, dispatcher = await _call(peers, "propose_config_change")
    assert result["is_error"] is False
    assert dispatcher.call_log[0].error is None
    assert result["content"] == {
        "validation": "ok",
        "version_id": None,
        "version_number": None,
        "answer_unreadable": reason,
        "note": tools.VERSION_STORED_UNREAD_NOTE,
    }
    assert dispatcher.side_effects == [
        {
            "device_id": DEVICE,
            "version_id": None,
            "version_number": None,
        }
    ]
    (record,) = [r for r in caplog.records if r.getMessage() == "ai_tool_answer_unreadable"]
    assert (record.read, record.reason) == ("created_config_version", reason)


@pytest.mark.parametrize(
    "body,reason",
    _bodies(
        _without(JOB_ROW, "id"),
        {**JOB_ROW, "id": None},
        {**JOB_ROW, "id": 5},
        {**JOB_ROW, "id": MARKER},
    ),
)
async def test_a_scheduled_dry_run_whose_answer_cannot_be_read_is_reported_as_done(
    caplog, body, reason
):
    """The job's id and status are not known; its mode and time are the ones asked for."""
    peers = Peers(schedule=_body(body))
    result, dispatcher = await _call(peers, "schedule_config_apply")
    assert result["is_error"] is False
    assert dispatcher.call_log[0].error is None
    (effect,) = dispatcher.side_effects
    asked_for = effect.pop("scheduled_for")
    assert effect == {
        "job_id": None,
        "version_id": VERSION,
        "device_id": DEVICE,
        "dry_run": True,
    }
    assert result["content"] == {
        "job_id": None,
        "dry_run": True,
        "scheduled_for": asked_for,
        "status": None,
        "answer_unreadable": reason,
        "note": tools.DRY_RUN_SCHEDULED_UNREAD_NOTE,
    }
    (record,) = [r for r in caplog.records if r.getMessage() == "ai_tool_answer_unreadable"]
    assert (record.read, record.reason) == ("scheduled_apply_job", reason)


@pytest.mark.parametrize(
    "field,value",
    [
        ("status", None),
        ("status", [MARKER]),
        ("dry_run", None),
        ("dry_run", "true"),
        ("scheduled_for", None),
        ("scheduled_for", MARKER),
        ("scheduled_for", 5),
        ("scheduled_for", "2027-01-01T00:00:00+05:30:15"),
        ("status", "absent"),
        ("dry_run", "absent"),
        ("scheduled_for", "absent"),
    ],
)
async def test_a_job_whose_id_is_known_keeps_it_whatever_else_cannot_be_used(caplog, field, value):
    """A `status` that cannot be used is null, a mode or a time the one asked for, and
    every other field is the answer's."""
    job = _without(JOB_ROW, field) if value == "absent" else {**JOB_ROW, field: value}
    result, dispatcher = await _call(
        Peers(schedule=json.dumps(job).encode()), "schedule_config_apply"
    )
    assert result["is_error"] is False
    (effect,) = dispatcher.side_effects
    assert (effect["job_id"], effect["dry_run"]) == (JOB, True)
    expected = {**_without(JOB_ROW, "id"), "job_id": JOB}
    if field == "status":
        expected["status"] = None
    if field == "scheduled_for":
        expected["scheduled_for"] = effect["scheduled_for"]
        assert effect["scheduled_for"] != "2027-01-01T00:00:00+00:00"
    else:
        assert effect["scheduled_for"] == "2027-01-01T00:00:00+00:00"
    assert result["content"] == expected
    (record,) = [r for r in caplog.records if r.getMessage() == "ai_tool_answer_unreadable"]
    assert (record.read, record.reason) == ("scheduled_apply_job", "wrong_field")


@pytest.mark.parametrize(
    "note,tool",
    [
        (tools.VERSION_STORED_UNREAD_NOTE, "propose_config_change"),
        (tools.DRY_RUN_SCHEDULED_UNREAD_NOTE, "schedule_config_apply"),
    ],
)
def test_the_note_says_the_write_is_done_and_not_to_repeat_it(note, tool):
    assert f"do not call {tool} again for it" in note
    assert "Tell the user" in note
    assert "fail" not in note


WRITE_CALLS = [("propose_config_change", "create"), ("schedule_config_apply", "schedule")]


def test_every_write_tool_has_its_outcome_words_and_its_cases():
    assert set(tools.WRITE_SUBJECTS) == set(WRITE_TOOL_NAMES) == {t for t, _ in WRITE_CALLS}


@pytest.mark.parametrize("tool,write", WRITE_CALLS)
@pytest.mark.parametrize(
    "answer,cause",
    [
        (httpx.ReadTimeout, "ReadTimeout"),
        (httpx.WriteTimeout, "WriteTimeout"),
        (httpx.ReadError, "ReadError"),
        (httpx.RemoteProtocolError, "RemoteProtocolError"),
        (httpx.LocalProtocolError, "LocalProtocolError"),
        (httpx.WriteError, "WriteError"),
        (httpx.CloseError, "CloseError"),
        (httpx.ProxyError, "ProxyError"),
        (httpx.DecodingError, "DecodingError"),
        (500, "HTTP 500"),
        (502, "HTTP 502"),
        (504, "HTTP 504"),
        (303, "HTTP 303"),
    ],
)
async def test_a_write_nobody_confirmed_is_said_to_be_unknown(tool, write, answer, cause):
    """Neither done nor failed: the tool cannot tell, and says so."""
    if isinstance(answer, int):
        answer = httpx.Response(answer, text=MARKER)
    peers = Peers(**{write: answer})
    result, dispatcher = await _call(peers, tool)
    message = result["content"]["message"]
    what, where = tools.WRITE_SUBJECTS[tool]
    assert result["is_error"] is True
    assert message.startswith(
        f"inventory did not confirm this {tool} call ({cause}), so it is not known whether {what}."
    )
    assert "Do not repeat the call" in message and where in message
    assert peers.writes == [write]
    assert dispatcher.side_effects == []
    assert dispatcher.unknown_writes == [tool]


@pytest.mark.parametrize("tool,write", WRITE_CALLS)
@pytest.mark.parametrize(
    "answer,message",
    [
        (httpx.ConnectError, "upstream service unreachable (ConnectError)"),
        (httpx.ConnectTimeout, "upstream service unreachable (ConnectTimeout)"),
        (httpx.PoolTimeout, "upstream service unreachable (PoolTimeout)"),
        (httpx.UnsupportedProtocol, "upstream service unreachable (UnsupportedProtocol)"),
        (503, "upstream service answered HTTP 503"),
        (404, "upstream service answered HTTP 404"),
    ],
)
async def test_a_write_that_did_not_land_keeps_its_plain_failure(tool, write, answer, message):
    if isinstance(answer, int):
        answer = httpx.Response(answer, text=MARKER)
    result, dispatcher = await _call(Peers(**{write: answer}), tool)
    assert result["content"] == {"is_error": True, "message": message}
    assert dispatcher.side_effects == []
    assert dispatcher.unknown_writes == []


@pytest.mark.parametrize("tool,write", WRITE_CALLS)
@pytest.mark.parametrize("status", [201, 403, 409, 422])
async def test_an_answered_write_is_not_one_of_unknown_outcome(tool, write, status):
    """AI-WRITE-7: a write inventory took is a side effect and one it refused is nothing."""
    bad = {} if status == 201 else {write: httpx.Response(status, json={"detail": "no"})}
    peers = Peers(**bad)
    _, dispatcher = await _call(peers, tool)
    assert peers.writes == [write]
    (record,) = dispatcher.call_log
    assert (record.name, record.side_effect is not None) == (tool, status == 201)
    assert dispatcher.unknown_writes == []


@pytest.mark.parametrize("error", [ssl.SSLError, RuntimeError, OSError])
@pytest.mark.parametrize("tool,write", WRITE_CALLS)
async def test_a_send_that_fails_with_any_other_exception_is_unknown_too(
    caplog, tool, write, error
):
    """AI-WRITE-5, AI-WRITE-7: the client passes some failures on as they are, a broken TLS
    record of the answer among them, and inventory may have the request by then."""
    peers = Peers()

    def inventory(request: httpx.Request) -> httpx.Response:
        answer = peers(request)
        if _read_of(request) == write:
            raise error(MARKER)
        return answer

    result, dispatcher = await _call(inventory, tool)
    what, _ = tools.WRITE_SUBJECTS[tool]
    assert result["content"]["message"].startswith(
        f"inventory did not confirm this {tool} call ({error.__name__}), "
        f"so it is not known whether {what}."
    )
    assert peers.writes == [write]
    assert (dispatcher.side_effects, dispatcher.unknown_writes) == ([], [tool])
    (record,) = [r for r in caplog.records if r.getMessage() == "ai_tool_call_failed"]
    assert (record.tool, record.error_class) == (tool, error.__name__)


@pytest.mark.parametrize("tool,write", WRITE_CALLS)
async def test_a_write_carries_the_callers_token(tool, write):
    peers, sent = Peers(), []

    def inventory(request: httpx.Request) -> httpx.Response:
        if _read_of(request) == write:
            sent.append(request.headers.get("Authorization"))
        return peers(request)

    await _call(inventory, tool)
    assert sent == ["Bearer t"]


@pytest.mark.parametrize(
    "tool,url,changed,cause",
    [
        (
            "propose_config_change",
            "http://inventory",
            {"config_payload": {"vlan": float("nan")}},
            "ValueError",
        ),
        ("schedule_config_apply", "http://inventory:port", {}, "InvalidURL"),
    ],
    ids=["payload", "url"],
)
async def test_a_request_that_cannot_be_built_was_never_sent(
    monkeypatch, tool, url, changed, cause
):
    """AI-WRITE-7: it is built before the call counts as one that may have been sent."""
    monkeypatch.setattr(settings, "inventory_service_url", url)
    peers = Peers()
    result, dispatcher = await _call(peers, tool, **changed)
    assert result["content"] == {"is_error": True, "message": f"tool failed ({cause})"}
    assert peers.writes == []
    assert (dispatcher.side_effects, dispatcher.unknown_writes) == ([], [])


@pytest.mark.parametrize("tool,write", WRITE_CALLS)
@pytest.mark.parametrize("lands", [0, 1])
async def test_a_write_that_lands_leaves_another_of_its_tool_unknown(tool, write, lands):
    """AI-WRITE-7: two calls of one tool are in flight together; one lands, and only then
    does the other lose its answer."""
    peers, sent, landed = Peers(), [], asyncio.Event()
    both, held_together = asyncio.Event(), []

    async def inventory(request: httpx.Request) -> httpx.Response:
        answer = peers(request)
        if _read_of(request) != write:
            return answer
        turn = len(sent)
        sent.append(turn)
        if len(sent) == 2:
            held_together.extend(dispatcher.unknown_writes)
            both.set()
        await both.wait()
        if turn == lands:
            return answer
        await landed.wait()
        raise httpx.ReadTimeout(MARKER, request=request)

    async with ToolDispatcher(
        token="t",
        reservation_id=uuid.UUID(RESERVATION),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(inventory)),
    ) as dispatcher:
        calls = [
            asyncio.create_task(dispatcher.dispatch(tool, dict(CALLS[tool]))) for _ in range(2)
        ]
        await calls[lands]
        while_other_waits = list(dispatcher.unknown_writes)
        landed.set()
        await asyncio.gather(*calls)
    assert held_together == [tool, tool]
    assert while_other_waits == dispatcher.unknown_writes == [tool]
    assert [r.outcome_unknown for r in dispatcher.call_log] == [lands == 1, lands == 0]
    assert [r.side_effect is not None for r in dispatcher.call_log] == [lands == 0, lands == 1]


LOST = {
    "no-answer": httpx.ReadTimeout,
    "no-connection": httpx.ConnectError,
    "500": 500,
    "502": 502,
    "503": 503,
    "empty": b"",
    "foreign": b'{"message": "hello"}',
    "a-list": b"[]",
    "html": b"<html></html>",
}
# What a write did when its own answer is lost: it landed, nobody knows, or neither.
WRITE_DID = {
    "no-answer": "unknown",
    "no-connection": "nothing",
    "500": "unknown",
    "502": "unknown",
    "503": "nothing",
    **dict.fromkeys(("empty", "foreign", "a-list", "html"), "landed"),
}


@pytest.mark.parametrize("lost", LOST)
@pytest.mark.parametrize("tool", CALLS)
async def test_the_record_says_what_a_call_did_whichever_of_its_answers_is_lost(tool, lost):
    """AI-WRITE-8, over every request of every tool: a call whose read is lost changed
    nothing, and sent no write; one whose write's answer is lost did what can be known."""
    usable = Peers()
    await _call(usable, tool)
    for request in dict.fromkeys(usable.seen):
        answer = LOST[lost]
        if isinstance(answer, int):
            answer = httpx.Response(answer, text=MARKER)
        peers = Peers(**{request: answer})
        result, dispatcher = await _call(peers, tool)
        (record,) = dispatcher.call_log
        did = "landed" if record.side_effect is not None else "nothing"
        if record.outcome_unknown:
            assert did == "nothing", request
            did = "unknown"
        is_write = request in WRITES
        assert did == (WRITE_DID[lost] if is_write else "nothing"), request
        assert is_write or peers.writes == [], request
        assert result["is_error"] is (record.error is not None), request
        if is_write:
            assert result["is_error"] is (did != "landed"), request


async def test_a_call_still_closing_is_listed_with_the_time_it_has_taken():
    """AI-TURN-2: its own code has not run again when the turn is reported."""
    running = tools.ToolCallRecord("get_device", "", 0, started=time.monotonic() - 5)
    ended = tools.ToolCallRecord("get_device", "", 7)
    async with ToolDispatcher(token="t", reservation_id=uuid.UUID(RESERVATION)) as dispatcher:
        dispatcher.call_log.extend([running, ended])
    assert 5000 <= running.duration_ms < 60_000
    assert ended.duration_ms == 7


async def test_a_call_that_ended_keeps_its_time_when_the_turn_ends_later(monkeypatch):
    """AI-TURN-2: `duration_ms` is the call's own time, not the time to the turn's end."""
    async with ToolDispatcher(
        token="t",
        reservation_id=uuid.UUID(RESERVATION),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(Peers())),
    ) as dispatcher:
        await dispatcher.dispatch("get_device", dict(CALLS["get_device"]))
        (record,) = dispatcher.call_log
        took = record.duration_ms
        later = time.monotonic() + 3600
        monkeypatch.setattr(tools, "time", SimpleNamespace(monotonic=lambda: later))
    assert record.duration_ms == took


@pytest.mark.parametrize("tool,write", WRITE_CALLS)
async def test_a_write_in_flight_is_held_as_unknown_through_its_cancellation(tool, write):
    """AI-WRITE-7: the call is held from before its POST is awaited, so it is there
    while the POST waits, while the connection closes, and after the cancellation."""
    waiting, closing, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    peers = Peers()

    async def inventory(request: httpx.Request) -> httpx.Response:
        if _read_of(request) != write:
            return peers(request)
        waiting.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            closing.set()
            await closed.wait()
            raise

    async with ToolDispatcher(
        token="t",
        reservation_id=uuid.UUID(RESERVATION),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(inventory)),
    ) as dispatcher:
        call = asyncio.create_task(dispatcher.dispatch(tool, dict(CALLS[tool])))
        await waiting.wait()
        while_waiting = list(dispatcher.unknown_writes)
        call.cancel()
        await closing.wait()
        while_closing = list(dispatcher.unknown_writes)
        closed.set()
        with pytest.raises(asyncio.CancelledError):
            await call
    assert (while_waiting, while_closing) == ([tool], [tool])
    assert (dispatcher.side_effects, dispatcher.unknown_writes) == ([], [tool])
