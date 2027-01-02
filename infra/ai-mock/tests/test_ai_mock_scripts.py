"""The AI mock's scripts and request readers, as pure functions (issue #1408).

Every request here is built the way the ai-orchestrator's two providers build theirs
(Anthropic content blocks; OpenAI messages with `role=tool` results), read with the
mock's own reader, and answered by `reply_for`. Nothing here opens a socket.
"""

from __future__ import annotations

import dataclasses
import json

import ai_mock
import pytest

DEVICE = "11111111-2222-3333-4444-555555555555"
VERSION = "99999999-8888-7777-6666-555555555555"
TARGET = "22222222-3333-4444-5555-666666666666"


def _tool(name: str, schema: dict | None = None) -> dict:
    return {"name": name, "description": name, "input_schema": schema or {"type": "object"}}


def _anthropic(messages, tools=(), choice=None, system="") -> ai_mock.Conversation:
    body = {
        "model": "m",
        "max_tokens": 10,
        "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
        "messages": messages,
        "tools": list(tools),
    }
    if choice:
        body["tool_choice"] = {"type": "tool", "name": choice}
    return ai_mock.read_anthropic(body)


def _user(text: str) -> dict:
    return {"role": "user", "content": [{"type": "text", "text": text}]}


def _calls(*names: str, turn: int = 0) -> dict:
    return {
        "role": "assistant",
        "content": [
            {"type": "tool_use", "id": f"t{turn}_{i}", "name": n, "input": {}}
            for i, n in enumerate(names)
        ],
    }


def _results(*contents, turn: int = 0, errors=()) -> dict:
    return {
        "role": "user",
        "content": [
            {
                "type": "tool_result",
                "tool_use_id": f"t{turn}_{i}",
                "content": c if isinstance(c, str) else json.dumps(c),
                "is_error": i in errors,
            }
            for i, c in enumerate(contents)
        ],
    }


ASSISTANT_TOOLS = [
    _tool(n)
    for n in (
        "get_device",
        "get_device_config_schema",
        "propose_config_change",
        "schedule_config_apply",
        "search_docs",
        "read_doc",
        "find_path",
        "list_executions_for_reservation",
    )
]


def _assistant(*messages, tools=ASSISTANT_TOOLS):
    return ai_mock.reply_for(_anthropic(list(messages), tools=tools))


def _calls_of(reply: ai_mock.Reply) -> list[tuple[str, dict]]:
    return [(c.name, c.input) for c in reply.calls]


# --- propose_topology -------------------------------------------------------------


def _topology_tool(names=None) -> dict:
    template_name = {"type": "string"}
    if names is not None:
        template_name["enum"] = names
    return _tool(
        "propose_topology",
        {
            "type": "object",
            "properties": {
                "devices": {
                    "type": "array",
                    "items": {"type": "object", "properties": {"template_name": template_name}},
                }
            },
        },
    )


INVENTORY = (
    "Rules: ...\n\nAvailable device templates (template_name: available count):\n"
    "- b-switch (Acme X1): 0 available\n"
    "- c-router: 2 available\n"
    "- a-firewall (Acme (2) F1): 3 available\n"
)


def test_topology_takes_the_first_sorted_template_with_an_available_device():
    names = ["c-router", "b-switch", "a-firewall"]
    conversation = _anthropic(
        [_user("two routers")],
        tools=[_topology_tool(names)],
        choice="propose_topology",
        system=INVENTORY,
    )
    script, reply = ai_mock.reply_for(conversation)
    assert script == "propose_topology"
    assert reply.text is None
    [(name, tool_input)] = _calls_of(reply)
    assert name == "propose_topology"
    assert tool_input["devices"] == [{"role": "mock-device-1", "template_name": "a-firewall"}]
    assert tool_input["edges"] == []
    assert tool_input["purpose"] == "herd-ai-mock topology"


def test_topology_skips_a_template_with_none_available_and_one_not_listed():
    system = "- b-switch: 0 available\n- c-router: 1 available\n"
    conversation = _anthropic(
        [_user("x")],
        tools=[_topology_tool(["a-missing", "b-switch", "c-router"])],
        choice="propose_topology",
        system=system,
    )
    devices = ai_mock.reply_for(conversation)[1].calls[0].input["devices"]
    assert devices == [{"role": "mock-device-1", "template_name": "c-router"}]


def test_topology_without_an_enum_reads_the_names_from_the_system_prompt():
    conversation = _anthropic(
        [_user("x")], tools=[_topology_tool()], choice="propose_topology", system=INVENTORY
    )
    devices = ai_mock.reply_for(conversation)[1].calls[0].input["devices"]
    assert devices == [{"role": "mock-device-1", "template_name": "a-firewall"}]


WINDOWED_INVENTORY = (
    "Rules: ...\n\nAvailable device templates (template_name: available count):\n"
    "Available means free for the whole requested window, "
    "2030-05-01T10:00:00+00:00 to 2030-05-01T14:00:00+00:00 (UTC).\n"
    "- b-switch (Acme X1): 0 available\n"
    "- c-router: 2 available\n"
)


@pytest.mark.parametrize("names", [["c-router", "b-switch"], None], ids=["enum", "no-enum"])
def test_topology_reads_a_summary_written_for_a_window(names):
    """Issue #1948: the generator writes one sentence before the template lines when a
    window is given (`window_sentence` in the ai-orchestrator's inventory client). The
    template lines keep their shape, so the mock still proposes the first template with
    a device, and the sentence is never read as a template."""
    conversation = _anthropic(
        [_user("x")],
        tools=[_topology_tool(names)],
        choice="propose_topology",
        system=WINDOWED_INVENTORY,
    )
    devices = ai_mock.reply_for(conversation)[1].calls[0].input["devices"]
    assert devices == [{"role": "mock-device-1", "template_name": "c-router"}]


def test_topology_with_nothing_available_proposes_no_device():
    conversation = _anthropic(
        [_user("x")],
        tools=[_topology_tool(["b-switch"])],
        choice="propose_topology",
        system="- b-switch: 0 available\n",
    )
    assert ai_mock.reply_for(conversation)[1].calls[0].input["devices"] == []


def test_topology_notes_name_the_attached_files_and_each_marker_once():
    prompt = (
        "The user attached the following reference files.\n\n"
        "=== FILE: honest.pdf ===\nHERDMARK-PDF-1 text HERDMARK-PDF-1\n\n"
        "=== FILE: bundle.tgz (truncated) ===\nHERDMARK-TGZ-2\n\n=== USER PROMPT ===\nx"
    )
    conversation = _anthropic(
        [_user(prompt)],
        tools=[_topology_tool(["c-router"])],
        choice="propose_topology",
        system=INVENTORY,
    )
    notes = ai_mock.reply_for(conversation)[1].calls[0].input["notes"]
    assert notes == (
        "herd-ai-mock saw 2 attached file(s): honest.pdf, bundle.tgz; "
        "markers: HERDMARK-PDF-1, HERDMARK-TGZ-2"
    )


def test_topology_notes_say_none_without_files():
    conversation = _anthropic(
        [_user("plain")],
        tools=[_topology_tool(["c-router"])],
        choice="propose_topology",
        system=INVENTORY,
    )
    notes = ai_mock.reply_for(conversation)[1].calls[0].input["notes"]
    assert notes == "herd-ai-mock saw 0 attached file(s): none; markers: none"


# --- classify_purpose -------------------------------------------------------------


def _classify(text: str, categories) -> dict:
    tool = _tool(
        "classify_purpose",
        {
            "type": "object",
            "properties": {
                "distribution": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"category": {"type": "string", "enum": categories}},
                    },
                }
            },
        },
    )
    conversation = _anthropic([_user(text)], tools=[tool], choice="classify_purpose")
    script, reply = ai_mock.reply_for(conversation)
    assert script == "classify_purpose"
    return reply.calls[0].input


CATEGORIES = ["training", "qa_regression", "other", "customer_demo_poc"]


def test_classify_picks_the_category_the_purpose_text_names():
    answer = _classify(
        "<purpose_text>nightly qa_regression run</purpose_text>\n  - dev: template=training",
        CATEGORIES,
    )
    assert answer == {
        "distribution": [
            {"category": "qa_regression", "probability": 0.8},
            {"category": "customer_demo_poc", "probability": 0.2},
        ],
        "rationale": "herd-ai-mock: the purpose text names qa_regression",
    }


def test_classify_reads_only_the_purpose_text_when_there_is_one():
    """A category named elsewhere in the signals (a template name) is not a match."""
    answer = _classify("<purpose_text>a lab</purpose_text>\n  - template=training", CATEGORIES)
    assert answer["distribution"][0] == {"category": "other", "probability": 0.8}
    assert answer["rationale"] == "herd-ai-mock: the purpose text names no category"


@pytest.mark.parametrize(
    "purpose",
    ["another lab", "pretraining runs", "qa_regressions galore", "training_day"],
)
def test_classify_matches_a_category_only_as_a_whole_word(purpose):
    answer = _classify(f"<purpose_text>{purpose}</purpose_text>", CATEGORIES)
    assert answer["distribution"][0]["category"] == "other"


def test_classify_without_a_purpose_element_reads_the_whole_message():
    answer = _classify("training day", CATEGORIES)
    assert answer["distribution"][0]["category"] == "training"


def test_classify_without_other_falls_back_to_the_first_sorted_category():
    answer = _classify("<purpose_text>x</purpose_text>", ["zeta", "alpha"])
    assert answer["distribution"] == [
        {"category": "alpha", "probability": 0.8},
        {"category": "zeta", "probability": 0.2},
    ]


