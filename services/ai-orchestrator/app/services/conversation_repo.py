"""Persistence layer for multi-turn assistant conversations.

A conversation is scoped to (user_id, reservation_id). Its first turn stores it with
the rendered reservation seed as the position-0 user message; a later turn loads the
prior messages before the model is asked and, at its end, appends the question and the
assistant's response (including all tool_result blocks dispatched during the loop) and
applies eviction. `conversation_turn` holds the order of a turn's steps.

Eviction policy (Branch 3 decision, locked in the plan):
- hard cap at settings.assistant_max_turns total messages
- approximate token budget at settings.assistant_history_token_budget,
  estimated as chars/4
- on eviction, drop the oldest USER and ASSISTANT messages (skipping the
  position-0 seed, which is pinned) until both bounds are satisfied
- tool-result messages count toward the budget but never trigger eviction
  on their own (they always pair with the preceding assistant turn)

Stored content_blocks JSON shape matches the dataclasses in
app/services/llm_provider.py: each block has a `type` discriminator
("text" | "tool_use" | "tool_result") and the structural fields of the
matching ContentBlock subclass. load_messages rehydrates back to Message
objects so the AIClient can pass them straight to the provider.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from typing import Any

from herd_common.db_refusal import sqlstate_of
from herd_common.read_transaction import end_read_transaction
from sqlalchemy import delete, false, func, not_, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.conversation import AssistantConversation, AssistantMessage, MessageRole
from app.services import transcript_retention
from app.services.llm_provider import (
    ContentBlock,
    Message,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
)
from app.services.tools import (
    mask_replayed_tool_result,
    withhold_deep_tool_inputs,
    without_unanswered_tool_calls,
)

logger = logging.getLogger(__name__)

# Answers whether a reservation's idle conversations must be kept (issue #1039).
KeepReservation = Callable[[uuid.UUID], Awaitable[bool]]


# --- Content-block serde ---


def _block_to_json(block: ContentBlock) -> dict[str, Any]:
    """Convert a dataclass ContentBlock to a JSON-storable dict."""
    return asdict(block)


def _json_to_block(raw: dict[str, Any]) -> ContentBlock:
    """Rehydrate a stored block dict back into a ContentBlock dataclass.

    Raises ValueError on unknown discriminator so a corrupted row fails
    loudly rather than silently dropping content the model needs.
    """
    type_ = raw.get("type")
    if type_ == "text":
        return TextBlock(text=raw["text"])
    if type_ == "tool_use":
        return ToolUseBlock(id=raw["id"], name=raw["name"], input=raw.get("input") or {})
    if type_ == "tool_result":
        return ToolResultBlock(
            tool_use_id=raw["tool_use_id"],
            content=raw["content"],
            is_error=raw.get("is_error", False),
        )
    raise ValueError(f"unknown content block type: {type_!r}")


def _blocks_to_json(blocks: list[ContentBlock]) -> list[dict[str, Any]]:
    """The stored form of `blocks`. A tool_use block whose input nests deeper than
    `JSON_OBJECT_MAX_DEPTH` levels is stored with the placeholder input of
    `withhold_deep_tool_inputs` (issue #1914, AI-TOOL-14), so no block can make the
    write fail on depth. The assistant loop already withholds such an input before a
    turn reaches here; a block withheld here instead logs one WARNING,
    `ai_tool_input_withheld_at_persistence`, with nothing of the block in it."""
    stored = withhold_deep_tool_inputs(blocks)
    if any(kept is not block for kept, block in zip(stored, blocks, strict=True)):
        logger.warning("ai_tool_input_withheld_at_persistence")
    return [_block_to_json(b) for b in stored]


def _blocks_from_json(raws: list[dict[str, Any]]) -> list[ContentBlock]:
    return [_json_to_block(r) for r in raws]


# --- Token estimation (rough) ---


def _estimate_tokens_in_blocks(blocks: list[dict[str, Any]]) -> int:
    """Char-divided-by-4 token estimate. Cheap and good enough for budget
    enforcement; a real tokenizer is not worth the dep here.
    """
    total = 0
    for block in blocks:
        if block.get("type") == "text":
            total += len(block.get("text", ""))
        elif block.get("type") == "tool_use":
            total += len(block.get("name", "")) + len(str(block.get("input") or ""))
        elif block.get("type") == "tool_result":
            total += len(str(block.get("content", "")))
    return max(1, total // 4)


# --- Repository operations ---


async def create(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    reservation_id: uuid.UUID,
    seed_block: str,
    commit: bool = True,
    conversation_id: uuid.UUID | None = None,
) -> AssistantConversation:
    """Create a new conversation and persist the seed as the position-0 user
    message. Returns the conversation with .id populated, `conversation_id` when given.

    When commit is True (the default) the row is committed before returning. A turn's
    end passes commit=False so the new conversation, the opening user message, and the
    assistant reply all land in one transaction.
    """
    conv = AssistantConversation(
        id=conversation_id or uuid.uuid4(),
        user_id=user_id,
        reservation_id=reservation_id,
        seed_block=seed_block,
        turn_count=0,
    )
    db.add(conv)
    await db.flush()  # populate conv.id without committing yet

    seed_message = AssistantMessage(
        conversation_id=conv.id,
        role=MessageRole.USER,
        content_blocks=_blocks_to_json([TextBlock(text=seed_block)]),
        position=0,
    )
    db.add(seed_message)
    if commit:
        await db.commit()
        await db.refresh(conv)
    return conv


# PostgreSQL's lock_not_available: what NOWAIT answers on a row another session locks.
LOCK_NOT_AVAILABLE = "55P03"


class ConversationBusyError(Exception):
    """Another turn holds the conversation, or its row is locked."""


async def get_or_404(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    reservation_id: uuid.UUID,
    conversation_id: uuid.UUID,
) -> AssistantConversation | None:
    """Load a conversation by id for a turn on it, its row locked until the transaction
    ends.

    Returns None when the row does not exist OR is owned by a different user OR is scoped
    to a different reservation. The route turns None into 404 rather than 403 to avoid
    leaking conversation existence.

    Raises ConversationBusyError while another turn holds the conversation (AI-CONV-14):
    a turn builds on the messages it reads here and stores its own after them, so one
    that read while another ran would store over it. So does a row that is locked: by
    another question that is taking the hold, by a turn that is being stored, or by the
    sweeper. Each is over in a few statements, but a question that waited would do so on
    a pooled connection.
    """
    try:
        result = await db.execute(_turn_lock(user_id, reservation_id, conversation_id))
    except DBAPIError as exc:
        if sqlstate_of(exc) != LOCK_NOT_AVAILABLE:
            raise
        raise ConversationBusyError from exc
    found = result.one_or_none()
    if found is None:
        return None
    conversation, held = found
    if held:
        raise ConversationBusyError
    return conversation


def _held():
    """Whether a turn holds the conversation, by the database's clock, the one every
    process of the service shares. A hold that has ended holds nothing."""
    return func.coalesce(AssistantConversation.turn_held_until > func.now(), false())


def _turn_lock(user_id: uuid.UUID, reservation_id: uuid.UUID, conversation_id: uuid.UUID):
    """The owner is part of the statement, so a caller who does not own the conversation
    is never told that it is busy."""
    return (
        select(AssistantConversation, _held())
        .where(
            AssistantConversation.id == conversation_id,
            AssistantConversation.user_id == user_id,
            AssistantConversation.reservation_id == reservation_id,
        )
        .with_for_update(nowait=True)
    )


async def load_messages(db: AsyncSession, *, conversation_id: uuid.UUID) -> list[Message]:
    """Return the conversation's messages as a list of Message objects ready
    to pass to the LLM provider. Ordered by position ascending; the seed is
    always position 0.
    """
    result = await db.execute(
        select(AssistantMessage)
        .where(AssistantMessage.conversation_id == conversation_id)
        .order_by(AssistantMessage.position)
    )
    rows = result.scalars().all()
    messages: list[Message] = []
    for row in rows:
        role = "assistant" if row.role == MessageRole.ASSISTANT else "user"
        messages.append(Message(role=role, content=_blocks_from_json(row.content_blocks)))
    return _mask_replayed_tool_results(_drop_unanswered_replayed_calls(messages))


def _drop_unanswered_replayed_calls(messages: list[Message]) -> list[Message]:
    """`messages` with every tool_use block that the message right after it does not
    answer with a tool_result of the same id left out (issue #1929, AI-LOOP-9): a turn
    stored before the loop dropped the calls of a reply that ended it holds such a
    call, and either provider refuses the whole history while it is resent. A paired
    call, the only kind the loop stores now, is kept as stored, and so is every other
    block. Returns new Message objects; rows are not changed."""
    repaired: list[Message] = []
    for index, message in enumerate(messages):
        if message.role == "assistant":
            following = messages[index + 1] if index + 1 < len(messages) else None
            answered = (
                {b.tool_use_id for b in following.content if isinstance(b, ToolResultBlock)}
                if following is not None and following.role == "user"
                else set()
            )
            message = Message(
                role=message.role,
                content=without_unanswered_tool_calls(message.content, answered),
            )
        repaired.append(message)
    return repaired


def _mask_replayed_tool_results(messages: list[Message]) -> list[Message]:
    """Mask every stored tool_result block before it is resent (issue #1464,
    AI-TOOL-13): a conversation stored before the assistant's tools masked
    configs holds them unmasked. Each result is matched to its tool by the
    tool_use block of the same id in the assistant message right before the
    result's message, the call it answers: a provider can reuse a call id in a
    later reply, and that later call names no earlier result's tool. An
    unmatched result is masked too. Text blocks are resent as stored (masking
    prose would cut ordinary chat at any mention of a password). Returns new
    Message objects; rows are not changed.
    """
    masked_messages: list[Message] = []
    for index, message in enumerate(messages):
        before = messages[index - 1] if index > 0 else None
        tool_names = (
            {b.id: b.name for b in before.content if isinstance(b, ToolUseBlock)}
            if before is not None and before.role == "assistant"
            else {}
        )
        blocks: list[ContentBlock] = []
        for block in message.content:
            if isinstance(block, ToolResultBlock):
                block = dataclasses.replace(
                    block,
                    content=mask_replayed_tool_result(
                        tool_names.get(block.tool_use_id), block.content
                    ),
                )
            blocks.append(block)
        masked_messages.append(Message(role=message.role, content=blocks))
    return masked_messages


async def set_seed_with_question(
    db: AsyncSession,
    *,
    conversation: AssistantConversation,
    question: str,
) -> None:
    """First-turn helper: rewrite the position-0 user message to combine the
    seed and the wrapped user question into one opening message. Called
    immediately after create() on first-turn requests so the model sees
    grounding context and the question together. Does not commit.
    """
    result = await db.execute(
        select(AssistantMessage)
        .where(AssistantMessage.conversation_id == conversation.id)
        .order_by(AssistantMessage.position)
        .limit(1)
    )
    seed_msg = result.scalar_one()
    opening = opening_text(conversation.seed_block, question)
    seed_msg.content_blocks = _blocks_to_json([TextBlock(text=opening)])
    conversation.turn_count = 1


def opening_text(seed_block: str, question: str) -> str:
    """A conversation's first user message: the seed and the wrapped first question."""
    return f"{seed_block}\n\n<question>\n{question}\n</question>"


async def append_user_text(
    db: AsyncSession,
    *,
    conversation: AssistantConversation,
    text: str,
) -> None:
    """Append a user-text turn to the conversation. Does not commit; the
    caller appends the assistant turn too and commits both as one.
    """
    position = await _next_position(db, conversation.id)
    msg = AssistantMessage(
        conversation_id=conversation.id,
        role=MessageRole.USER,
        content_blocks=_blocks_to_json([TextBlock(text=text)]),
        position=position,
    )
    db.add(msg)
    conversation.turn_count += 1
    conversation.last_used_at = datetime.now(UTC)


async def append_assistant_turn(
    db: AsyncSession,
    *,
    conversation: AssistantConversation,
    assistant_blocks: list[ContentBlock],
    tool_result_blocks: list[ContentBlock] | None = None,
) -> None:
    """Append one assistant turn and its tool-result echo (if any). The
    assistant blocks land first, then a single TOOL-role user message
    carrying every tool_result_block from that loop iteration set so the
    next turn's load_messages replays the same shape the provider already
    saw. No commit; the caller commits the full transaction.
    """
    position = await _next_position(db, conversation.id)
    assistant_msg = AssistantMessage(
        conversation_id=conversation.id,
        role=MessageRole.ASSISTANT,
        content_blocks=_blocks_to_json(assistant_blocks),
        position=position,
    )
    db.add(assistant_msg)

    if tool_result_blocks:
        tool_msg = AssistantMessage(
            conversation_id=conversation.id,
            role=MessageRole.TOOL,
            content_blocks=_blocks_to_json(tool_result_blocks),
            position=position + 1,
        )
        db.add(tool_msg)
    conversation.last_used_at = datetime.now(UTC)


async def evict_to_budget(
    db: AsyncSession,
    *,
    conversation: AssistantConversation,
    max_turns: int | None = None,
    token_budget: int | None = None,
) -> int:
    """Drop the oldest USER+ASSISTANT pair (and any TOOL echo between them)
    until both bounds hold. The position-0 seed message is pinned and never
    evicted; without it the model loses its grounding. Returns the number
    of messages dropped so the caller can log it.

    Idempotent: called once per turn after appending; a no-op when both
    bounds are already satisfied.
    """
    max_turns = max_turns if max_turns is not None else settings.assistant_max_turns
    token_budget = (
        token_budget if token_budget is not None else settings.assistant_history_token_budget
    )

    dropped = 0
    while True:
        result = await db.execute(
            select(AssistantMessage)
            .where(AssistantMessage.conversation_id == conversation.id)
            .order_by(AssistantMessage.position)
        )
        rows = list(result.scalars().all())
        if len(rows) <= 1:
            break  # seed only

        total_tokens = sum(_estimate_tokens_in_blocks(r.content_blocks) for r in rows)
        if len(rows) <= max_turns and total_tokens <= token_budget:
            break

        # Drop the oldest non-seed pair: the first USER (position > 0) plus
        # the following ASSISTANT and any TOOL echo immediately after.
        first_evictable_idx = None
        for idx, row in enumerate(rows):
            if row.position == 0:
                continue
            if row.role == MessageRole.USER:
                first_evictable_idx = idx
                break
        if first_evictable_idx is None:
            break  # nothing to drop

        evict_ids: list[uuid.UUID] = [rows[first_evictable_idx].id]
        next_idx = first_evictable_idx + 1
        while next_idx < len(rows) and rows[next_idx].role in (
            MessageRole.ASSISTANT,
            MessageRole.TOOL,
        ):
            evict_ids.append(rows[next_idx].id)
            next_idx += 1

        await db.execute(delete(AssistantMessage).where(AssistantMessage.id.in_(evict_ids)))
        dropped += len(evict_ids)

    if dropped:
        logger.info(
            "conversation_evicted",
            extra={
                "conversation_id": str(conversation.id),
                "dropped_messages": dropped,
            },
        )
    return dropped


async def touch(db: AsyncSession, *, conversation: AssistantConversation) -> None:
    """Bump last_used_at so the sweeper does not expire an active chat."""
    conversation.last_used_at = datetime.now(UTC)


async def expire_idle(
    db: AsyncSession,
    *,
    ttl_hours: int | None = None,
    keep_reservation: KeepReservation | None = None,
) -> int:
    """Delete conversations idle longer than ttl_hours. Returns count
    deleted so the sweeper task can log it.

    Issue #1039: an idle conversation is kept when `keep_reservation` says its
    reservation still owes the end-of-reservation purpose classification a
    read of the transcript. Left as None, the check is
    transcript_retention.reservation_keeps_transcript while this service would
    send transcripts to the classifier, and no check at all otherwise. Each
    reservation is asked once per call, at most LOOKUP_CONCURRENCY at a time,
    after the read transaction has ended. The rows are locked for the delete
    under the idle cutoff again, so a conversation used during the lookups is
    not deleted. One a turn holds is passed over, and so is one whose row is locked:
    waiting for it would hold the others locked, and a question in any of them would
    be told that an earlier one is still being answered (AI-CONV-14).
    """
    ttl_hours = ttl_hours if ttl_hours is not None else settings.assistant_conversation_ttl_hours
    cutoff = datetime.now(UTC) - timedelta(hours=ttl_hours)
    if keep_reservation is None and transcript_retention.transcripts_owed_to_classifier():
        keep_reservation = transcript_retention.reservation_keeps_transcript
    result = await db.execute(
        select(AssistantConversation.id, AssistantConversation.reservation_id).where(
            AssistantConversation.last_used_at < cutoff
        )
    )
    candidates = [(row[0], row[1]) for row in result.all()]
    if not candidates:
        return 0
    retained = 0
    if keep_reservation is not None:
        await end_read_transaction(db)
        reservation_ids = sorted({rid for _cid, rid in candidates}, key=str)
        semaphore = asyncio.Semaphore(transcript_retention.LOOKUP_CONCURRENCY)

        async def _ask(rid: uuid.UUID) -> bool:
            async with semaphore:
                return await keep_reservation(rid)

        answers = await asyncio.gather(*(_ask(rid) for rid in reservation_ids))
        kept = {rid for rid, keep in zip(reservation_ids, answers, strict=True) if keep}
        ids = [cid for cid, rid in candidates if rid not in kept]
        retained = len(candidates) - len(ids)
    else:
        ids = [cid for cid, _rid in candidates]
    deleted = 0
    if ids:
        free = await db.scalars(
            select(AssistantConversation.id)
            .where(
                AssistantConversation.id.in_(ids),
                AssistantConversation.last_used_at < cutoff,
                not_(_held()),
            )
            .with_for_update(skip_locked=True)
        )
        outcome = await db.execute(
            delete(AssistantConversation).where(AssistantConversation.id.in_(free.all()))
        )
        deleted = outcome.rowcount or 0
    await db.commit()
    if deleted or retained:
        logger.info(
            "conversation_sweeper_expired",
            extra={"expired_count": deleted, "retained_count": retained, "ttl_hours": ttl_hours},
        )
    return deleted


# --- internal ---


async def _next_position(db: AsyncSession, conversation_id: uuid.UUID) -> int:
    result = await db.execute(
        select(func.coalesce(func.max(AssistantMessage.position), -1)).where(
            AssistantMessage.conversation_id == conversation_id
        )
    )
    return int(result.scalar_one()) + 1


# Re-export so the route can use dataclasses.asdict on dispatched blocks
# without re-importing.
__all__ = [
    "create",
    "get_or_404",
    "load_messages",
    "set_seed_with_question",
    "append_user_text",
    "append_assistant_turn",
    "evict_to_budget",
    "touch",
    "expire_idle",
    "dataclasses",
]
