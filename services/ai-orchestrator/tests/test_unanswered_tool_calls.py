"""Issue #1929, unit: a tool call with no result is never kept (AI-LOOP-9).

`tools.without_unanswered_tool_calls` is the one rule: the assistant loop applies it
with no answered ids to every reply that ends the loop (whose calls are never
dispatched), and `conversation_repo` applies it to a resent history with the ids the
next message answers, so a turn stored before the loop dropped such calls replays.
"""

import dataclasses
import json
import uuid
from types import SimpleNamespace

import pytest
from app.database import Base, engine
from app.models.conversation import AssistantConversation, AssistantMessage, MessageRole
from app.services.ai_client import AIClient
from app.services.conversation_repo import (
    _blocks_to_json,
    _drop_unanswered_replayed_calls,
    load_messages,
)
from app.services.llm_provider import (
    Message,
    ProviderResponse,
    StreamDone,
    TextBlock,
    TextDelta,
    ToolResultBlock,
    ToolUseBlock,
    Usage,
)
from app.services.providers.anthropic_provider import (
    _message_to_anthropic,
    _response_from_anthropic,
)
from app.services.providers.openai_provider import _message_to_openai, _response_from_openai
from app.services.tools import without_unanswered_tool_calls
from herd_common.config_redaction import REDACTED_VALUE
from sqlalchemy.ext.asyncio import async_sessionmaker

_Session = async_sessionmaker(engine, expire_on_commit=False)

TEXT = TextBlock(text="r1 is up.")
CALL_A = ToolUseBlock(id="toolu_a", name="get_device", input={"device_id": "d"})
CALL_B = ToolUseBlock(id="toolu_b", name="get_device_ports", input={"device_id": "d"})
CALL_C = ToolUseBlock(id="toolu_c", name="find_path", input={})
RESULT_A = ToolResultBlock(tool_use_id="toolu_a", content='{"name": "r1"}')


# --- The helper, on each shape ----------------------------------------------------


@pytest.mark.parametrize(
    ("blocks", "kept"),
    [
        ([TEXT, CALL_A], [TEXT]),
        ([TEXT, CALL_A, CALL_B, CALL_C], [TEXT]),
        ([CALL_A, TEXT, CALL_B], [TEXT]),
        ([CALL_A, CALL_B], []),
        ([TEXT], [TEXT]),
        ([], []),
    ],
    ids=["text-and-one-call", "several-calls", "text-between-calls", "calls-only", "text", "none"],
)
def test_with_no_answered_ids_every_call_is_left_out(blocks, kept):
    before = list(blocks)

    assert without_unanswered_tool_calls(blocks) == kept
    assert blocks == before


@pytest.mark.parametrize(
    ("answered", "kept"),
    [
        ({"toolu_a", "toolu_b", "toolu_c"}, [TEXT, CALL_A, CALL_B, CALL_C]),
        ({"toolu_a"}, [TEXT, CALL_A]),
        ({"toolu_b"}, [TEXT, CALL_B]),
        ({"toolu_c"}, [TEXT, CALL_C]),
        ({"toolu_a", "toolu_c"}, [TEXT, CALL_A, CALL_C]),
        ({"toolu_other"}, [TEXT]),
    ],
    ids=["all", "first", "middle", "last", "first-and-last", "none-of-them"],
)
def test_exactly_the_answered_calls_are_kept_in_order(answered, kept):
    assert without_unanswered_tool_calls([TEXT, CALL_A, CALL_B, CALL_C], answered) == kept


def test_blocks_other_than_calls_are_kept_as_they_are():
    blocks = [TEXT, RESULT_A, TextBlock(text="")]

    assert without_unanswered_tool_calls(blocks) == blocks
    assert all(a is b for a, b in zip(without_unanswered_tool_calls(blocks), blocks, strict=True))


def test_an_anthropic_reply_holding_calls_keeps_only_its_text_on_the_wire():
    reply = _response_from_anthropic(
        SimpleNamespace(
            content=[
                SimpleNamespace(type="text", text="r1 is up."),
                SimpleNamespace(type="tool_use", id="toolu_a", name="get_device", input={}),
                SimpleNamespace(type="tool_use", id="toolu_b", name="find_path", input={}),
            ],
            usage=SimpleNamespace(input_tokens=1, output_tokens=1),
            stop_reason="max_tokens",
        ),
        "m",
    )

    kept = Message(role="assistant", content=without_unanswered_tool_calls(reply.content))

    assert _message_to_anthropic(kept) == {
        "role": "assistant",
        "content": [{"type": "text", "text": "r1 is up."}],
    }