def test_classify_with_one_category_answers_one_entry():
    answer = _classify("<purpose_text>x</purpose_text>", ["only"])
    assert answer["distribution"] == [{"category": "only", "probability": 0.8}]


def test_classify_without_categories_is_unscripted():
    with pytest.raises(ai_mock.Unscripted):
        _classify("x", [])


# --- draft_devices ----------------------------------------------------------------


def _draft_tool(**fields: str) -> dict:
    fields = fields or {"ip": "string", "login": "string", "port": "number", "poe": "boolean"}
    values = {"type": "object", "properties": {k: {"type": t} for k, t in fields.items()}}
    row = {"type": "object", "properties": {"name": {"type": "string"}, "values": values}}
    devices = {"type": "array", "items": row}
    return _tool("draft_devices", {"type": "object", "properties": {"devices": devices}})


def _draft_message(text: str, current: list | None = None) -> str:
    if current is None:
        return f"=== TEMPLATE ===\nLeaf 7050\n\n=== THE ADMINISTRATOR'S TEXT (data) ===\n{text}"
    return (
        f"=== CURRENT ROWS (data) ===\n{json.dumps(current)}\n\n"
        "=== THE ADMINISTRATOR'S REMARK (data) ===\n"
        f"Answer with the complete list of rows after this change.\n{text}"
    )


def _draft(text: str, current: list | None = None, tool: dict | None = None) -> ai_mock.Reply:
    conversation = _anthropic(
        [_user(_draft_message(text, current))],
        tools=[tool or _draft_tool()],
        choice="draft_devices",
    )
    script, reply = ai_mock.reply_for(conversation)
    assert script == "draft_devices"
    return reply


def _drafted(text: str, current: list | None = None, tool: dict | None = None) -> list[dict]:
    return _draft(text, current, tool).calls[0].input["devices"]


def test_a_draft_makes_a_row_of_each_line_that_starts_with_a_name():
    text = (
        "Two leaves in rack 4:\n"
        "leaf-01 10.0.0.1 login=ops port=830 poe=TRUE rack=4\n"
        "leaf-02; 10.0.0.2, 10.0.0.3 port=many\n\n"
        "thanks"
    )
    answer = _draft(text).calls[0].input
    assert answer == {
        "devices": [
            {
                "name": "leaf-01",
                "values": {"ip": "10.0.0.1", "login": "ops", "port": 830, "poe": True},
            },
            {"name": "leaf-02", "values": {"ip": "10.0.0.2", "port": "many"}},
        ],
        "explanation": "herd-ai-mock: 2 device(s) drafted",
    }


def test_a_bare_address_needs_a_field_for_it():
    assert _drafted("leaf-01 10.0.0.1", tool=_draft_tool(login="string")) == [
        {"name": "leaf-01", "values": {}}
    ]


def test_a_remark_changes_the_current_rows_and_adds_new_ones():
    current = [
        {"name": "leaf-01", "values": {"ip": "10.0.0.1", "login": "ops"}},
        {"name": "leaf-02", "values": {"ip": "10.0.0.2"}},
    ]
    assert _drafted("leaf-01 10.0.0.9\nleaf-03 10.0.0.3\nherd-ai-mock:drop leaf-02", current) == [
        {"name": "leaf-01", "values": {"ip": "10.0.0.9", "login": "ops"}},
        {"name": "leaf-03", "values": {"ip": "10.0.0.3"}},
    ]
    assert _drafted("looks good", current) == current


@pytest.mark.parametrize(
    ("directive", "values"),
    [
        ("without-values leaf-01", {}),
        ("hold-password leaf-01", {"ip": "10.0.0.1", "password": "herd-ai-mock-made-this-up"}),
        ("invent-value leaf-01", {"ip": ai_mock.INVENTED_VALUE}),
        ("without-values leaf-09", {"ip": "10.0.0.1"}),
        ("dance leaf-01", {"ip": "10.0.0.1"}),
    ],
)
def test_a_directive_spoils_the_row_it_names(directive, values):
    rows = _drafted(f"leaf-01 10.0.0.1\nleaf-02 10.0.0.2\nherd-ai-mock:{directive}")
    assert rows == [
        {"name": "leaf-01", "values": values},
        {"name": "leaf-02", "values": {"ip": "10.0.0.2"}},
    ]


@pytest.mark.parametrize(
    ("line", "seconds"),
    [
        ("", 0.0),
        ("herd-ai-mock:slow 1.5", 1.5),
        ("herd-ai-mock:slow 900", ai_mock.MAX_SLOW_SECONDS),
        ("herd-ai-mock:slow -2", 0.0),
        ("herd-ai-mock:slow soon", 0.0),
    ],
)
def test_a_slow_answer_waits_a_bounded_time(line, seconds):
    assert _draft(f"leaf-01\n{line}").delay_seconds == seconds


@pytest.mark.parametrize(("asked", "seconds"), [("2.5", 2.5), ("900", ai_mock.MAX_SLOW_SECONDS)])
def test_a_slow_assistant_answer_calls_no_tool(asked, seconds):
    question = _user(f"take your time\nherd-ai-mock:slow {asked}")
    script, reply = ai_mock.reply_for(_anthropic([question], tools=[_tool("a"), _tool("b")]))
    assert (script, reply.delay_seconds, reply.calls) == ("slow", seconds, [])
    assert reply.text == "herd-ai-mock answer: this answer took its time"


def test_a_draft_without_the_administrators_text_is_unscripted():
    conversation = _anthropic([_user("leaf-01")], tools=[_draft_tool()], choice="draft_devices")
    with pytest.raises(ai_mock.Unscripted):
        ai_mock.reply_for(conversation)


# --- map_columns --------------------------------------------------------------------

_FIELDS = [{"key": "ip", "label": "IP Address"}, {"key": "login", "label": "User"}]


def _map_tool(*keys: str) -> dict:
    entry = {"column": {"type": "integer"}, "field": {"type": "string", "enum": list(keys)}}
    fields = {"type": "array", "items": {"type": "object", "properties": entry}}
    return _tool("map_columns", {"type": "object", "properties": {"fields": fields}})


def _map(*headers: str, keys: tuple = ("ip", "login")) -> ai_mock.Reply:
    columns = [
        {"number": n, "header": header, "shapes": {"one word": 2}}
        for n, header in enumerate(headers, 1)
    ]
    message = (
        f"=== TEMPLATE FIELDS ===\n{json.dumps(_FIELDS)}\n\n"
        "=== COLUMNS OF THE TABLE (data) ===\nOne line for each column.\n"
        + "\n".join(json.dumps(column) for column in columns)
    )
    conversation = _anthropic([_user(message)], tools=[_map_tool(*keys)], choice="map_columns")
    script, reply = ai_mock.reply_for(conversation)
    assert script == "map_columns"
    return reply


def _pairs(reply: ai_mock.Reply) -> list[tuple[int, str]]:
    return [(entry["column"], entry["field"]) for entry in reply.calls[0].input["fields"]]


def test_a_header_equal_to_a_key_or_a_label_maps_its_column():
    reply = _map("Rack", "HOSTNAME", "ip address", "Login", "IP", "device")
    assert reply.calls[0].input == {
        "name_column": 2,
        "fields": [{"column": 3, "field": "ip"}, {"column": 4, "field": "login"}],
        "explanation": "herd-ai-mock: 2 column(s) mapped",
    }
    assert reply.delay_seconds == 0.0


def test_a_field_that_is_not_offered_and_a_table_without_a_name_are_left_open():
    reply = _map("IP", "Login", keys=("login",))
    assert _pairs(reply) == [(2, "login")]
    assert reply.calls[0].input["name_column"] is None


def test_a_table_without_headers_gets_no_mapping():
    answer = _map("Column 1", "Column 2").calls[0].input
    assert (answer["name_column"], answer["fields"]) == (None, [])


@pytest.mark.parametrize(
    ("directive", "pairs"),
    [
        ("map-twice", [(2, "ip"), (3, "ip")]),
        ("map-unknown", [(2, "ip"), (999, "ip")]),
        ("map-forbidden", [(2, "ip"), (3, "password")]),
        ("dance", [(2, "ip")]),
    ],
)
def test_a_directive_in_a_header_spoils_the_mapping(directive, pairs):
    reply = _map("name", "ip", f"herd-ai-mock:{directive}")
    assert _pairs(reply) == pairs and reply.calls[0].input["name_column"] == 1


def test_a_directive_drops_the_name_adds_a_value_or_waits():
    assert _map("name", "herd-ai-mock:no-name").calls[0].input["name_column"] is None
    answer = _map("name", "herd-ai-mock:add-values").calls[0].input
    assert answer["values"] == {"ip": ai_mock.INVENTED_VALUE}
    assert _map("name", "herd-ai-mock:slow 1.5", "ip").delay_seconds == 1.5


def test_a_mapping_without_columns_is_unscripted():
    conversation = _anthropic([_user("x")], tools=[_map_tool("ip")], choice="map_columns")
    with pytest.raises(ai_mock.Unscripted):
        ai_mock.reply_for(conversation)


# --- propose_template ---------------------------------------------------------------


def _propose(text: str) -> ai_mock.Reply:
    message = f"=== THE ADMINISTRATOR'S TEXT (data) ===\n{text}"
    conversation = _anthropic(
        [_user(message)], tools=[_tool("propose_template")], choice="propose_template"
    )
    script, reply = ai_mock.reply_for(conversation)
    assert script == "propose_template"
    return reply


