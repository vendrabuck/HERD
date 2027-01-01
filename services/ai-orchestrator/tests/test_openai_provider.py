"""Tests for OpenAICompatProvider's OpenAI-SDK translation layer.

Mocks AsyncOpenAI.chat.completions.create to verify request kwargs and
response parsing in both directions. Targets the wire shape that vLLM,
Ollama, LM Studio, OpenAI proper, and Azure all speak.
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx2
import jsonschema
import openai
import pytest
from app.services.ai_client import TOPOLOGY_TOOL
from app.services.llm_provider import (
    AIError,
    Message,
    TextBlock,
    ToolChoiceAuto,
    ToolChoiceNone,
    ToolChoiceRequired,
    ToolChoiceTool,
    ToolResultBlock,
    ToolSchema,
    ToolUseBlock,
)
from app.services.providers.openai_provider import (
    OpenAICompatProvider,
    _message_to_openai,
    _response_from_openai,
    _safe_json_loads,
    _sanitize_schema_for_openai,
    _stop_reason_from_openai,
    _tool_choice_to_openai,
    _tool_to_openai,
)

from tests._json_depth import deep_object, in_a_thread_with_a_fixed_stack, past_the_parser_here


def _sdk_tool_call(call_id, name, args_obj):
    """Build a SimpleNamespace mimicking the openai SDK's ChatCompletionMessageToolCall."""
    return SimpleNamespace(
        id=call_id,
        type="function",
        function=SimpleNamespace(name=name, arguments=json.dumps(args_obj)),
    )


def _sdk_message(content=None, tool_calls=None):
    return SimpleNamespace(content=content, tool_calls=tool_calls)


def _sdk_completion(content=None, tool_calls=None, finish_reason="stop", prompt=10, completion=20):
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=_sdk_message(content=content, tool_calls=tool_calls),
                finish_reason=finish_reason,
            )
        ],
        usage=SimpleNamespace(prompt_tokens=prompt, completion_tokens=completion),
    )


def _provider_with_response(completion):
    provider = OpenAICompatProvider(api_key="sk-test", base_url=None, model="test-model")
    create_mock = AsyncMock(return_value=completion)
    provider._client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create_mock))
    )
    return provider, create_mock


# --- Tool choice translation ---


def test_tool_choice_auto():
    assert _tool_choice_to_openai(ToolChoiceAuto()) == "auto"


def test_tool_choice_required():
    assert _tool_choice_to_openai(ToolChoiceRequired()) == "required"


def test_tool_choice_specific_tool():
    assert _tool_choice_to_openai(ToolChoiceTool(name="search")) == {
        "type": "function",
        "function": {"name": "search"},
    }


def test_tool_choice_none():
    assert _tool_choice_to_openai(ToolChoiceNone()) == "none"


def test_an_unknown_tool_choice_raises():
    with pytest.raises(AIError, match="unsupported tool_choice: object"):
        _tool_choice_to_openai(object())


@pytest.mark.asyncio
async def test_call_maps_connection_error_to_unavailable():
    """A transport-layer failure surfaces from the SDK as APIConnectionError; the
    provider translates it to AIProviderUnavailableError so a configured-but-
    unreachable endpoint maps to 503, not a bare 500/502 (issue #280)."""
    import httpx
    from app.services.llm_provider import AIProviderUnavailableError
    from openai import APIConnectionError

    provider = OpenAICompatProvider(api_key="sk-test", base_url=None, model="test-model")
    req = httpx.Request("POST", "http://vllm.test/v1/chat/completions")
    provider._client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=AsyncMock(side_effect=APIConnectionError(request=req))
            )
        )
    )
    with pytest.raises(AIProviderUnavailableError):
        await provider.call(
            system="sys",
            messages=[Message(role="user", content=[TextBlock(text="hi")])],
            tools=None,
            tool_choice=ToolChoiceAuto(),
            max_tokens=100,
            timeout_s=None,
        )


