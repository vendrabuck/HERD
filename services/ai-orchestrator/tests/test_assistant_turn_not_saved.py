"""An answer that reports a turn as failed names each write of the turn that landed or may
have (AI-TURN-13, issue #2559).

The model has answered and its writes stand; what then fails is the storing of the turn: a
statement of it, its commit, the answer of a commit that was carried out, or the hold on
the conversation, which another turn has taken. No model is called.
"""

import logging
import uuid

import httpx
import pytest
from app.models.conversation import AssistantConversation, AssistantMessage
from app.routes import reservation_assistant as route
from app.services import conversation_repo, conversation_turn
from app.services.ai_client import AIError
from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncSession

from tests.test_assistant_deep_tool_input_route import _Session
from tests.test_assistant_unknown_write_route import (  # noqa: F401  (fixtures)
    BOTH_ROUTES,
    CREATE,
    SCHEDULE,
    UNKNOWN_LINE,
    WRITE_OF,
    _Inventory,
    _rows,
    _Script,
    _tables,
    clock,
    turn,
)

FAILED = "Assistant call failed"
LANDED = "Actions that landed before the failure:"
UNKNOWN = "Actions whose outcome is not known:"
# The tools of the turn's one reply, whether each one's answer is lost, and what is told.
TOLD = {
    "no write": ([], FAILED),
    "landed": ([(CREATE, False)], f"{FAILED}\n\n{LANDED}\n- {CREATE}"),
    "unknown": ([(SCHEDULE, True)], f"{FAILED}\n\n{UNKNOWN}\n{UNKNOWN_LINE[SCHEDULE]}"),
    "both": (
        [(SCHEDULE, True), (CREATE, False)],
        f"{FAILED}\n\n{LANDED}\n- {CREATE}\n\n{UNKNOWN}\n{UNKNOWN_LINE[SCHEDULE]}",
    ),
}


@pytest.fixture(params=["statement", "commit", "lost answer"])
def store_fails(request, monkeypatch):
    """The one way the storing of the turn fails; answers whether the turn is stored."""
    touch, commit = conversation_repo.touch, AsyncSession.commit
    storing = []

    async def at_the_end(*args, **kwargs):
        if request.param == "statement":
            raise ConnectionResetError("database gone")
        storing.append(True)
        await touch(*args, **kwargs)

    async def failing_commit(self):
        if not storing:
            return await commit(self)
        storing.clear()
        if request.param == "lost answer":
            await commit(self)
        raise ConnectionResetError("database gone")

    monkeypatch.setattr(conversation_repo, "touch", at_the_end)
    monkeypatch.setattr(AsyncSession, "commit", failing_commit)
    return request.param == "lost answer"


@BOTH_ROUTES
@pytest.mark.parametrize(
    "case,end",
    # A turn that wrote nothing and whose loop failed is not stored at all.
    [("no write", None)]
    + [(case, end) for case in list(TOLD)[1:] for end in (None, AIError("later"))],
)
async def test_a_turn_that_cannot_be_stored_names_its_writes(
    turn,  # noqa: F811
    clock,  # noqa: F811
    store_fails,
    path,
    case,
    end,
):
    writes, told = TOLD[case]
    lost = {WRITE_OF[tool]: [httpx.ReadTimeout] for tool, is_lost in writes if is_lost}
    script = _Script([tool for tool, _ in writes] or ["get_device"], end=end)
    assert await turn(path, script, _Inventory(clock, **lost)) == (502, {"detail": told})
    assert bool(await _rows(AssistantConversation)) == store_fails


@BOTH_ROUTES
@pytest.mark.parametrize("meanwhile", ["deleted", "taken"])
async def test_a_turn_whose_conversation_is_no_longer_its_own_writes_nothing_into_it(
    turn,  # noqa: F811
    clock,  # noqa: F811
    monkeypatch,
    caplog,
    path,
    meanwhile,
):
    """AI-CONV-14: the hold ended while the model worked, and the sweeper deleted the
    conversation, or a later question took it."""
    code, body = await turn(path, _Script(), _Inventory(clock))
    assert code == 200
    conversation = uuid.UUID(body["conversation_id"])
    before = await _rows(AssistantMessage)
    later = uuid.uuid4()

    script = _Script([CREATE])
    real_call = script.call

    async def call(**kwargs):
        if len(script.calls) == 1:
            row = AssistantConversation.id == conversation
            async with _Session() as db:
                await db.execute(
                    delete(AssistantMessage).where(AssistantMessage.conversation_id == conversation)
                    if meanwhile == "deleted"
                    else update(AssistantConversation).where(row).values(turn_id=later)
                )
                if meanwhile == "deleted":
                    await db.execute(delete(AssistantConversation).where(row))
                await db.commit()
        return await real_call(**kwargs)

    script.call = call
    caplog.set_level(logging.ERROR, logger=route.logger.name)
    answer = await turn(path, script, _Inventory(clock), conversation_id=str(conversation))
    assert answer == (502, {"detail": TOLD["landed"][1]})
    (line,) = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert line.getMessage().endswith("_not_saved")
    assert line.exc_info[0].__name__ == "HoldLostError"
    assert await _rows(AssistantMessage) == (0 if meanwhile == "deleted" else before)
    if meanwhile == "taken":
        # And the later turn still holds it.
        async with _Session() as db:
            assert (await db.get(AssistantConversation, conversation)).turn_id == later


async def test_a_hold_that_cannot_be_ended_never_fails_the_turns_end(caplog):
    """With the connection gone the rollback fails too; the hold ends by itself."""

    class Gone:
        async def execute(self, _statement):
            raise ConnectionResetError("database gone")

        async def rollback(self):
            raise ConnectionResetError("database gone")

    ids = {k: uuid.uuid4() for k in ("conversation_id", "user_id", "reservation_id", "hold")}
    await conversation_turn.let_go(
        Gone(), conversation_turn.OpenTurn(question="q", messages=[], **ids)
    )
    (line,) = [r for r in caplog.records if r.getMessage() == "ai_conversation_hold_not_ended"]
    assert line.error_class == "ConnectionResetError"
