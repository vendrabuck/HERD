"""Issues #1950 and #2634, unit: how the seven structured calls ask for their tool (AI-PROV-21).

propose_topology, suggest_template_identity, draft_recipe, draft_devices, map_columns,
propose_template, and classify_purpose each offer one tool and read its call.
AIClient._structured_call is the one place that decides how they ask: a forced choice of that
tool first, exactly the request every endpoint that accepts one got before; when the endpoint
refuses it as a bad request (the SDKs' 400 and 422 classes, PROVIDER_REFUSED_ERRORS), the same
tool under a choice of auto with an instruction appended to the user message, and one retry with
a reminder when that reply holds no call of the tool. A reply without the call ends in the
method's existing AIError, and one that is not whole is no answer (AI-PROV-23; the table over
every stop reason is test_structured_reply.py).

The provider here is a scripted stand-in for the LLMProvider protocol; the SDK error
classes are the real ones, built as each SDK builds them for a status. The wire shape
each provider sends is pinned by test_structured_call_route.py.
"""

import json
from dataclasses import replace
from typing import Any, get_args

import anthropic
import httpx2
import openai
import pytest
from app.services.ai_client import (
    PROVIDER_REFUSED_ERRORS,
    STRUCTURED_CALL_INSTRUCTION,
    STRUCTURED_CALL_REMINDER,
    AIClient,
    AIError,
    AIProviderUnavailableError,
    AIReplyCutError,
    AIReplyNotWholeError,
)
from app.services.device_plan import build_draft_tool
from app.services.device_plan_columns import build_mapping_tool
from app.services.llm_provider import (
    ProviderResponse,
    StopReason,
    TextBlock,
    ToolChoiceAuto,
    ToolChoiceTool,
    ToolUseBlock,
    Usage,
)

# Anthropic's documented message for a model that refuses a forced tool choice.
REFUSAL = 'tool_choice: type "tool" and "any" are not supported for this model.'


def sdk_error(sdk, status: int) -> Exception:
    """The exception `sdk` raises for an HTTP `status` answer, built as the SDK builds it."""
    if sdk is anthropic:
        body = {"type": "error", "error": {"type": "invalid_request_error", "message": REFUSAL}}
    else:
        body = {"error": {"message": REFUSAL, "type": "invalid_request_error", "code": None}}
    response = httpx2.Response(
        status, json=body, request=httpx2.Request("POST", "http://wire.test/v1/messages")
    )
    name = {
        400: "BadRequestError",
        401: "AuthenticationError",
        403: "PermissionDeniedError",
        404: "NotFoundError",
        422: "UnprocessableEntityError",
        429: "RateLimitError",
        500: "InternalServerError",
    }[status]
    return getattr(sdk, name)(f"Error code: {status}", response=response, body=body)


class _Provider:
    """Answers each call with the next scripted item: a ProviderResponse, or an
    exception to raise. Records every call's keyword arguments."""

    def __init__(self, script: list) -> None:
        self.script = list(script)
        self.calls: list[dict[str, Any]] = []

    async def call(self, **kwargs: Any) -> ProviderResponse:
        self.calls.append(kwargs)
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def _reply(content: list, tokens: int) -> ProviderResponse:
    return ProviderResponse(
        content=content,
        stop_reason="tool_use" if any(isinstance(b, ToolUseBlock) for b in content) else "end_turn",
        usage=Usage(input_tokens=tokens, output_tokens=tokens + 1),
        raw_model="m",
    )