@pytest.mark.asyncio
async def test_call_maps_raw_httpx_transport_error_to_unavailable():
    """A raw httpx.TransportError that reaches the call boundary unwrapped is also
    classified as unreachable (belt-and-suspenders for the SDK connection type)."""
    import httpx
    from app.services.llm_provider import AIProviderUnavailableError

    provider = OpenAICompatProvider(api_key="sk-test", base_url=None, model="test-model")
    provider._client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=AsyncMock(side_effect=httpx.ConnectError("connection refused"))
            )
        )
    )
    with pytest.raises(AIProviderUnavailableError):
        await provider.call(
            system="sys",
            messages=[Message(role="user", content=[TextBlock(text="hi")])],
            tools=None,
            tool_choice=ToolChoiceAuto(),
            max_tokens=100,
            timeout_s=None,
        )


_TOOL = ToolSchema(name="x", description="x", input_schema={"type": "object"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("choice", "wire"),
    [
        (ToolChoiceAuto(), "auto"),
        (ToolChoiceRequired(), "required"),
        (ToolChoiceTool(name="x"), {"type": "function", "function": {"name": "x"}}),
        (ToolChoiceNone(), "none"),
    ],
)
async def test_every_tool_choice_is_sent_with_the_tools(choice, wire):
    """AI-LOOP-3: a tool choice of none still sends the tools (a history holding
    tool_calls is sent with the tools they name) plus "none", which forbids a
    call; every other choice sends the tools and its own form."""
    provider, create_mock = _provider_with_response(_sdk_completion(content="ok"))
    await provider.call(
        system="sys",
        messages=[Message(role="user", content=[TextBlock(text="hi")])],
        tools=[_TOOL],
        tool_choice=choice,
        max_tokens=100,
        timeout_s=None,
    )
    kwargs = create_mock.call_args.kwargs
    assert kwargs["tools"] == [_tool_to_openai(_TOOL)]
    assert kwargs["tool_choice"] == wire


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "choice", [ToolChoiceAuto(), ToolChoiceRequired(), ToolChoiceTool(name="x"), ToolChoiceNone()]
)
async def test_without_tools_no_tool_field_is_sent(choice):
    provider, create_mock = _provider_with_response(_sdk_completion(content="ok"))
    await provider.call(
        system="sys",
        messages=[Message(role="user", content=[TextBlock(text="hi")])],
        tools=None,
        tool_choice=choice,
        max_tokens=100,
        timeout_s=None,
    )
    kwargs = create_mock.call_args.kwargs
    assert "tools" not in kwargs
    assert "tool_choice" not in kwargs


@pytest.mark.asyncio
async def test_call_sends_tools_and_auto_choice():
    provider, create_mock = _provider_with_response(_sdk_completion(content="ok"))
    await provider.call(
        system="sys",
        messages=[Message(role="user", content=[TextBlock(text="hi")])],
        tools=[ToolSchema(name="x", description="x", input_schema={"type": "object"})],
        tool_choice=ToolChoiceAuto(),
        max_tokens=100,
        timeout_s=None,
    )
    kwargs = create_mock.call_args.kwargs
    assert kwargs["tools"][0]["type"] == "function"
    assert kwargs["tool_choice"] == "auto"


# --- Tool schema translation ---


def test_tool_to_openai_wraps_under_function():
    schema = {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}
    result = _tool_to_openai(
        ToolSchema(name="search", description="do search", input_schema=schema)
    )
    assert result == {
        "type": "function",
        "function": {"name": "search", "description": "do search", "parameters": schema},
    }


def test_sanitize_schema_is_passthrough_today():
    """Locks the no-op contract; revisit when vLLM reveals a quirk."""
    schema = {"type": "object", "properties": {"x": {"type": ["string", "null"]}}}
    assert _sanitize_schema_for_openai(schema) is schema


# --- Message translation ---


def test_user_text_message_becomes_single_user_message():
    out = _message_to_openai(Message(role="user", content=[TextBlock(text="hello")]))
    assert out == [{"role": "user", "content": "hello"}]