def test_an_openai_reply_holding_calls_keeps_only_its_text_on_the_wire():
    reply = _response_from_openai(
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content="r1 is up.",
                        tool_calls=[
                            SimpleNamespace(
                                id=f"call_{n}",
                                type="function",
                                function=SimpleNamespace(
                                    name="get_device", arguments=json.dumps({"device_id": "d"})
                                ),
                            )
                            for n in (1, 2)
                        ],
                    ),
                    finish_reason="stop",
                )
            ],
            usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1),
        ),
        "m",
    )

    kept = Message(role="assistant", content=without_unanswered_tool_calls(reply.content))

    assert _message_to_openai(kept) == [{"role": "assistant", "content": "r1 is up."}]


# --- The repair of a resent history -----------------------------------------------


def _user(text: str) -> Message:
    return Message(role="user", content=[TextBlock(text=text)])


def test_a_paired_history_is_resent_as_stored():
    call_b = ToolUseBlock(id="toolu_b", name="get_device", input={})
    history = [
        _user("seed and question"),
        Message(role="assistant", content=[TextBlock(text="Looking."), CALL_A, call_b]),
        Message(
            role="user",
            content=[RESULT_A, ToolResultBlock(tool_use_id="toolu_b", content="{}")],
        ),
        Message(role="assistant", content=[TEXT]),
        _user("and now?"),
    ]

    assert _drop_unanswered_replayed_calls(history) == history


def test_only_the_unanswered_calls_of_a_mixed_history_are_left_out():
    history = [
        _user("seed and question"),
        Message(role="assistant", content=[CALL_A]),
        Message(role="user", content=[RESULT_A]),
        # A reply that ended the loop, stored before issue #1929 with its calls.
        Message(role="assistant", content=[TEXT, CALL_B, CALL_C]),
        _user("and the ports?"),
        Message(role="assistant", content=[TextBlock(text="Again."), CALL_B]),
        Message(role="user", content=[ToolResultBlock(tool_use_id="toolu_b", content="{}")]),
        Message(role="assistant", content=[TextBlock(text="Fine."), CALL_C]),
    ]

    repaired = _drop_unanswered_replayed_calls(history)

    assert [m.content for m in repaired] == [
        history[0].content,
        [CALL_A],
        [RESULT_A],
        [TEXT],
        history[4].content,
        [TextBlock(text="Again."), CALL_B],
        history[6].content,
        [TextBlock(text="Fine.")],
    ]
    assert [m.role for m in repaired] == [m.role for m in history]


def test_a_result_two_messages_later_does_not_answer_a_call():
    """Both providers want the result in the very next message."""
    history = [
        Message(role="assistant", content=[TEXT, CALL_A]),
        _user("hm?"),
        Message(role="user", content=[RESULT_A]),
    ]

    assert _drop_unanswered_replayed_calls(history)[0].content == [TEXT]


def test_a_result_in_an_assistant_message_does_not_answer_a_call():
    history = [
        Message(role="assistant", content=[TEXT, CALL_A]),
        Message(role="assistant", content=[RESULT_A]),
    ]

    assert _drop_unanswered_replayed_calls(history)[0].content == [TEXT]


def test_the_repair_leaves_user_messages_and_results_alone():
    """The repair drops calls only; a result is never stored without its call."""
    history = [_user("q"), Message(role="user", content=[RESULT_A])]

    assert _drop_unanswered_replayed_calls(history) == history


@pytest.fixture
async def conversation_tables():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


SENTINEL = "Sentinel-1929-unmasked"


