"""An assistant turn ends once, whoever is still there when it does (AI-TURN-11,
AI-TURN-12, AI-STREAM-8, issue #2471), and gives its person's place back (AI-STREAM-9).

One turn is a read, a write, and an answer. A second actor steps in at every boundary of
it: the reader leaves, or the server stops and cancels the request. The app is driven over
raw ASGI with its middleware, as the server drives it: a reader who left is one
`http.disconnect`, and what is sent after it goes nowhere. No model is called.
"""

import asyncio
import json
import logging
import time
import uuid

import httpx
import pytest
from app.config import settings
from app.main import app, lifespan
from app.models.ai_usage import AIUsage
from app.models.conversation import AssistantConversation, AssistantMessage
from app.routes import reservation_assistant as route
from app.services import conversation_repo, conversation_turn
from app.services.ai_client import INCOMPLETE_AFTER_TOOLS_ANSWER
from app.services.tools import ToolDispatcher
from app.services.uncancellable import uncancellable
from fastapi import HTTPException
from herd_common.logging import RESERVED_LOG_RECORD_ATTRS
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.test_assistant_deep_tool_input_route import (
    RESERVATION_ID,
    _post,
    _Session,
    _sse,
    _token,
    _use,
)
from tests.test_assistant_unknown_write_route import (  # noqa: F401  (fixtures)
    ANSWER,
    SCHEDULE,
    _Inventory,
    _rows,
    _Script,
    _tables,
    _unknown_text,
    clock,
)
from tests.test_tools_peer_answers import WRITES, _read_of

BUFFERED, STREAMED = "assistant", "assistant/stream"
BOTH_ROUTES = pytest.mark.parametrize("path", [BUFFERED, STREAMED])

# Pinned literally, not read from the product: a caller tells the two by `error`.
BUSY = {
    "error": "conversation_busy",
    "message": "The assistant is still answering an earlier question in this conversation. "
    "Wait until it has finished, then ask again.",
}
TOO_MANY = {
    "error": "too_many_turns",
    "message": "The assistant is still answering your earlier questions. "
    "Wait until one of them has finished, then ask again.",
}

# A person with turns of their own, whose places no other person's turn touches.
ANOTHER = uuid.uuid4()

# Every boundary of the turn, in order. The first four are the loop's before its write is
# done, `wrote` is the loop's after it, and the last three are the turn's end.
BEFORE_THE_WRITE = ("asked", "reading", "read")
IN_THE_END = ("saving", "committing", "booking")
BOUNDARIES = (*BEFORE_THE_WRITE, "writing", "wrote", *IN_THE_END)

# What ends a wait for a request that never ends: this process's own processor time, to which
# a wait for a core adds nothing. A turn takes at most 0.2 s of it; a hang reaches the limit
# after half a minute when it spins, and after a minute or more when it rests, since only
# this wait then uses any.
HUNG_CPU_SECONDS = 5.0


async def _ends(task: asyncio.Future) -> bool:
    """Wait for the end of `task`, whatever time the host takes over it; false if it hangs.

    Once the server has cancelled a request, the app's middleware cancels it again in every
    pass of the event loop until it has ended, so the loop never rests. These tests store the
    turn in SQLite, whose statements run in a thread, and beside such a loop that thread can
    wait for the interpreter for seconds. Each pass here hands it over.
    """
    limit = time.process_time() + HUNG_CPU_SECONDS
    while not task.done() and time.process_time() < limit:
        time.sleep(0.0001)
        await asyncio.sleep(0)
    return task.done()


async def _assert_ends(task: asyncio.Future) -> None:
    assert await _ends(task), "the request outlived its turn"


async def _asked(path: str, user: uuid.UUID, body: dict) -> httpx.Response:
    """`_post`, whose own wait has no end if the request has none."""
    request = asyncio.create_task(_post(path, user, body))
    await _assert_ends(request)
    return request.result()


async def _cancel_what_is_left() -> list[str]:
    """Cancel every task but the caller's, wait until they have ended, and name them."""
    left = asyncio.all_tasks() - {asyncio.current_task()}
    for task in left:
        task.cancel()
    if left:
        await _ends(asyncio.gather(*left, return_exceptions=True))
    return sorted(task.get_coro().__qualname__ for task in left)


@pytest.fixture(autouse=True)
async def _no_task_is_left(_tables):  # noqa: F811
    """The tests share one SQLite connection: on it, what one test left running would meet
    the drop of its tables and then the next test."""
    yield
    assert await _cancel_what_is_left() == []