def test_assistant_with_text_and_tool_use_collapses_to_one_message_with_json_args():
    m = Message(
        role="assistant",
        content=[
            TextBlock(text="Let me check."),
            ToolUseBlock(id="call_1", name="get_device", input={"id": "dev-a"}),
        ],
    )
    out = _message_to_openai(m)
    assert len(out) == 1
    msg = out[0]
    assert msg["role"] == "assistant"
    assert msg["content"] == "Let me check."
    assert len(msg["tool_calls"]) == 1
    tc = msg["tool_calls"][0]
    assert tc["id"] == "call_1"
    assert tc["type"] == "function"
    assert tc["function"]["name"] == "get_device"
    # Critical: arguments MUST be a JSON-encoded string, not the dict object.
    assert tc["function"]["arguments"] == '{"id": "dev-a"}'


def test_assistant_with_tool_use_only_has_null_content():
    m = Message(
        role="assistant",
        content=[ToolUseBlock(id="call_1", name="t", input={})],
    )
    out = _message_to_openai(m)
    assert out[0]["content"] is None


def test_user_with_tool_results_emits_separate_tool_messages():
    """OpenAI requires one role=tool message per tool_call_id, not a single user message."""
    m = Message(
        role="user",
        content=[
            ToolResultBlock(tool_use_id="call_a", content='{"name":"a"}', is_error=False),
            ToolResultBlock(tool_use_id="call_b", content='{"name":"b"}', is_error=False),
        ],
    )
    out = _message_to_openai(m)
    assert len(out) == 2
    assert out[0] == {"role": "tool", "tool_call_id": "call_a", "content": '{"name":"a"}'}
    assert out[1] == {"role": "tool", "tool_call_id": "call_b", "content": '{"name":"b"}'}


def test_tool_result_is_error_true_prepends_sentinel():
    m = Message(
        role="user",
        content=[ToolResultBlock(tool_use_id="call_x", content="device not found", is_error=True)],
    )
    out = _message_to_openai(m)
    assert out[0]["content"].startswith("[tool error] ")
    assert "device not found" in out[0]["content"]


# --- Request structure ---


@pytest.mark.asyncio
async def test_call_prepends_system_message_as_first():
    provider, create_mock = _provider_with_response(_sdk_completion(content="ok"))
    await provider.call(
        system="be helpful",
        messages=[Message(role="user", content=[TextBlock(text="hi")])],
        tools=None,
        tool_choice=ToolChoiceAuto(),
        max_tokens=100,
        timeout_s=None,
    )
    msgs = create_mock.call_args.kwargs["messages"]
    assert msgs[0] == {"role": "system", "content": "be helpful"}
    assert msgs[1]["role"] == "user"


@pytest.mark.asyncio
async def test_call_passes_max_tokens_and_model():
    provider, create_mock = _provider_with_response(_sdk_completion(content="ok"))
    await provider.call(
        system="sys",
        messages=[Message(role="user", content=[TextBlock(text="hi")])],
        tools=None,
        tool_choice=ToolChoiceAuto(),
        max_tokens=2048,
        timeout_s=None,
    )
    kwargs = create_mock.call_args.kwargs
    assert kwargs["max_tokens"] == 2048
    assert kwargs["model"] == "test-model"


# --- Response translation ---


def test_response_extracts_text_and_tool_calls():
    completion = _sdk_completion(
        content="checking now",
        tool_calls=[_sdk_tool_call("call_xyz", "get_device", {"id": "dev"})],
        finish_reason="tool_calls",
        prompt=5,
        completion=7,
    )
    resp = _response_from_openai(completion, "test-model")
    assert len(resp.content) == 2
    assert isinstance(resp.content[0], TextBlock)
    assert resp.content[0].text == "checking now"
    assert isinstance(resp.content[1], ToolUseBlock)
    assert resp.content[1].id == "call_xyz"
    assert resp.content[1].name == "get_device"
    assert resp.content[1].input == {"id": "dev"}
    assert resp.stop_reason == "tool_use"
    assert resp.usage.input_tokens == 5
    assert resp.usage.output_tokens == 7


