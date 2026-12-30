"""Orchestration tests for AIClient.

Targets the AIClient public surface (propose_topology,
suggest_template_identity, draft_recipe, answer_reservation_question_with_tools)
through a _FakeProvider that satisfies the LLMProvider Protocol. SDK-translation
correctness lives in test_anthropic_provider.py.
"""

import json
import logging
import uuid
from typing import Any

import pytest
from app.services.ai_client import (
    NO_SUMMARY_FALLBACK_ANSWER,
    AIClient,
    AIError,
    AIProviderUnavailableError,
    TurnSegment,
)
from app.services.llm_provider import (
    LLMProvider,
    Message,
    ProviderResponse,
    TextBlock,
    ToolChoiceAuto,
    ToolChoiceNone,
    ToolChoiceTool,
    ToolUseBlock,
    Usage,
)
from app.services.tools import ToolCallRecord, ToolDispatcher, get_active_tool_definitions


class _FakeProvider:
    """In-test LLMProvider. Returns each response in sequence; records all calls."""

    def __init__(
        self,
        *,
        responses: list[ProviderResponse] | None = None,
        raises: BaseException | None = None,
    ) -> None:
        self._responses = list(responses or [])
        self._raises = raises
        self.calls: list[dict[str, Any]] = []

    async def call(self, **kwargs: Any) -> ProviderResponse:
        self.calls.append(kwargs)
        if self._raises is not None:
            raise self._raises
        if not self._responses:
            raise AssertionError("FakeProvider response sequence exhausted")
        return self._responses.pop(0)


def _resp(
    content: list,
    stop_reason: str = "end_turn",
    input_tokens: int = 10,
    output_tokens: int = 20,
) -> ProviderResponse:
    return ProviderResponse(
        content=content,
        stop_reason=stop_reason,
        usage=Usage(input_tokens=input_tokens, output_tokens=output_tokens),
        raw_model="test-model",
    )


def _make_client(provider: LLMProvider, max_tokens: int = 4096) -> AIClient:
    return AIClient(provider=provider, max_tokens=max_tokens)


def _tool_use(name: str, args: dict, block_id: str = "toolu_001") -> ToolUseBlock:
    return ToolUseBlock(id=block_id, name=name, input=args)


def _msgs(seed_block: str, question: str) -> list[Message]:
    """Build the opening messages list the route would persist on first turn:
    seed + wrapped question as a single user message. Matches the Branch 3
    contract where the route owns message construction and AIClient takes the
    pre-built list.
    """
    return [
        Message(
            role="user",
            content=[TextBlock(text=f"{seed_block}\n\n<question>\n{question}\n</question>")],
        )
    ]


# --- build_topology_tool / SYSTEM_PROMPT_TEMPLATE: network elements (issue #632) ---


def test_build_topology_tool_advertises_elements_with_four_value_enum():
    from app.services.ai_client import build_topology_tool

    tool = build_topology_tool()
    elements_schema = tool.input_schema["properties"]["elements"]
    element_type_schema = elements_schema["items"]["properties"]["element_type"]
    assert set(element_type_schema["enum"]) == {
        "vlan_segment",
        "subnet",
        "external_cloud",
        "patch_trunk",
    }
    # role/element_type/label required; attrs optional
    assert set(elements_schema["items"]["required"]) == {"role", "element_type", "label"}
    # elements itself stays optional at the top level (a device-only proposal
    # must still validate against this schema).
    assert "elements" not in tool.input_schema["required"]


def test_build_topology_tool_elements_attrs_allowlist():
    from app.services.ai_client import build_topology_tool

    tool = build_topology_tool()
    attrs_schema = tool.input_schema["properties"]["elements"]["items"]["properties"]["attrs"]
    assert attrs_schema["additionalProperties"] is False
    assert set(attrs_schema["properties"].keys()) == {"vlan_id", "cidr", "description"}


def test_build_topology_tool_elements_shape_unaffected_by_template_names():
    """The template_names enum constrains devices.template_name only; the
    elements array (which has no template concept) is untouched either way."""
    from app.services.ai_client import build_topology_tool

    unconstrained = build_topology_tool()
    constrained = build_topology_tool(["EX3400"])
    assert (
        unconstrained.input_schema["properties"]["elements"]
        == constrained.input_schema["properties"]["elements"]
    )


def test_system_prompt_template_contains_element_guidance():
    from app.services.ai_client import SYSTEM_PROMPT_TEMPLATE

    rendered = SYSTEM_PROMPT_TEMPLATE.format(inventory_block="(none)", allowed_config_keys="vlan")
    assert "shared network element" in rendered
    assert "never connect two" in rendered
    assert "elements to each other" in rendered


# --- propose_topology ---


@pytest.mark.asyncio
async def test_propose_topology_returns_tool_input():
    proposal = {"purpose": "demo", "devices": [], "edges": []}
    provider = _FakeProvider(responses=[_resp([_tool_use("propose_topology", proposal)])])
    client = _make_client(provider)
    out, usage = await client.propose_topology(inventory_block="- Alpha: 1", user_prompt="hi")
    assert out == proposal
    assert (usage.input_tokens, usage.output_tokens) == (10, 20)


@pytest.mark.asyncio
async def test_propose_topology_falls_back_to_text_json_block():
    """If the provider returns a text block (tool_choice not honored), JSON is parsed."""
    payload = '{"purpose":"t","devices":[],"edges":[]}'
    provider = _FakeProvider(responses=[_resp([TextBlock(text=payload)])])
    client = _make_client(provider)
    out, usage = await client.propose_topology(inventory_block="", user_prompt="hi")
    assert out == {"purpose": "t", "devices": [], "edges": []}
    assert (usage.input_tokens, usage.output_tokens) == (10, 20)


@pytest.mark.asyncio
async def test_propose_topology_prefers_tool_use_over_text():
    proposal = {"purpose": "tool-wins", "devices": [], "edges": []}
    provider = _FakeProvider(
        responses=[
            _resp(
                [
                    TextBlock(text='{"purpose":"text","devices":[],"edges":[]}'),
                    _tool_use("propose_topology", proposal),
                ]
            )
        ]
    )
    client = _make_client(provider)
    out, _usage = await client.propose_topology(inventory_block="", user_prompt="hi")
    assert out == proposal


@pytest.mark.asyncio
async def test_propose_topology_raises_when_no_usable_content():
    provider = _FakeProvider(responses=[_resp([])])
    client = _make_client(provider)
    with pytest.raises(AIError):
        await client.propose_topology(inventory_block="", user_prompt="hi")