# Each method: how to call it, its tool, the user text it sends, the input its tool
# call carries, the result the method returns for that input, and the AIError text
# of a reply without the call.
CATEGORIES = ["other", "qa_regression"]
DISTRIBUTION = {"distribution": [{"category": "other", "probability": 1.0}], "rationale": "r"}
METHODS = {
    "propose_topology": (
        lambda ai: ai.propose_topology(inventory_block="- a: 1", user_prompt="a lab"),
        "a lab",
        {"purpose": "p", "devices": [], "edges": []},
        {"purpose": "p", "devices": [], "edges": []},
        "AI did not return a tool_use block",
    ),
    "suggest_identity": (
        lambda ai: ai.suggest_template_identity(name="EX4300"),
        "<template_name>EX4300</template_name>",
        {"vendor": "v", "model": "m", "confidence": "low", "reasoning": "r"},
        {"vendor": "v", "model": "m", "confidence": "low", "reasoning": "r", "part_number": None},
        "AI did not return a suggest_identity tool_use block",
    ),
    "draft_recipe": (
        lambda ai: ai.draft_recipe(prompt="clone a vm"),
        "=== TASK ===\nclone a vm",
        {"driver_py": "x", "driver_metadata": {"name": "n", "version": "1"}, "explanation": "e"},
        {"driver_py": "x", "driver_metadata": {"name": "n", "version": "1"}, "explanation": "e"},
        "AI did not return a draft_recipe tool_use block",
    ),
    "draft_devices": (
        lambda ai: ai.draft_devices(message="leaf-01", tool=build_draft_tool([])),
        "leaf-01",
        {"devices": [{"name": "leaf-01", "values": {}}], "explanation": "e"},
        {"devices": [{"name": "leaf-01", "values": {}}], "explanation": "e"},
        "AI did not return a draft_devices tool_use block",
    ),
    "map_columns": (
        lambda ai: ai.map_columns(message="=== COLUMNS", tool=build_mapping_tool([], [])),
        "=== COLUMNS",
        {"name_column": 1, "fields": [], "explanation": "e"},
        {"name_column": 1, "fields": [], "explanation": "e"},
        "AI did not return a map_columns tool_use block",
    ),
    "propose_template": (
        lambda ai: ai.propose_template(message="Arista 7050"),
        "Arista 7050",
        {"name": "x", "sections": [], "explanation": "e"},
        {"name": "x", "sections": [], "explanation": "e"},
        "AI did not return a propose_template tool_use block",
    ),
    "classify_purpose": (
        lambda ai: ai.classify_purpose(
            categories=CATEGORIES, signals_block="<purpose_text>x</purpose_text>"
        ),
        "<purpose_text>x</purpose_text>",
        DISTRIBUTION,
        DISTRIBUTION,
        "AI did not return a classify_purpose tool_use block",
    ),
}
# The methods that refuse every reply about which anything leaves a doubt (AI-PLAN-6).
ONE_WHOLE_CALL = {"draft_devices", "map_columns", "propose_template"}
# The methods that take calls which are all equal as one (AI-PROV-23).
REPEAT_IS_ONE = {"suggest_identity", "draft_recipe", "classify_purpose"}
SDKS = {"anthropic": anthropic, "openai": openai}


def _call(name: str) -> ProviderResponse:
    return _reply(
        [TextBlock(text="Here it is."), ToolUseBlock(id="t1", name=name, input=METHODS[name][2])], 7
    )


def _text(tokens: int = 3) -> ProviderResponse:
    return _reply([TextBlock(text="I think the answer is plain.")], tokens)


def _stopped(stop_reason: str, tokens: int = 3) -> ProviderResponse:
    """A text reply without the call that stopped for `stop_reason`."""
    return ProviderResponse(
        content=[TextBlock(text="The answer, cut short")],
        stop_reason=stop_reason,
        usage=Usage(input_tokens=tokens, output_tokens=tokens + 1),
        raw_model="m",
    )


def _texts(call: dict) -> list[str]:
    [message] = call["messages"]
    assert message.role == "user"
    return [b.text for b in message.content]


def _assert_forced(call: dict, name: str) -> None:
    assert call["tool_choice"] == ToolChoiceTool(name=name)
    assert _texts(call) == [METHODS[name][1]]
    assert [t.name for t in call["tools"]] == [name]