async def test_an_unanswered_call_reusing_an_answered_id_leaves_the_result_masked(
    conversation_tables,
):
    """AI-LOOP-9 through the real `load_messages`: a later reply that ended the loop
    holds an unanswered documentation call under the id of an earlier configuration
    call (a provider can reuse a call id). The unanswered call is left out, the
    configuration result replays masked, and the value is in nothing replayed. Two
    rules hold this each on its own: the repair runs before the AI-TOOL-13 masking,
    and the masking matches a result only to the call right before it."""
    config = json.dumps({"config": f"hostname r1\npassword {SENTINEL}\n"})
    rows = [
        (MessageRole.USER, [TextBlock(text="<reservation/> show r1's config")]),
        (
            MessageRole.ASSISTANT,
            [ToolUseBlock(id="call_0", name="get_device_current_config", input={})],
        ),
        (MessageRole.TOOL, [ToolResultBlock(tool_use_id="call_0", content=config)]),
        (
            MessageRole.ASSISTANT,
            [TextBlock(text="done"), ToolUseBlock(id="call_0", name="read_doc", input={})],
        ),
        (MessageRole.USER, [TextBlock(text="and now?")]),
    ]
    async with _Session() as db:
        conversation = AssistantConversation(
            user_id=uuid.uuid4(), reservation_id=uuid.uuid4(), seed_block="<reservation/>"
        )
        db.add(conversation)
        await db.flush()
        for position, (role, blocks) in enumerate(rows):
            db.add(
                AssistantMessage(
                    conversation_id=conversation.id,
                    role=role,
                    content_blocks=_blocks_to_json(blocks),
                    position=position,
                )
            )
        await db.commit()

        replayed = await load_messages(db, conversation_id=conversation.id)

    assert json.loads(replayed[2].content[0].content) == {
        "config": f"hostname r1\npassword {REDACTED_VALUE}\n"
    }
    assert replayed[3].content == [TextBlock(text="done")]
    assert SENTINEL not in json.dumps([dataclasses.asdict(m) for m in replayed])


# --- Every exit of the loop that keeps a reply ------------------------------------


def _reply(content, stop_reason) -> ProviderResponse:
    return ProviderResponse(content, stop_reason, Usage(1, 1), "scripted")


class _Replies:
    def __init__(self, replies: list[ProviderResponse]) -> None:
        self.replies = list(replies)
        self.calls: list[dict] = []

    async def call(self, **kwargs):
        self.calls.append(kwargs)
        return self.replies.pop(0)


class _StreamedReplies(_Replies):
    async def call_stream(self, **kwargs):
        self.calls.append(kwargs)
        response = self.replies.pop(0)
        for block in response.content:
            if isinstance(block, TextBlock):
                yield TextDelta(text=block.text)
        yield StreamDone(response=response)


class _Dispatcher:
    def __init__(self) -> None:
        self.dispatched: list[str] = []

    async def dispatch(self, name, tool_input):
        self.dispatched.append(name)
        return {"content": "{}", "is_error": False}


async def _run(provider, *, streaming: bool, max_iterations: int):
    client = AIClient(provider=provider, max_tokens=64)
    dispatcher = _Dispatcher()
    kwargs = {"messages": [_user("q")], "dispatcher": dispatcher}
    if not streaming:
        result = await client.answer_reservation_question_with_tools(
            **kwargs, max_iterations=max_iterations
        )
        return result, dispatcher
    events = [
        event
        async for event in client.answer_reservation_question_streaming(
            **kwargs, max_iterations=max_iterations
        )
    ]
    assert events[-1].type == "done"
    return events[-1].result, dispatcher


PATHS = {
    "buffered": (_Replies, False),
    "streamed": (_StreamedReplies, True),
    "stream-fallback": (_Replies, True),
}
# The loop's own stop reasons that end it with calls in the reply ("tool_use" with
# calls is a dispatch), and the forced closing reply after the cap of one round.
EXITS = {
    "end_turn": ("end_turn", 8),
    "max_tokens": ("max_tokens", 8),
    "stop_sequence": ("stop_sequence", 8),
    "other": ("other", 8),
    "iteration_cap": ("end_turn", 1),
}


@pytest.mark.parametrize("path", sorted(PATHS))
@pytest.mark.parametrize("exit_name", sorted(EXITS))
async def test_a_reply_that_ends_the_loop_is_kept_without_its_calls(path, exit_name):
    provider_class, streaming = PATHS[path]
    stop, cap = EXITS[exit_name]
    provider = provider_class(
        [
            _reply([CALL_A], "tool_use"),
            _reply([TextBlock(text="Partial."), CALL_B, TEXT, CALL_C], stop),
        ]
    )

    result, dispatcher = await _run(provider, streaming=streaming, max_iterations=cap)

    assert dispatcher.dispatched == ["get_device"]
    assert result.answer == "Partial.\nr1 is up."
    assert [s.assistant_blocks for s in result.segments] == [
        [CALL_A],
        [TextBlock(text="Partial."), TEXT],
    ]
    assert result.segments[0].tool_result_blocks == [
        ToolResultBlock(tool_use_id="toolu_a", content="{}")
    ]
    assert result.segments[-1].tool_result_blocks == []
