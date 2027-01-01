"""Issue #2634, unit: a reply that is not whole is no answer, for every structured call, and
every whole one is read (AI-PROV-23).

Three things are held here. Every stop reason that each provider class can hand on has one
row, taken from the installed SDK's own types, so a reason an SDK adds is a red build until
somebody has judged it. Each row goes through the real translation of the provider class and
each of the structured calls. And the structured calls are read from the code: one that is not
in the table of test_structured_call.py fails, and so does a function that takes a step to the
model past `_structured_call` in a way `ways_around` sees.
"""

import ast
import json
import uuid
from pathlib import Path
from typing import Any, get_args
from unittest.mock import AsyncMock

import anthropic.types
import httpx
import pytest
from app.config import settings
from app.services import structured_reply
from app.services.ai_client import (
    AIClient,
    AIError,
    AIReplyCutError,
    AIReplyNotWholeError,
)
from app.services.llm_provider import (
    InputFault,
    Message,
    ProviderResponse,
    StopReason,
    TextBlock,
    ToolUseBlock,
    Usage,
)
from app.services.providers.anthropic_provider import _response_from_anthropic
from app.services.providers.openai_provider import _response_from_openai
from app.services.tools import ToolDispatcher
from herd_common.json_depth import JSON_OBJECT_MAX_DEPTH
from openai.types.chat import ChatCompletion
from openai.types.chat.chat_completion import Choice

from tests.test_structured_call import METHODS, ONE_WHOLE_CALL

# What a reply that holds one whole call of the tool is, by why it stopped.
READ = "read"
# Read, but not by the calls of `ONE_WHOLE_CALL`, which take no reason that leaves a doubt.
DOUBTED = "read by the four"
CUT = AIReplyCutError
UNUSABLE = AIReplyNotWholeError

ANTHROPIC = {
    "end_turn": READ,  # The reply is complete; an endpoint may end a call so (AI-PROV-14).
    "tool_use": READ,  # A call to run.
    "stop_sequence": DOUBTED,  # No limit. HERD sends no sequence; an endpoint may have some.
    "max_tokens": CUT,
    "model_context_window_exceeded": CUT,  # "Treat the response as truncated."
    "pause_turn": UNUSABLE,  # Not finished: the turn is to be sent back to go on.
    "refusal": UNUSABLE,  # A classifier stepped in while the reply was written.
    "schema_enforcement_failed": UNUSABLE,  # "Discard the response."
}
OPENAI = {
    "stop": READ,  # vLLM ends a named call so.
    "tool_calls": READ,
    "function_call": READ,  # The old name of `tool_calls`.
    "length": CUT,
    "content_filter": UNUSABLE,  # "content was omitted"
}
# No reason (Ollama sends none where it knows none), an empty one, the two words of vLLM that
# neither SDK lists, and one nobody has written yet.
UNKNOWN = [None, "", "abort", "repetition", "a reason of tomorrow"]


def _anthropic_reply(name: str | None, reason: str | None, given: Any, text: str = "Here."):
    blocks = [{"type": "text", "text": text}]
    if name is not None:
        blocks.append({"type": "tool_use", "id": "t1", "name": name, "input": given})
    message = anthropic.types.Message.construct(
        content=blocks, stop_reason=reason, usage={"input_tokens": 7, "output_tokens": 8}
    )
    return _response_from_anthropic(message, "m")


def _openai_reply(name: str | None, reason: str | None, given: Any, text: str = "Here."):
    arguments = given if isinstance(given, str | None) else json.dumps(given)
    call = {"id": "c1", "type": "function", "function": {"name": name, "arguments": arguments}}
    message = {"role": "assistant", "content": text, "tool_calls": [call] if name else None}
    completion = ChatCompletion.construct(
        choices=[{"index": 0, "message": message, "finish_reason": reason}],
        usage={"prompt_tokens": 7, "completion_tokens": 8, "total_tokens": 15},
    )
    return _response_from_openai(completion, "m")


class _Provider:
    def __init__(self, reply: ProviderResponse) -> None:
        self.reply, self.asked = reply, 0

    async def call(self, **_request: Any) -> ProviderResponse:
        self.asked += 1
        return self.reply


