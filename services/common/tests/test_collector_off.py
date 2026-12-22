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

import asyncio
import contextlib
import gc
import sys
import threading
import weakref

import herd_common.collector_off as collector_off_module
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
    gc.collect()
    assert left[0]() is None
    assert _reports(reported) == [(ValueError, "raised on purpose")]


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
def test_a_lone_block_puts_the_collector_back_exactly_as_it_was(
    reported, enabled_on_entry, inside, how
):
    """With no other block open: on entry the collector goes off; on exit it is on
    exactly when it was on at entry, whatever the block did to it and however the
    block ended (a return, an exception, a BaseException that is not an Exception,
    which propagates unchanged). The thresholds are never touched."""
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


# Several blocks open at once. The switch is process-wide, so the helper counts the
# open blocks: the first entry records the state, every entry and every exit that
# leaves a block open turns the collector off, and the last exit puts it back as the
# first entry found it. Every wait below is on an event, never on time; the timeout
# only stops a hang.

_HANG = 60


def _set_collector(enabled: bool) -> None:
    if enabled:
        gc.enable()
    else:
        gc.disable()


class _HeldBlock:
    """A block held open in a thread of its own until told to close. `inside` runs in
    the block before it reports itself open; `raises` makes the block end with an
    exception, which the thread keeps for the test."""

    def __init__(self, inside=None, raises: bool = False):
        self._inside = inside
        self._raises = raises
        self._open = threading.Event()
        self._close = threading.Event()
        self.ended_with: list[BaseException] = []
        self._thread = threading.Thread(target=self._run)

    def _run(self) -> None:
        try:
            with collector_off():
                if self._inside is not None:
                    self._inside()
                self._open.set()
                if not self._close.wait(_HANG):
                    return
                if self._raises:
                    raise ValueError("the call failed")
        except ValueError as exc:
            self.ended_with.append(exc)

    def open(self) -> None:
        self._thread.start()
        assert self._open.wait(_HANG), "the block never opened"

    def close(self) -> None:
        self._close.set()
        self._thread.join(_HANG)
        assert not self._thread.is_alive(), "the block never closed"


@pytest.mark.parametrize("enabled_before", [True, False], ids=["on before", "off before"])
@pytest.mark.parametrize(
    "inside_second",
    [None, gc.enable, gc.disable],
    ids=["second leaves it", "second turns it on", "second turns it off"],
)
@pytest.mark.parametrize("first_to_close", ["first opened", "last opened"])
def test_two_threads_keep_it_off_until_the_last_block_closes(
    reported, enabled_before, inside_second, first_to_close
):
    """Two blocks in two threads, closed in either order: the collector is off while
    either is open (on only right after the second block's own `gc.enable()`, until
    the next exit), and the last exit puts it back as it was before the first entry."""
    thresholds = gc.get_threshold()
    seen: list[bool] = []
    _set_collector(enabled_before)
    try:
        first, second = _HeldBlock(), _HeldBlock(inside=inside_second)
        first.open()
        seen.append(gc.isenabled())
        second.open()
        seen.append(gc.isenabled())
        closes = [first, second] if first_to_close == "first opened" else [second, first]
        closes[0].close()
        seen.append(gc.isenabled())
        closes[1].close()
        seen.append(gc.isenabled())
    finally:
        gc.enable()
    assert seen == [False, inside_second is gc.enable, False, enabled_before]
    assert gc.get_threshold() == thresholds
    assert reported == []


@pytest.mark.parametrize("enabled_before", [True, False], ids=["on before", "off before"])
def test_an_exception_in_one_of_two_open_blocks_leaves_it_off_for_the_other(
    reported, enabled_before
):
    """The block opened first ends with an exception while the other is still open:
    the exception reaches its thread unchanged, the collector stays off for the other
    block, and the other block's exit puts it back."""
    seen: list[bool] = []
    _set_collector(enabled_before)
    try:
        failing, other = _HeldBlock(raises=True), _HeldBlock()
        failing.open()
        other.open()
        failing.close()
        seen.append(gc.isenabled())
        other.close()
        seen.append(gc.isenabled())
    finally:
        gc.enable()
    assert [str(exc) for exc in failing.ended_with] == ["the call failed"]
    assert other.ended_with == []
    assert seen == [False, enabled_before]
    assert reported == []