def _assert_auto(call: dict, name: str, retry: bool) -> None:
    assert call["tool_choice"] == ToolChoiceAuto()
    expected = [METHODS[name][1], STRUCTURED_CALL_INSTRUCTION.format(tool=name)]
    if retry:
        expected.append(STRUCTURED_CALL_REMINDER.format(tool=name))
    assert _texts(call) == expected
    assert [t.name for t in call["tools"]] == [name]


def _usage(response_tokens: list[int]) -> tuple[int, int]:
    return (sum(response_tokens), sum(t + 1 for t in response_tokens))


@pytest.mark.parametrize("name", sorted(METHODS))
async def test_an_endpoint_that_accepts_a_forced_choice_gets_the_one_forced_request(name):
    """The request every deployment that works today gets: one request, the forced
    choice, the user text alone, under the structured call's per-request timeout
    (issue #2034, AI-PROV-22; before it, no timeout of HERD's own)."""
    provider = _Provider([_call(name)])
    result, usage = await METHODS[name][0](AIClient(provider=provider, max_tokens=64))
    [call] = provider.calls
    _assert_forced(call, name)
    assert call["timeout_s"] == 300.0 and call["max_tokens"] == 64
    assert result == METHODS[name][3]
    assert (usage.input_tokens, usage.output_tokens) == _usage([7])


@pytest.mark.parametrize("name", sorted(METHODS))
async def test_a_forced_reply_without_the_call_is_not_retried(name):
    """Under a forced choice nothing changed: a reply without the call ends in the
    method's existing AIError after one request, its tokens attached."""
    provider = _Provider([_text(4)])
    with pytest.raises(AIError) as raised:
        await METHODS[name][0](AIClient(provider=provider, max_tokens=64))
    assert len(provider.calls) == 1
    assert str(raised.value) == METHODS[name][4]
    assert (raised.value.usage.input_tokens, raised.value.usage.output_tokens) == _usage([4])


@pytest.mark.parametrize("sdk", sorted(SDKS))
@pytest.mark.parametrize("status", [400, 422])
@pytest.mark.parametrize("name", sorted(METHODS))
async def test_a_refused_forced_choice_is_asked_again_under_auto(name, status, sdk):
    provider = _Provider([sdk_error(SDKS[sdk], status), _call(name)])
    result, usage = await METHODS[name][0](AIClient(provider=provider, max_tokens=64))
    forced, auto = provider.calls
    _assert_forced(forced, name)
    _assert_auto(auto, name, retry=False)
    assert {k: v for k, v in auto.items() if k not in ("messages", "tool_choice")} == {
        k: v for k, v in forced.items() if k not in ("messages", "tool_choice")
    }
    assert result == METHODS[name][3]
    # The refused request reports no tokens.
    assert (usage.input_tokens, usage.output_tokens) == _usage([7])


@pytest.mark.parametrize("name", sorted(METHODS))
async def test_an_auto_reply_without_the_call_gets_one_retry_with_the_reminder(name):
    provider = _Provider([sdk_error(anthropic, 400), _text(3), _call(name)])
    result, usage = await METHODS[name][0](AIClient(provider=provider, max_tokens=64))
    forced, first, retry = provider.calls
    _assert_auto(first, name, retry=False)
    _assert_auto(retry, name, retry=True)
    assert result == METHODS[name][3]
    assert (usage.input_tokens, usage.output_tokens) == _usage([3, 7])


@pytest.mark.parametrize(
    "reply",
    [
        _reply([TextBlock(text='{"purpose": "p", "devices": [], "edges": []}')], 3),
        _reply([], 3),
        _reply([ToolUseBlock(id="t", name="some_other_tool", input={})], 3),
    ],
    ids=["json-text", "empty", "another-tool"],
)
@pytest.mark.parametrize("name", sorted(METHODS))
async def test_any_auto_reply_without_a_call_of_the_tool_is_retried(name, reply):
    """Text, even text that parses as the answer, no content, and a call of another
    tool are each a reply without the call: one retry follows."""
    provider = _Provider([sdk_error(anthropic, 400), reply, _call(name)])
    result, _usage = await METHODS[name][0](AIClient(provider=provider, max_tokens=64))
    assert len(provider.calls) == 3
    assert result == METHODS[name][3]


