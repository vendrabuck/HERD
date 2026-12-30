"""POST /reservations/{id}/assistant: multi-turn chat about a reservation.

Branch 3 of ROADMAP #16: the route now persists conversations in the
ai_orchestrator schema so the model can hold context across turns. The
seed is rendered once at conversation creation and pinned as the position-0
user message; each request appends either a new conversation (when
AssistantRequest.conversation_id is None) or another turn on an existing
one (404 when the caller does not own it).

The AIClient takes a pre-built messages list now, runs the same tool-use
loop, and returns segmented per-iteration content blocks that the route
persists via conversation_repo. Eviction (turn cap + token budget) runs
after persistence; the seed is pinned so the model never loses grounding.
"""

import asyncio
import json
import logging
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass, field
from functools import partial
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from herd_common.auth import make_auth_dependencies
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.types import Receive, Scope, Send

from app.config import settings
from app.database import get_db
from app.models.conversation import AssistantConversation
from app.routes.bearer import bearer_token
from app.schemas.assistant import (
    AssistantRequest,
    AssistantResponse,
    PendingApply,
    ToolCallSummary,
)
from app.services import conversation_repo, usage_repo
from app.services.ai_client import (
    AI_NOT_CONFIGURED_DETAIL,
    AI_PROVIDER_UNREACHABLE_DETAIL,
    INCOMPLETE_AFTER_TOOLS_ANSWER,
    AIClient,
    AIError,
    AIProviderUnavailableError,
    AssistantTurnResult,
    TurnSegment,
    ai_is_configured,
    get_ai_client,
)
from app.services.llm_provider import (
    Message,
    TextBlock,
    Usage,
)
from app.services.reservation_context import (
    ContextDeadlineExceededError,
    ContextUpstreamUnavailableError,
    ReservationNotFoundError,
    ReservationSeed,
    gather_reservation_seed,
    render_seed_block,
)
from app.services.tools import ToolCallRecord, ToolDispatcher, unknown_writes_text
from app.services.uncancellable import uncancellable

logger = logging.getLogger(__name__)

# Issue #871: reason codes for AssistantResponse.incomplete, chosen in
# _read_failure.
# Pinned strings (not the exception's own text) so the client and tests match
# on an exact, stable value instead of a raw exception message.
INCOMPLETE_REASON_TIMEOUT = "timeout"
INCOMPLETE_REASON_PROVIDER_UNAVAILABLE = "provider_unavailable"
INCOMPLETE_REASON_AI_ERROR = "ai_error"

# Client-facing text for a turn that failed for any reason other than the
# deadline, an unreachable provider, or a stream with no result: the buffered
# 502 detail and the streamed `error` frame both carry it. Pinned and neutral,
# never the exception's own text (CWE-209); the exception is logged instead.
ASSISTANT_CALL_FAILED_DETAIL = "Assistant call failed"

# The streamed `error` frame of a loop that ended with neither a result nor an
# exception (AI-STREAM-4).
ASSISTANT_NO_ANSWER_DETAIL = "Assistant produced no answer"

# Pinned 503 detail for a first-turn seed read that reservations or inventory
# could not answer (issue #1035). Never the upstream error text, which names
# the internal service URL (issue #1036).
RESERVATION_CONTEXT_UNAVAILABLE_DETAIL = (
    "Could not read the reservation or its devices; retry the request."
)

# Pinned 429 details. `error` tells the two apart, and both from the daily quota's 429,
# which has none; the page shows `message`.
# A question sent while another of its conversation is answered (AI-CONV-14).
CONVERSATION_BUSY_DETAIL = {
    "error": "conversation_busy",
    "message": (
        "The assistant is still answering an earlier question in this conversation. "
        "Wait until it has finished, then ask again."
    ),
}

# How many turns of one person run at once in this process. A turn goes on without its
# reader (AI-STREAM-8) and holds a pooled connection until it ends, so without a bound a
# person who asks and closes the page again and again takes the whole pool.
TURNS_PER_PERSON = 3
_TURNS_OF: Counter[uuid.UUID] = Counter()

