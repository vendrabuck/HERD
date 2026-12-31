"""Suite-wide guard: the service waits for nothing with a transaction open (issue #2557,
AI-POOL-1), and the settings and clock every test needs.

Each test of this suite in which product code asks the model or sends a request is also a
test that no session is in a transaction then. SQLAlchemy reports every transaction a
session begins; the ones judged at a wait are those begun in the context the wait runs in,
or in one it was started from, so a turn's task is judged with its request's session.

A test that breaks the rule fails when it ends, not inside the call: the service takes many
an exception there for the peer's or the model's own failure, and would hide it.

Its limits: it sees only what a test drives, and only at `httpx.AsyncClient.send` and
AIClient's two ways to its provider. A test that puts its own object in the place of
AIClient, or of a function that sends, is not judged for that wait. A test's own session,
open around a call, is judged like the service's. `tests/unit/test_ai_no_wait_in_a_transaction.py`
reads the source for the waits no test drives.
"""

import contextvars
import os
import weakref

import httpx
import pytest
from herd_common import device_config
from sqlalchemy import event
from sqlalchemy.orm import Session

os.environ.setdefault(
    "SECRET_KEY", "3fcbb4bf16b0e162be24d2eb59065316c1e84194669ebf9270203280b18e18f7"
)
os.environ.setdefault("ALGORITHM", "HS256")
os.environ.setdefault("CORS_ORIGINS", "")


def _still_clock() -> float:
    """A reading far along (2**30 seconds, exact): a deadline that is not counted
    from the start of the judgment or the read is already past."""
    return 2.0**30


@pytest.fixture(autouse=True)
def _schema_clocks_stand_still(monkeypatch):
    """Every judgment of a configuration in this suite reads a
    processor-time clock that stands still (`device_config._cpu_clock` and
    `_read_cpu_clock`), so no test's outcome depends on how fast the host runs: a
    judgment ends at its step budget, its cap on errors, or its cap on one match,
    never at a ceiling. A test of a ceiling patches one of the two names with a clock
    of its own; the fixture runs first, so the test's own clock is the one read."""
    monkeypatch.setattr(device_config, "_cpu_clock", _still_clock)
    monkeypatch.setattr(device_config, "_read_cpu_clock", _still_clock)


# The sessions that began a transaction in this context, or in the one it was copied from.
_began: contextvars.ContextVar[tuple] = contextvars.ContextVar("_began", default=())


@event.listens_for(Session, "after_begin")
def _remember(session, transaction, connection):
    known = [ref for ref in _began.get() if ref() is not None and ref() is not session]
    _began.set((*known, weakref.ref(session)))


def _in_a_transaction() -> bool:
    return any(session.in_transaction() for ref in _began.get() if (session := ref()))


@pytest.fixture(autouse=True)
def waits_made_in_a_transaction(monkeypatch):
    """Yields the names of the waits made so; the test fails when any is left at its end."""
    from app.services.ai_client import AIClient

    broken: list[str] = []
    send, call = httpx.AsyncClient.send, AIClient._call_provider
    turn_events = AIClient._turn_events

    async def judged_send(self, request, **kwargs):
        # A request to the app itself is the test's.
        if not isinstance(self._transport, httpx.ASGITransport) and _in_a_transaction():
            broken.append(f"{request.method} {request.url.path}")
        return await send(self, request, **kwargs)

    async def judged_call(self, **kwargs):
        if _in_a_transaction():
            broken.append("a model call")
        return await call(self, **kwargs)

    def judged_turn_events(self, **kwargs):
        if _in_a_transaction():
            broken.append("an assistant turn")
        return turn_events(self, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", judged_send)
    monkeypatch.setattr(AIClient, "_call_provider", judged_call)
    monkeypatch.setattr(AIClient, "_turn_events", judged_turn_events)
    yield broken
    assert broken == [], (
        "a session was in a transaction, and so held a pooled connection, during "
        f"{broken}: end it first (herd_common.read_transaction)"
    )