@pytest.mark.asyncio
async def test_propose_topology_raises_on_malformed_text_json():
    provider = _FakeProvider(responses=[_resp([TextBlock(text="not { json }")])])
    client = _make_client(provider)
    with pytest.raises(AIError):
        await client.propose_topology(inventory_block="", user_prompt="hi")


@pytest.mark.asyncio
async def test_propose_topology_wraps_provider_exceptions_as_aierror():
    """A non-AIError from the provider (rate limit, auth, network, model-not-found)
    is wrapped as AIError at the AIClient boundary, so the routes map it to a clean
    502 instead of an opaque 500. The original exception is preserved as the cause.
    The provider itself stays a thin pass-through (see the provider-level
    test_call_propagates_sdk_exceptions); the error boundary lives here."""

    class _RateLimited(Exception):
        pass

    provider = _FakeProvider(raises=_RateLimited("429"))
    client = _make_client(provider)
    with pytest.raises(AIError) as exc:
        await client.propose_topology(inventory_block="", user_prompt="hi")
    assert isinstance(exc.value.__cause__, _RateLimited)


@pytest.mark.asyncio
async def test_propose_topology_prepends_file_context_when_present():
    provider = _FakeProvider(
        responses=[
            _resp([_tool_use("propose_topology", {"purpose": "p", "devices": [], "edges": []})])
        ]
    )
    client = _make_client(provider)
    await client.propose_topology(
        inventory_block="- Alpha: 1",
        user_prompt="build me a fw",
        file_context="supplementary doc",
    )
    user_msg = provider.calls[0]["messages"][0]
    text = user_msg.content[0].text
    assert "supplementary doc" in text
    assert "=== USER PROMPT ===" in text
    assert "build me a fw" in text


@pytest.mark.asyncio
async def test_propose_topology_omits_file_context_wrapper_when_absent():
    provider = _FakeProvider(
        responses=[
            _resp([_tool_use("propose_topology", {"purpose": "p", "devices": [], "edges": []})])
        ]
    )
    client = _make_client(provider)
    await client.propose_topology(inventory_block="", user_prompt="just this")
    text = provider.calls[0]["messages"][0].content[0].text
    assert text == "just this"


@pytest.mark.asyncio
async def test_propose_topology_forces_tool_choice():
    proposal = {"purpose": "demo", "devices": [], "edges": []}
    provider = _FakeProvider(responses=[_resp([_tool_use("propose_topology", proposal)])])
    client = _make_client(provider)
    await client.propose_topology(inventory_block="", user_prompt="hi")
    tc = provider.calls[0]["tool_choice"]
    assert isinstance(tc, ToolChoiceTool)
    assert tc.name == "propose_topology"


# --- answer_reservation_question_with_tools (tool-use loop) ---


class _FakeDispatcher(ToolDispatcher):
    """The real call log with a dispatch of its own."""

    def __init__(self, returns: list[dict] | None = None) -> None:
        super().__init__(token="t", reservation_id=uuid.uuid4())
        self._returns = list(returns or [])
        self.dispatch_calls: list[tuple[str, dict]] = []

    async def dispatch(self, name: str, args: dict) -> dict:
        self.dispatch_calls.append((name, args))
        self.call_log.append(
            ToolCallRecord(name=name, arguments_summary=str(args)[:50], duration_ms=1)
        )
        if self._returns:
            return self._returns.pop(0)
        return {"content": '{"ok":true}', "is_error": False}


@pytest.mark.asyncio
async def test_tool_loop_zero_tool_calls_returns_text():
    provider = _FakeProvider(
        responses=[_resp([TextBlock(text="Reservation ends at 17:00.")], stop_reason="end_turn")]
    )
    client = _make_client(provider)
    dispatcher = _FakeDispatcher()
    turn = await client.answer_reservation_question_with_tools(
        messages=_msgs("<reservation>\n  id: r1\n</reservation>", "When does my reservation end?"),
        dispatcher=dispatcher,
    )
    answer, usage, stop_reason, iters = turn.answer, turn.usage, turn.stop_reason, turn.iteration
    calls = dispatcher.call_log
    assert answer == "Reservation ends at 17:00."
    assert stop_reason == "end_turn"
    assert iters == 1
    assert calls == []
    assert len(turn.segments) == 1
    assert turn.segments[0].tool_result_blocks == []
    assert dispatcher.dispatch_calls == []
    assert len(provider.calls) == 1
    assert usage.input_tokens == 10
    assert usage.output_tokens == 20


@pytest.mark.asyncio
async def test_tool_loop_one_tool_call_then_text():
    provider = _FakeProvider(
        responses=[
            _resp(
                [_tool_use("get_device", {"device_id": "dev-a"}, "toolu_abc")],
                stop_reason="tool_use",
                input_tokens=12,
                output_tokens=8,
            ),
            _resp(
                [TextBlock(text="Device fw-a is RESERVED.")],
                stop_reason="end_turn",
                input_tokens=30,
                output_tokens=15,
            ),
        ]
    )
    client = _make_client(provider)
    dispatcher = _FakeDispatcher(
        returns=[{"content": '{"name":"fw-a","status":"RESERVED"}', "is_error": False}]
    )
    turn = await client.answer_reservation_question_with_tools(
        messages=_msgs("<reservation>...</reservation>", "What is the status of dev-a?"),
        dispatcher=dispatcher,
    )
    answer, usage, iters = turn.answer, turn.usage, turn.iteration
    calls = dispatcher.call_log
    assert "fw-a" in answer
    assert iters == 2
    assert len(calls) == 1
    assert calls[0].name == "get_device"
    # Branch 3: per-iteration segments are surfaced for persistence.
    assert len(turn.segments) == 2
    assert turn.segments[0].tool_result_blocks  # tool iteration
    assert turn.segments[1].tool_result_blocks == []  # final text iteration
    assert dispatcher.dispatch_calls == [("get_device", {"device_id": "dev-a"})]
    assert usage.input_tokens == 42
    assert usage.output_tokens == 23
    # The follow-up call's last message is a user-role ToolResultBlock list echoing
    # the tool_use_id verbatim.
    follow_up_messages = provider.calls[1]["messages"]
    last = follow_up_messages[-1]
    assert last.role == "user"
    assert len(last.content) == 1
    result_block = last.content[0]
    from app.services.llm_provider import ToolResultBlock

    assert isinstance(result_block, ToolResultBlock)
    assert result_block.tool_use_id == "toolu_abc"
    assert result_block.is_error is False


# --- no text after tools ran this turn (issue #848) ---
#
# The two-case rule: no text AND no tool dispatched still raises unchanged
# (test_tool_loop_iteration_cap_with_no_text_raises_aierror and the exact-
# wording tests in test_reservation_assistant.py pin that). No text AND at
# least one tool dispatched must fall back to the fixed constant instead of
# raising, since the tool's side effects (an inventory write) already ran.


