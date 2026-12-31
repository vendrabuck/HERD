"""THE steps of one turn in its conversation: opened before the model is asked, stored or
let go after it (AI-CONV-6, AI-CONV-14).

The model works for up to ASSISTANT_OVERALL_DEADLINE_S, and no database connection is held
meanwhile (issue #2557). So nothing of a running turn is in a transaction: its question is
in memory until `store` writes question and answer in one short transaction, and what
keeps the next question of the conversation out is a hold on the conversation's row
(`turn_id`, `turn_held_until`), committed before the model is asked.

A hold ends by itself, since the process that took it can be killed. It then keeps nobody
out, and the turn, if it still runs, can store its answer as long as no other turn took the
conversation meanwhile: `store` and `let_go` act only on a row that still names their turn.

A first turn has no hold. Nobody else can name its conversation, whose row is written with
its answer.
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from dataclasses import dataclass
from datetime import timedelta

from herd_common.read_transaction import end_read_transaction
from herd_common.timeutil import to_utc_instant
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.conversation import AssistantConversation
from app.services import conversation_repo
from app.services.ai_client import TurnSegment
from app.services.llm_provider import Message, TextBlock

logger = logging.getLogger(__name__)

# What a turn may need after its loop's deadline: 5 seconds to close the tools' client, 30
# to get a pooled connection (SQLAlchemy's `pool_timeout`), and its last statements.
HOLD_MARGIN_SECONDS = 45.0


class HoldLostError(Exception):
    """The conversation is no longer this turn's: its hold ended and another turn took it,
    or the conversation was deleted since."""


@dataclass(frozen=True)
class OpenTurn:
    """What a turn keeps in memory while the model works."""

    conversation_id: uuid.UUID
    user_id: uuid.UUID
    reservation_id: uuid.UUID
    question: str
    # The history the model is asked with, the question last.
    messages: list[Message]
    # A first turn's seed, or a later turn's hold; never both.
    seed_block: str | None = None
    hold: uuid.UUID | None = None


def open_first(
    *, user_id: uuid.UUID, reservation_id: uuid.UUID, seed_block: str, question: str
) -> OpenTurn:
    """The turn that starts a conversation. It writes nothing yet."""
    opening = conversation_repo.opening_text(seed_block, question)
    return OpenTurn(
        conversation_id=uuid.uuid4(),
        user_id=user_id,
        reservation_id=reservation_id,
        question=question,
        messages=[_from_user(opening)],
        seed_block=seed_block,
    )


async def open_later(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    reservation_id: uuid.UUID,
    conversation_id: uuid.UUID,
    question: str,
) -> OpenTurn | None:
    """Take the conversation for a turn and read its history, in one transaction that has
    ended when this returns. None when the caller has no such conversation; raises
    ConversationBusyError when another turn holds it."""
    try:
        conversation = await conversation_repo.get_or_404(
            db, user_id=user_id, reservation_id=reservation_id, conversation_id=conversation_id
        )
    except conversation_repo.ConversationBusyError:
        # No lock is kept while the refusal is sent: the turn that holds the conversation
        # can end meanwhile.
        await db.rollback()
        raise
    if conversation is None:
        await end_read_transaction(db)
        return None
    history = await conversation_repo.load_messages(db, conversation_id=conversation_id)
    hold = uuid.uuid4()
    now = to_utc_instant(await db.scalar(select(func.now())))
    conversation.turn_id = hold
    conversation.turn_held_until = now + timedelta(seconds=_hold_seconds())
    # Last, so that whatever fails before it leaves no hold.
    await db.commit()
    return OpenTurn(
        conversation_id=conversation_id,
        user_id=user_id,
        reservation_id=reservation_id,
        question=question,
        messages=[*history, _from_user(question)],
        hold=hold,
    )


def _hold_seconds() -> float:
    return settings.assistant_overall_deadline_s + HOLD_MARGIN_SECONDS


def _from_user(text: str) -> Message:
    return Message(role="user", content=[TextBlock(text=text)])


async def store(db: AsyncSession, turn: OpenTurn, segments: list[TurnSegment]) -> int:
    """Commit the question and `segments`, held to the history budget, and end the hold;
    the number of turns the conversation then has. Raises HoldLostError, with nothing
    written, when the conversation is not this turn's any more."""
    if turn.hold is None:
        conversation = await _first_message(db, turn)
    else:
        conversation = await _still_held(db, turn)
        await conversation_repo.append_user_text(db, conversation=conversation, text=turn.question)
    for segment in segments:
        await conversation_repo.append_assistant_turn(
            db,
            conversation=conversation,
            assistant_blocks=segment.assistant_blocks,
            tool_result_blocks=segment.tool_result_blocks or None,
        )
    await conversation_repo.evict_to_budget(db, conversation=conversation)
    await conversation_repo.touch(db, conversation=conversation)
    conversation.turn_id = conversation.turn_held_until = None
    turns = conversation.turn_count
    await db.commit()
    return turns


async def _first_message(db: AsyncSession, turn: OpenTurn) -> AssistantConversation:
    conversation = await conversation_repo.create(
        db,
        user_id=turn.user_id,
        reservation_id=turn.reservation_id,
        seed_block=turn.seed_block,
        commit=False,
        conversation_id=turn.conversation_id,
    )
    await conversation_repo.set_seed_with_question(
        db, conversation=conversation, question=turn.question
    )
    return conversation


async def _still_held(db: AsyncSession, turn: OpenTurn) -> AssistantConversation:
    """The conversation, locked, if it still names this turn. Whether the hold has ended is
    not asked: until another turn takes the conversation, it is this one's."""
    found = await db.execute(
        select(AssistantConversation)
        .where(
            AssistantConversation.id == turn.conversation_id,
            AssistantConversation.turn_id == turn.hold,
        )
        .with_for_update()
    )
    conversation = found.scalar_one_or_none()
    if conversation is None:
        raise HoldLostError
    return conversation


async def let_go(db: AsyncSession, turn: OpenTurn) -> None:
    """End the hold of a turn that leaves nothing, so the next question need not wait for
    its end. Best effort: a hold this cannot end ends by itself."""
    if turn.hold is None:
        return
    try:
        await db.execute(
            update(AssistantConversation)
            .where(
                AssistantConversation.id == turn.conversation_id,
                AssistantConversation.turn_id == turn.hold,
            )
            .values(turn_id=None, turn_held_until=None)
            .execution_options(synchronize_session=False)
        )
        await db.commit()
    except Exception as exc:
        logger.warning(
            "ai_conversation_hold_not_ended",
            extra={
                "conversation_id": str(turn.conversation_id),
                "error_class": type(exc).__name__,
            },
        )
        with contextlib.suppress(Exception):
            await db.rollback()


async def end_holds_of_before(db: AsyncSession) -> None:
    """Called as the service starts, in the image its only process: whatever still holds a
    conversation is a turn of a process that is gone. Only the hold's end is moved, so a
    turn that does run, in another process, is still stored while no later question took
    its conversation. Best effort: a hold this cannot end ends by itself."""
    try:
        await db.execute(
            update(AssistantConversation)
            .where(AssistantConversation.turn_held_until > func.now())
            .values(turn_held_until=func.now())
            .execution_options(synchronize_session=False)
        )
        await db.commit()
    except Exception as exc:
        logger.warning("ai_conversation_holds_not_ended", extra={"error_class": type(exc).__name__})