class _Turn:
    """One turn of `path` over raw ASGI. `act(turn)` runs at `boundary`, and the turn goes
    on once the loop has had time to carry what it did to every task."""

    def __init__(
        self, path: str, boundary: str | None = None, act=None, conversation: str | None = None
    ) -> None:
        self.path = path
        self.conversation = conversation
        self.boundary = boundary
        self.act = act
        self.passed: list[str] = []
        self.left = asyncio.Event()
        # Set while the reader takes what is sent.
        self.takes = asyncio.Event()
        self.takes.set()
        self.sent: list[dict] = []
        self.request: asyncio.Task | None = None
        # How many places its person held at each boundary (AI-STREAM-9).
        self.places: list[int] = []

    async def at(self, boundary: str) -> None:
        self.passed.append(boundary)
        self.places.append(sum(route._TURNS_OF.values()))
        if boundary == self.boundary and self.passed.count(boundary) == 1:
            self.act(self)
            for _ in range(100):
                await asyncio.sleep(0)

    async def run(self, user: uuid.UUID) -> None:
        question = {"question": "rename it", "conversation_id": self.conversation}
        body = json.dumps(question).encode()
        path = f"/reservations/{RESERVATION_ID}/{self.path}"
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "scheme": "http",
            "server": ("test", 80),
            "client": ("c", 1),
            "headers": [
                (b"host", b"test"),
                (b"authorization", f"Bearer {_token(user)}".encode()),
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
            ],
        }
        messages = [{"type": "http.request", "body": body, "more_body": False}]

        async def receive() -> dict:
            if messages:
                return messages.pop()
            await self.left.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict) -> None:
            await self.takes.wait()
            if not self.left.is_set():
                self.sent.append(message)

        self.request = asyncio.create_task(app(scope, receive, send))
        await _assert_ends(self.request)

    @property
    def text(self) -> str:
        return b"".join(m.get("body", b"") for m in self.sent).decode()


def _leaves(turn: _Turn) -> None:
    # The shutdown knows of the turn for as long as it runs.
    assert len(route._RUNNING) == 1
    turn.left.set()


def _server_stops(turn: _Turn) -> None:
    turn.request.cancel()


def _server_insists(turn: _Turn) -> None:
    """A second cancellation while the first is still being carried out."""
    turn.request.cancel()
    asyncio.get_running_loop().call_soon(turn.request.cancel)


@pytest.fixture
def run(monkeypatch, clock, caplog):  # noqa: F811
    """Run one turn and answer what it left: its stored messages, its tokens, and its own
    log lines, with no id in them that a second run would not have."""
    caplog.set_level(logging.INFO, logger=route.logger.name)
    monkeypatch.setattr(settings, "ai_daily_token_quota", 1_000_000)
    current: list[_Turn] = []
    real_init = ToolDispatcher.__init__

    def pass_by(owner, name: str, boundary: str) -> None:
        real = getattr(owner, name)

        async def wrapped(*args, **kwargs):
            await current[-1].at(boundary)
            return await real(*args, **kwargs)

        monkeypatch.setattr(owner, name, wrapped)

    pass_by(conversation_repo, "touch", "saving")
    pass_by(route.usage_repo, "record_usage", "booking")
    real_commit = AsyncSession.commit

    async def commit(self):
        if "saving" in current[-1].passed and "booking" not in current[-1].passed:
            await current[-1].at("committing")
        await real_commit(self)

    monkeypatch.setattr(AsyncSession, "commit", commit)

    async def one(turn: _Turn, *, end=None, answer=None, user=None) -> dict:
        current.append(turn)
        caplog.clear()
        user = user or uuid.uuid4()
        peers = _Inventory(clock, schedule=[answer])

        async def handler(request: httpx.Request) -> httpx.Response:
            read = _read_of(request)
            if read in ("ports", *WRITES):
                await turn.at("writing" if read in WRITES else "reading")
            return peers(request)

        def init(self, **kwargs):
            client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            real_init(self, **{**kwargs, "http_client": client})
            self._owned_client = True

        monkeypatch.setattr(ToolDispatcher, "__init__", init)
        script = _Script(["get_device_ports"], [SCHEDULE], end=end)
        real_call = script.call

        async def call(**kwargs):
            await turn.at(("asked", "read", "wrote")[len(script.calls)])
            return await real_call(**kwargs)

        script.call = call
        _use(script)
        await turn.run(user)
        # Held from the first step to the last, and given back however the turn ended.
        assert set(turn.places) == {1} and not route._TURNS_OF
        async with _Session() as db:
            of_user = select(AssistantConversation.id).where(AssistantConversation.user_id == user)
            messages = await db.scalars(
                select(AssistantMessage)
                .where(AssistantMessage.conversation_id.in_(of_user))
                .order_by(AssistantMessage.position)
            )
            usage = await db.scalar(select(AIUsage).where(AIUsage.user_id == user))
            return {
                "messages": [(m.role.value, m.content_blocks) for m in messages],
                "tokens": usage and (usage.input_tokens, usage.output_tokens),
                "lines": [
                    (
                        r.getMessage(),
                        {
                            k: v
                            for k, v in vars(r).items()
                            if k not in RESERVED_LOG_RECORD_ATTRS and k != "conversation_id"
                        },
                    )
                    for r in caplog.records
                    if r.name == route.logger.name
                ],
                "writes": peers.writes,
            }

    return one