@pytest.mark.asyncio
async def test_tool_loop_no_text_after_successful_tool_returns_fallback():
    provider = _FakeProvider(
        responses=[
            _resp(
                [_tool_use("get_device", {"device_id": "dev-a"}, "toolu_1")],
                stop_reason="tool_use",
            ),
            _resp([], stop_reason="end_turn"),
        ]
    )
    client = _make_client(provider)
    dispatcher = _FakeDispatcher(returns=[{"content": '{"ok":true}', "is_error": False}])
    turn = await client.answer_reservation_question_with_tools(
        messages=_msgs("<reservation/>", "configure it"),
        dispatcher=dispatcher,
    )
    assert turn.answer == NO_SUMMARY_FALLBACK_ANSWER
    assert dispatcher.dispatch_calls == [("get_device", {"device_id": "dev-a"})]
    # The final segment must carry the fallback as a real TextBlock, not empty
    # content, so a later turn's replayed history is never an empty assistant
    # message.
    final_blocks = turn.segments[-1].assistant_blocks
    assert len(final_blocks) == 1
    assert isinstance(final_blocks[0], TextBlock)
    # Literal wording pin (not just the imported constant), so an accidental
    # wording change to NO_SUMMARY_FALLBACK_ANSWER itself is caught too.
    assert final_blocks[0].text == (
        "I ran the steps above but did not produce a summary. Check the tool "
        "results for what was done, or ask me again."
    )


@pytest.mark.asyncio
async def test_tool_loop_no_text_after_failed_tool_returns_fallback():
    """A dispatched tool that errored still ran: the fallback applies the same
    way as a successful dispatch (the model tried, the loop must not pretend
    nothing happened)."""
    provider = _FakeProvider(
        responses=[
            _resp(
                [_tool_use("get_device", {"device_id": "dev-a"}, "toolu_1")],
                stop_reason="tool_use",
            ),
            _resp([], stop_reason="end_turn"),
        ]
    )
    client = _make_client(provider)
    dispatcher = _FakeDispatcher(
        returns=[{"content": '{"is_error":true,"message":"boom"}', "is_error": True}]
    )
    turn = await client.answer_reservation_question_with_tools(
        messages=_msgs("<reservation/>", "configure it"),
        dispatcher=dispatcher,
    )
    assert turn.answer == NO_SUMMARY_FALLBACK_ANSWER


@pytest.mark.asyncio
async def test_tool_loop_no_text_after_tools_logs_warning(caplog):
    import logging as _logging

    provider = _FakeProvider(
        responses=[
            _resp(
                [_tool_use("get_device_ports", {"device_id": "dev-a"}, "toolu_9")],
                stop_reason="tool_use",
            ),
            _resp([], stop_reason="end_turn"),
        ]
    )
    client = _make_client(provider)
    dispatcher = _FakeDispatcher(returns=[{"content": "[]", "is_error": False}])
    with caplog.at_level(_logging.WARNING):
        await client.answer_reservation_question_with_tools(
            messages=_msgs("<reservation/>", "configure it"),
            dispatcher=dispatcher,
        )
    warnings = [r for r in caplog.records if r.message == "ai_assistant_no_text_after_tools"]
    assert len(warnings) == 1
    assert warnings[0].iteration == 2
    assert warnings[0].tool_names == ["get_device_ports"]


@pytest.mark.asyncio
async def test_tool_loop_parallel_tool_calls_in_one_turn():
    """Two tool_use blocks in one assistant turn dispatch in parallel; both
    results land in ONE user-message ToolResultBlock list."""
    provider = _FakeProvider(
        responses=[
            _resp(
                [
                    _tool_use("get_device", {"device_id": "dev-a"}, "toolu_1"),
                    _tool_use("get_device", {"device_id": "dev-b"}, "toolu_2"),
                ],
                stop_reason="tool_use",
            ),
            _resp([TextBlock(text="Both reserved.")], stop_reason="end_turn"),
        ]
    )
    client = _make_client(provider)
    dispatcher = _FakeDispatcher(
        returns=[
            {"content": '{"name":"fw-a"}', "is_error": False},
            {"content": '{"name":"fw-b"}', "is_error": False},
        ]
    )
    turn = await client.answer_reservation_question_with_tools(
        messages=_msgs("<reservation/>", "status of dev-a and dev-b?"),
        dispatcher=dispatcher,
    )
    answer, iters = turn.answer, turn.iteration
    calls = dispatcher.call_log
    assert iters == 2
    assert answer == "Both reserved."
    assert len(calls) == 2
    from app.services.llm_provider import ToolResultBlock

    tool_results = provider.calls[1]["messages"][-1].content
    assert all(isinstance(b, ToolResultBlock) for b in tool_results)
    assert {b.tool_use_id for b in tool_results} == {"toolu_1", "toolu_2"}


@pytest.mark.asyncio
async def test_tool_loop_iteration_cap_forces_final_answer_with_tool_use_refused():
    """AI-LOOP-3: the closing call after the cap sends the history holding this turn's
    calls and results with the same tools every loop call sent, and a tool choice of
    none, so the request names every tool its history uses and no tool round can
    start."""
    responses = [
        _resp(
            [_tool_use("get_device", {"device_id": f"d{i}"}, f"toolu_{i}")],
            stop_reason="tool_use",
        )
        for i in range(3)
    ] + [_resp([TextBlock(text="Best guess answer.")], stop_reason="end_turn")]
    provider = _FakeProvider(responses=responses)
    client = _make_client(provider)
    dispatcher = _FakeDispatcher()
    turn = await client.answer_reservation_question_with_tools(
        messages=_msgs("<reservation/>", "Why is everything broken?"),
        dispatcher=dispatcher,
        max_iterations=3,
    )
    answer, iters = turn.answer, turn.iteration
    assert answer == "Best guess answer."
    assert iters == 3
    assert len(provider.calls) == 4
    loop_tools = provider.calls[0]["tools"]
    assert [t.name for t in loop_tools] == [t["name"] for t in get_active_tool_definitions()]
    assert all(c["tools"] == loop_tools for c in provider.calls)
    assert [c["tool_choice"] for c in provider.calls] == [ToolChoiceAuto()] * 3 + [ToolChoiceNone()]
    # Last message is a user nudge from the post-cap branch.
    last_msg = provider.calls[3]["messages"][-1]
    assert last_msg.role == "user"
    assert "exhausted" in last_msg.content[0].text.lower()


