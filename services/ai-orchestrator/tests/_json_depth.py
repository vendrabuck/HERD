"""Documents nested past what `json.loads` can read, at a depth found where the test
runs, never a constant (docs/specs/TESTING.md, the rule from issue #1487).

Where `json.loads` refuses a nested document is the interpreter's. Python 3.12 and 3.13
count nesting against a fixed limit (about 10,000 levels); 3.14 checks the real C
stack, so its depth moves with the build, the stack size, and how deep in the stack
the parse runs: 3.14.3 parses an object nested 20,000 deep in an 8 MiB stack, and an
array nested 100,000 deep with `ulimit -s unlimited`. A test that hardcoded either
depth failed on 3.14, or passed there for another reason.

`refused_depth` searches for the shallowest depth `json.loads` refuses with
RecursionError in the calling thread, at the caller's own place in its stack, and
`past_the_parser_here` builds a document twice that deep and checks that the parser
refuses it there. A test calls them in the thread the product's parse runs in, from a
frame no deeper than that parse, so the product refuses the document too: on 3.14 a
deeper parse has less stack left, and twice the depth leaves room for the frames
between the two places.

`in_a_thread_with_a_fixed_stack` runs a check in a thread whose stack is `STACK_BYTES`,
read back from the C library, so neither `ulimit -s` nor a larger stack glibc hands out
from its cache can move a depth (issue #1895; the pattern of
`services/auth/tests/test_oidc_service.py`). A product parse that runs on the event
loop's thread or in a worker thread the test does not start is searched for in that
thread, or in one started the same way.

Limits. A worker thread searched in is not the worker the product's parse runs in, and
glibc can hand either a larger cached stack, so a test that searches so also asserts
an outcome only a refused parse gives (the raw text back, never the printed one).
Searched on the main thread of 3.14 with `ulimit -s unlimited`, no depth within
`DEEPEST_SEARCHED` is refused, and the search fails with `json.loads parsed every depth
searched`: there is no document there that a test could hand the product as one past
the parser.
"""

from __future__ import annotations

import ctypes
import json
import platform
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

STACK_BYTES = 8 * 1024 * 1024
# The deepest nesting the search tries: far above any depth an 8 MiB stack reaches on
# the interpreters measured (about 52,000 for an object on 3.14.3), so reaching it
# means `json.loads` stopped refusing deep documents here (3.14 with an unlimited
# stack does), and the search fails instead of going further.
DEEPEST_SEARCHED = 2_048_000
# The most threads `in_a_thread_with_a_fixed_stack` starts for one check. Each whose
# stack is larger than asked is held until the check ends, so the C library cannot
# hand that stack out again.
MAX_STACK_TRIES = 32


def deep_object(depth: int) -> str:
    """JSON text of objects nested `depth` deep, built as text."""
    return '{"k":' * depth + "{}" + "}" * depth


def deep_array(depth: int) -> bytes:
    """JSON bytes of arrays nested `depth` deep."""
    return b"[" * depth + b"]" * depth


def _refused(document: str | bytes) -> bool:
    try:
        json.loads(document)
    except RecursionError:
        return True
    return False


def refused_depth(build: Callable[[int], str | bytes]) -> int:
    """The shallowest depth at which `json.loads` raises RecursionError for `build`'s
    shape, here: double until it refuses, then bisect."""
    fits, too_deep = 0, 1_000
    while not _refused(build(too_deep)):
        fits, too_deep = too_deep, too_deep * 2
        assert too_deep <= DEEPEST_SEARCHED, "json.loads parsed every depth searched"
    while too_deep - fits > 1:
        middle = (fits + too_deep) // 2
        if _refused(build(middle)):
            too_deep = middle
        else:
            fits = middle
    return too_deep


def past_the_parser_here(build: Callable[[int], Any], at_least: int = 0) -> Any:
    """`build`'s shape at twice the shallowest depth `json.loads` refuses here, or at
    `at_least` levels if that is deeper, checked to be refused here."""
    document = build(max(2 * refused_depth(build), at_least))
    assert _refused(document), "json.loads read the document built past it"
    return document


def thread_stack_bytes() -> int | None:
    """The calling thread's stack size as the C library reports it
    (`pthread_getattr_np`, the call CPython 3.14 sizes its stack check from), or None
    where the C library is not glibc or has no such call."""
    if platform.libc_ver()[0] != "glibc":
        return None
    libc = ctypes.CDLL(None)
    getattr_np = getattr(libc, "pthread_getattr_np", None)
    if getattr_np is None:
        return None
    libc.pthread_self.restype = ctypes.c_ulong
    getattr_np.argtypes = [ctypes.c_ulong, ctypes.c_void_p]
    attr = ctypes.create_string_buffer(256)  # pthread_attr_t is 56 or 64 bytes
    assert getattr_np(libc.pthread_self(), attr) == 0
    try:
        size = ctypes.c_size_t()
        assert libc.pthread_attr_getstacksize(attr, ctypes.byref(size)) == 0
        return size.value
    finally:
        libc.pthread_attr_destroy(attr)


@dataclass
class _StackTry:
    decided: threading.Event = field(default_factory=threading.Event)
    fits: bool = False
    results: list = field(default_factory=list)
    raised: list = field(default_factory=list)


def _start_with_a_fixed_stack(
    check: Callable[[], Any], release: threading.Event, stack_bytes: int
) -> tuple[threading.Thread, _StackTry]:
    """Start a thread asked for a `stack_bytes` stack. If it got that stack it runs
    `check()`; if not, it waits for `release` without running anything."""
    attempt = _StackTry()

    def run() -> None:
        try:
            size = thread_stack_bytes()
            attempt.fits = size is None or size == stack_bytes
        except BaseException as exc:  # handed back to the test's own thread
            attempt.raised.append(exc)
        attempt.decided.set()
        if attempt.raised:
            return
        if not attempt.fits:
            release.wait()
            return
        try:
            attempt.results.append(check())
        except BaseException as exc:  # handed back to the test's own thread
            attempt.raised.append(exc)

    previous = threading.stack_size(stack_bytes)
    try:
        thread = threading.Thread(target=run)
        thread.start()
    finally:
        threading.stack_size(previous)
    attempt.decided.wait()
    return thread, attempt


def in_a_thread_with_a_fixed_stack(check: Callable[[], Any]) -> Any:
    """Run `check()` in a thread whose stack is `STACK_BYTES` and return its result;
    re-raise what it raised. A thread the C library gave a larger stack runs nothing
    and is held until the check ends, and another is started."""
    stack_bytes = STACK_BYTES
    release = threading.Event()
    held: list[threading.Thread] = []
    try:
        for _ in range(MAX_STACK_TRIES):
            thread, attempt = _start_with_a_fixed_stack(check, release, stack_bytes)
            if not attempt.fits and not attempt.raised:
                held.append(thread)
                continue
            thread.join()
            if attempt.raised:
                raise attempt.raised[0]
            return attempt.results[0]
        raise AssertionError(f"no thread got a {stack_bytes}-byte stack in {MAX_STACK_TRIES}")
    finally:
        release.set()
        for thread in held:
            thread.join()


def in_a_default_thread(check: Callable[[], Any]) -> Any:
    """Run `check()` in a thread started with the default stack size, as the event
    loop's default executor starts its workers; re-raise what it raised."""
    results: list = []
    raised: list = []

    def run() -> None:
        try:
            results.append(check())
        except BaseException as exc:  # handed back to the test's own thread
            raised.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    thread.join()
    if raised:
        raise raised[0]
    return results[0]
