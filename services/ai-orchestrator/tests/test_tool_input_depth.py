"""Issue #1914, unit: the depth bound on a model's tool input (AI-TOOL-14, AI-GEN-17).

The bound is 63 levels for each argument of a tool call, the argument itself level 1
(the input holding it one level more), and 63 levels for a topology proposal, the
proposal itself level 1, written here as literals rather than read from the product.
Three argument shapes are measured: objects in objects, arrays in arrays, and the two
alternating.
"""

import asyncio
import json
import logging
import uuid

import httpx
import pytest
from app.config import settings
from app.services.ai_client import AIClient, AIError
from app.services.conversation_repo import _blocks_to_json
from app.services.llm_provider import (
    ProviderResponse,
    StreamDone,
    TextBlock,
    TextDelta,
    ToolResultBlock,
    ToolUseBlock,
    Usage,
)
from app.services.tools import ToolDispatcher, _summarise_args, withhold_deep_tool_inputs

from tests._json_depth import (
    deep_object,
    in_a_thread_with_a_fixed_stack,
    past_the_parser_here,
    refused_depth,
)

RESERVATION_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
DEVICE = "33333333-3333-3333-3333-333333333333"
PLACEHOLDER = {
    "withheld": True,
    "note": (
        "HERD withheld this tool call's input because an argument of it is nested "
        "deeper than 63 levels."
    ),
}
SHAPES = ["dict", "list", "mixed"]
TOO_DEEP = [64, 500, 5000]


def _refusal(tool: str) -> str:
    return (
        f"an argument of {tool} is nested deeper than 63 levels; call it again with a flatter value"
    )


def _input(levels: int, shape: str) -> dict:
    """A get_device input whose `nest` argument nests exactly `levels` deep, the
    argument itself level 1 (the input is one level deeper)."""
    if shape == "dict":
        chain: object = {}
        for _ in range(levels - 1):
            chain = {"k": chain}
    elif shape == "list":
        chain = []
        for _ in range(levels - 1):
            chain = [chain]
    else:
        chain = {}
        for index in range(levels - 1):
            chain = [chain] if index % 2 == 0 else {"k": chain}
    return {"device_id": DEVICE, "nest": chain}


def test_the_input_builder_counts_the_argument_as_level_one():
    assert _input(3, "dict") == {"device_id": DEVICE, "nest": {"k": {"k": {}}}}
    assert _input(3, "list") == {"device_id": DEVICE, "nest": [[[]]]}
    assert _input(3, "mixed") == {"device_id": DEVICE, "nest": {"k": [{}]}}


# --- The dispatcher refuses before anything reads the input ------------------------


@pytest.fixture
async def dispatcher_harness(monkeypatch):
    """A dispatcher whose upstream records every request (the reservation's device
    list answers with DEVICE) and whose get_device handler records each call."""
    requests: list[str] = []
    handled: list[dict] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        requests.append(f"{request.method} {request.url.path}")
        return httpx.Response(200, json={"id": str(RESERVATION_ID), "device_ids": [DEVICE]})

    async def get_device(self, args):
        handled.append(args)
        return {"id": DEVICE}

    monkeypatch.setattr(ToolDispatcher, "_tool_get_device", get_device)
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
        yield (
            ToolDispatcher(token="t", reservation_id=RESERVATION_ID, http_client=http),
            requests,
            handled,
        )


@pytest.mark.parametrize("shape", SHAPES)
async def test_an_input_at_the_bound_reaches_the_handler(dispatcher_harness, shape):
    dispatcher, requests, handled = dispatcher_harness
    tool_input = _input(63, shape)

    result = await dispatcher.dispatch("get_device", tool_input)

    assert result == {"content": json.dumps({"id": DEVICE}), "is_error": False}
    assert handled == [tool_input]
    assert len(requests) == 1 and requests[0].endswith(f"/{RESERVATION_ID}")
    assert dispatcher.call_log[0].error is None
    assert dispatcher.call_log[0].arguments_summary == _summarise_args(tool_input) != ""


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("levels", TOO_DEEP)
async def test_an_input_past_the_bound_is_refused_before_the_scope_check_and_handler(
    dispatcher_harness, levels, shape
):
    dispatcher, requests, handled = dispatcher_harness
    refusal = _refusal("get_device")

    result = await dispatcher.dispatch("get_device", _input(levels, shape))

    assert result == {
        "content": json.dumps({"is_error": True, "message": refusal}),
        "is_error": True,
    }
    assert handled == []
    # The device argument names a device of the reservation, but the scope check
    # never ran: not even the device list was read.
    assert requests == []
    [record] = dispatcher.call_log
    assert (record.name, record.arguments_summary, record.error) == ("get_device", "", refusal)


