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
from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from herd_common.auth import make_auth_dependencies
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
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
    TurnSegment,
    ai_is_configured,
    get_ai_client,
)
from app.services.llm_provider import TextBlock, ToolResultBlock, ToolUseBlock, Usage
from app.services.reservation_context import (
    ContextDeadlineExceededError,
    ContextUpstreamUnavailableError,
    ReservationNotFoundError,
    ReservationSeed,
    gather_reservation_seed,
    render_seed_block,
)
from app.services.tools import WRITE_SUBJECTS, ToolDispatcher

logger = logging.getLogger(__name__)

# Sentinel for `anext(agen, _STREAM_END)` in the streaming loop (issue #946).
_STREAM_END = object()

# Issue #871: reason codes for AssistantResponse.incomplete, one per except
# branch below that now checks what the dispatcher's write tools did before rolling back.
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

# Pinned 503 detail for a first-turn seed read that reservations or inventory
# could not answer (issue #1035). Never the upstream error text, which names
# the internal service URL (issue #1036).
RESERVATION_CONTEXT_UNAVAILABLE_DETAIL = (
    "Could not read the reservation or its devices; retry the request."
)

# Issue #871 review follow-up: header for the landed-actions list appended to
# INCOMPLETE_AFTER_TOOLS_ANSWER when a side effect landed but its iteration
# never made it into `segments` (see _closing_incomplete_text below).
INCOMPLETE_LANDED_ACTIONS_HEADER = "Actions that landed before the failure:"

# Issue #2265 (AI-TURN-10): the second list of the closing text, one line for each entry of
# dispatcher.unknown_writes. Fixed text around the tool's name and the section of the
# device's page that lists what it writes (WRITE_SUBJECTS).
INCOMPLETE_UNKNOWN_ACTIONS_HEADER = "Actions whose outcome is not known:"
INCOMPLETE_UNKNOWN_ACTION_LINE = (
    "- {tool}: look under {where} on the device's page before asking for it again"
)

# Fallback tool name per dispatcher.side_effects `kind`, used only when an
# entry has no `tool` key of its own (every entry ToolDispatcher records
# today does; this only guards a hand-built entry, e.g. in a test double).
_SIDE_EFFECT_KIND_TOOL_NAMES = {
    "scheduled_apply": "schedule_config_apply",
    "config_version_created": "propose_config_change",
}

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
    HTTPException on 404/quota exactly as before so both endpoints behave the
    same up to the point where one buffers and the other streams.

    The new user turn is only FLUSHED here, never committed: the commit is
    deferred to _persist_turn, which writes the assistant reply in the same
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
        conversation = await conversation_repo.get_or_404(
            db,
            user_id=user_id,
            reservation_id=reservation_id,
            conversation_id=body.conversation_id,
        )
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
    # assistant reply written in _persist_turn. load_messages reads the flushed
    # (uncommitted) rows from this same session, so the AI loop still sees the
    # full history.
    await db.flush()

    messages = await conversation_repo.load_messages(db, conversation_id=conversation.id)
    return conversation, messages


def _pending_apply_from_side_effects(dispatcher: ToolDispatcher) -> PendingApply | None:
    """Build PendingApply from the most recent scheduled_apply side effect, if
    any. Shared by the normal persistence path (_persist_turn) and the
    incomplete-turn path (_finalize_incomplete_turn, issue #871) so both read
    dispatcher.side_effects the same way.

    None too when the most recent job's id is not known, because inventory stored the
    job and its answer could not be read (issue #2249): the dialog polls the job by its
    id, and an earlier job of the turn is not the one just scheduled. For the same reason
    None when a later schedule call's outcome is not known (issue #2265).
    """
    if _last_schedule_is_unknown(dispatcher):
        return None
    for entry in reversed(dispatcher.side_effects):
        if entry.get("kind") == "scheduled_apply":
            if entry["job_id"] is None:
                return None
            return PendingApply(
                job_id=entry["job_id"],
                version_id=entry["version_id"],
                device_id=entry["device_id"],
                dry_run=entry["dry_run"],
                scheduled_for=entry["scheduled_for"],
            )
    return None