# A question over that bound (AI-STREAM-9).
TOO_MANY_TURNS_DETAIL = {
    "error": "too_many_turns",
    "message": (
        "The assistant is still answering your earlier questions. "
        "Wait until one of them has finished, then ask again."
    ),
}

# Issue #871 review follow-up: header for the landed-actions list appended to
# INCOMPLETE_AFTER_TOOLS_ANSWER when a side effect landed but its iteration
# never made it into `segments` (see _closing_incomplete_text below).
INCOMPLETE_LANDED_ACTIONS_HEADER = "Actions that landed before the failure:"

get_current_user, _require_admin = make_auth_dependencies(
    secret_key=settings.secret_key,
    algorithm=settings.algorithm,
)

router = APIRouter(prefix="/reservations", tags=["assistant"])


def get_reservation_seed_dep(
    reservation_id: uuid.UUID,
    token: str = Depends(bearer_token),
):
    """Injectable factory: returns an awaitable the route invokes only on
    first-turn requests (subsequent turns read the persisted seed from the
    DB). Tests override this dep to return a coroutine yielding a canned
    seed, with no real HTTP hit.
    """

    async def _gather() -> ReservationSeed:
        try:
            return await gather_reservation_seed(token, reservation_id)
        except ReservationNotFoundError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Reservation not found") from exc
        except ContextDeadlineExceededError as exc:
            raise HTTPException(
                status.HTTP_504_GATEWAY_TIMEOUT,
                "Reservation seed gather exceeded its deadline",
            ) from exc
        except ContextUpstreamUnavailableError as exc:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                RESERVATION_CONTEXT_UNAVAILABLE_DETAIL,
            ) from exc

    return _gather


async def _prepare_turn(
    *,
    reservation_id: uuid.UUID,
    body: AssistantRequest,
    user_id: uuid.UUID,
    db: AsyncSession,
    seed_gatherer,
):
    """Shared setup for both the buffered and streaming endpoints.

    Enforces quota, resolves or creates the conversation, appends the new user
    turn, and returns (conversation, messages) ready for the tool loop. Raises
    HTTPException on 404/quota/busy, so both endpoints behave the same up to
    the point where one buffers and the other streams.

    The new user turn is only FLUSHED here, never committed: the commit is
    deferred to _store_turn, which writes the assistant reply in the same
    transaction. Keeping the whole turn in one transaction makes it atomic, if
    the AI loop fails (provider raises, returns no text, or times out) the
    session closes without committing and the user message never persists. That
    is the fix for the wedge bug: a committed orphan trailing user message would
    make the next turn's reconstructed history put two user messages in a row,
    which the provider rejects with a 400, permanently jamming the conversation.
    """
    await usage_repo.enforce_quota(db, user_id)

    # Resolve or create the conversation. A non-None conversation_id that
    # does not match (user_id, reservation_id) returns 404 to avoid leaking
    # existence; a missing one creates fresh (gather seed first since the
    # seed is the position-0 user message).
    if body.conversation_id is None:
        seed = await seed_gatherer()
        seed_block = render_seed_block(seed)
        conversation = await conversation_repo.create(
            db,
            user_id=user_id,
            reservation_id=reservation_id,
            seed_block=seed_block,
            commit=False,
        )
        is_new_conversation = True
    else:
        try:
            conversation = await conversation_repo.get_or_404(
                db,
                user_id=user_id,
                reservation_id=reservation_id,
                conversation_id=body.conversation_id,
            )
        except conversation_repo.ConversationBusyError as exc:
            raise HTTPException(
                status.HTTP_429_TOO_MANY_REQUESTS, CONVERSATION_BUSY_DETAIL
            ) from exc
        if conversation is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Conversation not found")
        is_new_conversation = False

    # Append the new user turn before loading messages so the LLM sees the
    # latest question as the most recent user message.
    if is_new_conversation:
        # The seed message at position 0 carries the user's first question
        # too: combine seed + wrapped question into one opening user
        # message so the model has both grounding and a concrete prompt.
        await conversation_repo.set_seed_with_question(
            db, conversation=conversation, question=body.question
        )
    else:
        await conversation_repo.append_user_text(db, conversation=conversation, text=body.question)
    # Flush, do NOT commit: the user turn must persist atomically with the
    # assistant reply written in _store_turn. load_messages reads the flushed
    # (uncommitted) rows from this same session, so the AI loop still sees the
    # full history.
    await db.flush()

    messages = await conversation_repo.load_messages(db, conversation_id=conversation.id)
    return conversation, messages


