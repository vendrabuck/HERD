"""The AI mock's scripts and request readers, as pure functions (issue #1408).

Every request here is built the way the ai-orchestrator's two providers build theirs
(Anthropic content blocks; OpenAI messages with `role=tool` results), read with the
mock's own reader, and answered by `reply_for`. Nothing here opens a socket.
"""

from __future__ import annotations

import json

import ai_mock
import pytest

DEVICE = "11111111-2222-3333-4444-555555555555"
VERSION = "99999999-8888-7777-6666-555555555555"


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
        ([_tool("draft_recipe")], "draft_recipe"),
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