async def _ask(name: str, reply: ProviderResponse) -> Any:
    provider = _Provider(reply)
    try:
        answer, usage = await METHODS[name][0](AIClient(provider=provider, max_tokens=64))
    except AIError as exc:
        answer, usage = exc, exc.usage
    assert provider.asked == 1
    assert (usage.input_tokens, usage.output_tokens) == (7, 8)
    return answer


def _expected(judged: Any, name: str) -> Any:
    if judged is DOUBTED:
        return UNUSABLE if name in ONE_WHOLE_CALL else READ
    return judged


def _assert_is(answer: Any, judged: Any, name: str) -> None:
    if judged is READ:
        assert answer == METHODS[name][3]
    else:
        assert type(answer) is judged, answer


def test_every_reason_of_each_sdk_has_its_row():
    assert set(ANTHROPIC) == set(get_args(anthropic.types.StopReason))
    assert set(OPENAI) == set(get_args(Choice.model_fields["finish_reason"].annotation))


ROWS = [
    *((_anthropic_reply, reason, judged) for reason, judged in ANTHROPIC.items()),
    *((_openai_reply, reason, judged) for reason, judged in OPENAI.items()),
    *(
        (build, reason, DOUBTED)
        for build in (_anthropic_reply, _openai_reply)
        for reason in UNKNOWN
    ),
]


@pytest.mark.parametrize("name", sorted(METHODS))
@pytest.mark.parametrize(("build", "reason", "judged"), ROWS)
async def test_a_reply_with_one_whole_call_by_why_it_stopped(build, reason, judged, name):
    answer = await _ask(name, build(name, reason, METHODS[name][2]))
    _assert_is(answer, _expected(judged, name), name)


@pytest.mark.parametrize("name", sorted(METHODS))
@pytest.mark.parametrize(
    ("build", "reason"), [(build, reason) for build, reason, judged in ROWS if judged is CUT]
)
async def test_nothing_of_a_cut_reply_is_read_whatever_it_holds(build, reason, name):
    """What an endpoint leaves of a cut call is its own affair: nothing, a part that parses, or
    the text it had. And a reply cut before its call may hold text that reads as an answer."""
    whole = METHODS[name][2]
    part = dict(list(whole.items())[:1])
    for given in (whole, part, {}, None, "", json.dumps(whole)[:-4], json.dumps(whole)):
        assert type(await _ask(name, build(name, reason, given))) is CUT
    for text in (json.dumps(whole), "Well,"):
        assert type(await _ask(name, build(None, reason, None, text))) is CUT


@pytest.mark.parametrize("name", sorted(METHODS))
@pytest.mark.parametrize("reason", UNKNOWN)
@pytest.mark.parametrize("build", [_anthropic_reply, _openai_reply])
async def test_an_unknown_reason_over_arguments_that_end_in_the_middle_is_no_answer(
    build, reason, name
):
    whole = json.dumps(METHODS[name][2])
    for given in (whole[:-4], "", None, "[]"):
        answer = await _ask(name, build(name, reason, given))
        assert type(answer) is AIReplyNotWholeError


@pytest.mark.parametrize("name", sorted(METHODS))
@pytest.mark.parametrize("reason", UNKNOWN)
async def test_an_unknown_reason_over_a_key_given_twice_is_read_as_any_such_call(reason, name):
    """Arguments that parse are whole, and a key given twice is the admin assistant's to refuse."""
    whole = json.dumps(METHODS[name][2])
    answer = await _ask(
        name,
        _openai_reply(
            name, reason, '{"explanation": "x", ' + whole[1:-1] + ', "explanation": "e"}'
        ),
    )
    if name in ONE_WHOLE_CALL:
        assert type(answer) is AIReplyNotWholeError
    else:
        assert answer == METHODS[name][3] | {"explanation": "e"}