def _proposed_fields(text: str) -> list[dict]:
    sections = _propose(text).calls[0].input["sections"]
    return [field for section in sections for field in section["fields"]]


def test_a_template_has_what_its_lines_name_and_nothing_else():
    reply = _propose(
        "A new switch, please.\n"
        "Vendor: Arista\nMODEL:  7050SX3 \npart number: DCS-7050\n"
        "field: IP address\n"
        "section: Login\n"
        "field: Enable Password\nfield: SSH port (number)\nfield: Speed = 10G | 25G\n"
        "name:\nfield of view: x"
    )
    [call] = reply.calls
    assert call.input == {
        "name": None,
        "vendor": "Arista",
        "model": "7050SX3",
        "part_number": "DCS-7050",
        "description": None,
        "sections": [
            {
                "name": "General",
                "fields": [
                    {
                        "key": "ip_address",
                        "label": "IP address",
                        "type": "string",
                        "required": False,
                        "options": None,
                    }
                ],
            },
            {
                "name": "Login",
                "fields": [
                    {
                        "key": "enable_password",
                        "label": "Enable Password",
                        "type": "password",
                        "required": False,
                        "options": None,
                    },
                    {
                        "key": "ssh_port",
                        "label": "SSH port",
                        "type": "number",
                        "required": False,
                        "options": None,
                    },
                    {
                        "key": "speed",
                        "label": "Speed",
                        "type": "dropdown",
                        "required": False,
                        "options": ["10G", "25G"],
                    },
                ],
            },
        ],
        "explanation": "herd-ai-mock: 4 field(s) proposed",
    }
    assert reply.delay_seconds == 0.0


def test_a_text_without_a_field_proposes_no_section():
    assert _propose("name: x").calls[0].input["sections"] == []


@pytest.mark.parametrize(
    ("directive", "changed"),
    [
        ("password-as-text", {"type": "string"}),
        ("add-secret", {"secret": False}),
        ("add-default", {"default": ai_mock.INVENTED_VALUE}),
    ],
)
def test_each_directive_changes_the_field_it_names(directive, changed):
    text = "field: Password\nfield: IP"
    first, second = _proposed_fields(text)
    assert _proposed_fields(f"{text}\nherd-ai-mock:{directive}") == [first | changed, second]


def test_the_directives_of_the_whole_template():
    answer = _propose("field: IP\nherd-ai-mock:add-driver").calls[0].input
    assert answer["driver"] and "driver" not in _propose("field: IP").calls[0].input
    many = _proposed_fields("field: IP\nherd-ai-mock:many-fields")
    assert len({field["key"] for field in many}) == len(many) == ai_mock.MANY_FIELDS == 61
    calls = _propose("field: IP\nherd-ai-mock:second-call").calls
    assert [call.name for call in calls] == ["propose_template"] * 2
    assert _propose("field: IP\nherd-ai-mock:slow 2.5").delay_seconds == 2.5


def test_a_second_call_is_only_a_templates():
    assert len(_draft("leaf-01\nherd-ai-mock:second-call").calls) == 1


def test_a_proposal_without_the_administrators_text_is_unscripted():
    conversation = _anthropic(
        [_user("x")], tools=[_tool("propose_template")], choice="propose_template"
    )
    with pytest.raises(ai_mock.Unscripted):
        ai_mock.reply_for(conversation)


# --- suggest_identity and the unscripted forced tools -----------------------------


def test_identity_names_the_template_as_the_model():
    conversation = _anthropic(
        [_user("<template_name> EX4300 </template_name>\n<template_description>d")],
        tools=[_tool("suggest_identity")],
        choice="suggest_identity",
    )
    assert ai_mock.reply_for(conversation)[1].calls[0].input == {
        "vendor": "HERD AI Mock",
        "model": "EX4300",
        "part_number": None,
        "confidence": "low",
        "reasoning": "herd-ai-mock: a fixed identity for every template",
    }


def test_identity_without_a_template_name_says_unknown():
    conversation = _anthropic(
        [_user("nothing")], tools=[_tool("suggest_identity")], choice="suggest_identity"
    )
    assert ai_mock.reply_for(conversation)[1].calls[0].input["model"] == "unknown"


@pytest.mark.parametrize(
    ("tools", "choice"),
    [
        ([_tool("summarize")], "summarize"),
        # Forced to a tool the request does not offer.
        ([_tool("propose_topology")], "suggest_identity"),
    ],
    ids=["unknown-tool", "tool-not-offered"],
)
def test_a_forced_tool_without_a_builder_is_unscripted(tools, choice):
    with pytest.raises(ai_mock.Unscripted):
        ai_mock.reply_for(_anthropic([_user("x")], tools=tools, choice=choice))


def test_a_request_with_no_tools_gets_the_plain_answer():
    script, reply = ai_mock.reply_for(_anthropic([_user("anything")]))
    assert (script, reply.text, reply.calls) == ("plain", ai_mock.PLAIN_ANSWER, [])


# --- The assistant scripts --------------------------------------------------------


def test_no_directive_answers_the_default_text_and_calls_nothing():
    script, reply = _assistant(_user("<question>\nWhat devices are here?\n</question>"))
    assert (script, reply.text, reply.calls) == ("assistant", ai_mock.DEFAULT_ANSWER, [])


def test_an_unknown_script_is_unscripted():
    with pytest.raises(ai_mock.Unscripted):
        _assistant(_user("herd-ai-mock:dance now"))


def test_the_last_directive_of_the_current_question_wins():
    first = _user(f"seed herd-ai-mock:dance\n<question>\nherd-ai-mock:read {DEVICE}\n</question>")
    assert _calls_of(_assistant(first)[1]) == [("get_device", {"device_id": DEVICE})]