@BOTH_ROUTES
@pytest.mark.parametrize("boundary", BOUNDARIES)
@pytest.mark.parametrize(
    "end,answer",
    [(None, None), (RuntimeError("later"), None), (RuntimeError("later"), httpx.ReadTimeout)],
    ids=["finishes", "fails-after-a-write", "fails-after-a-lost-answer"],
)
async def test_a_turn_whose_reader_left_is_recorded_as_any_other(run, path, boundary, end, answer):
    stayed = _Turn(path)
    expected = await run(stayed, end=end, answer=answer)
    assert tuple(stayed.passed) == BOUNDARIES
    assert len(expected["messages"]) == 6 and expected["tokens"] == (10 + 5 * (not end),) * 2
    assert expected["writes"] == ["schedule"] and len(expected["lines"]) == 1

    left = _Turn(path, boundary, _leaves)
    assert await run(left, end=end, answer=answer) == expected
    assert tuple(left.passed) == BOUNDARIES
    assert "event: done" not in left.text
    assert route._RUNNING == set()


async def test_a_reader_who_left_before_the_answer_began_leaves_a_whole_turn(run):
    """The disconnect is already there when the response first listens for one."""
    expected = await run(_Turn(STREAMED))
    gone = _Turn(STREAMED)
    gone.left.set()
    assert await run(gone) == expected
    assert gone.sent == []


@BOTH_ROUTES
@pytest.mark.parametrize("stop", [_server_stops, _server_insists])
@pytest.mark.parametrize("boundary", BOUNDARIES)
async def test_a_turn_the_server_stops_is_ended_like_any_other(run, path, boundary, stop):
    """Before its write nothing is stored; from the write on, what is stored says what is
    known of it; and an end that has begun is carried through."""
    turn = _Turn(path, boundary, stop)
    left = await run(turn)
    assert turn.request.cancelled()
    assert route._RUNNING == set()

    texts = [blocks[0].get("text") for _, blocks in left["messages"]]
    names = [name for name, _ in left["lines"]]
    prefix = "ai_assistant" if path == BUFFERED else "ai_assistant_stream"
    if boundary in BEFORE_THE_WRITE:
        assert left["messages"] == [] and left["writes"] == []
        assert names == [f"{prefix}_unexpected_error"]
        spent = {"asked": None, "reading": (5, 5), "read": (5, 5)}[boundary]
        assert left["tokens"] == spent
        assert await _rows(AssistantConversation) == 0
        return
    if boundary in IN_THE_END:
        assert texts[-1] == ANSWER and len(texts) == 6
        assert names == ["ai_reservation_assistant"]
        assert left["tokens"] == (15, 15)
        return
    # The write's own iteration is stored once it has its answer.
    closing = {"writing": _unknown_text(SCHEDULE), "wrote": INCOMPLETE_AFTER_TOOLS_ANSWER}
    assert texts[-1] == closing[boundary]
    assert len(texts) == {"writing": 4, "wrote": 6}[boundary]
    assert names == [f"{prefix}_unexpected_error", "ai_assistant_incomplete_after_tools"]
    assert left["lines"][0][1]["error_class"] == "CancelledError"
    assert left["tokens"] == (10, 10)