@pytest.mark.parametrize("name", sorted(METHODS))
async def test_two_auto_replies_without_the_call_end_in_the_existing_error(name):
    """The unusable answer the product already handles: the method's own AIError,
    after exactly three requests, with the tokens of both answered ones."""
    provider = _Provider([sdk_error(anthropic, 400), _text(3), _text(5)])
    with pytest.raises(AIError) as raised:
        await METHODS[name][0](AIClient(provider=provider, max_tokens=64))
    assert len(provider.calls) == 3
    assert str(raised.value) == METHODS[name][4]
    assert (raised.value.usage.input_tokens, raised.value.usage.output_tokens) == _usage([3, 5])


async def test_the_topology_text_fallback_reads_the_last_reply_after_the_retry():
    """AI-GEN-8 still holds under auto: with no call in either reply, the first text
    block of the last reply that parses as JSON is the proposal."""
    last = {"purpose": "from the retry", "devices": [], "edges": []}
    provider = _Provider(
        [
            sdk_error(anthropic, 400),
            _reply([TextBlock(text='{"purpose": "first", "devices": [], "edges": []}')], 3),
            _reply(
                [TextBlock(text='{"purpose": "from the retry", "devices": [], "edges": []}')], 5
            ),
        ]
    )
    result, usage = await AIClient(provider=provider, max_tokens=64).propose_topology(
        inventory_block="", user_prompt="a lab"
    )
    assert result == last
    assert (usage.input_tokens, usage.output_tokens) == _usage([3, 5])


class _NotARefusal(Exception):
    """An error that carries a 400 status but is not one of the SDKs' refusal classes."""

    status_code = 400


@pytest.mark.parametrize(
    "failure",
    [
        sdk_error(anthropic, 401),
        sdk_error(anthropic, 403),
        sdk_error(anthropic, 404),
        sdk_error(anthropic, 429),
        sdk_error(anthropic, 500),
        sdk_error(openai, 401),
        sdk_error(openai, 429),
        sdk_error(openai, 500),
        _NotARefusal("Error code: 400"),
        AIError("AI call exceeded 20.0s"),
        AIProviderUnavailableError("AI provider endpoint unreachable: ConnectError"),
    ],
    ids=[
        "anthropic-401",
        "anthropic-403",
        "anthropic-404",
        "anthropic-429",
        "anthropic-500",
        "openai-401",
        "openai-429",
        "openai-500",
        "other-class-with-a-400-status",
        "timeout",
        "unreachable",
    ],
)
@pytest.mark.parametrize("name", sorted(METHODS))
async def test_a_forced_request_failing_any_other_way_is_not_asked_again(name, failure):
    provider = _Provider([failure])
    expected = type(failure) if isinstance(failure, AIError) else AIError
    with pytest.raises(expected) as raised:
        await METHODS[name][0](AIClient(provider=provider, max_tokens=64))
    assert len(provider.calls) == 1
    if not isinstance(failure, AIError):
        assert raised.value.__cause__ is failure
    assert raised.value.usage is None


def test_the_refusal_classes_are_exactly_each_sdks_400_and_422():
    assert set(PROVIDER_REFUSED_ERRORS) == {
        anthropic.BadRequestError,
        anthropic.UnprocessableEntityError,
        openai.BadRequestError,
        openai.UnprocessableEntityError,
    }