def test_a_directive_in_an_earlier_turn_is_not_the_current_question():
    """Turn 2 asks a plain question: the turn-1 directive and its calls are history."""
    reply = _assistant(
        _user(f"herd-ai-mock:read {DEVICE}"),
        _calls("get_device"),
        _results({"name": "dev-1"}),
        {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
        _user("and now?"),
    )[1]
    assert reply.text == ai_mock.DEFAULT_ANSWER


def test_read_calls_get_device_then_answers_with_its_name():
    question = _user(f"herd-ai-mock:read {DEVICE}")
    assert _calls_of(_assistant(question)[1]) == [("get_device", {"device_id": DEVICE})]
    answer = _assistant(question, _calls("get_device"), _results({"name": "int-device-7"}))[1]
    assert answer.text == "herd-ai-mock answer: the device is named int-device-7"
    assert answer.calls == []


@pytest.mark.parametrize(
    ("result", "errors"),
    [({"name": "x"}, (0,)), ("not json", ()), ("[1, 2]", ())],
    ids=["tool-error", "not-json", "not-an-object"],
)
def test_read_answers_a_failure_when_the_result_is_unusable(result, errors):
    reply = _assistant(
        _user(f"herd-ai-mock:read {DEVICE}"), _calls("get_device"), _results(result, errors=errors)
    )[1]
    assert reply.text == "herd-ai-mock answer: get_device failed"


def test_read_without_a_device_id_answers_so():
    reply = _assistant(_user("herd-ai-mock:read nothing"))[1]
    assert reply.text == "herd-ai-mock answer: read needs a device id"


def test_a_tool_that_is_not_offered_is_answered_not_called():
    reply = _assistant(_user(f"herd-ai-mock:read {DEVICE}"), tools=[_tool("search_docs")])[1]
    assert reply.text == "herd-ai-mock answer: the tool get_device is not offered"
    assert reply.calls == []


def test_deep_calls_get_device_with_an_input_nested_as_asked():
    question = _user(f"herd-ai-mock:deep 4 {DEVICE}")
    assert _calls_of(_assistant(question)[1]) == [
        ("get_device", {"device_id": DEVICE, "nest": {"k": {"k": {}}}})
    ]
    [(_name, deepest)] = _calls_of(_assistant(_user(f"herd-ai-mock:deep 5000 {DEVICE}"))[1])
    levels, node = 1, deepest
    while node:
        node = next(value for value in node.values() if isinstance(value, dict))
        levels += 1
    assert levels == 5000


def test_deep_answers_with_the_message_of_the_refusal():
    refusal = {"is_error": True, "message": "get_device input is too deep"}
    reply = _assistant(
        _user(f"herd-ai-mock:deep 64 {DEVICE}"),
        _calls("get_device"),
        _results(refusal, errors=(0,)),
    )[1]
    assert (
        reply.text
        == "herd-ai-mock answer: get_device refused the call: get_device input is too deep"
    )
    assert reply.calls == []


@pytest.mark.parametrize(
    ("result", "errors", "expected"),
    [
        ({"name": "x"}, (), "get_device ran the nested call"),
        ("not json", (0,), "get_device refused the call: None"),
        ("[1]", (0,), "get_device refused the call: None"),
    ],
    ids=["ran", "error-not-json", "error-not-an-object"],
)
def test_deep_answers_each_other_result(result, errors, expected):
    reply = _assistant(
        _user(f"herd-ai-mock:deep 64 {DEVICE}"),
        _calls("get_device"),
        _results(result, errors=errors),
    )[1]
    assert reply.text == f"herd-ai-mock answer: {expected}"


@pytest.mark.parametrize("arguments", [f"1 {DEVICE}", f"5001 {DEVICE}", "64", f"x {DEVICE}"])
def test_deep_needs_a_level_count_in_range_and_a_device_id(arguments):
    reply = _assistant(_user(f"herd-ai-mock:deep {arguments}"))[1]
    assert reply.text == (
        "herd-ai-mock answer: deep needs a level count of 2 to 5000 and a device id"
    )
    assert reply.calls == []


def _write(*messages):
    return _assistant(_user(f"herd-ai-mock:write {DEVICE} demo-fw-1"), *messages)[1]


def test_write_runs_schema_then_propose_then_schedule_then_answers():
    assert _calls_of(_write()) == [("get_device_config_schema", {"device_id": DEVICE})]
    schema = (_calls("get_device_config_schema"), _results({"allowed_keys": ["hostname", "ip"]}))
    assert _calls_of(_write(*schema)) == [
        (
            "propose_config_change",
            {
                "device_id": DEVICE,
                "config_payload": {"hostname": "demo-fw-1"},
                "description": "herd-ai-mock hostname change",
            },
        )
    ]
    proposed = (
        _calls("propose_config_change", turn=1),
        _results({"validation": "ok", "version_id": VERSION}, turn=1),
    )
    assert _calls_of(_write(*schema, *proposed)) == [
        ("schedule_config_apply", {"device_id": DEVICE, "version_id": VERSION})
    ]
    scheduled = (_calls("schedule_config_apply", turn=2), _results({"job_id": "j"}, turn=2))
    final = _write(*schema, *proposed, *scheduled)
    assert (
        final.text
        == "herd-ai-mock answer: the dry run is scheduled; confirm it in the assistant tab"
    )
    assert final.calls == []


@pytest.mark.parametrize(
    ("schema_result", "expected"),
    [
        ({"allowed_keys": ["ip"]}, "the device schema does not allow a hostname"),
        ({"allowed_keys": None}, "the device schema does not allow a hostname"),
    ],
    ids=["no-hostname-key", "no-keys"],
)
def test_write_stops_when_the_schema_has_no_hostname(schema_result, expected):
    reply = _write(_calls("get_device_config_schema"), _results(schema_result))
    assert reply.text == f"herd-ai-mock answer: {expected}"


@pytest.mark.parametrize(
    "propose_result",
    [{"validation": "errors", "detail": "bad"}, {"validation": "ok"}],
    ids=["did-not-validate", "no-version-id"],
)
def test_write_stops_when_the_change_did_not_validate(propose_result):
    reply = _write(
        _calls("get_device_config_schema"),
        _results({"allowed_keys": ["hostname"]}),
        _calls("propose_config_change", turn=1),
        _results(propose_result, turn=1),
    )
    assert reply.text == "herd-ai-mock answer: the config change did not validate"


def test_write_reports_a_refused_schedule():
    reply = _write(
        _calls("get_device_config_schema"),
        _results({"allowed_keys": ["hostname"]}),
        _calls("propose_config_change", turn=1),
        _results({"validation": "ok", "version_id": VERSION}, turn=1),
        _calls("schedule_config_apply", turn=2),
        _results({"is_error": True, "message": "no"}, turn=2, errors=(0,)),
    )
    assert reply.text == "herd-ai-mock answer: the dry run could not be scheduled"


def test_write_needs_a_device_and_a_hostname():
    reply = _assistant(_user(f"herd-ai-mock:write {DEVICE}"))[1]
    assert reply.text == "herd-ai-mock answer: write needs a device id and a hostname"


def test_docs_searches_then_reads_the_first_hit_then_cites_its_title():
    question = _user("herd-ai-mock:docs ldap group sync")
    assert _calls_of(_assistant(question)[1]) == [("search_docs", {"query": "ldap group sync"})]
    hits = {"hits": [{"source": "herd-manual", "path": "admin/ldap.md"}, {"source": "x"}]}
    searched = (_calls("search_docs"), _results(hits))
    assert _calls_of(_assistant(question, *searched)[1]) == [
        ("read_doc", {"source": "herd-manual", "path": "admin/ldap.md"})
    ]
    read = (_calls("read_doc", turn=1), _results({"title": "LDAP sync"}, turn=1))
    final = _assistant(question, *searched, *read)[1]
    assert final.text == "herd-ai-mock answer: according to the manual page LDAP sync"


@pytest.mark.parametrize(
    ("messages", "expected"),
    [
        ((), "docs needs a query"),
        (
            (_calls("search_docs"), _results({"hits": []})),
            "the documentation search found nothing",
        ),
        (
            (
                _calls("search_docs"),
                _results({"hits": [{"source": "s", "path": "p"}]}),
                _calls("read_doc", turn=1),
                _results("x", turn=1, errors=(0,)),
            ),
            "the documentation page could not be read",
        ),
    ],
    ids=["no-query", "no-hits", "read-failed"],
)
def test_docs_answers_each_failure(messages, expected):
    query = "" if not messages else " ldap"
    reply = _assistant(_user(f"herd-ai-mock:docs{query}"), *messages)[1]
    assert reply.text == f"herd-ai-mock answer: {expected}"


def test_the_tool_budget_of_a_turn_ends_in_text():
    messages = []
    for turn in range(ai_mock.MAX_TOOL_CALLS_PER_TURN):
        messages += [_calls("get_device", turn=turn), _results({"name": "x"}, turn=turn)]
    reply = _assistant(_user(f"herd-ai-mock:read {DEVICE}"), *messages)[1]
    assert reply.text == "herd-ai-mock answer: the tool call budget of this turn is spent"


# --- The readers ------------------------------------------------------------------


def test_the_openai_reader_maps_roles_ids_and_the_error_prefix():
    body = {
        "messages": [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": f"herd-ai-mock:read {DEVICE}"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "c1", "type": "function", "function": {"name": "get_device"}}
                ],
            },
            {"role": "tool", "tool_call_id": "c1", "content": "[tool error] boom"},
        ],
        "tools": [{"type": "function", "function": {"name": "get_device", "parameters": {}}}],
        "tool_choice": "auto",
    }
    conversation = ai_mock.read_openai(body)
    assert conversation.system == "sys"
    assert conversation.forced_tool is None
    assert conversation.tools == {"get_device": {}}
    assert conversation.assistant_turns == 1
    [exchange] = conversation.exchanges
    assert exchange.name == "get_device"
    assert exchange.result == ai_mock.ToolResult("boom", True)


def test_the_openai_reader_reads_a_forced_function():
    body = {
        "messages": [{"role": "user", "content": [{"type": "text", "text": "q"}]}],
        "tools": [{"type": "function", "function": {"name": "suggest_identity"}}],
        "tool_choice": {"type": "function", "function": {"name": "suggest_identity"}},
    }
    conversation = ai_mock.read_openai(body)
    assert (conversation.forced_tool, conversation.question) == ("suggest_identity", "q")


def test_the_anthropic_reader_reads_a_string_system_and_list_tool_results():
    conversation = ai_mock.read_anthropic(
        {
            "system": "plain system",
            "messages": [
                {"role": "user", "content": "first"},
                _calls("get_device"),
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "t0_0",
                            "content": [{"type": "text", "text": '{"name": "a"}'}],
                        }
                    ],
                },
            ],
        }
    )
    assert conversation.system == "plain system"
    assert conversation.question == "first"
    assert conversation.exchanges[0].result == ai_mock.ToolResult('{"name": "a"}', False)


def test_a_call_with_no_result_yet_has_none():
    conversation = _anthropic([_user("q"), _calls("get_device", "get_device_config_schema")])
    assert [(e.name, e.result) for e in conversation.exchanges] == [
        ("get_device", None),
        ("get_device_config_schema", None),
    ]


@pytest.mark.parametrize(
    "body",
    [
        {"messages": "not a list"},
        {"messages": ["not an object"]},
        {"messages": [], "tools": {"not": "a list"}},
    ],
    ids=["messages-not-list", "message-not-object", "tools-not-list"],
)
@pytest.mark.parametrize("reader", [ai_mock.read_anthropic, ai_mock.read_openai])
def test_a_malformed_request_is_a_bad_request(body, reader):
    with pytest.raises(ai_mock.BadRequest):
        reader(body)


# --- The writers ------------------------------------------------------------------


def _conversation(turns: int = 2) -> ai_mock.Conversation:
    return ai_mock.Conversation(
        system="", tools={}, forced_tool=None, question="", assistant_turns=turns
    )


def test_an_anthropic_tool_reply_is_a_tool_use_message():
    reply = ai_mock.Reply(calls=[ai_mock.ToolCall("get_device", {"device_id": DEVICE})])
    message = ai_mock.anthropic_message(_conversation(), reply, 7)
    assert message["stop_reason"] == "tool_use"
    assert message["model"] == ai_mock.MODEL
    assert message["content"] == [
        {
            "type": "tool_use",
            "id": "toolu_mock_2_0",
            "name": "get_device",
            "input": {"device_id": DEVICE},
        }
    ]
    assert message["usage"]["input_tokens"] == 7
    assert message["usage"]["output_tokens"] >= 1


def test_an_anthropic_text_reply_ends_the_turn():
    message = ai_mock.anthropic_message(_conversation(), ai_mock.Reply(text="hello there"), 1)
    assert message["stop_reason"] == "end_turn"
    assert message["content"] == [{"type": "text", "text": "hello there"}]