@pytest.mark.asyncio
async def test_tool_loop_iteration_cap_with_no_text_raises_aierror():
    """Pathological: forced final call returns nothing usable."""
    responses = [
        _resp(
            [_tool_use("get_device", {"device_id": "d"}, "toolu_x")],
            stop_reason="tool_use",
        ),
        _resp([], stop_reason="end_turn"),
    ]
    provider = _FakeProvider(responses=responses)
    client = _make_client(provider)
    dispatcher = _FakeDispatcher()
    with pytest.raises(AIError) as exc:
        await client.answer_reservation_question_with_tools(
            messages=_msgs("<reservation/>", "?"),
            dispatcher=dispatcher,
            max_iterations=1,
        )
    assert "exhausted" in str(exc.value).lower()


class _ClosingScriptProvider:
    """Serves the closing call's requests from `closing`, a ProviderResponse or an
    exception to raise per request, after one tool turn: served by `call` for the
    buffered loop, by `call_stream` for the streaming one. Records every request."""

    def __init__(self, closing: list, *, streaming: bool) -> None:
        self._tool_turn = _resp(
            [_tool_use("get_device", {"device_id": "d"}, "toolu_1")], stop_reason="tool_use"
        )
        self._closing = list(closing)
        self.calls: list[dict[str, Any]] = []
        if not streaming:
            self._closing.insert(0, self._tool_turn)
        else:
            self.call_stream = self._call_stream

    async def call(self, **kwargs: Any) -> ProviderResponse:
        self.calls.append(kwargs)
        reply = self._closing.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply

    async def _call_stream(self, **kwargs: Any):
        self.calls.append(kwargs)
        yield StreamDone(response=self._tool_turn)


async def _closing_turn(client: AIClient, streaming: bool, **kwargs: Any):
    if streaming:
        events = await _collect_stream(
            client, messages=_msgs("<reservation/>", "?"), max_iterations=1, **kwargs
        )
        return events[-1].result
    return await client.answer_reservation_question_with_tools(
        messages=_msgs("<reservation/>", "?"), max_iterations=1, **kwargs
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True], ids=["buffered", "streaming"])
async def test_closing_call_fallback_counts_the_tokens_of_every_answered_request(streaming, caplog):
    """AI-LOOP-3: when the closing call's first reply holds calls and no text, the
    turn's usage counts the loop's call, that discarded reply, and the fallback's
    reply; the iteration count stays the loop's, and the cap log names two closing
    requests."""
    provider = _ClosingScriptProvider(
        [
            _resp(
                [_tool_use("get_device", {"device_id": "d"}, "toolu_2")],
                stop_reason="tool_use",
                input_tokens=7,
                output_tokens=3,
            ),
            _resp([TextBlock(text="Closing.")], input_tokens=1, output_tokens=2),
        ],
        streaming=streaming,
    )
    with caplog.at_level(logging.INFO, logger="app.services.ai_client"):
        turn = await _closing_turn(_make_client(provider), streaming, dispatcher=_FakeDispatcher())

    assert turn.answer == "Closing."
    assert (turn.usage.input_tokens, turn.usage.output_tokens) == (18, 25)
    assert turn.iteration == 1
    # The second closing request has no tools, and with none a provider sends neither
    # tools nor tool_choice, so its tool_choice never reaches the wire and is not pinned.
    assert [c["tool_choice"] for c in provider.calls[:2]] == [ToolChoiceAuto(), ToolChoiceNone()]
    assert [c["tools"] is None for c in provider.calls] == [False, False, True]
    if not streaming:
        [cap] = [r for r in caplog.records if r.message == "ai_assistant_iteration_cap"]
        assert cap.closing_requests == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True], ids=["buffered", "streaming"])
async def test_a_failed_fallback_leaves_the_discarded_reply_tokens_in_the_callers_usage(
    streaming,
):
    """AI-LOOP-3 with AI-LOOP-8: the fallback request failing raises as a single
    closing call's failure did, and the caller's usage still holds the tokens of the
    first closing reply, which were spent though its calls were discarded."""
    provider = _ClosingScriptProvider(
        [
            _resp(
                [_tool_use("get_device", {"device_id": "d"}, "toolu_2")],
                stop_reason="tool_use",
                input_tokens=7,
                output_tokens=3,
            ),
            AIError("AI call exceeded 20.0s"),
        ],
        streaming=streaming,
    )
    caller_usage = Usage()
    caller_segments: list = []

    with pytest.raises(AIError, match="exceeded"):
        await _closing_turn(
            _make_client(provider),
            streaming,
            dispatcher=_FakeDispatcher(),
            usage=caller_usage,
            segments=caller_segments,
        )

    assert (caller_usage.input_tokens, caller_usage.output_tokens) == (17, 23)
    assert len(caller_segments) == 1
    assert len(provider.calls) == 3


class _SdkStatusError(Exception):
    """An SDK status error that is not one of the closing call's refusals."""

    status_code = 400


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True], ids=["buffered", "streaming"])
@pytest.mark.parametrize(
    "failure",
    [
        AIError("AI call exceeded 20.0s"),
        AIProviderUnavailableError("AI provider endpoint unreachable: ConnectError"),
        _SdkStatusError("Error code: 400"),
    ],
    ids=["timeout", "unreachable", "other-class-with-a-400-status"],
)
async def test_a_closing_call_failure_that_is_not_a_refusal_is_not_retried(streaming, failure):
    """AI-LOOP-3: a timeout, an unreachable endpoint, or an error that is not one of
    the SDKs' refusal classes (whatever status it carries) ends the turn as a single
    closing call's failure did, with no second closing request."""
    provider = _ClosingScriptProvider([failure], streaming=streaming)

    with pytest.raises(type(failure) if isinstance(failure, AIError) else AIError):
        await _closing_turn(_make_client(provider), streaming, dispatcher=_FakeDispatcher())

    assert len(provider.calls) == 2


# --- shared-mutable segments/usage output params (issue #871) ---
#
# The route (services/ai-orchestrator/app/routes/reservation_assistant.py)
# needs to know what a tool loop completed even when it raises partway
# through, so it can persist an already-real write instead of rolling the
# turn back. Rather than adding another return path here (patching this one
# call site at a time does not converge, per issue #871), the loop accepts
# the caller's own `segments` list and `usage` object and mutates them in
# place as it runs; these tests pin that contract directly against the client,
# independent of the route.


class _RaiseOnSecondCallProvider:
    """Returns `first_response` on the first call, then raises `exc` on every
    call after that: models a tool call that succeeds on iteration one and a
    provider failure (timeout, unreachable, or any other AIError) on
    iteration two."""

    def __init__(self, first_response: ProviderResponse, exc: BaseException) -> None:
        self._first = first_response
        self._exc = exc
        self.calls = 0

    async def call(self, **kwargs: Any) -> ProviderResponse:
        self.calls += 1
        if self.calls == 1:
            return self._first
        raise self._exc