def test_response_handles_null_content():
    """When the model returns only tool_calls, message.content is None."""
    completion = _sdk_completion(
        content=None,
        tool_calls=[_sdk_tool_call("call_1", "t", {})],
        finish_reason="tool_calls",
    )
    resp = _response_from_openai(completion, "m")
    assert len(resp.content) == 1
    assert isinstance(resp.content[0], ToolUseBlock)


def test_response_handles_no_tool_calls():
    completion = _sdk_completion(content="just text", tool_calls=None, finish_reason="stop")
    resp = _response_from_openai(completion, "m")
    assert len(resp.content) == 1
    assert isinstance(resp.content[0], TextBlock)


def test_response_raises_on_empty_choices():
    completion = SimpleNamespace(
        choices=[], usage=SimpleNamespace(prompt_tokens=0, completion_tokens=0)
    )
    with pytest.raises(AIError):
        _response_from_openai(completion, "m")


# --- Stop reason normalization ---


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("stop", "end_turn"),
        ("tool_calls", "tool_use"),
        ("length", "max_tokens"),
        ("content_filter", "unusable"),
        ("function_call", "tool_use"),  # legacy alias
        (None, "other"),
        ("something_new", "other"),
        ("", "other"),
    ],
)
def test_stop_reason_normalization(raw, expected):
    assert _stop_reason_from_openai(raw) == expected


# What a reply that holds a tool call stops on, by its finish_reason (issue #1983): the
# mapping above, except that `stop` is `tool_use`.
_REASON_WITH_A_CALL = {
    "stop": "tool_use",
    "tool_calls": "tool_use",
    "function_call": "tool_use",
    "length": "max_tokens",
    "content_filter": "unusable",
    "something_new": "other",
    "": "other",
    None: "other",
}


@pytest.mark.parametrize("text", [None, "narration"])
@pytest.mark.parametrize("raw", list(_REASON_WITH_A_CALL))
def test_a_reply_holding_a_call_stops_on_tool_use_only_over_end_turn(raw, text):
    completion = _sdk_completion(
        content=text, tool_calls=[_sdk_tool_call("call_1", "t", {"a": 1})], finish_reason=raw
    )
    resp = _response_from_openai(completion, "m")
    assert resp.stop_reason == _REASON_WITH_A_CALL[raw]
    assert [b.input for b in resp.content if isinstance(b, ToolUseBlock)] == [{"a": 1}]


@pytest.mark.parametrize("tool_calls", [None, []])
@pytest.mark.parametrize("raw", list(_REASON_WITH_A_CALL))
def test_a_reply_holding_no_call_keeps_the_mapped_reason(raw, tool_calls):
    completion = _sdk_completion(content="text", tool_calls=tool_calls, finish_reason=raw)
    resp = _response_from_openai(completion, "m")
    assert resp.stop_reason == _stop_reason_from_openai(raw)


# --- A forced call as it comes over the wire (issue #1983) ---
#
# tests/integration/test_vllm_live.py::test_vllm_returns_tool_use, which no gate runs,
# asks a real endpoint for a forced propose_topology call and asserts three things: a
# call is there, the reply stops on `tool_use`, and the call's input is valid under the
# tool's schema. Here the real SDK reads a body of each shape an endpoint can send, so
# each case says which of the three that shape would fail, if any.

_PROPOSAL = {
    "purpose": "two routers",
    "devices": [
        {"role": "r1", "template_name": "Generic Router"},
        {"role": "r2", "template_name": "Generic Router"},
    ],
    "edges": [{"source_role": "r1", "target_role": "r2", "layer": "L3"}],
}