def test_the_stream_carries_the_message_in_sdk_order_and_text_in_pieces():
    reply = ai_mock.Reply(
        text="one two three", calls=[ai_mock.ToolCall("get_device", {"device_id": DEVICE})]
    )
    message = ai_mock.anthropic_message(_conversation(), reply, 5)
    events = ai_mock.anthropic_events(message)
    names = [name for name, _ in events]
    assert names[0] == "message_start" and names[-2:] == ["message_delta", "message_stop"]
    assert events[0][1]["message"]["content"] == []
    text = [d["delta"]["text"] for n, d in events if n == "content_block_delta" and d["index"] == 0]
    assert text == ["one ", "two ", "three"]
    partial = "".join(
        d["delta"]["partial_json"]
        for n, d in events
        if n == "content_block_delta" and d["index"] == 1
    )
    assert json.loads(partial) == {"device_id": DEVICE}
    assert events[-2][1]["delta"]["stop_reason"] == "tool_use"
    assert events[-2][1]["usage"]["output_tokens"] == message["usage"]["output_tokens"]


def test_an_openai_reply_carries_json_arguments_and_the_finish_reason():
    reply = ai_mock.Reply(calls=[ai_mock.ToolCall("get_device", {"device_id": DEVICE})])
    completion = ai_mock.openai_completion(_conversation(3), reply, 4)
    choice = completion["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    call = choice["message"]["tool_calls"][0]
    assert call["id"] == "call_mock_3_0"
    assert json.loads(call["function"]["arguments"]) == {"device_id": DEVICE}
    text = ai_mock.openai_completion(_conversation(), ai_mock.Reply(text="hi"), 4)
    assert text["choices"][0]["finish_reason"] == "stop"
    assert text["choices"][0]["message"] == {"role": "assistant", "content": "hi"}
    assert text["usage"]["total_tokens"] == 4 + text["usage"]["completion_tokens"]


# --- end-with-call: a reply that ends the turn while holding a call (issue #1929) ---


def test_end_with_call_answers_text_and_a_call_under_a_stop_that_ends_the_turn():
    script, reply = _assistant(_user(f"herd-ai-mock:end-with-call {DEVICE}"))
    assert script == "end-with-call"
    assert reply.text == ai_mock.END_WITH_CALL_ANSWER
    assert _calls_of(reply) == [("get_device", {"device_id": DEVICE})]
    assert reply.ends_turn is True
    message = ai_mock.anthropic_message(_conversation(), reply, 1)
    assert message["stop_reason"] == "end_turn"
    assert [b["type"] for b in message["content"]] == ["text", "tool_use"]
    events = ai_mock.anthropic_events(message)
    assert events[-2][1]["delta"]["stop_reason"] == "end_turn"
    choice = ai_mock.openai_completion(_conversation(), reply, 1)["choices"][0]
    assert choice["finish_reason"] == "stop"
    assert choice["message"]["content"] == ai_mock.END_WITH_CALL_ANSWER
    assert [c["function"]["name"] for c in choice["message"]["tool_calls"]] == ["get_device"]


@pytest.mark.parametrize(
    ("arguments", "messages", "tools", "expected"),
    [
        ("nothing", (), ASSISTANT_TOOLS, "end-with-call needs a device id"),
        (DEVICE, (), [_tool("search_docs")], "the tool get_device is not offered"),
        (
            DEVICE,
            (_calls("get_device"), _results({"name": "x"})),
            ASSISTANT_TOOLS,
            "the get_device call of end-with-call was dispatched",
        ),
    ],
    ids=["no-device", "not-offered", "already-dispatched"],
)
def test_end_with_call_answers_in_text_otherwise(arguments, messages, tools, expected):
    reply = _assistant(_user(f"herd-ai-mock:end-with-call {arguments}"), *messages, tools=tools)[1]
    assert reply.text == f"herd-ai-mock answer: {expected}"
    assert reply.calls == []
    assert ai_mock.anthropic_message(_conversation(), reply, 1)["stop_reason"] == "end_turn"


def test_only_a_reply_marked_to_end_the_turn_keeps_its_calls_under_end_turn():
    """The stop reason still follows the calls for every other reply."""
    call = ai_mock.ToolCall("get_device", {"device_id": DEVICE})
    plain = ai_mock.Reply(text="t", calls=[call])
    assert ai_mock.anthropic_message(_conversation(), plain, 1)["stop_reason"] == "tool_use"
    choice = ai_mock.openai_completion(_conversation(), plain, 1)["choices"][0]
    assert choice["finish_reason"] == "tool_calls"


# --- The tool choice of none ------------------------------------------------------


@pytest.mark.parametrize(
    ("choice", "script"),
    [({"type": "none"}, "plain"), ({"type": "auto"}, "read"), (None, "read")],
    ids=["none", "auto", "absent"],
)
def test_the_anthropic_tool_choice_of_none_gets_the_plain_answer(choice, script):
    """The closing call after the iteration cap: the tools are offered, their use is
    not, so no script may call one."""
    body = {"messages": [_user(f"herd-ai-mock:read {DEVICE}")], "tools": ASSISTANT_TOOLS}
    if choice is not None:
        body["tool_choice"] = choice
    conversation = ai_mock.read_anthropic(body)
    assert conversation.tool_use_refused is (script == "plain")
    name, reply = ai_mock.reply_for(conversation)
    assert name == script
    if script == "plain":
        assert (reply.text, reply.calls) == (ai_mock.PLAIN_ANSWER, [])


@pytest.mark.parametrize(
    ("choice", "script"), [("none", "plain"), ("auto", "read"), (None, "read")]
)
def test_the_openai_tool_choice_of_none_gets_the_plain_answer(choice, script):
    body = {
        "messages": [{"role": "user", "content": f"herd-ai-mock:read {DEVICE}"}],
        "tools": [{"type": "function", "function": {"name": "get_device", "parameters": {}}}],
    }
    if choice is not None:
        body["tool_choice"] = choice
    name, reply = ai_mock.reply_for(ai_mock.read_openai(body))
    assert name == script
    if script == "plain":
        assert (reply.text, reply.calls) == (ai_mock.PLAIN_ANSWER, [])


# --- The pairing rule of each wire format (issue #1929) ---------------------------


def _text(role: str, text: str = "x") -> dict:
    return {"role": role, "content": [{"type": "text", "text": text}]}


_A_CALL = {"type": "tool_use", "id": "a", "name": "get_device", "input": {}}
_B_CALL = {"type": "tool_use", "id": "b", "name": "get_device", "input": {}}
_A_RESULT = {"type": "tool_result", "tool_use_id": "a", "content": "{}"}
_B_RESULT = {"type": "tool_result", "tool_use_id": "b", "content": "{}"}


@pytest.mark.parametrize(
    ("messages", "unpaired"),
    [
        ([_text("user")], False),
        (
            [
                _text("user"),
                {"role": "assistant", "content": [_A_CALL, _B_CALL]},
                {"role": "user", "content": [_B_RESULT, _A_RESULT]},
                _text("assistant"),
                _text("user"),
            ],
            False,
        ),
        ([_text("user"), {"role": "assistant", "content": [_A_CALL]}], True),
        (
            [_text("user"), {"role": "assistant", "content": [_A_CALL]}, _text("user", "q")],
            True,
        ),
        (
            [
                {"role": "assistant", "content": [_A_CALL, _B_CALL]},
                {"role": "user", "content": [_A_RESULT]},
            ],
            True,
        ),
        (
            [
                {"role": "assistant", "content": [_A_CALL]},
                _text("user"),
                {"role": "user", "content": [_A_RESULT]},
            ],
            True,
        ),
        (
            [
                {"role": "assistant", "content": [_A_CALL]},
                {"role": "assistant", "content": [_A_RESULT]},
            ],
            True,
        ),
        # The only result of `a` comes after a later call reusing the id: it answers
        # that call, never the first one, which the next message left open.
        (
            [
                {"role": "assistant", "content": [_A_CALL]},
                _text("user"),
                {"role": "assistant", "content": [_A_CALL]},
                {"role": "user", "content": [_A_RESULT]},
            ],
            True,
        ),
        ([_text("assistant"), {"role": "user", "content": [_A_RESULT]}], True),
        ([{"role": "user", "content": [_A_RESULT]}], True),
        (
            [
                {"role": "assistant", "content": [_A_CALL]},
                {"role": "user", "content": [_A_RESULT]},
                _text("assistant"),
                {"role": "user", "content": [_A_RESULT]},
            ],
            True,
        ),
    ],
    ids=[
        "no-calls",
        "paired-two-calls",
        "call-last",
        "call-then-a-question",
        "one-of-two-answered",
        "result-two-messages-later",
        "result-in-an-assistant-message",
        "result-only-after-a-later-call-of-the-id",
        "result-after-a-text-reply",
        "result-first",
        "result-answered-again-later",
    ],
)
def test_the_anthropic_pairing_rule(messages, unpaired):
    assert ai_mock.anthropic_unpaired(messages) is unpaired
    conversation = ai_mock.read_anthropic({"messages": messages, "tools": ASSISTANT_TOOLS})
    assert conversation.unpaired is unpaired


def _oai_call(*ids: str) -> dict:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": i, "type": "function", "function": {"name": "get_device", "arguments": "{}"}}
            for i in ids
        ],
    }


def _oai_result(call_id: str) -> dict:
    return {"role": "tool", "tool_call_id": call_id, "content": "{}"}


_Q = {"role": "user", "content": "q"}
_SYSTEM = {"role": "system", "content": "s"}
_DONE = {"role": "assistant", "content": "done"}