@pytest.mark.asyncio
async def test_with_tools_segments_and_usage_reflect_partial_progress_on_raise():
    """A caller-supplied `segments` list and `usage` object are the SAME
    objects the loop mutates (not copies): after the second call raises, they
    still hold the first iteration's completed tool round-trip and its token
    counts."""
    tool_turn = _resp(
        [_tool_use("get_device", {"device_id": "d"}, "toolu_1")], stop_reason="tool_use"
    )
    provider = _RaiseOnSecondCallProvider(tool_turn, AIError("boom on iteration two"))
    client = _make_client(provider)
    dispatcher = _FakeDispatcher(returns=[{"content": '{"ok":true}', "is_error": False}])
    caller_segments: list = []
    caller_usage = Usage()

    with pytest.raises(AIError, match="boom on iteration two"):
        await client.answer_reservation_question_with_tools(
            messages=_msgs("<reservation/>", "configure it"),
            dispatcher=dispatcher,
            segments=caller_segments,
            usage=caller_usage,
        )

    assert len(caller_segments) == 1
    assert caller_segments[0].tool_result_blocks
    assert caller_usage.input_tokens == 10
    assert caller_usage.output_tokens == 20


@pytest.mark.asyncio
async def test_with_tools_omitted_segments_and_usage_default_to_fresh_objects():
    """Omitting segments/usage (every existing caller) must behave exactly as
    before: a fresh, loop-local list and Usage(), never shared state leaking
    between calls."""
    provider = _FakeProvider(responses=[_resp([TextBlock(text="ok")])])
    client = _make_client(provider)
    turn = await client.answer_reservation_question_with_tools(
        messages=_msgs("<reservation/>", "?"),
        dispatcher=_FakeDispatcher(),
    )
    assert turn.segments == [TurnSegment(assistant_blocks=[TextBlock(text="ok")])]


@pytest.mark.asyncio
async def test_tool_loop_propagates_provider_timeout_as_aierror():
    """Provider raises AIError on its own timeout; AIClient propagates."""
    provider = _FakeProvider(raises=AIError("AI call exceeded 0.05s"))
    client = _make_client(provider)
    with pytest.raises(AIError) as exc:
        await client.answer_reservation_question_with_tools(
            messages=_msgs("<reservation/>", "?"),
            dispatcher=_FakeDispatcher(),
            per_call_timeout_s=0.05,
        )
    assert "exceeded" in str(exc.value).lower()


@pytest.mark.asyncio
async def test_tool_loop_wraps_provider_sdk_error_as_aierror():
    """A raw SDK error on the assistant tool loop (e.g. the model id is no longer
    served, as in the reservation-assistant 500) is wrapped as AIError so the route
    returns 502, not an opaque 500. This is the regression this fix closes."""

    class _ModelNotFound(Exception):
        pass

    provider = _FakeProvider(raises=_ModelNotFound("unknown model"))
    client = _make_client(provider)
    with pytest.raises(AIError) as exc:
        await client.answer_reservation_question_with_tools(
            messages=_msgs("<reservation/>", "?"),
            dispatcher=_FakeDispatcher(),
            per_call_timeout_s=None,
        )
    assert isinstance(exc.value.__cause__, _ModelNotFound)


@pytest.mark.asyncio
async def test_tool_loop_passes_timeout_to_provider():
    """Every loop call carries the per_call_timeout_s value through to the provider."""
    provider = _FakeProvider(responses=[_resp([TextBlock(text="ok")], stop_reason="end_turn")])
    client = _make_client(provider)
    await client.answer_reservation_question_with_tools(
        messages=_msgs("<reservation/>", "?"),
        dispatcher=_FakeDispatcher(),
        per_call_timeout_s=12.5,
    )
    assert provider.calls[0]["timeout_s"] == 12.5


@pytest.mark.asyncio
async def test_tool_loop_uses_auto_tool_choice_during_loop():
    provider = _FakeProvider(responses=[_resp([TextBlock(text="ok")], stop_reason="end_turn")])
    client = _make_client(provider)
    await client.answer_reservation_question_with_tools(
        messages=_msgs("<reservation/>", "?"), dispatcher=_FakeDispatcher()
    )
    assert isinstance(provider.calls[0]["tool_choice"], ToolChoiceAuto)


@pytest.mark.asyncio
async def test_tool_loop_exits_when_stop_reason_is_max_tokens_with_text():
    provider = _FakeProvider(
        responses=[_resp([TextBlock(text="Partial answer truncated.")], stop_reason="max_tokens")]
    )
    client = _make_client(provider)
    turn = await client.answer_reservation_question_with_tools(
        messages=_msgs("<reservation/>", "long question"),
        dispatcher=_FakeDispatcher(),
    )
    answer, stop_reason, iters = turn.answer, turn.stop_reason, turn.iteration
    assert answer.startswith("Partial answer")
    assert stop_reason == "max_tokens"
    assert iters == 1


@pytest.mark.asyncio
async def test_tool_loop_question_text_not_in_log_records(caplog):
    import logging as _logging

    secret_q = "TOPSECRET-question-12345"
    provider = _FakeProvider(responses=[_resp([TextBlock(text="ok")], stop_reason="end_turn")])
    client = _make_client(provider)
    with caplog.at_level(_logging.INFO):
        await client.answer_reservation_question_with_tools(
            messages=_msgs("<reservation/>", secret_q),
            dispatcher=_FakeDispatcher(),
        )
    for record in caplog.records:
        assert secret_q not in record.getMessage()
        for value in record.__dict__.values():
            assert secret_q not in str(value)


# --- suggest_template_identity ---


@pytest.mark.asyncio
async def test_suggest_template_identity_returns_parsed_tool_input():
    proposed = {
        "vendor": "Juniper Networks",
        "model": "EX4300",
        "part_number": None,
        "confidence": "high",
        "reasoning": "EX4300 is a Juniper Networks switch.",
    }
    provider = _FakeProvider(responses=[_resp([_tool_use("suggest_identity", proposed)])])
    client = _make_client(provider)
    out, usage = await client.suggest_template_identity(
        name="EX4300",
        description="Border firewall template",
        sections=None,
    )
    assert out["vendor"] == "Juniper Networks"
    assert out["model"] == "EX4300"
    assert out["confidence"] == "high"
    assert (usage.input_tokens, usage.output_tokens) == (10, 20)