@pytest.mark.parametrize("name", sorted(METHODS))
async def test_a_failing_auto_request_after_a_refusal_raises_with_the_answered_tokens(name):
    """The first auto request failing: nothing was answered, no tokens. The retry
    failing: the first auto reply's tokens ride on the error, for the route to meter."""
    provider = _Provider([sdk_error(anthropic, 400), sdk_error(anthropic, 500)])
    with pytest.raises(AIError) as raised:
        await METHODS[name][0](AIClient(provider=provider, max_tokens=64))
    assert len(provider.calls) == 2
    assert raised.value.usage is None

    retry_refused = sdk_error(anthropic, 400)
    provider = _Provider([sdk_error(anthropic, 400), _text(3), retry_refused])
    with pytest.raises(AIError) as raised:
        await METHODS[name][0](AIClient(provider=provider, max_tokens=64))
    assert len(provider.calls) == 3
    assert (raised.value.usage.input_tokens, raised.value.usage.output_tokens) == _usage([3])
    # The retry follows an answered auto request: its own refusal is the cause.
    assert raised.value.__cause__ is retry_refused


REFUSED = [("anthropic", 400), ("anthropic", 422), ("openai", 400), ("openai", 422)]


@pytest.mark.parametrize(("auto_sdk", "auto_status"), REFUSED)
@pytest.mark.parametrize(("forced_sdk", "forced_status"), REFUSED)
@pytest.mark.parametrize("name", sorted(METHODS))
async def test_a_refused_auto_request_after_a_refusal_raises_the_forced_requests_error(
    name, forced_sdk, forced_status, auto_sdk, auto_status
):
    """The forced request refused, then the first auto request refused too, each with
    either SDK's 400 or 422: the error raised is the forced request's, so the route's
    log names the first cause."""
    forced_refused = sdk_error(SDKS[forced_sdk], forced_status)
    auto_refused = sdk_error(SDKS[auto_sdk], auto_status)
    provider = _Provider([forced_refused, auto_refused])
    with pytest.raises(AIError) as raised:
        await METHODS[name][0](AIClient(provider=provider, max_tokens=64))
    assert len(provider.calls) == 2
    assert raised.value.__cause__ is forced_refused
    assert raised.value.usage is None


@pytest.mark.parametrize(
    "failure",
    [
        sdk_error(anthropic, 401),
        sdk_error(anthropic, 429),
        sdk_error(anthropic, 500),
        sdk_error(openai, 500),
        _NotARefusal("Error code: 400"),
    ],
    ids=["anthropic-401", "anthropic-429", "anthropic-500", "openai-500", "other-class-400"],
)
@pytest.mark.parametrize("name", sorted(METHODS))
async def test_an_auto_request_failing_any_other_way_raises_its_own_error(name, failure):
    """Only a refusal of the first auto request swaps in the forced error: any other
    failure of it raises as itself."""
    provider = _Provider([sdk_error(anthropic, 400), failure])
    with pytest.raises(AIError) as raised:
        await METHODS[name][0](AIClient(provider=provider, max_tokens=64))
    assert len(provider.calls) == 2
    assert raised.value.__cause__ is failure


@pytest.mark.parametrize("name", sorted(METHODS))
async def test_a_client_already_under_auto_raises_its_auto_refusal_as_itself(name):
    """A structured call that started under auto made no forced request this call, so
    a refused auto request raises its own error."""
    auto_refused = sdk_error(openai, 422)
    provider = _Provider([sdk_error(anthropic, 400), _call(name), auto_refused])
    ai = AIClient(provider=provider, max_tokens=64)
    await METHODS[name][0](ai)
    with pytest.raises(AIError) as raised:
        await METHODS[name][0](ai)
    assert len(provider.calls) == 3
    assert raised.value.__cause__ is auto_refused