async def _forced_call_over_the_wire(message: dict, finish_reason: str | None):
    body = {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "created": 0,
        "model": "m",
        "choices": [
            {
                "index": 0,
                "finish_reason": finish_reason,
                "message": {"role": "assistant", **message},
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }
    transport = httpx2.MockTransport(lambda _request: httpx2.Response(200, json=body))
    provider = OpenAICompatProvider(api_key="sk-test", base_url=None, model="m")
    provider._client = openai.AsyncOpenAI(
        api_key="sk-test",
        base_url="http://wire.test/v1",
        http_client=httpx2.AsyncClient(transport=transport),
        max_retries=0,
    )
    return await provider.call(
        system="s",
        messages=[Message(role="user", content=[TextBlock(text="q")])],
        tools=[TOPOLOGY_TOOL],
        tool_choice=ToolChoiceTool(name="propose_topology"),
        max_tokens=64,
        timeout_s=None,
    )


def _wire_call(arguments, **overrides) -> dict:
    function = {"name": "propose_topology", "arguments": arguments}
    return {"id": "call_1", "type": "function", "function": function, **overrides}


_GOOD = json.dumps(_PROPOSAL)
_NO_ID = {k: v for k, v in _wire_call(_GOOD).items() if k != "id"}
_OFF_SCHEMA = json.dumps({**_PROPOSAL, "edges": [{"source_role": "r1", "target_role": "r2"}]})
# Each case: the message, its finish_reason, and which of (a call, `tool_use`, a valid
# input) the reply gives.
_WIRE_CASES = {
    "null content": ({"content": None, "tool_calls": [_wire_call(_GOOD)]}, "stop", (1, 1, 1)),
    "empty content": ({"content": "", "tool_calls": [_wire_call(_GOOD)]}, "stop", (1, 1, 1)),
    "no content key": ({"tool_calls": [_wire_call(_GOOD)]}, "stop", (1, 1, 1)),
    "reasoning beside the call": (
        {"content": None, "reasoning_content": "hm", "tool_calls": [_wire_call(_GOOD)]},
        "stop",
        (1, 1, 1),
    ),
    "a call without an id": ({"content": None, "tool_calls": [_NO_ID]}, "stop", (1, 1, 1)),
    "arguments as an object": (
        {"content": None, "tool_calls": [_wire_call(_PROPOSAL)]},
        "stop",
        (1, 1, 0),
    ),
    "arguments encoded twice": (
        {"content": None, "tool_calls": [_wire_call(json.dumps(_GOOD))]},
        "stop",
        (1, 1, 0),
    ),
    "malformed arguments": (
        {"content": None, "tool_calls": [_wire_call(_GOOD[:-5])]},
        "stop",
        (1, 1, 0),
    ),
    "arguments off the schema": (
        {"content": None, "tool_calls": [_wire_call(_OFF_SCHEMA)]},
        "stop",
        (1, 1, 0),
    ),
    "cut at the token cap": (
        {"content": None, "tool_calls": [_wire_call(_GOOD[:-5])]},
        "length",
        (1, 0, 0),
    ),
    "the call written as text": ({"content": _GOOD, "tool_calls": []}, "stop", (0, 0, 0)),
    "the call in the legacy field": (
        {"content": None, "function_call": {"name": "propose_topology", "arguments": _GOOD}},
        "function_call",
        (0, 1, 0),
    ),
}


@pytest.mark.parametrize("case", list(_WIRE_CASES))
async def test_a_forced_call_over_the_wire(case):
    message, finish_reason, expected = _WIRE_CASES[case]

    resp = await _forced_call_over_the_wire(message, finish_reason)

    calls = [b for b in resp.content if isinstance(b, ToolUseBlock)]
    schema = jsonschema.Draft202012Validator(TOPOLOGY_TOOL.input_schema)
    valid = bool(calls) and schema.is_valid(calls[0].input)
    assert (len(calls), resp.stop_reason == "tool_use", valid) == expected


# --- Tool call ID round-trip (the most critical correctness test) ---


@pytest.mark.asyncio
async def test_tool_call_id_round_trips_verbatim():
    """OpenAI rejects requests where role=tool's tool_call_id doesn't match a
    prior tool_calls[i].id from the assistant turn. Lock the contract."""
    # Simulate the loop: assistant returns a tool_call with a specific ID;
    # the orchestrator echoes it back in the next turn.
    given_id = "call_RANDOM_abc_123"
    msg = Message(
        role="user",
        content=[ToolResultBlock(tool_use_id=given_id, content='{"ok":true}', is_error=False)],
    )
    out = _message_to_openai(msg)
    assert out[0]["tool_call_id"] == given_id


# --- Arguments JSON safety ---


def test_safe_json_loads_returns_empty_dict_on_malformed():
    assert _safe_json_loads("not { json }") == {}


def test_a_number_python_cannot_read_is_malformed_and_its_reply_keeps_its_tokens():
    """A ValueError that is no JSONDecodeError: let through, it took the reply's token counts
    with it, and nothing was booked."""
    call = _sdk_tool_call("c1", "propose_template", {})
    call.function.arguments = '{"sections": [], "name": 1' + "0" * 5000 + "}"
    answer = _response_from_openai(_sdk_completion(tool_calls=[call]), "m")
    assert [block.input for block in answer.content] == [{}]
    assert answer.usage.input_tokens + answer.usage.output_tokens > 0
    assert answer.input_fault == "unreadable"


def test_safe_json_loads_returns_empty_on_none():
    assert _safe_json_loads(None) == {}


def test_safe_json_loads_returns_empty_on_non_dict():
    """Tool arguments must be an object; a JSON array or scalar is treated as missing."""
    assert _safe_json_loads('["a","b"]') == {}
    assert _safe_json_loads('"just a string"') == {}


def test_safe_json_loads_decodes_well_formed_object():
    assert _safe_json_loads('{"id": "dev", "n": 1}') == {"id": "dev", "n": 1}


@pytest.mark.parametrize(
    ("arguments", "fault"),
    [
        ('{"a": 1, "b": {"a": 1}, "c": [{"a": 1}, {"a": 1}]}', None),
        ('{"a": 1, "a": 1}', "repeated_key"),
        ('{"a": {"b": 1, "b": 2}}', "repeated_key"),
        ('{"a": [1, {"b": null, "c": 1, "b": null}, {}]}', "repeated_key"),
        # The same key, written in two ways.
        ('{"a": 1, "\\u0061": 2}', "repeated_key"),
        ('{"a": 1, "A": 2, "a ": 3}', None),
        ("{}", None),
        # Cut, or no object.
        ('{"a": 1, "a"', "unreadable"),
        ('{"a": 1, "a": 1, "b"', "unreadable"),
        ("", "unreadable"),
        (None, "unreadable"),
        ("[]", "unreadable"),
        ("null", "unreadable"),
        ('[{"a": 1, "a": 1}]', "unreadable"),
        ("[" * 200000, "unreadable"),
    ],
)
def test_a_fault_of_the_arguments_is_reported_beside_an_honest_call(arguments, fault):
    call = _sdk_tool_call("c1", "propose_template", {})
    call.function.arguments = arguments
    honest = _sdk_tool_call("c0", "propose_template", {"a": 1})
    for calls in ([call], [honest, call]):
        answer = _response_from_openai(_sdk_completion(tool_calls=calls), "m")
        assert answer.input_fault == fault
    assert _response_from_openai(_sdk_completion(content="x"), "m").input_fault is None


def test_of_two_faults_the_unreadable_one_is_reported():
    twice, cut = (_sdk_tool_call(f"c{n}", "propose_template", {}) for n in (1, 2))
    twice.function.arguments, cut.function.arguments = '{"a": 1, "a": 2}', '{"a": 1'
    for calls in ([twice, cut], [cut, twice]):
        assert _response_from_openai(_sdk_completion(tool_calls=calls), "m").input_fault == (
            "unreadable"
        )


def test_safe_json_loads_malformed_never_logs_raw_content(caplog):
    """Issue #887: a malformed tool-call arguments string is model output and
    can carry a credential-shaped fragment (a truncated password value the
    model echoed or hallucinated). The warning must carry only the failure's
    SHAPE (length, decoder error position, error class, tool name), never the
    raw text, in the extra dict AND once formatted through JSONFormatter.
    """
    from herd_common.logging import JSONFormatter

    credential_fragment = '{"password": "S3cr3t-Do-Not-Leak-9c2"'  # malformed: unterminated
    with caplog.at_level("WARNING"):
        result = _safe_json_loads(credential_fragment, tool_name="schedule_config_apply")

    assert result == {}
    assert len(caplog.records) == 1
    record = caplog.records[0]

    # Not present as a raw string anywhere on the record's own extras.
    for value in vars(record).values():
        assert "S3cr3t-Do-Not-Leak-9c2" not in str(value)
        assert "password" not in str(value)

    assert record.tool_name == "schedule_config_apply"
    assert record.raw_length == len(credential_fragment)
    assert record.error_kind == "JSONDecodeError"
    assert isinstance(record.error_position, int)

    formatted = JSONFormatter("ai-orchestrator").format(record)
    assert "S3cr3t-Do-Not-Leak-9c2" not in formatted
    assert "password" not in formatted
    assert '"raw_length"' in formatted
    assert '"error_position"' in formatted
    assert '"error_kind": "JSONDecodeError"' in formatted
    assert '"tool_name": "schedule_config_apply"' in formatted


def test_safe_json_loads_type_error_has_no_error_position(caplog):
    """A non-str/bytes argument (TypeError from json.loads) has no .pos; the
    warning must degrade to error_position=None rather than raising."""
    with caplog.at_level("WARNING"):
        result = _safe_json_loads(12345, tool_name="get_device")  # type: ignore[arg-type]

    assert result == {}
    record = caplog.records[0]
    assert record.error_kind == "TypeError"
    assert record.error_position is None


def test_safe_json_loads_arguments_past_the_parsers_depth_limit_are_empty(caplog):
    """Issue #1914: arguments nested past what json.loads can read raise RecursionError
    there; they decode as no arguments, with the same shape-only warning, never an
    exception out of the provider. The depth is found in the thread that parses, whose
    stack the test sets (tests/_json_depth.py): a fixed 20000 parses on Python 3.14."""

    def check() -> tuple[str, dict]:
        raw = past_the_parser_here(deep_object)
        return raw, _safe_json_loads(raw, tool_name="get_device")

    with caplog.at_level("WARNING"):
        raw, result = in_a_thread_with_a_fixed_stack(check)

    assert result == {}
    [record] = caplog.records
    assert record.getMessage() == "openai_tool_arguments_malformed"
    assert record.error_kind == "RecursionError"
    assert record.raw_length == len(raw)
    assert record.error_position is None
    assert record.tool_name == "get_device"


@pytest.mark.asyncio
async def test_malformed_tool_arguments_surface_as_empty_input():
    """The dispatcher's argument validator catches the empty-args case."""
    bad_tc = SimpleNamespace(
        id="call_x",
        type="function",
        function=SimpleNamespace(name="get_device", arguments="not { json }"),
    )
    completion = _sdk_completion(content=None, tool_calls=[bad_tc], finish_reason="tool_calls")
    resp = _response_from_openai(completion, "m")
    assert len(resp.content) == 1
    block = resp.content[0]
    assert isinstance(block, ToolUseBlock)
    assert block.input == {}
    assert block.id == "call_x"


# --- Timeout and SDK error behavior ---


@pytest.mark.asyncio
async def test_call_raises_aierror_on_timeout():
    provider = OpenAICompatProvider(api_key="sk-test", base_url=None, model="m")

    async def _hang(**_kwargs):
        import asyncio as _a

        await _a.sleep(10)

    provider._client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=_hang))
    )
    with pytest.raises(AIError) as exc:
        await provider.call(
            system="sys",
            messages=[Message(role="user", content=[TextBlock(text="hi")])],
            tools=None,
            tool_choice=ToolChoiceAuto(),
            max_tokens=100,
            timeout_s=0.05,
        )
    assert "exceeded" in str(exc.value).lower()
    # Issue #2034: the class a route can answer a stalled model by (AI-PROV-11).
    from app.services.llm_provider import AICallTimeoutError

    assert type(exc.value) is AICallTimeoutError
    assert str(exc.value) == "AI call exceeded 0.05s"


