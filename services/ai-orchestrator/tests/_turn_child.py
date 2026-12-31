"""One assistant turn in a process of its own, stopped at a named step for
test_assistant_turn_hold_live_pg.py to kill (AI-CONV-14).

Run as `python -m tests._turn_child <dsn> <schema> <user> <conversation> <step>`. It sends
one question through the real route, says `at <step>` when it gets there, and goes no
further. Its hold ends HOLD_SECONDS after it was taken.
"""

import asyncio
import sys
import uuid

from app.config import settings
from app.database import get_db
from app.main import app
from app.services import conversation_repo, conversation_turn, usage_repo
from app.services.llm_provider import ProviderResponse, TextBlock, Usage
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import tests.conftest  # noqa: F401  (the settings the app reads at import)
from tests.test_assistant_deep_tool_input_route import _post, _use

HOLD_SECONDS = 4.0
# In the order a turn passes them. The hold is there from `held` to `committing`.
STEPS = ("reading", "held", "asked", "storing", "committing", "stored")
HELD = ("held", "asked", "storing", "committing")


async def main(dsn: str, schema: str, user: str, conversation: str, stop_at: str) -> None:
    settings.ai_api_key = "sk-ant-fake"
    settings.ai_daily_token_quota = 1_000_000
    engine = create_async_engine(
        dsn,
        connect_args={
            "server_settings": {"search_path": schema, "application_name": f"child-{schema}"}
        },
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def own_session():
        async with sessions() as session:
            yield session

    async def at(step: str) -> None:
        if step == stop_at:
            print(f"at {step}", flush=True)
            await asyncio.Event().wait()

    def before(owner, name: str, step: str) -> None:
        real = getattr(owner, name)

        async def stopped(*args, **kwargs):
            await at(step)
            return await real(*args, **kwargs)

        setattr(owner, name, stopped)

    class Model:
        async def call(self, **_kwargs):
            await at("asked")
            return ProviderResponse([TextBlock(text="re: killed")], "end_turn", Usage(5, 6), "m")

    saving = []
    touch, commit, open_later = (
        conversation_repo.touch,
        AsyncSession.commit,
        conversation_turn.open_later,
    )

    async def touched(*args, **kwargs):
        saving.append(True)
        await touch(*args, **kwargs)

    async def committed(self):
        if saving:
            # What the turn wrote has been sent, and is lost with the connection.
            await self.flush()
            await at("committing")
        await commit(self)

    async def opened(*args, **kwargs):
        turn = await open_later(*args, **kwargs)
        await at("held")
        return turn

    before(conversation_repo, "load_messages", "reading")
    before(conversation_turn, "store", "storing")
    before(usage_repo, "record_usage", "stored")
    conversation_repo.touch, AsyncSession.commit = touched, committed
    conversation_turn.open_later = opened
    conversation_turn._hold_seconds = lambda: HOLD_SECONDS
    _use(Model())
    app.dependency_overrides[get_db] = own_session
    body = {"question": "killed", "conversation_id": conversation}
    await _post("assistant", uuid.UUID(user), body)


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:]))