def _pending_apply(calls: list[ToolCallRecord]) -> PendingApply | None:
    """The dry run the page opens its confirmation dialog for: the job of the turn's last
    schedule_config_apply call that scheduled one, by the order the calls started (issue
    #2470: calls of one reply run together, and are answered in any order).

    None when that call is one whose outcome is not known (issue #2265), and when its
    job's id could not be read (issue #2249): the dialog polls the job by its id, and an
    earlier job of the turn is not the one just asked for. A call that scheduled nothing
    is passed over.
    """
    for call in reversed(calls):
        if call.name != "schedule_config_apply":
            continue
        if call.outcome_unknown:
            return None
        if call.side_effect is not None:
            job = call.side_effect
            return PendingApply(**job) if job["job_id"] is not None else None
    return None


def _tool_call_summaries(call_log) -> list[ToolCallSummary]:
    return [
        ToolCallSummary(
            name=rec.name,
            arguments_summary=rec.arguments_summary,
            duration_ms=rec.duration_ms,
            error=rec.error,
        )
        for rec in call_log
    ]


def _closing_incomplete_text(*, segments: list[TurnSegment], dispatcher: ToolDispatcher) -> str:
    """The closing assistant text for an incomplete turn (issue #871).

    A write that landed is named only when its iteration is not stored. A reply's calls
    run together, and the turn's end can cancel one after another landed; that whole
    iteration then never reaches `segments`, so nothing else in the stored history tells
    of the write. The stored iterations hold a result for each of their calls, and the
    calls are recorded in the order they started, so the calls of a cut iteration are the
    records after those.

    Every write whose outcome is not known is named (AI-TURN-10), stored iteration or
    not: a stored one holds the warning only in a tool result, which the person does not
    read as the answer.
    """
    stored = sum(len(segment.tool_result_blocks) for segment in segments)
    cut = dispatcher.call_log[stored:]
    landed = [f"- {call.name}" for call in cut if call.side_effect is not None]
    parts = [INCOMPLETE_AFTER_TOOLS_ANSWER]
    if landed:
        parts.append("\n".join([INCOMPLETE_LANDED_ACTIONS_HEADER, *landed]))
    if dispatcher.unknown_writes:
        parts.append(unknown_writes_text(dispatcher.unknown_writes))
    return "\n\n".join(parts)


@dataclass
class _Turn:
    """One request's turn, as both routes run it: who asked what, and what its loop
    has done so far."""

    reservation_id: uuid.UUID
    user_id: uuid.UUID
    caller_name: str | None
    token: str
    question: str
    db: AsyncSession
    conversation: AssistantConversation
    messages: list[Message]
    # What the names of this turn's log lines start with: which route it came by.
    log_prefix: str
    # None until the dispatcher is open.
    dispatcher: ToolDispatcher | None = None
    # Issue #871: shared-mutable output params (see AIClient's docstring), mutated in
    # place by the loop, so they still hold whatever completed if a later failure
    # raises out of it, letting _finish_turn store a real, non-empty turn instead of
    # rolling back writes that already landed.
    segments: list[TurnSegment] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)

    def new_dispatcher(self) -> ToolDispatcher:
        return ToolDispatcher(
            token=self.token,
            reservation_id=self.reservation_id,
            char_cap=settings.assistant_tool_result_char_cap,
            caller_id=self.user_id,
            caller_name=self.caller_name,
        )

    def loop_arguments(self) -> dict[str, Any]:
        """What either AIClient loop method is called with."""
        return {
            "messages": self.messages,
            "dispatcher": self.dispatcher,
            "max_iterations": settings.assistant_max_tool_iterations,
            "per_call_timeout_s": settings.assistant_per_call_timeout_s,
            "segments": self.segments,
            "usage": self.usage,
        }


