"""`herd_common.collector_off`, the one way a test runs code near the recursion limit
with the cyclic garbage collector off (issue #2036).

A gate run failed `test_every_defect_is_found_with_its_reason[deeply_nested]` in the
auth suite with no product change: the check drives ldap3's filter compiler to the
recursion limit, and pytest's own `sys.unraisablehook` was called twice there and
had no frame left to format what it was given (`RuntimeError: Failed to process
unraisable exception`). The log kept only that; a scratch reproduction that runs an
automatic collection there, over cyclic garbage whose finalizer calls a method, fails
the test with the same two lines. The first test here shows that hazard on its own,
so the second can show the helper closes it.

Every test here calls nothing but builtins at the frame next to the limit (a builtin
takes no frame), and hooks `sys.unraisablehook` with a list's `append`, a builtin, so
the report itself needs no frame either.
"""

from __future__ import annotations

import contextlib
import gc
import sys
import threading
import weakref

import pytest
from herd_common.collector_off import collector_off


class _AtTheLimit(Exception):
    pass


class _NeedsAFrame:
    """Garbage like an earlier test's: its finalizer calls a method, as a closed event
    loop's `__del__` calls `self.is_closed()`. Made with builtins only (no `__init__`)."""

    def __del__(self):
        self.method()

    def method(self):
        return None


class _Plain:
    """An object the collector counts. An empty list would not do: CPython reuses
    freed lists without counting them as allocations, so making new lists can leave
    the youngest generation's count, and so the collection, where it was."""


class _RaisesWhenFinalized:
    def __del__(self):
        raise ValueError("raised on purpose")


def _frames() -> int:
    frame, count = sys._getframe(), 0
    while frame is not None:
        frame, count = frame.f_back, count + 1
    return count


def _probe_at_the_limit(seen: list, left: list) -> None:
    """Recurse until a call is refused, then, in the frame next to the deepest one the
    interpreter allows, leave cyclic garbage whose finalizer needs a frame, lower the
    youngest generation's threshold to 1, and make new objects the collector counts:
    with the collector on, that runs a collection right there. Records whether the
    collector was on and whether the garbage was still waiting after the allocations.

    On the way down, a hundred frames under the limit, an object whose finalizer
    raises is dropped: reference counting finalizes it at once, which is the code under
    test setting off a finalizer of its own."""
    dropped: list[bool] = []

    def down():
        if not dropped and _frames() > sys.getrecursionlimit() - 100:
            dropped.append(True)
            _RaisesWhenFinalized()
        try:
            down()
        except RecursionError:
            raise _AtTheLimit from None
        except _AtTheLimit:
            # Builtins only from here: a builtin takes no frame.
            seen.append(gc.isenabled())
            garbage = _NeedsAFrame()
            garbage.cycle = garbage
            left.append(weakref.ref(garbage))
            del garbage
            thresholds = gc.get_threshold()
            gc.set_threshold(1)
            made: list[_Plain] = []
            while len(made) < 8:
                made.append(_Plain())
            gc.set_threshold(*thresholds)
            seen.append(left[0]() is not None)

    down()


@pytest.fixture
def reported(monkeypatch):
    seen: list = []
    monkeypatch.setattr(sys, "unraisablehook", seen.append)
    yield seen
    gc.enable()


def _reports(reported: list) -> list[tuple[type, str]]:
    return [(type(r.exc_value), str(r.exc_value)) for r in reported]


def test_without_it_a_collection_at_the_limit_runs_a_finalizer_with_no_frame(reported):
    """The hazard itself: with the collector on, the collection at the frame next to
    the limit runs the garbage's finalizer there, and its one method call is refused
    with RecursionError, reported as unraisable. This is what fails a test through
    pytest's hook, which needs frames of its own to format the report."""
    assert gc.isenabled()
    seen: list = []
    left: list = []
    _probe_at_the_limit(seen, left)
    assert seen == [True, False], "a collection ran there and took the garbage"
    assert _reports(reported) == [
        (ValueError, "raised on purpose"),
        (RecursionError, "maximum recursion depth exceeded"),
    ]
    assert gc.isenabled()


def test_a_call_at_the_recursion_limit_runs_no_collection_there(reported):
    """With the helper: the collector is off at the frame next to the limit, the
    garbage is still waiting after the allocations, and no finalizer ran there; the
    finalizer the code set off itself still reached `sys.unraisablehook`. The garbage
    is collected after the block, where its finalizer has frames, and reports nothing;
    the collector is on again and its thresholds are unchanged."""
    thresholds = gc.get_threshold()
    seen: list = []
    left: list = []
    with collector_off():
        _probe_at_the_limit(seen, left)
    assert seen == [False, True]
    assert _reports(reported) == [(ValueError, "raised on purpose")]
    assert gc.isenabled()
    assert gc.get_threshold() == thresholds
    gc.collect()
    assert left[0]() is None
    assert _reports(reported) == [(ValueError, "raised on purpose")]


def test_a_deep_call_in_another_thread_inside_the_block_runs_no_collection_there(reported):
    """The switch is process-wide: a call the block hands to a worker thread (a route
    that runs its check in one) and waits for is covered at that thread's limit too."""
    seen: list = []
    left: list = []
    with collector_off():
        worker = threading.Thread(target=_probe_at_the_limit, args=(seen, left))
        worker.start()
        worker.join()
    assert seen == [False, True]
    assert _reports(reported) == [(ValueError, "raised on purpose")]
    assert gc.isenabled()


class _EndsTheBlock(BaseException):
    """Not an Exception: the restore must hold however the block ends."""


def _end(how: str) -> None:
    if how == "raises":
        raise ValueError("the call failed")
    if how == "raises a BaseException":
        raise _EndsTheBlock()


def _expect(how: str):
    if how == "raises":
        return pytest.raises(ValueError, match="^the call failed$")
    if how == "raises a BaseException":
        return pytest.raises(_EndsTheBlock)
    return contextlib.nullcontext()


@pytest.mark.parametrize("how", ["returns", "raises", "raises a BaseException"])
@pytest.mark.parametrize("enabled_on_entry", [True, False], ids=["on", "off"])
@pytest.mark.parametrize(
    "inside",
    [None, gc.enable, gc.disable],
    ids=["leaves it", "turns it on", "turns it off"],
)
def test_the_collector_is_put_back_exactly_as_it_was(reported, enabled_on_entry, inside, how):
    """On entry the collector goes off; on exit it is on exactly when it was on at
    entry, whatever the block did to it and however the block ended (a return, an
    exception, a BaseException that is not an Exception, which propagates unchanged).
    The thresholds are never touched."""
    thresholds = gc.get_threshold()
    if enabled_on_entry:
        gc.enable()
    else:
        gc.disable()
    seen_inside: list[bool] = []
    try:
        with _expect(how):
            with collector_off():
                seen_inside.append(gc.isenabled())
                if inside is not None:
                    inside()
                _end(how)
        after = gc.isenabled()
    finally:
        gc.enable()
    assert seen_inside == [False]
    assert after is enabled_on_entry
    assert gc.get_threshold() == thresholds
    assert reported == []