@BOTH_ROUTES
@pytest.mark.parametrize("boundary,messages", [("asked", 6), ("wrote", 12), ("saving", 12)])
async def test_a_later_turn_the_server_stops_lets_its_conversation_go(
    run, path, boundary, messages
):
    """A first turn holds nothing; a later one holds its conversation (AI-CONV-14), which is
    let go by the discard of a turn that leaves nothing and by the store of any other."""
    user = uuid.uuid4()
    await run(_Turn(path), user=user)
    async with _Session() as db:
        conversation = await db.scalar(select(AssistantConversation.id))
    turn = _Turn(path, boundary, _server_stops, str(conversation))
    left = await run(turn, user=user)
    assert turn.request.cancelled() and len(left["messages"]) == messages
    async with _Session() as db:
        row = await db.get(AssistantConversation, conversation)
        assert (row.turn_id, row.turn_held_until) == (None, None)


@BOTH_ROUTES
async def test_one_cancellation_of_the_request_reaches_its_turn_and_is_not_lost(path):
    """The app's middleware repeats a cancellation until the request has ended; a route
    does not count on it. The turn takes the cancellation as the end of its loop and
    returns; the request is cancelled all the same, and after it."""
    begun, order = asyncio.Event(), []

    async def turn() -> None:
        begun.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            await asyncio.sleep(0.01)
            order.append("turn")

    async def receive() -> dict:
        return await asyncio.Event().wait()

    async def send(_message: dict) -> None:
        return None

    task = asyncio.create_task(turn())
    waits = (
        route._end_of(task)
        if path == BUFFERED
        else route._TurnStream(task, asyncio.Queue())(
            {"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send
        )
    )
    request = asyncio.create_task(waits)
    request.add_done_callback(lambda _: order.append("request"))
    await begun.wait()
    request.cancel()
    await _assert_ends(request)
    await asyncio.sleep(0)
    assert request.cancelled()
    assert order == ["turn", "request"]


async def test_a_request_that_never_ends_fails_its_test_and_is_not_left(monkeypatch):
    """The wait above has no bound in seconds, so this is what a hang comes to."""
    monkeypatch.setattr(f"{__name__}.HUNG_CPU_SECONDS", 0.02)
    inner = asyncio.create_task(asyncio.Event().wait())
    request = asyncio.create_task(uncancellable(inner))
    with pytest.raises(AssertionError, match="^the request outlived its turn"):
        await _assert_ends(request)
    assert await _cancel_what_is_left() == ["Event.wait", "uncancellable"]
    assert inner.cancelled() and request.cancelled()


def _raises(exc: BaseException):
    async def raising(*_args, **_kwargs):
        raise exc

    return raising


@BOTH_ROUTES
@pytest.mark.usefixtures("clock")
async def test_a_turn_whose_end_itself_fails_gives_its_place_back(path, monkeypatch):
    """No failure is known to leave `_finish_turn`; a place it kept would be lost to its
    person until the service restarts."""
    _use(_Script())
    monkeypatch.setattr(route, "_finish_turn", _raises(RuntimeError("a bug")))
    monkeypatch.setitem(route._TURNS_OF, ANOTHER, 2)
    with pytest.raises(RuntimeError, match="a bug"):
        await _asked(path, uuid.uuid4(), {"question": "q"})
    assert route._TURNS_OF == {ANOTHER: 2}


@BOTH_ROUTES
@pytest.mark.parametrize(
    "owner,name,exc,status,detail",
    [
        (route.usage_repo, "enforce_quota", HTTPException(429, {"limit": 1}), 429, {"limit": 1}),
        (conversation_repo, "get_or_404", conversation_repo.ConversationBusyError(), 429, BUSY),
        (conversation_turn, "open_later", RuntimeError("a bug"), None, None),
        (conversation_repo, "load_messages", asyncio.CancelledError(), None, None),
    ],
    ids=["over-quota", "busy", "a-bug", "cancelled"],
)
@pytest.mark.usefixtures("clock")
async def test_a_turn_that_cannot_begin_gives_its_place_back(
    path,
    owner,
    name,
    exc,
    status,
    detail,
    monkeypatch,
):
    """One place, not the others its person holds."""
    user = uuid.uuid4()
    _use(_Script())
    first = await _asked(BUFFERED, user, {"question": "q"})
    body = {"question": "q", "conversation_id": first.json()["conversation_id"]}
    monkeypatch.setattr(owner, name, _raises(exc))
    monkeypatch.setitem(route._TURNS_OF, ANOTHER, 2)
    monkeypatch.setitem(route._TURNS_OF, user, 2)
    if status is None:
        # The app's middleware turns the cancellation into a RuntimeError of its own.
        with pytest.raises(RuntimeError):
            await _asked(path, user, body)
    else:
        refused = await _asked(path, user, body)
        assert (refused.status_code, refused.json()) == (status, {"detail": detail})
    assert route._TURNS_OF == {ANOTHER: 2, user: 2}


@BOTH_ROUTES
@pytest.mark.usefixtures("clock")
async def test_a_question_over_the_bound_is_refused_before_anything_is_read(
    path,
    monkeypatch,
):
    """The bound counts the turns of one person, on both routes together, and the refusal
    comes before the quota's read, the first use of the database."""
    user = uuid.uuid4()
    monkeypatch.setitem(route._TURNS_OF, user, 3)
    read = _raises(AssertionError("the database was read"))
    monkeypatch.setattr(route.usage_repo, "enforce_quota", read)
    refused = await _asked(path, user, {"question": "q"})
    assert (refused.status_code, refused.json()) == (429, {"detail": TOO_MANY})
    assert route._TURNS_OF == {user: 3}


async def test_a_loop_that_returned_is_finished_though_the_server_stops_before_its_end(
    run, monkeypatch
):
    """Between the loop and the turn's end stands the close of the tools' client."""
    real_aclose = ToolDispatcher.aclose
    turn = _Turn(BUFFERED, "closing", _server_stops)

    async def aclose(self):
        await turn.at("closing")
        await real_aclose(self)

    monkeypatch.setattr(ToolDispatcher, "aclose", aclose)
    left = await run(turn)
    assert turn.request.cancelled()
    assert [blocks[0].get("text") for _, blocks in left["messages"]][-1] == ANSWER
    assert len(left["messages"]) == 6
    assert [name for name, _ in left["lines"]] == ["ai_reservation_assistant"]


async def test_a_slow_reader_does_not_hold_the_turn_up(run):
    """AI-STREAM-5: a reader who takes nothing until the turn is stored gets all of it."""
    turn = _Turn(STREAMED, "booking", lambda turn: turn.takes.set())
    turn.takes.clear()
    left = await run(turn)
    assert left["tokens"] == (15, 15)
    assert [event for event, _ in _sse(turn.text)] == [*("status",) * 5, "done"]


async def test_the_shutdown_waits_for_the_turns_the_server_cancelled(monkeypatch, caplog):
    """For as long as they take, and no longer than its bound."""

    async def ends_after(passes: int) -> None:
        for _ in range(passes):
            await asyncio.sleep(0)

    # Ends that take a hundred passes of the loop and more, under a bound no pause of the
    # host reaches: a wait that looks once, or stops at the first end, leaves one of them.
    ending = {asyncio.create_task(ends_after(n)) for n in (100, 200)}
    monkeypatch.setattr(route, "_RUNNING", ending)
    await route.drain_turns(timeout=60)
    assert all(task.done() for task in ending)
    assert "ai_assistant_turns_not_ended" not in caplog.text

    ended = []

    async def slow_end(seconds: float):
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            await asyncio.sleep(seconds)
            ended.append(seconds)
            raise

    # The quick one's end takes one pass of the loop, which no pause of the host lengthens.
    quick, slow = (asyncio.create_task(slow_end(s)) for s in (0, 60))
    await asyncio.sleep(0)
    monkeypatch.setattr(route, "_RUNNING", {quick, slow})
    quick.cancel()
    slow.cancel()
    await route.drain_turns(timeout=0.3)
    assert ended == [0] and not slow.done()
    (line,) = [r for r in caplog.records if r.getMessage() == "ai_assistant_turns_not_ended"]
    assert (line.count, line.timeout_s) == (1, 0.3)
    slow.cancel()
    await asyncio.wait({slow})

    monkeypatch.setattr(route, "_RUNNING", set())
    await route.drain_turns(timeout=0)


async def test_the_lifespan_waits_for_the_turns_before_it_returns(monkeypatch):
    waited = []

    async def drain():
        waited.append(True)

    monkeypatch.setattr("app.main.drain_turns", drain)
    async with lifespan(app):
        assert waited == []
    assert waited == [True]


async def test_the_stream_carries_the_same_answer_the_turn_is_stored_with(run):
    turn = _Turn(STREAMED)
    left = await run(turn)
    frames = _sse(turn.text)
    assert [event for event, _ in frames] == [*("status",) * 5, "done"]
    assert frames[-1][1]["answer"] == left["messages"][-1][1][0]["text"] == ANSWER