@pytest.mark.asyncio
async def test_call_propagates_sdk_exceptions():
    class _RateLimited(Exception):
        pass

    provider = OpenAICompatProvider(api_key="sk-test", base_url=None, model="m")
    provider._client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(create=AsyncMock(side_effect=_RateLimited("429")))
        )
    )
    with pytest.raises(_RateLimited):
        await provider.call(
            system="sys",
            messages=[Message(role="user", content=[TextBlock(text="hi")])],
            tools=None,
            tool_choice=ToolChoiceAuto(),
            max_tokens=100,
            timeout_s=None,
        )


# --- Local-server "EMPTY" api_key handling ---


def test_blank_api_key_becomes_empty_placeholder():
    """AsyncOpenAI rejects truly blank keys; vLLM/Ollama accept any non-empty string."""
    provider = OpenAICompatProvider(api_key="", base_url="http://vllm:8000/v1", model="m")
    # The SDK was constructed with api_key="EMPTY"; verify by reading what it stored.
    # We don't introspect AsyncOpenAI internals beyond confirming construction did not raise.
    assert provider._client is not None


def test_verify_tls_true_uses_default_http_client():
    """verify_tls=True (the default) passes http_client=None so the SDK verifies TLS normally."""
    with patch("app.services.providers.openai_provider.AsyncOpenAI") as mock_openai:
        OpenAICompatProvider(api_key="k", base_url="https://vllm:8000/v1", model="m")
    _, kwargs = mock_openai.call_args
    assert kwargs["http_client"] is None