@pytest.mark.parametrize(
    ("messages", "unpaired"),
    [
        ([_SYSTEM, _Q], False),
        ([_SYSTEM, _Q, _oai_call("a", "b"), _oai_result("b"), _oai_result("a"), _DONE, _Q], False),
        ([_SYSTEM, _Q, _oai_call("a")], True),
        ([_Q, _oai_call("a"), _Q], True),
        ([_Q, _oai_call("a", "b"), _oai_result("a"), _DONE], True),
        ([_Q, _oai_call("a"), _Q, _oai_result("a")], True),
        ([_Q, _oai_call("a"), _Q, _oai_call("a"), _oai_result("a")], True),
        ([_Q, _DONE, _oai_result("a")], True),
        ([_oai_result("a")], True),
        ([_Q, _oai_call("a"), _oai_result("a"), _oai_result("a")], True),
        ([_Q, _oai_call("a"), _oai_result("a"), _DONE, _oai_result("a")], True),
    ],
    ids=[
        "no-calls",
        "paired-two-calls",
        "call-last",
        "call-then-a-question",
        "one-of-two-answered",
        "result-two-messages-later",
        "result-only-after-a-later-call-of-the-id",
        "result-after-a-text-reply",
        "result-first",
        "answered-twice",
        "result-answered-again-later",
    ],
)
def test_the_openai_pairing_rule(messages, unpaired):
    assert ai_mock.openai_unpaired(messages) is unpaired
    conversation = ai_mock.read_openai({"messages": messages})
    assert conversation.unpaired is unpaired


@pytest.mark.parametrize(
    "body",
    [
        {"messages": [{"role": "assistant", "content": [_A_CALL]}], "tools": ASSISTANT_TOOLS},
        # A forced tool or no tools at all: the history is checked before any script.
        {
            "messages": [{"role": "assistant", "content": [_A_CALL]}],
            "tools": [_tool("suggest_identity")],
            "tool_choice": {"type": "tool", "name": "suggest_identity"},
        },
        {"messages": [{"role": "assistant", "content": [_A_CALL]}]},
    ],
    ids=["assistant", "forced", "plain"],
)
def test_an_unpaired_history_is_refused_before_any_script(body):
    with pytest.raises(ai_mock.UnpairedHistory):
        ai_mock.reply_for(ai_mock.read_anthropic(body))


# --- Every script replays as the product stores it (issue #1929) ------------------

# Each assistant script, keyed by the name its directive carries, with the question
# that runs it to its end on the results below and the answer it ends with. A script
# added to ASSISTANT_SCRIPTS must be added here (the test below fails until it is).
SCRIPT_RUNS = {
    ai_mock._directive(question)[0]: (question, expected)
    for question, expected in [
        (f"herd-ai-mock:read {DEVICE}", "the device is named dev-1"),
        (
            f"herd-ai-mock:write {DEVICE} demo-fw-1",
            "the dry run is scheduled; confirm it in the assistant tab",
        ),
        ("herd-ai-mock:docs ldap", "according to the manual page LDAP sync"),
        ("herd-ai-mock:slow 0", "this answer took its time"),
        (f"herd-ai-mock:deep 4 {DEVICE}", "get_device ran the nested call"),
        (
            f"herd-ai-mock:end-with-call {DEVICE}",
            "the get_device call of end-with-call was dispatched",
        ),
        (
            f"herd-ai-mock:path {DEVICE} {TARGET}",
            "the devices are connected; path 1: dev-1 to dev-2",
        ),
        (
            "herd-ai-mock:runs 5",
            "the reservation has 1 runs; run 1: connect on sw-1 with drv-1 by words",
        ),
        ("herd-ai-mock:seed topology_name", "the seed gives no topology_name"),
    ]
}
RESULTS = {
    "get_device": {"name": "dev-1"},
    "get_device_config_schema": {"allowed_keys": ["hostname"]},
    "propose_config_change": {"validation": "ok", "version_id": VERSION},
    "schedule_config_apply": {"job_id": "j"},
    "search_docs": {"hits": [{"source": "herd-manual", "path": "admin/ldap.md"}]},
    "read_doc": {"title": "LDAP sync"},
    "list_executions_for_reservation": {
        "items": [
            {
                "action": "connect",
                "device_name": "sw-1",
                "driver_name": "drv-1",
                "user_name": None,
                "user_description": "words",
            }
        ]
    },
    "find_path": {
        "reachable": True,
        "hop_count": 2,
        "paths": [
            [
                {"device_id": DEVICE, "device_name": "dev-1"},
                {"device_id": TARGET, "device_name": "dev-2"},
            ]
        ],
    },
}
TOOL_NAMES = [t["name"] for t in ASSISTANT_TOOLS]


class _Product:
    """The assistant's tool loop as the ai-orchestrator runs it, in one wire format,
    against the mock's own reader, scripts, and writers: a reply under the tool stop
    reason has each call answered in the next message, and in the OpenAI form so has a
    reply holding calls under `stop` (AI-PROV-14); a reply that ends the turn is
    stored with its text only (AI-LOOP-9), or with its calls too when `keep_calls` is
    set, the shape stored before issue #1929; after `cap` tool rounds a closing call
    offers the tools with a tool choice of none (AI-LOOP-3)."""

    def __init__(self, wire: str, *, cap: int = 8, keep_calls: bool = False) -> None:
        self.wire = wire
        self.cap = cap
        self.keep_calls = keep_calls
        self.messages: list[dict] = [{"role": "system", "content": "s"}] if wire == "openai" else []

    def _body(self, refuse: bool) -> dict:
        if self.wire == "anthropic":
            body = {"messages": self.messages, "tools": [_tool(n) for n in TOOL_NAMES]}
            if refuse:
                body["tool_choice"] = {"type": "none"}
            return body
        body = {
            "messages": self.messages,
            "tools": [{"type": "function", "function": {"name": n}} for n in TOOL_NAMES],
            "tool_choice": "none" if refuse else "auto",
        }
        return body

    def _ask(self, refuse: bool = False) -> tuple[str, dict]:
        reader = ai_mock.read_anthropic if self.wire == "anthropic" else ai_mock.read_openai
        conversation = reader(self._body(refuse))
        _script, reply = ai_mock.reply_for(conversation)
        if self.wire == "anthropic":
            message = ai_mock.anthropic_message(conversation, reply, 1)
            return message["stop_reason"], {"role": "assistant", "content": message["content"]}
        choice = ai_mock.openai_completion(conversation, reply, 1)["choices"][0]
        message = choice["message"]
        called = choice["finish_reason"] == "tool_calls" or self._calls(message)
        return "tool_use" if called else "end_turn", message

    def _calls(self, message: dict) -> list[tuple[str, str]]:
        if self.wire == "anthropic":
            return [(b["id"], b["name"]) for b in message["content"] if b["type"] == "tool_use"]
        return [(c["id"], c["function"]["name"]) for c in message.get("tool_calls") or []]

    def _store_final(self, message: dict) -> str:
        if self.wire == "anthropic":
            text = "".join(b["text"] for b in message["content"] if b["type"] == "text")
            kept = (
                message["content"]
                if self.keep_calls
                else [b for b in message["content"] if b["type"] == "text"]
            )
            self.messages.append({"role": "assistant", "content": kept})
            return text
        text = message["content"]
        if self.keep_calls:
            self.messages.append(message)
        else:
            self.messages.append({"role": "assistant", "content": text})
        return text

    def turn(self, question: str) -> tuple[str, int]:
        """(the turn's answer, the tool calls it dispatched)."""
        if self.wire == "anthropic":
            self.messages.append(_user(question))
        else:
            self.messages.append({"role": "user", "content": question})
        dispatched = 0
        for _ in range(self.cap):
            stop, message = self._ask()
            calls = self._calls(message)
            if stop != "tool_use" or not calls:
                return self._store_final(message), dispatched
            dispatched += len(calls)
            self.messages.append(message)
            results = [(i, json.dumps(RESULTS[name])) for i, name in calls]
            if self.wire == "anthropic":
                self.messages.append(
                    {
                        "role": "user",
                        "content": [
                            {"type": "tool_result", "tool_use_id": i, "content": c}
                            for i, c in results
                        ],
                    }
                )
            else:
                self.messages += [
                    {"role": "tool", "tool_call_id": i, "content": c} for i, c in results
                ]
        self.messages.append(
            _user("You have exhausted your tool budget.")
            if self.wire == "anthropic"
            else {"role": "user", "content": "You have exhausted your tool budget."}
        )
        _stop, message = self._ask(refuse=True)
        return self._store_final(message), dispatched


WIRES = ["anthropic", "openai"]


def test_every_assistant_script_has_a_run():
    assert set(SCRIPT_RUNS) == set(ai_mock.ASSISTANT_SCRIPTS)


@pytest.mark.parametrize("wire", WIRES)
@pytest.mark.parametrize("script", sorted(SCRIPT_RUNS))
def test_every_script_leaves_a_history_the_next_turn_replays(wire, script):
    """Each script runs to its end, every request on the way passing the pairing
    check, and a second turn in the same conversation is answered: no existing
    script makes the stacks' assistant tests meet the new refusal. The end-with-call
    reply ends the turn in the Anthropic form only; in the OpenAI form its call runs."""
    question, expected = SCRIPT_RUNS[script]
    product = _Product(wire)
    answer, dispatched = product.turn(question)
    if (script, wire) == ("end-with-call", "anthropic"):
        assert (answer, dispatched) == (ai_mock.END_WITH_CALL_ANSWER, 0)
    else:
        assert answer == f"herd-ai-mock answer: {expected}"
        # These two answer from the question alone; every other script calls a tool.
        assert (dispatched >= 1) is (script not in ("seed", "slow"))
    assert product.turn("What devices are here?") == (ai_mock.DEFAULT_ANSWER, 0)
    assert product.turn(question)[0] == answer