@pytest.mark.asyncio
async def test_suggest_template_identity_never_sends_a_password_default():
    """Issue #1464: a password field's default is the shared credential the
    template's devices inherit; it never reaches the provider. A non-password
    default and the password field itself (key, label, type) still do."""
    canary = "Canary-S3cr3t-1464"
    proposed = {
        "vendor": "Nokia",
        "model": "7220 IXR-D2L",
        "part_number": None,
        "confidence": "medium",
        "reasoning": "SR Linux fields.",
    }
    provider = _FakeProvider(responses=[_resp([_tool_use("suggest_identity", proposed)])])
    client = _make_client(provider)
    sections = [
        {
            "name": "Access",
            "fields": [
                {"key": "HERD_login", "label": "Login", "type": "string", "default": "admin"},
                {"key": "HERD_password", "label": "Pass", "type": "password", "default": canary},
                {"key": "enable", "label": "Enable", "type": "PASSWORD", "default": canary},
                f"password {canary}",
            ],
        },
        f"secret {canary}",
        {"name": "Odd", "fields": f"password {canary}"},
    ]
    await client.suggest_template_identity(name="SRL leaf", sections=sections)

    sent = repr(provider.calls)
    assert canary not in sent
    user_text = provider.calls[0]["messages"][0].content[0].text
    sections_json = user_text.split("<template_sections>")[1].split("</template_sections>")[0]
    assert json.loads(sections_json) == [
        {
            "name": "Access",
            "fields": [
                {"key": "HERD_login", "label": "Login", "type": "string", "default": "admin"},
                {"key": "HERD_password", "label": "Pass", "type": "password"},
                {"key": "enable", "label": "Enable", "type": "PASSWORD"},
            ],
        },
        {"name": "Odd", "fields": []},
    ]
    # The caller's sections are not changed.
    assert sections[0]["fields"][1]["default"] == canary


@pytest.mark.asyncio
async def test_suggest_template_identity_handles_low_confidence_path():
    proposed = {
        "vendor": "Generic",
        "model": "Generic Firewall",
        "confidence": "low",
        "reasoning": "Template name is generic; no vendor inferred.",
    }
    provider = _FakeProvider(responses=[_resp([_tool_use("suggest_identity", proposed)])])
    client = _make_client(provider)
    out, _usage = await client.suggest_template_identity(name="Generic Firewall")
    assert out["confidence"] == "low"
    assert out["part_number"] is None


@pytest.mark.asyncio
async def test_suggest_template_identity_raises_when_no_tool_use():
    provider = _FakeProvider(responses=[_resp([TextBlock(text="Just text, no tool call.")])])
    client = _make_client(provider)
    with pytest.raises(AIError):
        await client.suggest_template_identity(name="X")


@pytest.mark.asyncio
async def test_suggest_template_identity_forces_tool_choice():
    proposed = {
        "vendor": "Cisco",
        "model": "Catalyst 9300",
        "part_number": None,
        "confidence": "high",
        "reasoning": "Catalyst 9300 is a Cisco switch.",
    }
    provider = _FakeProvider(responses=[_resp([_tool_use("suggest_identity", proposed)])])
    client = _make_client(provider)
    await client.suggest_template_identity(name="Catalyst 9300")
    tc = provider.calls[0]["tool_choice"]
    assert isinstance(tc, ToolChoiceTool)
    assert tc.name == "suggest_identity"


# --- draft_recipe ---


@pytest.mark.asyncio
async def test_draft_recipe_returns_parsed_tool_input():
    draft = {
        "driver_py": "class Driver:\n    pass\n",
        "metadata": {"name": "acme_switch", "version": "0.1.0", "notes": "initial draft"},
        "explanation": "A minimal driver stub.",
    }
    provider = _FakeProvider(
        responses=[_resp([_tool_use("draft_recipe", draft)], input_tokens=30, output_tokens=50)]
    )
    client = _make_client(provider)
    out, usage = await client.draft_recipe(prompt="Write a driver for an Acme switch.")
    assert out == draft
    assert (usage.input_tokens, usage.output_tokens) == (30, 50)


@pytest.mark.asyncio
async def test_draft_recipe_forces_tool_choice():
    draft = {"driver_py": "x", "metadata": {}, "explanation": "e"}
    provider = _FakeProvider(responses=[_resp([_tool_use("draft_recipe", draft)])])
    client = _make_client(provider)
    await client.draft_recipe(prompt="Write a driver.")
    tc = provider.calls[0]["tool_choice"]
    assert isinstance(tc, ToolChoiceTool)
    assert tc.name == "draft_recipe"


@pytest.mark.asyncio
async def test_draft_recipe_assembles_optional_context_sections():
    """Each optional context argument must land in the assembled user message
    under its own real section header (ai_client.py:571-614), not just be
    silently accepted and dropped."""
    draft = {"driver_py": "x", "metadata": {}, "explanation": "e"}
    provider = _FakeProvider(responses=[_resp([_tool_use("draft_recipe", draft)])])
    client = _make_client(provider)
    await client.draft_recipe(
        prompt="Write a driver for an Acme switch.",
        hypervisor_type="acme_hv",
        previous_driver_py="class Driver:\n    pass\n",
        previous_metadata_json='{"name": "acme_switch"}',
        repair_feedback="dry_run must not raise.",
    )
    sent_messages = provider.calls[0]["messages"]
    user_text = sent_messages[0].content[0].text

    assert "=== TASK ===\nWrite a driver for an Acme switch." in user_text
    assert "=== TARGET HYPERVISOR TYPE ===\nacme_hv" in user_text
    assert (
        "=== CURRENT DRAFT driver.py (revise this, do not start over) ===\n"
        "class Driver:\n    pass\n" in user_text
    )
    assert '=== CURRENT DRAFT driver_metadata.json ===\n{"name": "acme_switch"}' in user_text
    assert "=== CORRECTION ===\n" in user_text
    assert "dry_run must not raise." in user_text


@pytest.mark.asyncio
async def test_draft_recipe_omits_optional_sections_when_absent():
    """The inverse of the assembly test: with no optional args passed, none of
    the optional section headers appear (repair_feedback defaults to "", the
    others to None)."""
    draft = {"driver_py": "x", "metadata": {}, "explanation": "e"}
    provider = _FakeProvider(responses=[_resp([_tool_use("draft_recipe", draft)])])
    client = _make_client(provider)
    await client.draft_recipe(prompt="Write a driver.")
    sent_messages = provider.calls[0]["messages"]
    user_text = sent_messages[0].content[0].text

    assert user_text == "=== TASK ===\nWrite a driver."
    assert "=== TARGET HYPERVISOR TYPE ===" not in user_text
    assert "=== CURRENT DRAFT driver.py" not in user_text
    assert "=== CURRENT DRAFT driver_metadata.json ===" not in user_text
    assert "=== CORRECTION ===" not in user_text