def _take_a_place(user_id: uuid.UUID) -> None:
    """Refuse a person's question over TURNS_PER_PERSON, before it takes a connection.
    The place is given back when the turn has ended, or could not begin."""
    if _TURNS_OF[user_id] >= TURNS_PER_PERSON:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, TOO_MANY_TURNS_DETAIL)
    _TURNS_OF[user_id] += 1


def _give_the_place_back(user_id: uuid.UUID) -> None:
    _TURNS_OF[user_id] -= 1
    if not _TURNS_OF[user_id]:
        del _TURNS_OF[user_id]


async def _begin_turn(
    *,
    reservation_id: uuid.UUID,
    body: AssistantRequest,
    user: dict[str, Any],
    token: str,
    db: AsyncSession,
    seed_gatherer,
    log_prefix: str,
) -> _Turn:
    """What both routes do before the loop: refuse when no provider is configured, then
    _prepare_turn."""
    if not ai_is_configured():
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            AI_NOT_CONFIGURED_DETAIL,
        )

    user_id = uuid.UUID(user["sub"])
    _take_a_place(user_id)
    try:
        conversation, messages = await _prepare_turn(
            reservation_id=reservation_id,
            body=body,
            user_id=user_id,
            db=db,
            seed_gatherer=seed_gatherer,
        )
    except BaseException:
        _give_the_place_back(user_id)
        raise
    return _Turn(
        reservation_id=reservation_id,
        user_id=user_id,
        caller_name=user.get("username"),
        token=token,
        question=body.question,
        db=db,
        conversation=conversation,
        messages=messages,
        log_prefix=log_prefix,
    )


class _NoResultError(AIError):
    """The streamed loop ended with neither a result nor an exception."""


@dataclass(frozen=True)
class _TurnFailure:
    """What a turn that is not stored tells the client: the buffered route's status and
    detail; the streamed route sends the detail alone, in its `error` frame."""

    status_code: int
    detail: str


_CALL_FAILED = _TurnFailure(status.HTTP_502_BAD_GATEWAY, ASSISTANT_CALL_FAILED_DETAIL)


def _read_failure(exc: BaseException) -> tuple[str, _TurnFailure]:
    """How a loop that raised `exc` is told: the `incomplete` reason of a turn that is
    kept, and the answer of one that is not. Never the exception's own text (CWE-209)."""
    if isinstance(exc, TimeoutError):
        detail = f"Assistant did not respond within {settings.assistant_overall_deadline_s:.0f}s"
        return INCOMPLETE_REASON_TIMEOUT, _TurnFailure(status.HTTP_504_GATEWAY_TIMEOUT, detail)
    if isinstance(exc, AIProviderUnavailableError):
        # Configured but unreachable endpoint: a 503 (issue #131).
        return INCOMPLETE_REASON_PROVIDER_UNAVAILABLE, _TurnFailure(
            status.HTTP_503_SERVICE_UNAVAILABLE, AI_PROVIDER_UNREACHABLE_DETAIL
        )
    if isinstance(exc, _NoResultError):
        return INCOMPLETE_REASON_AI_ERROR, _TurnFailure(
            status.HTTP_502_BAD_GATEWAY, ASSISTANT_NO_ANSWER_DETAIL
        )
    return INCOMPLETE_REASON_AI_ERROR, _CALL_FAILED


def _log_failure(turn: _Turn, exc: BaseException, *, stored: bool) -> None:
    """The line of a loop that raised, the one place its own text goes. An exception
    class with no branch of its own (issues #1037, #1280: a bug in a tool handler, a
    database error inside the loop) is a bug by definition, so it is logged also when the
    turn is stored; an AIError or an unreachable provider only when it is not."""
    if isinstance(exc, TimeoutError):
        return
    if not isinstance(exc, AIError):
        extra = {"reservation_id": str(turn.reservation_id), "error_class": type(exc).__name__}
        logger.error(f"{turn.log_prefix}_unexpected_error", exc_info=exc, extra=extra)
    elif stored:
        return
    elif isinstance(exc, AIProviderUnavailableError):
        logger.warning(f"{turn.log_prefix}_provider_unreachable: %s", exc)
    else:
        logger.error(f"{turn.log_prefix}_failed", exc_info=exc)