@pytest.mark.parametrize("name", sorted(METHODS))
async def test_an_auto_reply_stopped_at_max_tokens_is_not_retried(name):
    """A retry would send the same max_tokens and cannot do better: the reply ends the
    call as any cut reply does, with its tokens."""
    provider = _Provider([sdk_error(anthropic, 400), _stopped("max_tokens", 9), _call(name)])
    with pytest.raises(AIReplyCutError) as raised:
        await METHODS[name][0](AIClient(provider=provider, max_tokens=64))
    assert len(provider.calls) == 2
    assert (raised.value.usage.input_tokens, raised.value.usage.output_tokens) == _usage([9])


@pytest.mark.parametrize("stop_reason", sorted(set(get_args(StopReason)) - {"max_tokens"}))
@pytest.mark.parametrize("name", sorted(METHODS))
async def test_every_other_stop_reason_gets_its_one_retry(name, stop_reason):
    provider = _Provider([sdk_error(anthropic, 400), _stopped(stop_reason, 3), _call(name)])
    result, usage = await METHODS[name][0](AIClient(provider=provider, max_tokens=64))
    assert len(provider.calls) == 3
    _assert_auto(provider.calls[2], name, retry=True)
    assert result == METHODS[name][3]
    assert (usage.input_tokens, usage.output_tokens) == _usage([3, 7])


@pytest.mark.parametrize("name", sorted(METHODS))
async def test_a_retry_stopped_at_max_tokens_still_makes_three_requests_at_most(name):
    """The max_tokens rule only spares a retry; a retry that stops there ends the call
    as any retry does."""
    provider = _Provider([sdk_error(anthropic, 400), _text(3), _stopped("max_tokens", 5)])
    with pytest.raises(AIError) as raised:
        await METHODS[name][0](AIClient(provider=provider, max_tokens=64))
    assert len(provider.calls) == 3
    assert (raised.value.usage.input_tokens, raised.value.usage.output_tokens) == _usage([3, 5])


@pytest.mark.parametrize("name", sorted(METHODS))
async def test_a_client_that_saw_a_refusal_answered_under_auto_asks_under_auto_next(name):
    """The later structured calls of the same client (one route request: repair
    rounds, the classifier's retry) skip the request that would be refused; a new
    client starts forced again."""
    provider = _Provider([sdk_error(anthropic, 400), _call(name), _call(name)])
    ai = AIClient(provider=provider, max_tokens=64)
    await METHODS[name][0](ai)
    await METHODS[name][0](ai)
    forced, auto, next_call = provider.calls
    _assert_auto(next_call, name, retry=False)

    provider = _Provider([_call(name)])
    await METHODS[name][0](AIClient(provider=provider, max_tokens=64))
    _assert_forced(provider.calls[0], name)


@pytest.mark.parametrize("name", sorted(METHODS))
async def test_a_refusal_whose_auto_request_also_failed_leaves_the_client_forced(name):
    """Only a refusal followed by an answered auto request switches the client: an
    endpoint that refused both (a 400 for another reason) is asked forced again."""
    provider = _Provider([sdk_error(anthropic, 400), sdk_error(anthropic, 400), _call(name)])
    ai = AIClient(provider=provider, max_tokens=64)
    with pytest.raises(AIError):
        await METHODS[name][0](ai)
    await METHODS[name][0](ai)
    _assert_forced(provider.calls[2], name)


@pytest.mark.parametrize("name", sorted(METHODS))
async def test_the_refusal_and_the_retry_are_logged_by_name_without_provider_text(name, caplog):
    caplog.set_level("WARNING", logger="app.services.ai_client")
    provider = _Provider([sdk_error(openai, 422), _text(3), _call(name)])
    await METHODS[name][0](AIClient(provider=provider, max_tokens=64))
    records = [r for r in caplog.records if r.name == "app.services.ai_client"]
    assert [r.getMessage() for r in records] == [
        "ai_structured_call_forced_choice_refused",
        "ai_structured_call_retry",
    ]
    refused, retry = records
    assert (refused.tool, refused.error_class, refused.status_code) == (
        name,
        "UnprocessableEntityError",
        422,
    )
    assert retry.tool == name
    assert all(REFUSAL not in str(r.__dict__) for r in records)