def _last_schedule_is_unknown(dispatcher: ToolDispatcher) -> bool:
    """Whether the turn's last schedule_config_apply call that scheduled a job, or may
    have, is one whose outcome is not known, by the order the calls started. A call that
    failed scheduled nothing and is passed over."""
    for record in reversed(dispatcher.call_log):
        if record.name == "schedule_config_apply":
            if record.outcome_unknown:
                return True
            if record.error is None:
                return False
    return False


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
    """The closing assistant text for an incomplete turn (issue #871 review
    follow-up: the mid-dispatch cancellation gap).

    Ordinarily this is just INCOMPLETE_AFTER_TOOLS_ANSWER: the normal case is
    that every side effect's iteration fully completed and was appended to
    `segments` before the LATER failure struck. But `asyncio.gather` over a
    multi-tool dispatch (see ToolDispatcher.dispatch's docstring) can be
    cancelled after one sibling call already landed its side effect and
    before a concurrent sibling finishes: that whole iteration then never
    reaches segments.append, so the persisted history holds no tool_use for a
    write that genuinely happened. Detect that gap by matching each
    dispatcher.side_effects entry against a tool_use block of the same name
    recorded in `segments` (a plain per-name count match, since side_effects
    carries no iteration index to compare against; a tool_use block whose
    tool_result is an error landed nothing and is not counted, issue #906);
    any side effect left unmatched is named explicitly in an appended,
    deterministic list, so the closing message is never a dangling reference
    to nothing.

    A second list names every write whose outcome is not known
    (dispatcher.unknown_writes, issue #2265), stored iteration or not: a stored
    one holds the warning only in a tool result, which the person does not read
    as the answer.
    """
    # Only a tool_use whose paired tool_result succeeded can have recorded a
    # side effect; an errored call (refused, 403/409/422) landed nothing, so
    # counting it would make a later landed call of the same tool look
    # recorded (issue #906).
    errored_ids = {
        block.tool_use_id
        for segment in segments
        for block in segment.tool_result_blocks
        if isinstance(block, ToolResultBlock) and block.is_error
    }
    recorded_names: Counter[str] = Counter(
        block.name
        for segment in segments
        for block in segment.assistant_blocks
        if isinstance(block, ToolUseBlock) and block.id not in errored_ids
    )
    unrecorded: list[str] = []
    for entry in dispatcher.side_effects:
        name = entry.get("tool") or _SIDE_EFFECT_KIND_TOOL_NAMES.get(
            entry.get("kind"), entry.get("kind") or "a tool"
        )
        if recorded_names[name] > 0:
            recorded_names[name] -= 1
        else:
            unrecorded.append(name)

    parts = [INCOMPLETE_AFTER_TOOLS_ANSWER]
    if unrecorded:
        landed_lines = [f"- {name}" for name in unrecorded]
        parts.append("\n".join([INCOMPLETE_LANDED_ACTIONS_HEADER, *landed_lines]))
    if dispatcher.unknown_writes:
        unknown_lines = [
            INCOMPLETE_UNKNOWN_ACTION_LINE.format(tool=name, where=WRITE_SUBJECTS[name][1])
            for name in dispatcher.unknown_writes
        ]
        parts.append("\n".join([INCOMPLETE_UNKNOWN_ACTIONS_HEADER, *unknown_lines]))
    return "\n\n".join(parts)


async def _persist_turn(
    *,
    db: AsyncSession,
    conversation,
    turn,
    user_id: uuid.UUID,
    question: str,
    dispatcher: ToolDispatcher,
) -> PendingApply | None:
    """Persist a completed turn's segments, evict to budget, record usage, and
    surface any pending scheduled-apply. Shared by both endpoints so the
    persistence shape is identical whether the answer was buffered or streamed.
    """
    for segment in turn.segments:
        await conversation_repo.append_assistant_turn(
            db,
            conversation=conversation,
            assistant_blocks=segment.assistant_blocks,
            tool_result_blocks=segment.tool_result_blocks or None,
        )
    await conversation_repo.evict_to_budget(db, conversation=conversation)
    await conversation_repo.touch(db, conversation=conversation)
    await db.commit()

    await usage_repo.record_usage(db, user_id, turn.usage, fallback_text=question + turn.answer)

    return _pending_apply_from_side_effects(dispatcher)