@pytest.mark.parametrize("first_to_close", ["first opened", "last opened"])
@pytest.mark.parametrize("enabled_before", [True, False], ids=["on before", "off before"])
def test_two_tasks_holding_the_block_across_an_await(reported, enabled_before, first_to_close):
    """Two asyncio tasks in one thread, each holding a block across an `await`, closed
    in either order: off while either is open, back as it was after the last."""
    seen: list[bool] = []

    async def hold(opened: asyncio.Event, close: asyncio.Event) -> None:
        with collector_off():
            opened.set()
            await close.wait()

    async def scenario() -> None:
        events = [(asyncio.Event(), asyncio.Event()) for _ in range(2)]
        tasks = []
        for opened, close in events:
            tasks.append(asyncio.create_task(hold(opened, close)))
            await asyncio.wait_for(opened.wait(), _HANG)
            seen.append(gc.isenabled())
        order = [0, 1] if first_to_close == "first opened" else [1, 0]
        for index in order:
            events[index][1].set()
            await asyncio.wait_for(tasks[index], _HANG)
            seen.append(gc.isenabled())

    _set_collector(enabled_before)
    try:
        asyncio.run(scenario())
    finally:
        after = gc.isenabled()
        gc.enable()
    assert seen == [False, False, False, enabled_before]
    assert after is enabled_before
    assert reported == []


@pytest.mark.parametrize("enabled_before", [True, False], ids=["on before", "off before"])
def test_nested_blocks_turn_it_off_again_after_an_enable_inside(reported, enabled_before):
    """Nesting in one thread: a `gc.enable()` in the outer block lasts until the inner
    entry turns the collector off; one in the inner block lasts until the inner exit
    turns it off again for the outer block; the outer exit puts it back as it was
    before the outer entry."""
    seen: list[bool] = []
    _set_collector(enabled_before)
    try:
        with collector_off():
            seen.append(gc.isenabled())
            gc.enable()
            with collector_off():
                seen.append(gc.isenabled())
                gc.enable()
                seen.append(gc.isenabled())
            seen.append(gc.isenabled())
        seen.append(gc.isenabled())
    finally:
        gc.enable()
    assert seen == [False, False, True, False, enabled_before]
    assert reported == []


class _GcWhoseFirstCallWaits:
    """Stands in for the `gc` module inside the helper: the first call of `name`
    signals that it started and waits until the test lets it go, so the test can try a
    second entry in the middle of the first block's entry (`isenabled`, its read of the
    switch) or of its exit (`enable`, its restore). Everything else is the real
    module."""

    def __init__(self, name: str):
        self.started = threading.Event()
        self.let_go = threading.Event()
        self._name = name
        self._calls = 0

    def __getattr__(self, name):
        real = getattr(gc, name)
        if name != self._name:
            return real

        def call():
            self._calls += 1
            if self._calls == 1:
                self.started.set()
                assert self.let_go.wait(_HANG)
            return real()

        return call


class _LockThatTellsWhenWaitedFor:
    """Stands in for the helper's lock and sets `someone_arrived` each time a block
    asks for it, before it waits; otherwise it is a plain lock."""

    def __init__(self):
        self._lock = threading.Lock()
        self.someone_arrived = threading.Event()

    def __enter__(self):
        self.someone_arrived.set()
        return self._lock.__enter__()

    def __exit__(self, *exc):
        return self._lock.__exit__(*exc)


@pytest.mark.parametrize("step", ["isenabled", "enable"], ids=["its entry", "its exit"])
def test_a_second_entry_waits_for_the_first_block_to_finish(reported, monkeypatch, step):
    """An entry or an exit is one step to every other block: while the first block is
    in the middle of its entry (reading the switch) or of its exit (counted out, about
    to turn the collector on), a second block in another thread does not get in; it
    waits for the lock. Without the lock on the entry, the second block would see no
    block open and record the switch itself; without it on the exit, the second would
    record a collector that is about to be turned on as off, and run with it on. The
    first block holds the lock until the test lets it go, so a second block inside
    before that is one the lock did not stop. The collector is off inside the second
    block and on after both."""
    fake_gc = _GcWhoseFirstCallWaits(step)
    lock = _LockThatTellsWhenWaitedFor()
    monkeypatch.setattr(collector_off_module, "gc", fake_gc)
    monkeypatch.setattr(collector_off_module, "_lock", lock)
    seen: list[tuple[bool, bool]] = []

    def first():
        with collector_off():
            pass

    def second():
        with collector_off():
            seen.append((fake_gc.let_go.is_set(), gc.isenabled()))
            lock.someone_arrived.set()

    gc.enable()
    one, two = threading.Thread(target=first), threading.Thread(target=second)
    try:
        one.start()
        assert fake_gc.started.wait(_HANG)
        lock.someone_arrived.clear()
        two.start()
        # The second block either asks for the lock (and waits there) or, with no
        # lock, gets inside; either sets the event, so no outcome waits on time.
        assert lock.someone_arrived.wait(_HANG)
        fake_gc.let_go.set()
        two.join(_HANG)
        one.join(_HANG)
        assert not one.is_alive() and not two.is_alive()
        after = gc.isenabled()
    finally:
        fake_gc.let_go.set()
        gc.enable()
    assert seen == [(True, False)]
    assert after is True
    assert reported == []