def test_verify_tls_false_injects_non_verifying_http_client():
    """verify_tls=False builds an httpx client with verify=False (for self-signed on-prem
    endpoints) and hands it to AsyncOpenAI, so verification is skipped before auth."""
    sentinel = object()
    with (
        patch("app.services.providers.openai_provider.AsyncOpenAI") as mock_openai,
        patch(
            "app.services.providers.openai_provider.httpx.AsyncClient",
            return_value=sentinel,
        ) as mock_async_client,
    ):
        OpenAICompatProvider(
            api_key="k",
            base_url="https://self-signed:8000/v1",
            model="m",
            verify_tls=False,
        )
    mock_async_client.assert_called_once_with(verify=False)
    _, kwargs = mock_openai.call_args
    assert kwargs["http_client"] is sentinel


def test_ca_cert_verifies_against_bundle_and_takes_precedence():
    """ca_cert builds an SSL context from the bundle and verifies against it
    (fail-closed), overriding verify_tls."""
    client_sentinel = object()
    ctx_sentinel = object()
    with (
        patch("app.services.providers.openai_provider.AsyncOpenAI") as mock_openai,
        patch(
            "app.services.providers.openai_provider.ssl.create_default_context",
            return_value=ctx_sentinel,
        ) as mock_ctx,
        patch(
            "app.services.providers.openai_provider.httpx.AsyncClient",
            return_value=client_sentinel,
        ) as mock_async_client,
    ):
        OpenAICompatProvider(
            api_key="k",
            base_url="https://self-signed:8000/v1",
            model="m",
            verify_tls=True,
            ca_cert="/certs/spark-ca.pem",
        )
    mock_ctx.assert_called_once_with(cafile="/certs/spark-ca.pem")
    mock_async_client.assert_called_once_with(verify=ctx_sentinel)
    _, kwargs = mock_openai.call_args
    assert kwargs["http_client"] is client_sentinel