@pytest.mark.parametrize("wire", WIRES)
def test_the_default_answer_and_the_closing_call_replay(wire):
    """No directive answers at once; a script cut short by the iteration cap gets the
    plain answer from the closing call (tools offered, their use refused), and the
    conversation goes on."""
    product = _Product(wire, cap=1)
    assert product.turn("hello") == (ai_mock.DEFAULT_ANSWER, 0)
    assert product.turn(f"herd-ai-mock:write {DEVICE} demo-fw-1") == (ai_mock.PLAIN_ANSWER, 1)
    assert product.turn("and now?") == (ai_mock.DEFAULT_ANSWER, 0)


@pytest.mark.parametrize("wire", WIRES)
def test_a_reply_stored_with_its_unanswered_call_is_refused_on_the_next_turn(wire):
    """The shape issue #1929 fixed: stored with its call, the end-with-call reply makes
    the next request unpaired, which the mock refuses. The reply is stored by hand, since
    in the OpenAI form the loop would run its call; a conversation stored before the fix
    can still hold one."""
    product = _Product(wire, keep_calls=True)
    product.messages.append(_user(f"herd-ai-mock:end-with-call {DEVICE}"))
    _stop, message = product._ask()
    assert len(product._calls(message)) == 1
    assert product._store_final(message) == ai_mock.END_WITH_CALL_ANSWER
    with pytest.raises(ai_mock.UnpairedHistory):
        product.turn("What devices are here?")


@pytest.mark.parametrize(
    ("tool", "message"),
    [
        (_topology_tool(["c-router"]), "two routers"),
        (
            _tool(
                "classify_purpose",
                {
                    "type": "object",
                    "properties": {
                        "distribution": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {"category": {"type": "string", "enum": ["other"]}},
                            },
                        }
                    },
                },
            ),
            "<purpose_text>x</purpose_text>",
        ),
        (_tool("suggest_identity"), "<template_name>EX</template_name>"),
        (_draft_tool(), _draft_message("leaf-01")),
        (
            _map_tool("ip"),
            '=== COLUMNS OF THE TABLE (data) ===\n{"number": 1, "header": "x", "shapes": {}}',
        ),
        (_tool("propose_template"), "=== THE ADMINISTRATOR'S TEXT (data) ===\nfield: IP"),
        (_tool("draft_recipe"), "=== TASK ===\nclone a vm"),
    ],
    ids=["topology", "purpose", "identity", "draft_devices", "map", "template", "recipe"],
)
def test_every_forced_tool_request_passes_the_pairing_check(tool, message):
    """The forced calls of generate, classify, identity, a device draft, a mapping of
    columns, a template's proposal, and a recipe send one user message and no history, so the check
    never refuses them."""
    assert sorted(ai_mock.FORCED_TOOL_BUILDERS) == [
        "classify_purpose",
        "draft_devices",
        "draft_recipe",
        "map_columns",
        "propose_template",
        "propose_topology",
        "suggest_identity",
    ]
    conversation = _anthropic([_user(message)], tools=[tool], choice=tool["name"], system=INVENTORY)
    assert conversation.unpaired is False
    assert ai_mock.reply_for(conversation)[0] == tool["name"]


# --- Issue #1950: a structured call asked under auto, and a refused forced choice ---

_CLASSIFY_TOOL = _tool(
    "classify_purpose",
    {
        "type": "object",
        "properties": {
            "distribution": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"category": {"type": "string", "enum": CATEGORIES}},
                },
            }
        },
    },
)
# Each tool with a builder, and a user message its builder reads.
STRUCTURED = {
    "propose_topology": (_topology_tool(["a-firewall", "c-router"]), "two routers HERDMARK-X"),
    "classify_purpose": (_CLASSIFY_TOOL, "<purpose_text>weekly qa_regression</purpose_text>"),
    "suggest_identity": (_tool("suggest_identity"), "<template_name>EX4300</template_name>"),
    "draft_recipe": (_tool("draft_recipe"), "=== TASK ===\nclone a vm"),
}
# The tool choices that do not force a call by name, in each wire format; None means
# no tool_choice field at all.
UNFORCED = {
    "anthropic": [None, {"type": "auto"}],
    "openai": [None, "auto"],
}


def _openai(messages, tools=(), choice=None, system="") -> ai_mock.Conversation:
    body = {
        "model": "m",
        "messages": [{"role": "system", "content": system}, *messages],
        "tools": [
            {
                "type": "function",
                "function": {"name": t["name"], "parameters": t["input_schema"]},
            }
            for t in tools
        ],
    }
    if choice is not None:
        body["tool_choice"] = choice
    return ai_mock.read_openai(body)


def _structured(wire: str, name: str, choice, extra_text: str = "") -> ai_mock.Conversation:
    """The request a structured call sends in `wire`: one user message (the product's
    text, then `extra_text` as a second text block, as the product adds its
    instruction), the one tool, and `choice` as that wire spells it."""
    tool, text = STRUCTURED[name]
    parts = [{"type": "text", "text": text}]
    if extra_text:
        parts.append({"type": "text", "text": extra_text})
    message = {"role": "user", "content": parts}
    if wire == "anthropic":
        body = {
            "model": "m",
            "max_tokens": 10,
            "system": [{"type": "text", "text": INVENTORY}],
            "messages": [message],
            "tools": [tool],
        }
        if choice is not None:
            body["tool_choice"] = choice
        return ai_mock.read_anthropic(body)
    return _openai([message], tools=[tool], choice=choice, system=INVENTORY)


def _forced(wire: str, name: str) -> dict | str:
    if wire == "anthropic":
        return {"type": "tool", "name": name}
    return {"type": "function", "function": {"name": name}}


@pytest.mark.parametrize("wire", WIRES)
@pytest.mark.parametrize("name", sorted(STRUCTURED))
def test_one_builder_tool_not_forced_is_answered_by_its_builder(wire, name):
    """The shape the product sends after a refused forced choice: the same builder,
    the same call, as the forced shape gets, whether the choice is auto or absent, and
    whatever instruction text follows the product's own."""
    forced_script, forced_reply = ai_mock.reply_for(_structured(wire, name, _forced(wire, name)))
    assert forced_script == name
    for choice in UNFORCED[wire]:
        script, reply = ai_mock.reply_for(
            _structured(wire, name, choice, "Answer by calling the tool exactly once.")
        )
        assert (script, _calls_of(reply), reply.text) == (
            name,
            _calls_of(forced_reply),
            None,
        )
        assert reply.ends_turn is False


@pytest.mark.parametrize("wire", WIRES)
@pytest.mark.parametrize(
    ("tools", "expected"),
    [
        # One tool, but no builder for it: the assistant, which answers its default.
        ([_tool("summarize")], "assistant"),
        # A builder tool among others: the assistant, never the builder, whether the
        # builder comes first in the request, first by name, or both.
        ([_tool("suggest_identity"), _tool("get_device")], "assistant"),
        ([_CLASSIFY_TOOL, _tool("get_device")], "assistant"),
        ([_tool("get_device"), _CLASSIFY_TOOL], "assistant"),
    ],
    ids=[
        "one-tool-without-a-builder",
        "a-builder-tool-among-others",
        "a-builder-tool-first-in-the-request-and-by-name",
        "a-builder-tool-first-by-name-only",
    ],
)
def test_only_a_lone_builder_tool_is_answered_by_its_builder(wire, tools, expected):
    message = _user("<template_name>EX4300</template_name>")
    if wire == "anthropic":
        conversation = _anthropic([message], tools=tools)
    else:
        conversation = _openai([message], tools=tools)
    script, reply = ai_mock.reply_for(conversation)
    assert (script, reply.text, reply.calls) == (expected, ai_mock.DEFAULT_ANSWER, [])


@pytest.mark.parametrize(
    ("wire", "choice"),
    [("anthropic", {"type": "none"}), ("openai", "none")],
)
def test_one_builder_tool_under_a_choice_of_none_gets_the_plain_answer(wire, choice):
    script, reply = ai_mock.reply_for(_structured(wire, "suggest_identity", choice))
    assert (script, reply.text, reply.calls) == ("plain", ai_mock.PLAIN_ANSWER, [])


@pytest.mark.parametrize("name", sorted(STRUCTURED))
@pytest.mark.parametrize(
    "choice",
    [{"type": "tool", "name": "NAME"}, {"type": "any"}],
    ids=["tool", "any"],
)
def test_an_anthropic_forced_choice_is_refused_when_the_question_asks(name, choice):
    choice = {k: (name if v == "NAME" else v) for k, v in choice.items()}
    conversation = _structured("anthropic", name, choice, ai_mock.REFUSE_FORCED_DIRECTIVE)
    assert conversation.refuse_forced_choice is True
    with pytest.raises(ai_mock.ForcedChoiceRefused):
        ai_mock.reply_for(conversation)


