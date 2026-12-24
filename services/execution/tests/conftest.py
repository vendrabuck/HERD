"""Suite-wide guard: no driver call is made while its own session is in a transaction (issue
#2386, CFG-EXEC-24).

Every driver call, and every other wait on a driver's child (a dependency install, the
read of its config schema), reaches its worker thread through `asyncio.to_thread`. So each
test of this suite that drives anything, by whatever path, is also a test that the call
holds no pooled connection. SQLAlchemy reports every transaction a session begins; the
sessions judged are those whose transaction the calling task began, the test's own
included, since the code under test is handed them. A thread the test itself asks for is
not judged.

A test that breaks the rule fails when it ends, not inside the call: a wiring path takes an
exception out of a driver call for the driver's own failure, and would hide it. A test that
runs another replica's work inside this one's transaction runs it in a task of its own.

Its limit: it sees only what a test drives. `test_no_connection_held_while_a_driver_runs.py`
reads the source for the rest.
"""

import asyncio
import sys
import weakref

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session

# Each session that began a transaction, and the task it last began one in.
_began: "weakref.WeakKeyDictionary[Session, weakref.ref]" = weakref.WeakKeyDictionary()


def _this_task() -> asyncio.Task | None:
    try:
        return asyncio.current_task()
    except RuntimeError:  # a synchronous test: no loop runs
        return None


@event.listens_for(Session, "after_begin")
def _remember(session, transaction, connection):
    task = _this_task()
    if task is not None:
        _began[session] = weakref.ref(task)


@pytest.fixture(autouse=True)
def calls_made_in_a_transaction(monkeypatch):
    """Yields the names of the calls made so; the test fails when any is left at its end."""
    broken: list[str] = []
    real = asyncio.to_thread

    async def to_thread(func, /, *args, **kwargs):
        by_the_test = sys._getframe(1).f_globals.get("__name__", "").startswith("tests.")
        task = _this_task()
        mine = [s for s, began_in in _began.items() if began_in() is task]
        if not by_the_test and any(session.in_transaction() for session in mine):
            broken.append(getattr(func, "__name__", None) or repr(func))
        return await real(func, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", to_thread)
    yield broken
    assert broken == [], (
        "a session was in a transaction, and so held a pooled connection, while a worker "
        f"thread took {broken}: end it first (app.services.read_transaction)"
    )