@pytest.mark.asyncio
async def test_draft_recipe_raises_when_no_tool_use():
    provider = _FakeProvider(responses=[_resp([TextBlock(text="Just text, no tool call.")])])
    client = _make_client(provider)
    with pytest.raises(AIError, match="AI did not return a draft_recipe tool_use block"):
        await client.draft_recipe(prompt="Write a driver.")


@pytest.mark.asyncio
async def test_draft_recipe_skips_tool_use_block_with_wrong_name():
    """A tool_use block present under a different name (e.g. a stale/mismatched
    tool call) must not be mistaken for the draft_recipe result; the loop
    skips it and still raises the pinned AIError."""
    provider = _FakeProvider(responses=[_resp([_tool_use("suggest_identity", {"vendor": "Acme"})])])
    client = _make_client(provider)
    with pytest.raises(AIError, match="AI did not return a draft_recipe tool_use block"):
        await client.draft_recipe(prompt="Write a driver.")


# --- ToolChoiceNone smoke (consumed only by the post-cap branch indirectly) ---


def test_tool_choice_none_is_instantiable():
    """Smoke test: ToolChoiceNone is wired into the algebra (the closing call after
    the iteration cap passes it, AI-LOOP-3)."""
    assert ToolChoiceNone().kind == "none"


# --- answer_reservation_question_streaming (SSE tool loop) ---

from app.services.llm_provider import StreamDone, TextDelta  # noqa: E402


class _StreamingFakeProvider:
    """LLMProvider with call_stream. Each turn is (deltas, final_response):
    yields a TextDelta per delta, then a StreamDone with the final response."""

    def __init__(self, turns: list[tuple[list[str], ProviderResponse]]) -> None:
        self._turns = list(turns)
        self.stream_calls = 0

    async def call(self, **kwargs: Any) -> ProviderResponse:
        raise AssertionError("streaming path must use call_stream")

    async def call_stream(self, **kwargs: Any):
        self.stream_calls += 1
        if not self._turns:
            raise AssertionError("streaming turn sequence exhausted")
        deltas, final = self._turns.pop(0)
        for d in deltas:
            yield TextDelta(text=d)
        yield StreamDone(response=final)


async def _collect_stream(client, **kwargs):
    return [ev async for ev in client.answer_reservation_question_streaming(**kwargs)]


@pytest.mark.asyncio
async def test_streaming_single_turn_streams_tokens_then_done():
    final = _resp([TextBlock(text="Reservation ends 17:00.")])
    provider = _StreamingFakeProvider(turns=[(["Reser", "vation ", "ends 17:00."], final)])
    client = _make_client(provider)
    events = await _collect_stream(
        client,
        messages=_msgs("<reservation>r1</reservation>", "When does it end?"),
        dispatcher=_FakeDispatcher(),
    )
    types = [e.type for e in events]
    # analyzing status, three live tokens, then done.
    assert types == ["status", "token", "token", "token", "done"]
    assert [e.text for e in events if e.type == "token"] == ["Reser", "vation ", "ends 17:00."]
    done = events[-1]
    assert done.result.answer == "Reservation ends 17:00."
    assert done.result.stop_reason == "end_turn"


@pytest.mark.asyncio
async def test_streaming_tool_turn_marks_interim_then_final_answer():
    """A tool turn that emits narration tokens before the tool_use must flag the
    following status interim=True so the client discards the provisional tokens;
    the final turn's tokens are the real answer."""
    provider = _StreamingFakeProvider(
        turns=[
            (
                ["Let me check"],
                _resp(
                    [TextBlock(text="Let me check"), _tool_use("list_ports", {})],
                    stop_reason="tool_use",
                ),
            ),
            (["eth1/6 ", "is down."], _resp([TextBlock(text="eth1/6 is down.")])),
        ]
    )
    client = _make_client(provider)
    dispatcher = _FakeDispatcher()
    events = await _collect_stream(
        client,
        messages=_msgs("<reservation>r1</reservation>", "What's wrong?"),
        dispatcher=dispatcher,
    )
    # The tool-turn status carries interim=True and the tool name.
    statuses = [e for e in events if e.type == "status"]
    tool_status = [s for s in statuses if s.tools]
    assert tool_status and tool_status[0].tools == ["list_ports"]
    assert tool_status[0].interim is True
    # The dispatcher ran the tool, and the final answer is the second turn's text.
    assert dispatcher.dispatch_calls == [("list_ports", {})]
    done = events[-1]
    assert done.type == "done"
    assert done.result.answer == "eth1/6 is down."
    # Final-answer tokens streamed live (the second turn's deltas).
    final_tokens = [e.text for e in events if e.type == "token"]
    assert "eth1/6 " in final_tokens and "is down." in final_tokens


@pytest.mark.asyncio
async def test_streaming_falls_back_when_provider_lacks_call_stream():
    """A provider without call_stream (e.g. openai_compat today) still works:
    the buffered loop runs and its answer is emitted as token(s) + done."""
    provider = _FakeProvider(responses=[_resp([TextBlock(text="Buffered answer.")])])
    client = _make_client(provider)
    events = await _collect_stream(
        client,
        messages=_msgs("<reservation>r1</reservation>", "Q?"),
        dispatcher=_FakeDispatcher(),
    )
    assert events[-1].type == "done"
    assert events[-1].result.answer == "Buffered answer."
    assert any(e.type == "token" and e.text == "Buffered answer." for e in events)


@pytest.mark.asyncio
async def test_streaming_empty_final_text_raises():
    provider = _StreamingFakeProvider(turns=[([], _resp([], stop_reason="end_turn"))])
    client = _make_client(provider)
    with pytest.raises(AIError, match="no text content"):
        await _collect_stream(
            client,
            messages=_msgs("<reservation>r1</reservation>", "Q?"),
            dispatcher=_FakeDispatcher(),
        )


# --- no text after tools ran this turn, streaming twin (issue #848) ---


@pytest.mark.asyncio
async def test_streaming_no_text_after_successful_tool_returns_fallback():
    provider = _StreamingFakeProvider(
        turns=[
            (
                [],
                _resp(
                    [_tool_use("get_device", {"device_id": "dev-a"}, "toolu_1")],
                    stop_reason="tool_use",
                ),
            ),
            ([], _resp([], stop_reason="end_turn")),
        ]
    )
    client = _make_client(provider)
    dispatcher = _FakeDispatcher(returns=[{"content": '{"ok":true}', "is_error": False}])
    events = await _collect_stream(
        client,
        messages=_msgs("<reservation/>", "configure it"),
        dispatcher=dispatcher,
    )
    done = events[-1]
    assert done.type == "done"
    assert done.result.answer == NO_SUMMARY_FALLBACK_ANSWER
    # The client must actually receive the fallback text as a token, not just
    # find it in the done payload: nothing else streams it since the turn had
    # no real text to stream live.
    tokens = [e.text for e in events if e.type == "token"]
    assert NO_SUMMARY_FALLBACK_ANSWER in tokens