async def test_a_deep_input_to_an_unknown_tool_keeps_the_unknown_tool_refusal(
    dispatcher_harness,
):
    """The depth refusal names only a tool HERD has a handler for."""
    dispatcher, requests, _handled = dispatcher_harness

    result = await dispatcher.dispatch("no_such_tool", _input(64, "dict"))

    assert json.loads(result["content"]) == {
        "is_error": True,
        "message": "unknown tool: no_such_tool",
    }
    assert requests == []
    assert dispatcher.call_log[0].arguments_summary == ""


async def test_a_deep_input_to_a_disabled_write_tool_is_summarized_as_nothing(
    dispatcher_harness, monkeypatch
):
    monkeypatch.setattr(settings, "ai_write_tools_enabled", False)
    dispatcher, requests, _handled = dispatcher_harness

    result = await dispatcher.dispatch("propose_config_change", _input(5000, "mixed"))

    assert json.loads(result["content"])["message"] == "write tools are disabled"
    assert requests == []
    assert dispatcher.call_log[0].arguments_summary == ""


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("levels", [1, 62, 63, 64, 65])
async def test_the_dispatcher_refuses_exactly_the_calls_kept_withheld(
    dispatcher_harness, levels, shape
):
    """One rule decides both: a call that ran is never kept with the placeholder, and
    a call refused for depth is never kept whole."""
    dispatcher, _requests, handled = dispatcher_harness
    tool_input = _input(levels, shape)

    result = await dispatcher.dispatch("get_device", tool_input)
    [kept] = withhold_deep_tool_inputs(
        [ToolUseBlock(id="toolu_1", name="get_device", input=tool_input)]
    )

    refused = result["is_error"]
    assert refused is (levels > 63)
    assert (handled == []) is refused
    assert (kept.input == PLACEHOLDER) is refused
    assert (kept.input is tool_input) is not refused


# --- The kept form of a reply --------------------------------------------------------


@pytest.mark.parametrize("shape", SHAPES)
def test_an_input_at_the_bound_is_kept_as_sent(shape):
    block = ToolUseBlock(id="toolu_1", name="get_device", input=_input(63, shape))

    assert withhold_deep_tool_inputs([block])[0] is block


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("levels", TOO_DEEP)
def test_an_input_past_the_bound_is_kept_as_the_placeholder(levels, shape):
    text = TextBlock(text="checking")
    deep = ToolUseBlock(id="toolu_2", name="get_device", input=_input(levels, shape))
    shallow = ToolUseBlock(id="toolu_3", name="get_device", input={"device_id": DEVICE})
    result = ToolResultBlock(tool_use_id="toolu_0", content="{}")
    blocks = [text, deep, shallow, result]

    kept = withhold_deep_tool_inputs(blocks)

    assert kept == [
        text,
        ToolUseBlock(id="toolu_2", name="get_device", input=PLACEHOLDER),
        shallow,
        result,
    ]
    assert kept[0] is text and kept[2] is shallow and kept[3] is result
    assert blocks[1] is deep  # the list it was given is not changed


@pytest.mark.parametrize("levels", TOO_DEEP)
def test_persistence_stores_a_deep_input_as_the_placeholder_and_says_so(levels, caplog):
    """Belt and braces at the write: a deep block that reaches it anyway is stored."""
    block = ToolUseBlock(id="toolu_2", name="get_device", input=_input(levels, "dict"))

    with caplog.at_level(logging.WARNING, logger="app.services.conversation_repo"):
        stored = _blocks_to_json([block])

    assert stored == [
        {"type": "tool_use", "id": "toolu_2", "name": "get_device", "input": PLACEHOLDER}
    ]
    warnings = [r for r in caplog.records if r.name == "app.services.conversation_repo"]
    assert [r.getMessage() for r in warnings] == ["ai_tool_input_withheld_at_persistence"]


def test_persistence_stores_an_input_at_the_bound_as_sent_without_a_warning(caplog):
    block = ToolUseBlock(id="toolu_2", name="get_device", input=_input(63, "mixed"))

    with caplog.at_level(logging.WARNING, logger="app.services.conversation_repo"):
        stored = _blocks_to_json([block])

    assert stored[0]["input"] == _input(63, "mixed")
    assert [r for r in caplog.records if r.name == "app.services.conversation_repo"] == []


# --- Every path of the loop that keeps a reply ---------------------------------------


def _reply(content, stop_reason="end_turn") -> ProviderResponse:
    return ProviderResponse(content, stop_reason, Usage(1, 1), "scripted")