def _stored_as(
    turn: _Turn, outcome: AssistantTurnResult | BaseException, reason: str | None
) -> tuple[AssistantResponse, list[TurnSegment]] | None:
    """The answer and the iterations a turn is stored with, or None for one that leaves
    nothing: its loop raised and none of its calls wrote, or may have.

    A later failure must not roll back a turn whose write landed (issue #871), or may
    have (issue #2265): an error status would hide the only record of what ran. Its
    finished iterations are kept, closed by a message with real text, so the history the
    next turn replays never ends on a dangling tool call. `tool_iterations` then counts
    the finished iterations only.
    """
    dispatcher = turn.dispatcher
    if isinstance(outcome, AssistantTurnResult):
        answer, stop_reason = outcome.answer, outcome.stop_reason
        usage, iterations, segments = outcome.usage, outcome.iteration, outcome.segments
    elif dispatcher is not None and (dispatcher.side_effects or dispatcher.unknown_writes):
        answer = _closing_incomplete_text(segments=turn.segments, dispatcher=dispatcher)
        stop_reason, usage, iterations = "incomplete", turn.usage, len(turn.segments)
        segments = [*turn.segments, TurnSegment(assistant_blocks=[TextBlock(text=answer)])]
    else:
        return None
    response = AssistantResponse(
        answer=answer,
        model=settings.ai_model,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        stop_reason=stop_reason,
        tool_calls=_tool_call_summaries(dispatcher.call_log),
        tool_iterations=iterations,
        conversation_id=str(turn.conversation.id),
        pending_apply=_pending_apply(dispatcher.call_log),
        incomplete=reason,
    )
    return response, segments


async def _store_turn(turn: _Turn, segments: list[TurnSegment]) -> None:
    """Commit the question and `segments`, held to the history budget."""
    for segment in segments:
        await conversation_repo.append_assistant_turn(
            turn.db,
            conversation=turn.conversation,
            assistant_blocks=segment.assistant_blocks,
            tool_result_blocks=segment.tool_result_blocks or None,
        )
    await conversation_repo.evict_to_budget(turn.db, conversation=turn.conversation)
    await conversation_repo.touch(turn.db, conversation=turn.conversation)
    await turn.db.commit()


async def _discard_turn(turn: _Turn) -> None:
    """Leave nothing of the turn but the tokens it spent (issue #1034).

    The rollback comes first: booking the tokens commits, and a committed question with
    no answer would put two user messages in a row in the next turn's history, which the
    provider refuses with a 400, for good.
    """
    try:
        await turn.db.rollback()
    except Exception:
        logger.exception(f"{turn.log_prefix}_rollback_failed")
        return
    await usage_repo.record_failed_usage(turn.db, turn.user_id, turn.usage)


async def _finish_turn(
    turn: _Turn, outcome: AssistantTurnResult | BaseException
) -> AssistantResponse | _TurnFailure:
    """THE one end of every turn that started, on both routes and whatever ended its loop:
    `outcome` is the loop's result or what it raised (AI-TURN-11).

    Two parts that must not be mixed. Up to the commit, a failure means that the turn is
    lost: it is rolled back and told as a failed call. After it the turn is stored, and
    nothing may tell the person otherwise: its answer was built before, and booking its
    tokens is best effort (`record_usage`).
    """
    reason: str | None = None
    failure = _CALL_FAILED
    if isinstance(outcome, BaseException):
        reason, failure = _read_failure(outcome)
    stored = None
    try:
        stored = _stored_as(turn, outcome, reason)
        if stored is not None:
            await _store_turn(turn, stored[1])
    except Exception:
        # The writes stand all the same, and with no turn stored this line is their record.
        calls = turn.dispatcher.call_log
        logger.exception(
            f"{turn.log_prefix}_not_saved",
            extra={
                "reservation_id": str(turn.reservation_id),
                "landed_writes": [c.name for c in calls if c.side_effect is not None],
                "unknown_writes": [c.name for c in calls if c.outcome_unknown],
            },
        )
        stored, failure = None, _CALL_FAILED
    if isinstance(outcome, BaseException):
        _log_failure(turn, outcome, stored=stored is not None)
    if stored is None:
        await _discard_turn(turn)
        return failure

    response, _ = stored
    spent = outcome.usage if isinstance(outcome, AssistantTurnResult) else turn.usage
    _log_stored_turn(turn, response)
    await usage_repo.record_usage(
        turn.db, turn.user_id, spent, fallback_text=turn.question + response.answer
    )
    return response