@pytest.mark.parametrize("name", sorted(STRUCTURED))
def test_the_refusal_needs_both_a_forced_choice_and_the_directive(name):
    """Unforced with the directive: the builder answers (the product's fallback
    request). Forced without it: the builder answers (every existing stack test).
    OpenAI forced with it: never refused, the documented refusal is Anthropic's."""
    directive = ai_mock.REFUSE_FORCED_DIRECTIVE
    cases = [
        _structured("anthropic", name, {"type": "auto"}, directive),
        _structured("anthropic", name, None, directive),
        _structured("anthropic", name, _forced("anthropic", name)),
        _structured("openai", name, _forced("openai", name), directive),
        _structured("openai", name, "auto", directive),
    ]
    for conversation in cases:
        assert conversation.refuse_forced_choice is False
        assert ai_mock.reply_for(conversation)[0] == name


def test_the_pairing_check_runs_before_the_forced_choice_refusal():
    body = {
        "messages": [
            {"role": "assistant", "content": [_A_CALL]},
            _user(ai_mock.REFUSE_FORCED_DIRECTIVE),
        ],
        "tools": [_tool("suggest_identity")],
        "tool_choice": {"type": "tool", "name": "suggest_identity"},
    }
    conversation = ai_mock.read_anthropic(body)
    assert conversation.refuse_forced_choice is True
    with pytest.raises(ai_mock.UnpairedHistory):
        ai_mock.reply_for(conversation)


def test_the_refusal_directive_is_no_assistant_script():
    """In an assistant request (many tools, none forced) the directive is an unknown
    script, unscripted as before; it never refuses there."""
    conversation = _anthropic([_user(ai_mock.REFUSE_FORCED_DIRECTIVE)], tools=ASSISTANT_TOOLS)
    assert conversation.refuse_forced_choice is False
    assert "refuse-forced" not in ai_mock.ASSISTANT_SCRIPTS
    with pytest.raises(ai_mock.Unscripted):
        ai_mock.reply_for(conversation)


# --- path (issue #2149) -------------------------------------------------------------

SWITCH = "33333333-4444-5555-6666-777777777777"


def test_path_calls_find_path_with_both_devices():
    reply = _assistant(_user(f"herd-ai-mock:path {DEVICE} {TARGET}"), tools=[_tool("find_path")])[1]
    assert _calls_of(reply) == [
        ("find_path", {"source_device_id": DEVICE, "target_device_id": TARGET})
    ]


def test_path_writes_each_hop_as_the_result_gives_it():
    """A name, then the words for a nameless hop, then an id when that is all the
    result carries, so a result without names shows as ids in the answer."""
    result = {
        "reachable": True,
        "hop_count": 3,
        "paths": [
            [
                {"device_id": DEVICE, "device_name": "dut-a"},
                {"device_id": SWITCH, "device_name": "core-sw"},
                {"device_id": TARGET, "device_name": "dut-b"},
            ],
            [
                {"device_id": DEVICE, "device_name": "dut-a"},
                {"device_id": None, "device_name": None, "device_description": "hidden words"},
                {"device_id": TARGET},
            ],
        ],
    }
    answer = _assistant(
        _user(f"herd-ai-mock:path {DEVICE} {TARGET}"),
        _calls("find_path"),
        _results(result),
        tools=[_tool("find_path")],
    )[1]
    assert answer.text == (
        "herd-ai-mock answer: the devices are connected; "
        "path 1: dut-a to core-sw to dut-b; "
        f"path 2: dut-a to hidden words to id {TARGET}"
    )
    assert answer.calls == []


@pytest.mark.parametrize(
    ("result", "errors", "expected"),
    [
        ({"reachable": True, "paths": []}, (0,), "find_path failed"),
        ("not json", (), "find_path failed"),
        ({"reachable": False, "hop_count": 0, "paths": []}, (), "the devices are not connected"),
    ],
    ids=["tool-error", "not-json", "unreachable"],
)
def test_path_answers_each_other_result(result, errors, expected):
    reply = _assistant(
        _user(f"herd-ai-mock:path {DEVICE} {TARGET}"),
        _calls("find_path"),
        _results(result, errors=errors),
        tools=[_tool("find_path")],
    )[1]
    assert reply.text == f"herd-ai-mock answer: {expected}"


def test_path_needs_two_device_ids():
    reply = _assistant(_user(f"herd-ai-mock:path {DEVICE}"), tools=[_tool("find_path")])[1]
    assert reply.text == "herd-ai-mock answer: path needs two device ids"


# --- runs and seed (issue #2178) ----------------------------------------------------


def _runs(*messages):
    tools = [_tool("list_executions_for_reservation")]
    return _assistant(_user("herd-ai-mock:runs 5"), *messages, tools=tools)[1]


def test_runs_calls_the_run_list_with_the_limit():
    assert _calls_of(_runs()) == [("list_executions_for_reservation", {"limit": 5})]


def test_runs_writes_each_run_as_the_result_gives_it():
    """A name, then the words for a nameless thing, then an id when that is all the
    result carries, so a result without names shows as ids in the answer."""
    items = [
        {
            "action": "connect",
            "device_id": SWITCH,
            "device_name": "core-sw",
            "driver_id": TARGET,
            "driver_name": None,
            "driver_description": "driver words",
            "user_id": DEVICE,
            "retried_by": TARGET,
            "retried_by_name": None,
            "retried_by_description": "an administrator",
        },
        {"action": "login", "device_id": SWITCH, "retried_by": None},
    ]
    reply = _runs(_calls("list_executions_for_reservation"), _results({"items": items}))
    assert reply.text == (
        "herd-ai-mock answer: the reservation has 2 runs; "
        f"run 1: connect on core-sw with driver words by id {DEVICE}, "
        "retried by an administrator; "
        f"run 2: login on id {SWITCH} with nothing by nothing"
    )
    assert reply.calls == []


@pytest.mark.parametrize(
    ("result", "errors"),
    [({"items": []}, (0,)), ("not json", ()), ({"items": "no list"}, ())],
    ids=["tool-error", "not-json", "items-not-a-list"],
)
def test_runs_answers_a_result_it_cannot_read(result, errors):
    reply = _runs(_calls("list_executions_for_reservation"), _results(result, errors=errors))
    assert reply.text == "herd-ai-mock answer: list_executions_for_reservation failed"


@pytest.mark.parametrize("arguments", ["", "many", "-1"])
def test_runs_needs_a_limit(arguments):
    reply = _assistant(_user(f"herd-ai-mock:runs {arguments}"))[1]
    assert reply.text == "herd-ai-mock answer: runs needs a limit"


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("topology_name", "the seed gives topology_name as edge: lab"),
        ("purpose", "the seed gives no purpose"),
        # Only the block's own lines count, not the question's.
        ("status", "the seed gives no status"),
    ],
)
def test_seed_reads_a_line_of_the_reservation_block(key, expected):
    text = (
        "<reservation>\n  id: x\n  topology_name: edge: lab\n</reservation>\n\n"
        f"<question>\nstatus: x\nherd-ai-mock:seed {key}\n</question>"
    )
    reply = _assistant(_user(text))[1]
    assert reply.text == f"herd-ai-mock answer: {expected}"
    assert reply.calls == []


# --- Issue #2634: a call cut at the token limit ---


@pytest.mark.parametrize("wire", WIRES)
@pytest.mark.parametrize("name", sorted(STRUCTURED))
def test_a_cut_call_is_a_part_under_the_words_of_the_limit(wire, name):
    """Only the directive cuts, in a forced and in an auto request, and what is left of the
    call is less than the whole."""
    write = ai_mock.anthropic_message if wire == "anthropic" else ai_mock.openai_completion
    for choice in (_forced(wire, name), UNFORCED[wire][1]):
        sent = {}
        for extra in ("", "herd-ai-mock:cut"):
            conversation = _structured(wire, name, choice, extra)
            sent[extra] = write(conversation, ai_mock.reply_for(conversation)[1], 1)
        whole, cut = sent[""], sent["herd-ai-mock:cut"]
        if wire == "anthropic":
            assert (whole["stop_reason"], cut["stop_reason"]) == ("tool_use", "max_tokens")
            given, left = whole["content"][0]["input"], cut["content"][0]["input"]
            assert left.items() < given.items() and left
        else:
            [one], [other] = whole["choices"], cut["choices"]
            assert (one["finish_reason"], other["finish_reason"]) == ("tool_calls", "length")
            given = one["message"]["tool_calls"][0]["function"]["arguments"]
            left = other["message"]["tool_calls"][0]["function"]["arguments"]
            assert given.startswith(left) and json.loads(given)
            with pytest.raises(ValueError):
                json.loads(left)


# --- Issue #2662: a reply that counts nothing ---


@pytest.mark.parametrize("wire", WIRES)
@pytest.mark.parametrize("name", sorted(STRUCTURED))
def test_null_counts_change_the_usage_and_nothing_else(wire, name):
    write = ai_mock.anthropic_message if wire == "anthropic" else ai_mock.openai_completion
    conversation = _structured(wire, name, _forced(wire, name), "herd-ai-mock:null-counts")
    _script, reply = ai_mock.reply_for(conversation)
    assert reply.null_counts
    assert not ai_mock.reply_for(_structured(wire, name, _forced(wire, name)))[1].null_counts
    null = write(conversation, reply, 1)
    counted = write(conversation, dataclasses.replace(reply, null_counts=False), 1)
    assert null.pop("usage") == dict.fromkeys(counted["usage"])
    assert all(count >= 1 for count in counted.pop("usage").values())
    assert null == counted
