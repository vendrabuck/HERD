"""Suite-wide guard: no driver call is made while its own session is in a transaction (issue
#2386, CFG-EXEC-24).

Every driver call, and every other wait on a driver's child (a dependency install, the
read of its config schema), reaches its worker thread through `asyncio.to_thread`. So each
test of this suite in which product code calls that is also a test that the call is made
in no transaction. SQLAlchemy reports every transaction a session begins; the sessions
judged are those whose transaction the calling task began, the test's own included, since
the code under test is handed them. A thread the test itself asks for is not judged.

A test that breaks the rule fails when it ends, not inside the call: a wiring path takes an
exception out of a driver call for the driver's own failure, and would hide it. A test that
runs another replica's work inside this one's transaction runs it in a task of its own.

Its limits: it sees only what a test drives, and only at `asyncio.to_thread`. A test that
replaces that function, or one between it and the caller (`_run_driver_with_retry`,
`_run_sandbox`), is not judged for the call, nor is anything after a test's own
`monkeypatch.undo()`. Three things the product does not do today would pass unseen: asking
for the thread in another task than the one that began the transaction, `run_in_executor`,
and holding a pooled connection taken from the engine without a session.
`test_no_connection_held_while_a_driver_runs.py` reads the source for the calls no test
drives.
"""

import asyncio
import sys
import weakref
from unittest.mock import AsyncMock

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
        f"thread took {broken}: end it first (herd_common.read_transaction)"
    )


@pytest.fixture
def real_instance_request_close():
    """A test that asks for this one reaches the real close of a request in inventory."""


@pytest.fixture(autouse=True)
def _inventory_has_no_unrecorded_device(request, monkeypatch):
    """A teardown of a row that names no device asks inventory for one (DYN-DESTROY-18).
    Here inventory answers that there is none, unless a test takes
    `real_instance_request_close` or sets its own answer."""
    if "real_instance_request_close" not in request.fixturenames:
        monkeypatch.setattr(
            "app.services.instance_device.close_instance_request", AsyncMock(return_value=None)
        )