def _log_stored_turn(turn: _Turn, response: AssistantResponse) -> None:
    """The line of a stored turn, the same facts whichever route it came by: what it
    spent, what it ran, and how it ended."""
    facts = {
        "reservation_id": str(turn.reservation_id),
        "conversation_id": response.conversation_id,
        "model": response.model,
        "input_tokens": response.input_tokens,
        "output_tokens": response.output_tokens,
        "stop_reason": response.stop_reason,
        "question_length": len(turn.question),
        "tool_iterations": response.tool_iterations,
        "tool_call_count": len(response.tool_calls),
        "turn_count": turn.conversation.turn_count,
    }
    if response.incomplete is None:
        logger.info("ai_reservation_assistant", extra=facts)
    else:
        logger.warning(
            "ai_assistant_incomplete_after_tools", extra={**facts, "reason": response.incomplete}
        )


# Every turn that runs, so the service's shutdown can wait for their ends.
_RUNNING: set[asyncio.Task] = set()

# What the shutdown waits for turns the server has cancelled: a few statements.
TURNS_DRAIN_SECONDS = 5.0


def _start_turn(
    turn: _Turn, loop: Callable[[], Awaitable[AssistantTurnResult]]
) -> asyncio.Task[AssistantResponse | _TurnFailure]:
    """Run the turn in a task of its own, so that it ends by itself, whoever still waits
    for its answer (issue #2471)."""
    task = asyncio.create_task(_run_turn(turn, loop))
    _RUNNING.add(task)
    task.add_done_callback(_RUNNING.discard)
    task.add_done_callback(lambda _: _give_the_place_back(turn.user_id))
    return task


async def _run_turn(
    turn: _Turn, loop: Callable[[], Awaitable[AssistantTurnResult]]
) -> AssistantResponse | _TurnFailure:
    """A whole turn after its question is written: `loop`, then the turn's one end.

    The deadline bounds the loop alone (issue #904): neither the close of the
    dispatcher's client nor the end is cut by it. A cancellation, which only the server's
    shutdown sends, ends the loop like any other failure, and never the end itself.
    """
    outcome: AssistantTurnResult | BaseException | None = None
    try:
        async with turn.new_dispatcher() as turn.dispatcher:
            async with asyncio.timeout(settings.assistant_overall_deadline_s):
                outcome = await loop()
    except (Exception, asyncio.CancelledError) as exc:
        # A loop that returned has finished, whatever is raised after it (issue #2513).
        outcome = outcome or exc
    end = asyncio.ensure_future(_finish_turn(turn, outcome))
    await uncancellable(end)
    return end.result()


async def _end_of(task: asyncio.Task[AssistantResponse | _TurnFailure]):
    """The turn's answer, once it has ended. The request never leaves its turn behind:
    its session is the turn's, and the server's shutdown waits for requests. A request
    the server cancels cancels its turn's loop, once, and waits for the turn's end."""
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        task.cancel()
        await uncancellable(task)
        raise


async def drain_turns(timeout: float = TURNS_DRAIN_SECONDS) -> None:
    """Wait at most `timeout` seconds for the turns that still run, which the server has
    cancelled by the time the service shuts down, so that the event loop's own close
    finds none of them in the middle of its last statements."""
    running = {task for task in _RUNNING if task.get_loop() is asyncio.get_running_loop()}
    if not running:
        return
    _, pending = await asyncio.wait(running, timeout=timeout)
    if pending:
        logger.warning(
            "ai_assistant_turns_not_ended", extra={"count": len(pending), "timeout_s": timeout}
        )