@pytest.mark.parametrize(
    ("build", "reason"),
    [
        *((_openai_reply, reason) for reason in ("stop", "tool_calls", "function_call")),
        *((_anthropic_reply, reason) for reason in ("end_turn", "tool_use", "stop_sequence")),
    ],
)
async def test_arguments_that_are_no_json_in_a_reply_that_ended_are_read_as_empty(build, reason):
    """On both classes, and the reply says so (AI-PROV-18): the loops of a recipe and of a
    classification ask again."""
    for given in ('{"a": 1, "b"', "", None, [], [["driver_py", "x"]], 7):
        for name in ("draft_recipe", "classify_purpose"):
            reply = build(name, reason, given)
            assert reply.input_fault == "unreadable"
            assert await _ask(name, reply) == {}


@pytest.mark.parametrize("build", [_anthropic_reply, _openai_reply])
def test_an_empty_object_is_an_honest_input(build):
    """A call of a tool that needs no argument: empty as the model wrote it, and no fault."""
    reply = build("a_tool", "tool_use" if build is _anthropic_reply else "tool_calls", {})
    assert (reply.content[-1].input, reply.input_fault) == ({}, None)


DEVICE = str(uuid.uuid4())
RUNS = "list_executions_for_reservation"


@pytest.mark.parametrize("build", [_anthropic_reply, _openai_reply])
@pytest.mark.parametrize("given", ['{"device_id": 1, "b"', None, [], [["device_id", DEVICE]], 7])
async def test_the_assistants_call_without_readable_arguments_reaches_no_write(
    build, given, monkeypatch
):
    """The assistant's loop takes the same empty call: a tool that needs an argument refuses
    it, nothing is sent, and the turn goes on. The one tool that needs none runs without its
    filters (AI-PROV-18)."""
    monkeypatch.setattr(settings, "ai_write_tools_enabled", True)
    sent = []

    def _peer(request: httpx.Request) -> httpx.Response:
        sent.append((request.method, request.url.path, dict(request.url.params)))
        return httpx.Response(200, json={"items": []})

    for tool in ("propose_config_change", "schedule_config_apply", RUNS):
        reason = "tool_use" if build is _anthropic_reply else "tool_calls"
        provider = AsyncMock()
        provider.call.side_effect = [build(tool, reason, given), build(None, "stop", None, "Done.")]
        reservation = uuid.uuid4()
        peer = httpx.AsyncClient(transport=httpx.MockTransport(_peer))
        async with ToolDispatcher(token="t", reservation_id=reservation, http_client=peer) as tools:
            turn = await AIClient(
                provider=provider, max_tokens=64
            ).answer_reservation_question_with_tools(
                messages=[Message(role="user", content=[TextBlock("q")])], dispatcher=tools
            )
        assert (turn.answer, turn.usage.input_tokens, turn.usage.output_tokens) == ("Done.", 14, 16)
        [call] = tools.call_log
        assert call.side_effect is None
        if tool == RUNS:
            params = {"reservation_id": str(reservation), "limit": "20"}
            assert (call.error, sent.pop()) == (None, ("GET", "/runs", params))
        else:
            assert call.error == "missing required argument: device_id"
        assert sent == []


@pytest.mark.parametrize("inputs", [('{"a": 1', {}), ({}, '{"a": 1'), (None, {}, {})])
async def test_an_unreadable_call_beside_an_empty_one_is_not_its_repeat(inputs):
    """Both read as empty; only the fault beside them says that one of them was something else."""
    blocks = [
        {"type": "tool_use", "id": f"t{n}", "name": "draft_recipe", "input": given}
        for n, given in enumerate(inputs)
    ]
    message = anthropic.types.Message.construct(
        content=blocks, stop_reason="tool_use", usage={"input_tokens": 7, "output_tokens": 8}
    )
    answer = await _ask("draft_recipe", _response_from_anthropic(message, "m"))
    assert type(answer) is AIReplyNotWholeError


TEXT = json.dumps(METHODS["propose_topology"][2])