async def _finalize_incomplete_turn(
    *,
    db: AsyncSession,
    conversation,
    dispatcher: ToolDispatcher | None,
    segments: list[TurnSegment],
    usage: Usage,
    user_id: uuid.UUID,
    question: str,
    reason: str,
) -> AssistantResponse | None:
    """Issue #871: a later failure (per-call timeout, an unreachable provider,
    or any other AIError including the tool-iteration budget being exhausted)
    that surfaces AFTER at least one write tool already produced a real side
    effect must not roll back the turn: the write already landed, and
    returning an error status here would tell the user the call failed while
    hiding the only record of what ran (see issue #848 for the sibling case
    inside the loop itself, and docs/AI_ASSISTANT.md's Errors section for the
    user-facing contract). A write whose outcome is not known keeps the turn too
    (issue #2265): it may have landed, and only the closing text says so.

    Persists whatever complete segments the loop produced before the failure,
    then closes the turn with one more assistant message carrying a real
    TextBlock (see _closing_incomplete_text) so the persisted history always
    ends in usable text and the next turn never replays an empty or dangling
    assistant message. Returns a 200-shaped AssistantResponse with the real
    tool_calls and pending_apply, `stop_reason="incomplete"`, and
    `incomplete` set to the caller's reason code.

    Returns None when there is no dispatcher, or it recorded no side effect and
    holds no write of unknown outcome: the caller falls through to today's
    rollback-and-raise behavior, unchanged.
    """
    if dispatcher is None or not (dispatcher.side_effects or dispatcher.unknown_writes):
        return None

    for segment in segments:
        await conversation_repo.append_assistant_turn(
            db,
            conversation=conversation,
            assistant_blocks=segment.assistant_blocks,
            tool_result_blocks=segment.tool_result_blocks or None,
        )
    # Close the turn with a real TextBlock, mirroring #848's fallback-answer
    # rule, so the conversation never ends on a dangling tool_use/tool_result
    # pair and the next turn's reconstructed history is always replayable.
    # _closing_incomplete_text names any side effect the loop's segments
    # never recorded (the mid-dispatch cancellation gap) and any write of
    # unknown outcome, so this message is never a bare reference to nothing
    # when that happened.
    closing_text = _closing_incomplete_text(segments=segments, dispatcher=dispatcher)
    await conversation_repo.append_assistant_turn(
        db,
        conversation=conversation,
        assistant_blocks=[TextBlock(text=closing_text)],
        tool_result_blocks=None,
    )
    await conversation_repo.evict_to_budget(db, conversation=conversation)
    await conversation_repo.touch(db, conversation=conversation)
    await db.commit()

    await usage_repo.record_usage(db, user_id, usage, fallback_text=question + closing_text)

    logger.warning(
        "ai_assistant_incomplete_after_tools",
        extra={"reason": reason},
    )

    return AssistantResponse(
        answer=closing_text,
        model=settings.ai_model,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        stop_reason="incomplete",
        tool_calls=_tool_call_summaries(dispatcher.call_log),
        # Approximate: counts only the iterations that fully completed (a real
        # assistant turn plus its tool_result echo) before the failure. The
        # in-flight iteration that was interrupted is not counted, since there
        # is no way to tell it happened without a text/tool_use block for it.
        tool_iterations=len(segments),
        conversation_id=str(conversation.id),
        pending_apply=_pending_apply_from_side_effects(dispatcher),
        incomplete=reason,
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
    if not ai_is_configured():
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            AI_NOT_CONFIGURED_DETAIL,
        )

    user_id = uuid.UUID(user["sub"])
    conversation, messages = await _prepare_turn(
        reservation_id=reservation_id,
        body=body,
        user_id=user_id,
        db=db,
        seed_gatherer=seed_gatherer,
    )

    dispatcher: ToolDispatcher | None = None
    # Issue #871: shared-mutable output params (see AIClient's docstring).
    # partial_segments/partial_usage are mutated in place by the loop below,
    # so they still hold whatever completed if a later failure raises out of
    # it, letting the except branches persist a real, non-empty turn instead
    # of rolling back writes that already landed.
    partial_segments: list[TurnSegment] = []
    partial_usage = Usage()
    try:
        async with asyncio.timeout(settings.assistant_overall_deadline_s):
            async with ToolDispatcher(
                token=token,
                reservation_id=reservation_id,
                char_cap=settings.assistant_tool_result_char_cap,
                caller_id=user_id,
                caller_name=user.get("username"),
            ) as dispatcher:
                turn = await ai.answer_reservation_question_with_tools(
                    messages=messages,
                    dispatcher=dispatcher,
                    max_iterations=settings.assistant_max_tool_iterations,
                    per_call_timeout_s=settings.assistant_per_call_timeout_s,
                    segments=partial_segments,
                    usage=partial_usage,
                )
                call_log = list(dispatcher.call_log)
    except asyncio.TimeoutError as exc:
        incomplete_response = await _finalize_incomplete_turn(
            db=db,
            conversation=conversation,
            dispatcher=dispatcher,
            segments=partial_segments,
            usage=partial_usage,
            user_id=user_id,
            question=body.question,
            reason=INCOMPLETE_REASON_TIMEOUT,
        )
        if incomplete_response is not None:
            return incomplete_response
        # Wedge-bug fix: discard the flushed-but-uncommitted user turn so a
        # timed-out turn leaves no orphan trailing user message. If we committed
        # the user turn without the assistant reply, the next turn's reconstructed
        # message history would have two consecutive user messages, causing a 400
        # from the provider and permanently jamming the conversation.
        await db.rollback()
        # Issue #1034, on every rollback below as well: the turn is discarded
        # but the provider calls it made are metered, in a fresh transaction.
        await usage_repo.record_failed_usage(db, user_id, partial_usage)
        raise HTTPException(
            status.HTTP_504_GATEWAY_TIMEOUT,
            f"Assistant did not respond within {settings.assistant_overall_deadline_s:.0f}s",
        ) from exc
    except AIProviderUnavailableError as exc:
        incomplete_response = await _finalize_incomplete_turn(
            db=db,
            conversation=conversation,
            dispatcher=dispatcher,
            segments=partial_segments,
            usage=partial_usage,
            user_id=user_id,
            question=body.question,
            reason=INCOMPLETE_REASON_PROVIDER_UNAVAILABLE,
        )
        if incomplete_response is not None:
            return incomplete_response
        # Configured but unreachable endpoint: a 503, matching the issue #131
        # standardization. Caught before AIError (its subclass); rolls back the
        # flushed user turn like the other failure branches so no orphan persists.
        await db.rollback()
        await usage_repo.record_failed_usage(db, user_id, partial_usage)
        logger.warning("ai_assistant_provider_unreachable: %s", exc)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            AI_PROVIDER_UNREACHABLE_DETAIL,
        ) from exc
    except AIError as exc:
        incomplete_response = await _finalize_incomplete_turn(
            db=db,
            conversation=conversation,
            dispatcher=dispatcher,
            segments=partial_segments,
            usage=partial_usage,
            user_id=user_id,
            question=body.question,
            reason=INCOMPLETE_REASON_AI_ERROR,
        )
        if incomplete_response is not None:
            return incomplete_response
        # Roll back first so the failed turn's user message never persists, then
        # log the exception detail server-side and return a generic message so a
        # backend exception string is never exposed to the client (CWE-209).
        await db.rollback()
        await usage_repo.record_failed_usage(db, user_id, partial_usage)
        logger.exception("ai_assistant_failed")
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            ASSISTANT_CALL_FAILED_DETAIL,
        ) from exc
    except Exception as exc:
        # Issue #1280, the buffered twin of the streaming route's outer guard
        # (#1037): an exception class none of the branches above names (a bug
        # in a tool handler, a database error inside the loop) answers the
        # same neutral 502 as an AIError instead of FastAPI's plain 500. The
        # #871 carve-out holds: a write that already landed keeps the turn and
        # answers 200 with `incomplete: "ai_error"`. The response and the
        # stored rows carry no exception text (an unnamed exception's text can
        # carry an internal URL or upstream body); the log line carries the
        # traceback for the operator, like the streaming guard, since an
        # unnamed exception is a bug by definition.
        logger.exception(
            "ai_assistant_unexpected_error",
            extra={
                "reservation_id": str(reservation_id),
                "error_class": type(exc).__name__,
            },
        )
        incomplete_response = await _finalize_incomplete_turn(
            db=db,
            conversation=conversation,
            dispatcher=dispatcher,
            segments=partial_segments,
            usage=partial_usage,
            user_id=user_id,
            question=body.question,
            reason=INCOMPLETE_REASON_AI_ERROR,
        )
        if incomplete_response is not None:
            return incomplete_response
        await db.rollback()
        await usage_repo.record_failed_usage(db, user_id, partial_usage)
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            ASSISTANT_CALL_FAILED_DETAIL,
        ) from exc

    # Issue #904: the overall deadline bounds only the model-and-tool loop
    # above. Persisting a completed turn runs outside it, so a deadline can
    # never interrupt the commit or re-enter _finalize_incomplete_turn with
    # the same segments (persistence happens at most once per turn).
    # dispatcher.call_log and side_effects stay readable after its async-with
    # exits (__aexit__ only closes the HTTP client).
    pending_apply = await _persist_turn(
        db=db,
        conversation=conversation,
        turn=turn,
        user_id=user_id,
        question=body.question,
        dispatcher=dispatcher,
    )

    tool_calls = _tool_call_summaries(call_log)

    logger.info(
        "ai_reservation_assistant",
        extra={
            "reservation_id": str(reservation_id),
            "conversation_id": str(conversation.id),
            "model": settings.ai_model,
            "input_tokens": turn.usage.input_tokens,
            "output_tokens": turn.usage.output_tokens,
            "stop_reason": turn.stop_reason,
            "question_length": len(body.question),
            "tool_iterations": turn.iteration,
            "tool_call_count": len(call_log),
            "turn_count": conversation.turn_count,
        },
    )

    return AssistantResponse(
        answer=turn.answer,
        model=settings.ai_model,
        input_tokens=turn.usage.input_tokens,
        output_tokens=turn.usage.output_tokens,
        stop_reason=turn.stop_reason,
        tool_calls=tool_calls,
        tool_iterations=turn.iteration,
        conversation_id=str(conversation.id),
        pending_apply=pending_apply,
    )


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
    if not ai_is_configured():
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            AI_NOT_CONFIGURED_DETAIL,
        )

    user_id = uuid.UUID(user["sub"])
    conversation, messages = await _prepare_turn(
        reservation_id=reservation_id,
        body=body,
        user_id=user_id,
        db=db,
        seed_gatherer=seed_gatherer,
    )

    async def _event_stream() -> AsyncIterator[str]:
        # Issue #1037: every streamed turn ends in exactly one `done` or
        # `error` frame. The inner handlers below cover the failures they
        # name; this outer guard covers everything else, including an
        # exception raised BY one of those handlers or by persistence (a
        # database failure while committing the turn). `terminal_sent`
        # records whether a terminal frame already went out, so the guard
        # never adds a second one.
        terminal_sent = False
        frames = _turn_frames()
        try:
            async for frame in frames:
                if frame.startswith(("event: done\n", "event: error\n")):
                    terminal_sent = True
                yield frame
        except Exception:
            logger.exception("ai_assistant_stream_unexpected_error")
            try:
                await db.rollback()
            except Exception:
                logger.exception("ai_assistant_stream_rollback_failed")
            if not terminal_sent:
                terminal_sent = True
                yield _sse("error", {"message": ASSISTANT_CALL_FAILED_DETAIL})
        finally:
            # Close the inner generator on every exit, a consumer that left
            # at a yield included, so its own finally (closing the AI
            # stream) runs now rather than at garbage collection.
            await frames.aclose()
        if not terminal_sent:
            # Defensive: every path of _turn_frames ends in a terminal frame
            # or raises, so this is unreachable today; it keeps the invariant
            # if a future branch forgets one.
            yield _sse("error", {"message": ASSISTANT_CALL_FAILED_DETAIL})

    async def _turn_frames() -> AsyncIterator[str]:
        dispatcher: ToolDispatcher | None = None
        # Issue #871: same shared-mutable-output-param plumbing as the
        # buffered endpoint; see the comment there and AIClient's docstring.
        partial_segments: list[TurnSegment] = []
        partial_usage = Usage()
        turn = None
        try:
            # Issue #946: no yield may sit inside a timeout scope. A deadline
            # that fires while this generator is suspended at a yield cancels
            # the CONSUMER, so the handlers below never run and the stream ends
            # with no terminal frame. So the deadline is ONE absolute instant
            # and only the wait for the NEXT event is bounded by it; each frame
            # is yielded after that scope has closed. Time spent suspended at a
            # yield still counts against the deadline: the next wait then
            # raises at once.
            deadline = asyncio.get_running_loop().time() + settings.assistant_overall_deadline_s
            async with ToolDispatcher(
                token=token,
                reservation_id=reservation_id,
                char_cap=settings.assistant_tool_result_char_cap,
                caller_id=user_id,
                caller_name=user.get("username"),
            ) as dispatcher:
                agen = ai.answer_reservation_question_streaming(
                    messages=messages,
                    dispatcher=dispatcher,
                    max_iterations=settings.assistant_max_tool_iterations,
                    per_call_timeout_s=settings.assistant_per_call_timeout_s,
                    segments=partial_segments,
                    usage=partial_usage,
                )
                try:
                    while True:
                        async with asyncio.timeout_at(deadline):
                            ev = await anext(agen, _STREAM_END)
                        if ev is _STREAM_END:
                            break
                        if ev.type == "status":
                            yield _sse(
                                "status",
                                {"message": ev.message, "tools": ev.tools, "interim": ev.interim},
                            )
                        elif ev.type == "token":
                            yield _sse("token", {"text": ev.text})
                        elif ev.type == "done":
                            turn = ev.result

                    if turn is None:
                        # No assistant reply assembled (stream ended without a done event).
                        # A write that landed, or may have, keeps the turn as in the
                        # failure branches below.
                        incomplete_response = await _finalize_incomplete_turn(
                            db=db,
                            conversation=conversation,
                            dispatcher=dispatcher,
                            segments=partial_segments,
                            usage=partial_usage,
                            user_id=user_id,
                            question=body.question,
                            reason=INCOMPLETE_REASON_AI_ERROR,
                        )
                        if incomplete_response is not None:
                            yield _sse("done", incomplete_response.model_dump(mode="json"))
                            return
                        # Otherwise the wedge-bug fix, same as the buffered endpoint: roll
                        # back the flushed user turn so it does not persist without a reply and
                        # wedge the next turn's role alternation.
                        await db.rollback()
                        await usage_repo.record_failed_usage(db, user_id, partial_usage)
                        yield _sse("error", {"message": "Assistant produced no answer"})
                        return
                finally:
                    # Close the inner generator on every exit (timeout, error,
                    # consumer disconnect): a no-op once it has finished.
                    await agen.aclose()
        except asyncio.TimeoutError:
            incomplete_response = await _finalize_incomplete_turn(
                db=db,
                conversation=conversation,
                dispatcher=dispatcher,
                segments=partial_segments,
                usage=partial_usage,
                user_id=user_id,
                question=body.question,
                reason=INCOMPLETE_REASON_TIMEOUT,
            )
            if incomplete_response is not None:
                yield _sse("done", incomplete_response.model_dump(mode="json"))
                return
            # Discard the flushed-but-uncommitted user turn so a timed-out turn
            # leaves no orphan trailing user message.
            await db.rollback()
            await usage_repo.record_failed_usage(db, user_id, partial_usage)
            yield _sse(
                "error",
                {
                    "message": (
                        f"Assistant did not respond within "
                        f"{settings.assistant_overall_deadline_s:.0f}s"
                    )
                },
            )
        except AIProviderUnavailableError as exc:
            incomplete_response = await _finalize_incomplete_turn(
                db=db,
                conversation=conversation,
                dispatcher=dispatcher,
                segments=partial_segments,
                usage=partial_usage,
                user_id=user_id,
                question=body.question,
                reason=INCOMPLETE_REASON_PROVIDER_UNAVAILABLE,
            )
            if incomplete_response is not None:
                yield _sse("done", incomplete_response.model_dump(mode="json"))
                return
            # A configured-but-unreachable provider that fails once the stream has
            # already opened: a 503 status line is no longer possible, so surface
            # it as the existing `error` event shape with a diagnosable message
            # rather than dropping the connection. Roll back the flushed user turn
            # so no orphan persists, exactly as the AIError branch does.
            await db.rollback()
            await usage_repo.record_failed_usage(db, user_id, partial_usage)
            logger.warning("ai_assistant_stream_provider_unreachable: %s", exc)
            yield _sse("error", {"message": AI_PROVIDER_UNREACHABLE_DETAIL})
        except AIError:
            incomplete_response = await _finalize_incomplete_turn(
                db=db,
                conversation=conversation,
                dispatcher=dispatcher,
                segments=partial_segments,
                usage=partial_usage,
                user_id=user_id,
                question=body.question,
                reason=INCOMPLETE_REASON_AI_ERROR,
            )
            if incomplete_response is not None:
                yield _sse("done", incomplete_response.model_dump(mode="json"))
                return
            # Log the exception detail server-side; the client-facing error frame
            # carries a generic message so no backend exception string leaks
            # (CWE-209 stack-trace exposure). Roll back first so the failed turn's
            # user message never persists.
            await db.rollback()
            await usage_repo.record_failed_usage(db, user_id, partial_usage)
            logger.exception("ai_assistant_stream_failed")
            yield _sse("error", {"message": ASSISTANT_CALL_FAILED_DETAIL})
        except Exception:
            # Issue #1037: an exception class none of the branches above
            # names (a bug in a tool handler, a database error inside the
            # loop). Logged in full here; the client gets the same neutral
            # frame as an AIError. The #871 carve-out holds: a write that
            # already landed keeps the turn and ends it in `done`.
            logger.exception("ai_assistant_stream_failed")
            incomplete_response = await _finalize_incomplete_turn(
                db=db,
                conversation=conversation,
                dispatcher=dispatcher,
                segments=partial_segments,
                usage=partial_usage,
                user_id=user_id,
                question=body.question,
                reason=INCOMPLETE_REASON_AI_ERROR,
            )
            if incomplete_response is not None:
                yield _sse("done", incomplete_response.model_dump(mode="json"))
                return
            await db.rollback()
            await usage_repo.record_failed_usage(db, user_id, partial_usage)
            yield _sse("error", {"message": ASSISTANT_CALL_FAILED_DETAIL})
        else:
            # Issue #904: persist AFTER the deadline-bounded loop, never inside
            # it, so the overall deadline cannot interrupt the commit or make
            # a timeout handler persist the same segments a second time. The
            # `done` frame follows persistence. dispatcher.call_log and
            # side_effects remain readable after its async-with exits.
            pending_apply = await _persist_turn(
                db=db,
                conversation=conversation,
                turn=turn,
                user_id=user_id,
                question=body.question,
                dispatcher=dispatcher,
            )
            payload = AssistantResponse(
                answer=turn.answer,
                model=settings.ai_model,
                input_tokens=turn.usage.input_tokens,
                output_tokens=turn.usage.output_tokens,
                stop_reason=turn.stop_reason,
                tool_calls=_tool_call_summaries(dispatcher.call_log),
                tool_iterations=turn.iteration,
                conversation_id=str(conversation.id),
                pending_apply=pending_apply,
            )
            yield _sse("done", payload.model_dump(mode="json"))

    return StreamingResponse(
        _event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# --- helpers ---