@router.post("/{reservation_id}/assistant", response_model=AssistantResponse)
async def reservation_assistant(
    reservation_id: uuid.UUID,
    body: AssistantRequest,
    user=Depends(get_current_user),
    token: str = Depends(bearer_token),
    ai: AIClient = Depends(get_ai_client),
    db: AsyncSession = Depends(get_db),
    seed_gatherer=Depends(get_reservation_seed_dep),
) -> AssistantResponse:
    turn = await _begin_turn(
        reservation_id=reservation_id,
        body=body,
        user=user,
        token=token,
        db=db,
        seed_gatherer=seed_gatherer,
        log_prefix="ai_assistant",
    )

    async def loop() -> AssistantTurnResult:
        return await ai.answer_reservation_question_with_tools(**turn.loop_arguments())

    ended = await _end_of(_start_turn(turn, loop))
    if isinstance(ended, _TurnFailure):
        raise HTTPException(ended.status_code, ended.detail)
    return ended


def _sse(event: str, data: dict) -> str:
    """Frame one Server-Sent Event. `data` is JSON; the client reads e.data."""
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


@router.post("/{reservation_id}/assistant/stream")
async def reservation_assistant_stream(
    reservation_id: uuid.UUID,
    body: AssistantRequest,
    user=Depends(get_current_user),
    token: str = Depends(bearer_token),
    ai: AIClient = Depends(get_ai_client),
    db: AsyncSession = Depends(get_db),
    seed_gatherer=Depends(get_reservation_seed_dep),
) -> StreamingResponse:
    """Streaming twin of POST .../assistant.

    Emits Server-Sent Events: `status` (analyzing / running tools, with an
    `interim` flag telling the client to discard provisional tokens before a
    tool turn), `token` (final-answer text as it streams), `done` (the full
    AssistantResponse payload), and `error` (a failure after streaming began,
    where an HTTP status can no longer be set). Setup (auth, quota, conversation
    resolution) happens BEFORE the stream so 404/503/quota still surface as real
    HTTP statuses; only post-setup failures become an `error` event.
    """
    turn = await _begin_turn(
        reservation_id=reservation_id,
        body=body,
        user=user,
        token=token,
        db=db,
        seed_gatherer=seed_gatherer,
        log_prefix="ai_assistant_stream",
    )
    # Never full, so a slow reader never holds the turn up; None ends it.
    frames: asyncio.Queue[str | None] = asyncio.Queue()
    task = _start_turn(turn, partial(_send_events, turn, ai, frames))
    task.add_done_callback(lambda _: frames.put_nowait(None))
    return _TurnStream(task, frames)


async def _send_events(
    turn: _Turn, ai: AIClient, frames: asyncio.Queue[str | None]
) -> AssistantTurnResult:
    """The streamed loop: a frame for each of its events but the last, which is its
    result."""
    async with aclosing(
        ai.answer_reservation_question_streaming(**turn.loop_arguments())
    ) as events:
        async for ev in events:
            if ev.type == "done":
                return ev.result
            if ev.type == "status":
                data = {"message": ev.message, "tools": ev.tools, "interim": ev.interim}
            else:
                data = {"text": ev.text}
            frames.put_nowait(_sse(ev.type, data))
    raise _NoResultError(ASSISTANT_NO_ANSWER_DETAIL)


class _TurnStream(StreamingResponse):
    """A turn as Server-Sent Events, for as long as its reader stays.

    A reader who leaves ends the frames, not the turn (issue #2471): the turn runs to its
    end and is recorded as any other. The request ends with its turn (`_end_of`).
    """

    def __init__(
        self,
        task: asyncio.Task[AssistantResponse | _TurnFailure],
        frames: asyncio.Queue[str | None],
    ) -> None:
        super().__init__(
            _turn_frames(task, frames),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
        self.task = task

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        except asyncio.CancelledError:
            self.task.cancel()
            raise
        finally:
            await _end_of(self.task)


async def _turn_frames(
    task: asyncio.Task[AssistantResponse | _TurnFailure], frames: asyncio.Queue[str | None]
) -> AsyncIterator[str]:
    """The turn as frames: the loop's events as they come, then the turn's end, which is
    stored by then, in one `done` or `error`."""
    while (frame := await frames.get()) is not None:
        yield frame
    ended = task.result()
    if isinstance(ended, _TurnFailure):
        yield _sse("error", {"message": ended.detail})
    else:
        yield _sse("done", ended.model_dump(mode="json"))