@pytest.mark.parametrize("name", sorted(METHODS))
async def test_an_auto_reply_stopped_at_max_tokens_is_logged_by_name(name, caplog):
    caplog.set_level("WARNING", logger="app.services.ai_client")
    provider = _Provider([sdk_error(anthropic, 400), _stopped("max_tokens")])
    with pytest.raises(AIError):
        await METHODS[name][0](AIClient(provider=provider, max_tokens=64))
    records = [r for r in caplog.records if r.name == "app.services.ai_client"]
    assert [r.getMessage() for r in records] == [
        "ai_structured_call_forced_choice_refused",
        "ai_structured_call_stopped_at_max_tokens",
    ]
    assert records[1].tool == name
    assert "cut short" not in str(records[1].__dict__)


@pytest.mark.parametrize("forced", [True, False], ids=["forced", "auto"])
@pytest.mark.parametrize("name", sorted(METHODS))
async def test_a_reply_cut_at_the_token_limit_is_no_answer_whatever_it_holds(name, forced, caplog):
    """The end of what a cut call holds may be missing, so it is never read as the whole."""
    caplog.set_level("WARNING", logger="app.services.ai_client")
    whole = _call(name)
    script = [replace(whole, stop_reason="max_tokens"), whole]
    provider = _Provider(script if forced else [sdk_error(anthropic, 400), *script])
    with pytest.raises(AIReplyCutError) as raised:
        await METHODS[name][0](AIClient(provider=provider, max_tokens=64))
    assert provider.script == [whole]
    assert (raised.value.usage.input_tokens, raised.value.usage.output_tokens) == _usage([7])
    record = caplog.records[-1]
    assert record.getMessage() == "ai_structured_call_stopped_at_max_tokens"
    assert (record.tool, record.stop_reason) == (name, "max_tokens")
    assert (record.input_tokens, record.output_tokens) == _usage([7])
    assert "Here it is." not in str(record.__dict__)


def _calls(name: str, *inputs: Any, **fields: Any) -> ProviderResponse:
    """A reply with a text and one call of the tool for each input."""
    blocks = [ToolUseBlock(id=f"t{n}", name=name, input=given) for n, given in enumerate(inputs)]
    return replace(_reply([TextBlock(text="Both."), *blocks], 7), **fields)


@pytest.mark.parametrize("name", sorted(METHODS))
async def test_two_equal_calls_are_one_only_where_a_repeat_says_no_more(name):
    """Of a list split into two equal halves one half would read as the whole, so a call
    that is not in `REPEAT_IS_ONE` refuses any second call (AI-PLAN-6)."""
    given = METHODS[name][2]
    again = json.loads(json.dumps(dict(reversed(given.items()))))
    for inputs in ([given, again], [given, again, given]):
        provider = _Provider([_calls(name, *inputs), _call(name)])
        asked = METHODS[name][0](AIClient(provider=provider, max_tokens=64))
        if name in REPEAT_IS_ONE:
            result, usage = await asked
            assert result == METHODS[name][3]
        else:
            with pytest.raises(AIReplyNotWholeError) as raised:
                await asked
            usage = raised.value.usage
        assert len(provider.calls) == 1
        assert (usage.input_tokens, usage.output_tokens) == _usage([7])


