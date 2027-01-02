"""A pass held at any statement or commit of its engine, for the live suites.

`StatementGate(engine, number)` stops the pass that uses `engine` right before its
`number`th statement or commit, its transaction open and its locks held, until the test calls
`let_go`. `until_it_stops` waits for that, and answers False when the pass ended first: it has
fewer steps than that, so a test that counts up from 1 has then tried them all.

`ended_or_blocked` waits for the other pass: it is over, or PostgreSQL says that its session
waits for a lock, which only the held pass can give it.
"""

import asyncio

from sqlalchemy import event, text
from sqlalchemy.util import await_only

from tests._two_connections import WAIT_SECONDS

_WAITS_FOR_A_LOCK = text(
    "SELECT count(*) FROM pg_stat_activity "
    "WHERE application_name = :app AND wait_event_type = 'Lock'"
)


class StatementGate:
    def __init__(self, engine, number: int) -> None:
        self._engine, self._number, self.steps = engine.sync_engine, number, 0
        self.inside, self._proceed = asyncio.Event(), asyncio.Event()

    def __enter__(self):
        event.listen(self._engine, "before_cursor_execute", self._step)
        event.listen(self._engine, "commit", self._step)
        return self

    def __exit__(self, *_exc) -> None:
        self.let_go()
        event.remove(self._engine, "before_cursor_execute", self._step)
        event.remove(self._engine, "commit", self._step)

    def _step(self, *_args) -> None:
        self.steps += 1
        if self.steps == self._number:
            self.inside.set()
            await_only(asyncio.wait_for(self._proceed.wait(), WAIT_SECONDS))

    def let_go(self) -> None:
        self._proceed.set()

    async def until_it_stops(self, task: asyncio.Task) -> bool:
        stopped = asyncio.create_task(self.inside.wait())
        try:
            await asyncio.wait(
                {stopped, task}, timeout=WAIT_SECONDS, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            stopped.cancel()
        assert self.inside.is_set() or task.done(), "the pass neither stopped nor ended"
        return self.inside.is_set()


async def ended_or_blocked(task: asyncio.Task, sessions, application_name: str) -> None:
    async with asyncio.timeout(WAIT_SECONDS):
        while not task.done():
            async with sessions() as s:
                if await s.scalar(_WAITS_FOR_A_LOCK, {"app": application_name}):
                    return
            await asyncio.sleep(0.005)