@pytest.mark.parametrize(("build", "reason", "judged"), ROWS)
async def test_a_topology_in_text_is_read_unless_the_reply_is_refused(build, reason, judged):
    """AI-GEN-8 sees no text of a reply that is not whole."""
    answer = await _ask("propose_topology", build(None, reason, None, TEXT))
    if judged is UNUSABLE:
        assert type(answer) is AIError
    else:
        _assert_is(answer, READ if judged is DOUBTED else judged, "propose_topology")


# --- Equal calls ------------------------------------------------------------------------


def _nested(levels: int) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for _ in range(levels - 1):
        value = {"a": value}
    return value


NAN = float("nan")


@pytest.mark.parametrize(
    ("one", "other", "equal"),
    [
        ({}, {}, True),
        ({"a": 1, "b": [None, {"c": "x"}]}, {"b": [None, {"c": "x"}], "a": 1}, True),
        ({"a": 1}, {"a": 1.0}, True),
        ({"a": True}, {"a": True}, True),
        ({"a": True}, {"a": 1}, False),
        ({"a": [0]}, {"a": [False]}, False),
        ({"a": "1"}, {"a": 1}, False),
        ({"a": None}, {}, False),
        ({"a": [1, 2]}, {"a": [2, 1]}, False),
        ({"a": [1]}, {"a": [1, 1]}, False),
        ({"a": []}, {"a": {}}, False),
        ({"a": "x"}, {"a": "x "}, False),
        ({"a": {"b": 1}}, {"a": {"b": 2}}, False),
        ({"a": NAN}, {"a": NAN}, False),
        (_nested(JSON_OBJECT_MAX_DEPTH), _nested(JSON_OBJECT_MAX_DEPTH), True),
        (_nested(JSON_OBJECT_MAX_DEPTH + 1), _nested(JSON_OBJECT_MAX_DEPTH + 1), False),
        (_nested(5000), _nested(5000), False),
    ],
)
def test_two_calls_are_one_only_when_their_inputs_are_the_same_value(one, other, equal):
    for pair in ((one, other), (other, one)):
        calls = [ToolUseBlock(f"t{n}", "a_tool", given) for n, given in enumerate(pair)]
        reply = ProviderResponse([TextBlock("x"), *calls], "tool_use", Usage(7, 8), "m")
        if equal:
            read = structured_reply.whole_reply(reply, "a_tool", reply.usage, repeat_is_one=True)
            assert read.content == [TextBlock("x"), calls[0]]
        # Strict unless the caller says otherwise.
        for asked in ({}, {"repeat_is_one": False}, {"repeat_is_one": not equal}):
            with pytest.raises(AIReplyNotWholeError):
                structured_reply.whole_reply(reply, "a_tool", reply.usage, **asked)


def test_a_reply_without_a_doubt_is_handed_on_as_it_came():
    for fault in (None, *get_args(InputFault)):
        for stop_reason in set(get_args(StopReason)) - {"max_tokens", "unusable", "other"}:
            for blocks in (
                [TextBlock("x"), ToolUseBlock("t", "a_tool", {"a": 1})],
                [ToolUseBlock("t", "another", {}), ToolUseBlock("u", "another", {"a": 1})],
                [TextBlock("x")],
                [],
            ):
                reply = ProviderResponse(blocks, stop_reason, Usage(1, 1), "m", fault)
                assert structured_reply.whole_reply(reply, "a_tool", reply.usage) is reply


# --- No call goes around ----------------------------------------------------------------

APP = Path(structured_reply.__file__).parents[1]
CLIENT = "ai_client.py"
# Who may use each step to the model, in the client's file; in another file nobody may. The
# last of the structured steps is `_structured_call`; the rest of the callers are the
# assistant's loop, which reads its replies by AI-LOOP-2.
STEPS = {
    "call": {"_call_provider"},
    "call_stream": {"_turn_events"},
    "_call_provider": {"_structured_request", "_closing_call", "_whole_reply"},
    "_whole_reply": {"_turn_events"},
    "_closing_call": {"_closing_reply"},
    "_closing_reply": {"_turn_events"},
    "_structured_request": {"_ask_for_the_call"},
    "_ask_for_the_call": {"_structured_call"},
}
# Who may name a tool choice that asks for a call: the one place, and the two translators.
CHOOSERS = {"_ask_for_the_call", "_tool_choice_to_anthropic", "_tool_choice_to_openai"}