class _Replies:
    """Answers each call with the next reply; streams it when asked to."""

    def __init__(self, replies: list[ProviderResponse]) -> None:
        self.replies = list(replies)

    async def call(self, **kwargs):
        return self.replies.pop(0)


class _StreamedReplies(_Replies):
    async def call_stream(self, **kwargs):
        response = self.replies.pop(0)
        for block in response.content:
            if isinstance(block, TextBlock):
                yield TextDelta(text=block.text)
        yield StreamDone(response=response)


class _NoDispatch:
    async def dispatch(self, name, tool_input):
        raise AssertionError("no tool should be dispatched")


async def _run(client: AIClient, dispatcher, *, streaming: bool, max_iterations: int = 8):
    if not streaming:
        return await client.answer_reservation_question_with_tools(
            messages=[], dispatcher=dispatcher, max_iterations=max_iterations
        )
    done = None
    async for event in client.answer_reservation_question_streaming(
        messages=[], dispatcher=dispatcher, max_iterations=max_iterations
    ):
        if event.type == "done":
            done = event.result
    return done


@pytest.mark.parametrize("provider_class", [_Replies, _StreamedReplies])
async def test_a_final_reply_holding_a_deep_tool_call_keeps_no_call(provider_class):
    """A reply that ends the loop (not stop_reason tool_use) is kept without its tool
    calls (AI-LOOP-9), so a deep input in one is kept neither whole nor withheld."""
    deep = ToolUseBlock(id="toolu_9", name="get_device", input=_input(500, "list"))
    provider = provider_class([_reply([TextBlock(text="Done."), deep])])
    client = AIClient(provider=provider, max_tokens=64)

    result = await _run(client, _NoDispatch(), streaming=provider_class is _StreamedReplies)

    assert result.segments[-1].assistant_blocks == [TextBlock(text="Done.")]


class _Results:
    def __init__(self) -> None:
        self.dispatched: list[str] = []

    async def dispatch(self, name, tool_input):
        self.dispatched.append(name)
        return {"content": "{}", "is_error": False}


@pytest.mark.parametrize("provider_class", [_Replies, _StreamedReplies])
async def test_the_forced_closing_reply_holding_a_deep_tool_call_keeps_no_call(provider_class):
    """After the iteration cap the closing call offers no tools; a tool call in its
    reply is not kept (AI-LOOP-9), whatever its depth."""
    shallow = ToolUseBlock(id="toolu_1", name="get_device", input={"device_id": DEVICE})
    deep = ToolUseBlock(id="toolu_9", name="get_device", input=_input(64, "dict"))
    provider = provider_class(
        [
            _reply([shallow], stop_reason="tool_use"),
            _reply([TextBlock(text="Out of budget."), deep]),
        ]
    )
    client = AIClient(provider=provider, max_tokens=64)
    dispatcher = _Results()

    result = await _run(
        client, dispatcher, streaming=provider_class is _StreamedReplies, max_iterations=1
    )

    assert dispatcher.dispatched == ["get_device"]
    assert result.segments[0].assistant_blocks == [shallow]
    assert result.segments[-1].assistant_blocks == [TextBlock(text="Out of budget.")]


# --- The proposal of the generate route (AI-GEN-17) ----------------------------------


def _proposal(levels: int) -> dict:
    """A proposal nested exactly `levels` deep, the proposal itself level 1: the
    device's `config` holds the chain."""
    chain: dict = {}
    for _ in range(levels - 4):
        chain = {"k": chain}
    return {
        "purpose": "p",
        "devices": [{"role": "a", "template_name": "EX3400", "config": chain}],
        "edges": [],
    }


def test_the_proposal_builder_counts_the_proposal_as_level_one():
    assert _proposal(5)["devices"] == [
        {"role": "a", "template_name": "EX3400", "config": {"k": {}}}
    ]


async def test_a_proposal_at_the_bound_is_returned():
    tool_use = ToolUseBlock(id="t", name="propose_topology", input=_proposal(63))
    client = AIClient(provider=_Replies([_reply([tool_use])]), max_tokens=64)

    proposal, _usage = await client.propose_topology(inventory_block="", user_prompt="x")

    assert proposal == _proposal(63)


@pytest.mark.parametrize("levels", TOO_DEEP)
async def test_a_proposal_past_the_bound_is_no_usable_answer(levels):
    tool_use = ToolUseBlock(id="t", name="propose_topology", input=_proposal(levels))
    client = AIClient(provider=_Replies([_reply([tool_use])]), max_tokens=64)

    with pytest.raises(AIError) as raised:
        await client.propose_topology(inventory_block="", user_prompt="x")

    assert str(raised.value) == "AI proposal is nested deeper than 63 levels"
    assert (raised.value.usage.input_tokens, raised.value.usage.output_tokens) == (1, 1)