@pytest.mark.parametrize("name", sorted(METHODS))
async def test_two_calls_that_differ_are_no_answer(name, caplog):
    """Nothing says which of the two calls is meant, or that one of them is the whole."""
    caplog.set_level("WARNING", logger="app.services.ai_client")
    given = METHODS[name][2]
    other = ToolUseBlock(id="o", name="some_other_tool", input=given)
    own = _call(name).content[1]
    for reply in (
        _calls(name, given, given | {"explanation": "another"}),
        _calls(name, given, given, {}),
        # A fault of an input hides whether the two were equal.
        _calls(name, given, given, input_fault="repeated_key"),
        _calls(name, {}, {}, input_fault="unreadable"),
        _reply([own, other], 7),
        _reply([other, own], 7),
    ):
        provider = _Provider([reply, _call(name)])
        with pytest.raises(AIReplyNotWholeError) as raised:
            await METHODS[name][0](AIClient(provider=provider, max_tokens=64))
        assert len(provider.calls) == 1
        assert raised.value.usage == reply.usage
        assert caplog.records[-1].getMessage() == "ai_structured_call_reply_not_whole"
        assert caplog.records[-1].tool == name


@pytest.mark.parametrize("name", sorted(METHODS))
async def test_a_refused_reply_to_the_retry_carries_the_tokens_of_both(name):
    given = METHODS[name][2]
    differ = _calls(name, given, given | {"explanation": "another"})
    withheld = replace(_call(name), stop_reason="unusable")
    for last in (differ, withheld):
        provider = _Provider([sdk_error(anthropic, 400), _stopped("end_turn", 3), last])
        with pytest.raises(AIReplyNotWholeError) as raised:
            await METHODS[name][0](AIClient(provider=provider, max_tokens=64))
        usage = raised.value.usage
        assert (usage.input_tokens, usage.output_tokens) == _usage([3, 7])


@pytest.mark.parametrize("name", sorted(METHODS))
async def test_a_reply_that_gives_a_key_twice_is_not_one_whole_call(name):
    """Of two values of one key only the last is in the input. Where one whole call is asked
    for, the reply is refused with its tokens; the other calls read it as they did."""
    reply = replace(_call(name), input_fault="repeated_key")
    asked = METHODS[name][0](AIClient(provider=_Provider([reply]), max_tokens=64))
    if name in ONE_WHOLE_CALL:
        with pytest.raises(AIReplyNotWholeError) as raised:
            await asked
        assert raised.value.usage == reply.usage
    else:
        assert (await asked)[0] == METHODS[name][3]


@pytest.mark.parametrize("name", sorted(METHODS))
async def test_a_retry_stopped_at_max_tokens_is_logged_by_name(name, caplog):
    caplog.set_level("WARNING", logger="app.services.ai_client")
    provider = _Provider([sdk_error(anthropic, 400), _text(3), _stopped("max_tokens", 5)])
    with pytest.raises(AIError):
        await METHODS[name][0](AIClient(provider=provider, max_tokens=64))
    records = [r for r in caplog.records if r.name == "app.services.ai_client"]
    assert [r.getMessage() for r in records] == [
        "ai_structured_call_forced_choice_refused",
        "ai_structured_call_retry",
        "ai_structured_call_stopped_at_max_tokens",
    ]
    assert records[2].tool == name


@pytest.mark.parametrize("name", sorted(METHODS))
async def test_a_reply_stopped_at_max_tokens_still_moves_the_client_to_auto(name):
    """An auto request answered after a refusal sets the client's memory, even when its
    reply stopped on max_tokens: the next structured call of the same client starts
    under auto, with no forced request."""
    provider = _Provider([sdk_error(anthropic, 400), _stopped("max_tokens"), _call(name)])
    ai = AIClient(provider=provider, max_tokens=64)
    with pytest.raises(AIError):
        await METHODS[name][0](ai)
    result, _usage = await METHODS[name][0](ai)
    assert len(provider.calls) == 3
    _assert_auto(provider.calls[2], name, retry=False)
    assert result == METHODS[name][3]


def test_the_reminder_stands_alone():
    """The retry carries no earlier reply, so the reminder must not refer to one."""
    reminder = STRUCTURED_CALL_REMINDER.format(tool="suggest_identity")
    assert reminder == (
        "You must answer by calling the suggest_identity tool now, exactly once, with "
        "your complete answer as its input."
    )
    assert "previous" not in reminder.lower()