def _functions(tree: ast.AST):
    return [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)]


def _used(node: ast.AST) -> set[str]:
    """Every attribute a function names, called or only passed on."""
    return {n.attr for n in ast.walk(node) if isinstance(n, ast.Attribute)}


def structured_calls(source: str) -> set[str]:
    """The public functions of a client's source that reach `_structured_call`, by way of
    however many helpers."""
    uses = {f.name: _used(f) for f in _functions(ast.parse(source))}
    reached, grown = {"_structured_call"}, True
    while grown:
        more = {name for name, used in uses.items() if used & reached} - reached
        reached, grown = reached | more, bool(more)
    return {name for name in reached if not name.startswith("_")}


def ways_around(source: str, *, client: bool = True) -> set[tuple[str, str]]:
    """Each (function, step) of a source in which a function names a step to the model that
    `STEPS` does not give it, or one of the two classes of a forced choice outside `CHOOSERS`.
    With `client` false, for a file that is not the client's, `STEPS` gives nobody a step.

    It reads names, so it refuses any attribute called as a step is, on whatever object (an
    `x.call` that is no provider's), and any mention of the two classes, an annotation too. It
    does not see: a step or a forced choice outside a function; a step through `getattr`; a
    second function in the client's file with the name of an allowed one, a subclass's for
    example; a forced choice under another name, as an attribute of its module, or written as
    the provider's own JSON; a request through a provider's SDK or through a provider method
    that is no step here. Nor does it read what the allowed functions do, which the tests above
    hold."""
    found = set()
    for function in _functions(ast.parse(source)):
        for step in _used(function) & STEPS.keys():
            if not client or function.name not in STEPS[step]:
                found.add((function.name, step))
        names = {n.id for n in ast.walk(function) if isinstance(n, ast.Name)}
        for choice in names & {"ToolChoiceTool", "ToolChoiceRequired"}:
            if function.name not in CHOOSERS:
                found.add((function.name, choice))
    return found


async def test_every_structured_call_of_the_client_is_in_the_table():
    source = (APP / "services" / CLIENT).read_text()
    asked = set()
    for ask, *_rest in METHODS.values():

        class _Named:
            def __getattr__(self, method: str):
                asked.add(method)
                return lambda **_arguments: None

        ask(_Named())
    assert structured_calls(source) == asked


def test_nothing_reaches_the_model_past_the_judgment():
    for path in sorted(APP.rglob("*.py")):
        assert ways_around(path.read_text(), client=path.name == CLIENT) == set(), path


AROUND = """
class AIClient:
    async def {name}(self, tool):
        {body}
"""


@pytest.mark.parametrize(
    "body",
    [
        "return await self._ask_for_the_call(system='', user_content='', tool=tool)",
        "return await self._structured_request(tools=[tool])",
        "return await self._call_provider(tools=[tool])",
        "return await self._provider.call(tools=[tool])",
        "ask = self._provider.call\n        return await ask(tools=[tool])",
        "return [event async for event in self._whole_reply(tools=[tool])]",
        "return await self._closing_call(tools=[tool])",
        "return ToolChoiceTool(name=tool.name)",
        "return ToolChoiceRequired()",
    ],
)
def test_a_call_that_goes_around_is_found(body):
    assert ways_around(AROUND.format(name="summarize", body=body))


def test_the_name_of_an_allowed_function_allows_nothing_in_another_file():
    source = AROUND.format(
        name="_structured_call", body="return await self._ask_for_the_call(tool=tool)"
    )
    assert ways_around(source) == set()
    assert ways_around(source, client=False) == {("_structured_call", "_ask_for_the_call")}


def test_a_new_call_that_goes_through_is_found_by_its_name():
    source = AROUND.format(name="summarize", body="return await self._one(tool)") + (
        "    async def _one(self, tool):\n        return await self._structured_call(tool=tool)\n"
    )
    assert structured_calls(source) == {"summarize"}
    assert ways_around(source) == set()