@pytest.mark.parametrize("levels", [64, 500])
async def test_a_text_proposal_past_the_bound_is_no_usable_answer(levels):
    text = TextBlock(text=json.dumps(_proposal(levels)))
    client = AIClient(provider=_Replies([_reply([text])]), max_tokens=64)

    with pytest.raises(AIError, match="^AI proposal is nested deeper than 63 levels$"):
        await client.propose_topology(inventory_block="", user_prompt="x")


async def test_a_text_proposal_at_the_bound_is_returned():
    text = TextBlock(text=json.dumps(_proposal(63)))
    client = AIClient(provider=_Replies([_reply([text])]), max_tokens=64)

    proposal, _usage = await client.propose_topology(inventory_block="", user_prompt="x")

    assert proposal == _proposal(63)


# The depth past the JSON parser is found where each check runs, never a constant: a
# text nested 20,000 deep, the depth these tests once hardcoded, parses on Python 3.14
# in an 8 MiB stack (tests/_json_depth.py). Each check runs in a thread whose stack the
# test sets and builds its text there, before the product parses it deeper in the
# same stack.


def test_the_text_past_the_parser_is_past_it():
    """The search is right: at the depth found here `json.loads` refuses the text, and
    one level shallower it parses."""

    def check() -> None:
        depth = refused_depth(deep_object)
        with pytest.raises(RecursionError):
            json.loads(deep_object(depth))
        json.loads(deep_object(depth - 1))
        with pytest.raises(RecursionError):
            json.loads(past_the_parser_here(deep_object))

    in_a_thread_with_a_fixed_stack(check)


def test_a_text_proposal_past_the_json_parser_is_no_usable_answer():
    """Text the JSON parser cannot read for depth is no candidate, as text that is not
    JSON is not: no tool_use block, so no usable answer, with the call's tokens."""

    def check() -> AIError:
        text = TextBlock(text=past_the_parser_here(deep_object))
        client = AIClient(provider=_Replies([_reply([text])]), max_tokens=64)
        with pytest.raises(AIError) as raised:
            asyncio.run(client.propose_topology(inventory_block="", user_prompt="x"))
        return raised.value

    error = in_a_thread_with_a_fixed_stack(check)
    assert str(error) == "AI did not return a tool_use block"
    assert (error.usage.input_tokens, error.usage.output_tokens) == (1, 1)


def test_the_text_fallback_reads_on_past_a_text_the_json_parser_cannot_read():
    def check() -> dict:
        deep = TextBlock(text=past_the_parser_here(deep_object))
        usable = TextBlock(text=json.dumps(_proposal(5)))
        client = AIClient(provider=_Replies([_reply([deep, usable])]), max_tokens=64)
        proposal, _usage = asyncio.run(client.propose_topology(inventory_block="", user_prompt="x"))
        return proposal

    assert in_a_thread_with_a_fixed_stack(check) == _proposal(5)


def test_an_anthropic_proposal_past_the_json_parser_is_a_failed_call():
    """A propose_topology call nested past the JSON parser's limit never reaches the
    depth bound on the Anthropic provider: its SDK cannot read the response, and the
    call fails with no usage read (AI-GEN-17)."""
    import anthropic
    import httpx2
    from app.services.providers.anthropic_provider import AnthropicProvider

    def check() -> AIError:
        body = (
            '{"id": "msg_1", "type": "message", "role": "assistant", "model": "m",'
            ' "stop_reason": "tool_use", "stop_sequence": null,'
            ' "usage": {"input_tokens": 1, "output_tokens": 1},'
            ' "content": [{"type": "tool_use", "id": "t", "name": "propose_topology",'
            ' "input": ' + past_the_parser_here(deep_object) + "}]}"
        )
        provider = AnthropicProvider(api_key="k", model="m")
        provider._client = anthropic.AsyncAnthropic(
            api_key="k",
            http_client=httpx2.AsyncClient(
                transport=httpx2.MockTransport(
                    lambda request: httpx2.Response(
                        200, content=body, headers={"content-type": "application/json"}
                    )
                )
            ),
        )
        client = AIClient(provider=provider, max_tokens=64)
        with pytest.raises(AIError) as raised:
            asyncio.run(client.propose_topology(inventory_block="", user_prompt="x"))
        return raised.value

    error = in_a_thread_with_a_fixed_stack(check)
    assert isinstance(error.__cause__, RecursionError)
    assert error.usage is None