@pytest.mark.asyncio
async def test_streaming_no_text_after_failed_tool_returns_fallback():
    provider = _StreamingFakeProvider(
        turns=[
            (
                [],
                _resp(
                    [_tool_use("get_device", {"device_id": "dev-a"}, "toolu_1")],
                    stop_reason="tool_use",
                ),
            ),
            ([], _resp([], stop_reason="end_turn")),
        ]
    )
    client = _make_client(provider)
    dispatcher = _FakeDispatcher(
        returns=[{"content": '{"is_error":true,"message":"boom"}', "is_error": True}]
    )
    events = await _collect_stream(
        client,
        messages=_msgs("<reservation/>", "configure it"),
        dispatcher=dispatcher,
    )
    done = events[-1]
    assert done.result.answer == NO_SUMMARY_FALLBACK_ANSWER


class _StreamingCapFakeProvider:
    """call_stream always returns a tool_use turn, so the streaming tool loop
    never returns early and runs to its iteration cap; call serves the forced
    buffered close the cap path makes with tool use refused (the streaming
    _StreamingFakeProvider.call raises, so it cannot exercise this). Records the
    kwargs of both kinds of call so a test can compare their tools and read the
    tool choice and the nudge message.
    """

    def __init__(self, *, final: ProviderResponse) -> None:
        self._final = final
        self.stream_calls = 0
        self.stream_kwargs: list[dict[str, Any]] = []
        self.buffered_calls: list[dict[str, Any]] = []

    async def call(self, **kwargs: Any) -> ProviderResponse:
        self.buffered_calls.append(kwargs)
        return self._final

    async def call_stream(self, **kwargs: Any):
        self.stream_calls += 1
        self.stream_kwargs.append(kwargs)
        i = self.stream_calls
        yield StreamDone(
            response=_resp(
                [_tool_use("get_device", {"device_id": f"d{i}"}, f"toolu_{i}")],
                stop_reason="tool_use",
            )
        )


@pytest.mark.asyncio
async def test_streaming_iteration_cap_forces_buffered_final_answer():
    """Streaming twin of test_tool_loop_iteration_cap_forces_final_answer_with_tool_use_refused.

    Every streamed turn is a tool_use turn, so the loop exhausts its iteration
    budget and forces a final buffered answer with the loop's tools and a tool
    choice of none. The forced close streams its text as token(s) and the done
    event carries the answer.
    """
    provider = _StreamingCapFakeProvider(
        final=_resp([TextBlock(text="Best guess answer.")], stop_reason="end_turn"),
    )
    client = _make_client(provider)
    dispatcher = _FakeDispatcher()
    events = await _collect_stream(
        client,
        messages=_msgs("<reservation/>", "Why is everything broken?"),
        dispatcher=dispatcher,
        max_iterations=3,
    )
    # Three streamed tool turns, then exactly one forced buffered close.
    assert provider.stream_calls == 3
    assert len(provider.buffered_calls) == 1
    # The forced close sends the tools every streamed call sent, refuses tool use,
    # and nudges with an "exhausted" user message.
    loop_tools = provider.stream_kwargs[0]["tools"]
    assert [t.name for t in loop_tools] == [t["name"] for t in get_active_tool_definitions()]
    assert all(k["tools"] == loop_tools for k in provider.stream_kwargs)
    assert [k["tool_choice"] for k in provider.stream_kwargs] == [ToolChoiceAuto()] * 3
    assert provider.buffered_calls[0]["tools"] == loop_tools
    assert provider.buffered_calls[0]["tool_choice"] == ToolChoiceNone()
    nudge = provider.buffered_calls[0]["messages"][-1]
    assert nudge.role == "user"
    assert "exhausted" in nudge.content[0].text.lower()
    # The forced answer flushes as token(s) and the done event carries it.
    done = events[-1]
    assert done.type == "done"
    assert done.result.answer == "Best guess answer."
    assert done.result.iteration == 3
    assert any(e.type == "token" and e.text == "Best guess answer." for e in events)


@pytest.mark.asyncio
async def test_streaming_iteration_cap_no_text_raises_aierror():
    """Streaming twin of test_tool_loop_iteration_cap_with_no_text_raises_aierror.

    The forced buffered close returns no usable text, so the streaming path
    raises AIError naming the exhausted budget rather than emitting a done event.
    """
    provider = _StreamingCapFakeProvider(final=_resp([], stop_reason="end_turn"))
    client = _make_client(provider)
    with pytest.raises(AIError, match="exhausted"):
        await _collect_stream(
            client,
            messages=_msgs("<reservation/>", "?"),
            dispatcher=_FakeDispatcher(),
            max_iterations=1,
        )


class _RaiseOnSecondStreamProvider:
    """Streaming twin of _RaiseOnSecondCallProvider: the first call_stream
    yields one tool-use turn, the second raises."""

    def __init__(self, first_response: ProviderResponse, exc: BaseException) -> None:
        self._first = first_response
        self._exc = exc
        self.calls = 0

    async def call(self, **kwargs: Any) -> ProviderResponse:
        raise AssertionError("streaming path must use call_stream")

    async def call_stream(self, **kwargs: Any):
        self.calls += 1
        if self.calls == 1:
            yield StreamDone(response=self._first)
            return
        raise self._exc


@pytest.mark.asyncio
async def test_streaming_segments_and_usage_reflect_partial_progress_on_raise():
    """Streaming twin of test_with_tools_segments_and_usage_reflect_partial_progress_on_raise:
    the same shared-mutable contract holds for the native streaming loop."""
    tool_turn = _resp(
        [_tool_use("get_device", {"device_id": "d"}, "toolu_1")], stop_reason="tool_use"
    )
    provider = _RaiseOnSecondStreamProvider(tool_turn, AIError("boom on iteration two"))
    client = _make_client(provider)
    dispatcher = _FakeDispatcher(returns=[{"content": '{"ok":true}', "is_error": False}])
    caller_segments: list = []
    caller_usage = Usage()

    with pytest.raises(AIError, match="boom on iteration two"):
        await _collect_stream(
            client,
            messages=_msgs("<reservation/>", "configure it"),
            dispatcher=dispatcher,
            segments=caller_segments,
            usage=caller_usage,
        )

    assert len(caller_segments) == 1
    assert caller_segments[0].tool_result_blocks
    assert caller_usage.input_tokens == 10
    assert caller_usage.output_tokens == 20
