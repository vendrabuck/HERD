"""The depth helpers of tests/_json_depth.py do what the depth tests rely on."""

import json
import os
import threading
import time

import pytest

from tests import _json_depth
from tests._json_depth import (
    MAX_STACK_TRIES,
    deep_array,
    deep_object,
    in_a_thread_with_a_fixed_stack,
    past_the_parser_here,
    refused_depth,
    thread_stack_bytes,
)


@pytest.mark.parametrize("build", [deep_object, deep_array], ids=["object", "array"])
def test_the_depth_found_is_the_edge_and_the_document_built_is_past_it(build):
    """At the depth found `json.loads` refuses the shape and one level shallower it
    parses, in the same thread; the document built is refused there too."""

    def check() -> None:
        depth = refused_depth(build)
        with pytest.raises(RecursionError):
            json.loads(build(depth))
        json.loads(build(depth - 1))
        with pytest.raises(RecursionError):
            json.loads(past_the_parser_here(build))
        assert len(past_the_parser_here(build, at_least=3 * depth)) >= 6 * depth

    in_a_thread_with_a_fixed_stack(check)


def _start_a_held_thread(stack_bytes: int) -> tuple[threading.Thread, threading.Event, int]:
    """Start a thread asked for a `stack_bytes` stack that waits for the event returned;
    return the thread, the event, and the stack size the thread reports."""
    release = threading.Event()
    reported = threading.Event()
    sizes: list[int | None] = []

    def run() -> None:
        try:
            sizes.append(thread_stack_bytes())
        finally:
            reported.set()
        release.wait()

    previous = threading.stack_size(stack_bytes)
    try:
        thread = threading.Thread(target=run)
        thread.start()
    finally:
        threading.stack_size(previous)
    reported.wait()
    assert sizes and sizes[0] is not None, "the thread could not read its stack size"
    return thread, release, sizes[0]


def _end(thread: threading.Thread, release: threading.Event) -> None:
    """Release `thread` and wait until the kernel has removed it from
    /proc/self/task. glibc hands a cached stack out again only once its thread's id is
    cleared, which the kernel does before it removes the thread from /proc; on 3.12,
    which detaches its threads, `join` can return while the thread is still exiting."""
    release.set()
    thread.join()
    task = f"/proc/self/task/{thread.native_id}"
    for _ in range(10_000):
        if not os.path.exists(task):
            return
        time.sleep(0.001)
    raise AssertionError(f"thread {thread.native_id} still in /proc/self/task")


def _leave_a_free_stack_newest_in_the_cache(stack_bytes: int) -> None:
    """Leave a free stack of exactly `stack_bytes` as the newest in glibc's stack cache,
    whatever the cache held before. Threads asked for `stack_bytes` are started and held
    until one reports exactly that size (each larger cached stack an earlier one took
    stays taken, so a later one cannot get it). The larger ones end first, then the
    exact one, each waited for until the kernel has removed it. When the cache passes
    its size limit (40 MiB by default) glibc frees its oldest free stacks first, and
    one stack of `stack_bytes` is under that limit, so this one stays."""
    held: list[tuple[threading.Thread, threading.Event]] = []
    try:
        for _ in range(MAX_STACK_TRIES):
            thread, release, size = _start_a_held_thread(stack_bytes)
            held.append((thread, release))
            if size == stack_bytes:
                return
        raise AssertionError(f"no thread got a {stack_bytes}-byte stack in {MAX_STACK_TRIES}")
    finally:
        for thread, release in held:  # in start order: the exact one, if any, is last
            _end(thread, release)


def test_the_check_runs_in_a_thread_whose_stack_is_the_size_asked_for(monkeypatch):
    """Whatever glibc's stack cache holds when the test starts, the check runs on a stack
    of exactly the size asked although the first thread started gets a larger one
    (issue #1895). glibc hands a new thread a free cached stack of exactly the size
    asked if it has one, else the smallest free one at least that size and at most
    about four times it, else a new one. The size asked is one no other test asks for,
    so no stack of it is cached; a free stack of twice that size is left newest in the
    cache first, so the first thread started gets a cached stack larger than asked, and
    the test asserts that it did before it asserts where the check ran. Mutation:
    running the check in the first thread started, whatever its stack, runs it on that
    larger stack."""
    if thread_stack_bytes() is None:
        pytest.skip("the C library is not glibc: no stack cache to defeat, no size to read")
    if not os.path.isdir("/proc/self/task"):
        pytest.skip("no /proc/self/task: no way to wait until a thread's stack is free")
    asked = 6 * 1024 * 1024 + 64 * 1024
    _leave_a_free_stack_newest_in_the_cache(2 * asked)

    reported: list[int | None] = []

    def recorded() -> int | None:
        size = thread_stack_bytes()
        reported.append(size)
        return size

    monkeypatch.setattr(_json_depth, "thread_stack_bytes", recorded)
    monkeypatch.setattr(_json_depth, "STACK_BYTES", asked)
    ran_on = in_a_thread_with_a_fixed_stack(thread_stack_bytes)

    assert reported[0] > asked, f"the first thread got {reported[0]} bytes: nothing tested"
    assert ran_on == asked
