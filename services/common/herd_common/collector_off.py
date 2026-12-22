"""The ONE way a test runs code near the recursion limit with the collector off (#2036).

Test support, not runtime code: only tests import it, and it imports nothing from
pytest, so the runtime package gains no test dependency (the same footing as
`herd_common.pg_live_suite`). Every service's tests can import it, the config
service's included, since all of them run in the workspace environment.

Why. An automatic cyclic collection runs the finalizers of whatever garbage is
waiting, earlier tests' leftovers included, in the frame whose bytecode runs when it
starts (since Python 3.12, soon after the allocation that called for it). When that
frame is a few frames under the interpreter's recursion limit, such a
finalizer (a closed event loop's `__del__` calls a method, a `ResourceWarning` goes
through the warnings machinery) raises `RecursionError`, and pytest's
`sys.unraisablehook` either reports it or, with no frame left to format it, fails
itself with `RuntimeError: Failed to process unraisable exception`. Either way the
root `filterwarnings = ["error"]` fails a test that found no defect, at random,
depending on what garbage the tests before it left and when the collector ran.

Use it around the call that drives code to the limit, and around nothing more:

    with collector_off():
        problem = ldap_service.user_filter_problem(DEEP_TEMPLATE)

The collector's switch is process-wide, so the helper keeps one process-wide count
of open blocks, behind a lock, and the rule is stated over all of them, in every
thread and every asyncio task:

- The entry that opens the first block records whether the collector is on, and
  every entry turns it off.
- Every exit that leaves another block open turns it off again.
- The exit that closes the last open block puts it back as the first entry found
  it: on if it was on, off if it was off, however that block ends (a return, an
  exception, a BaseException).

So the collector is off whenever a block is open, except after code calls
`gc.enable()` itself while one is: it is then on until the next entry or exit of
any block turns it off. Nothing a block does to the switch survives the last exit,
and neither does a change made outside the blocks while one is open. With one
block, that is the block putting the collector back exactly as it was. Blocks may
nest and may close in any order (two threads, or two tasks each holding a block
across an `await`); a block held by a suspended generator keeps the collector off
until the generator is closed, and one held by a generator or task that was abandoned
in a reference cycle keeps it off for good, since only the collector would free it.
The lock is not re-entrant: a signal handler or a finalizer that opens a block while
its own thread is inside an entry or an exit waits forever. The thresholds are not
touched, and an explicit `gc.collect()` inside a block still collects: only automatic
collections stop.

Reference counting still runs, so a finalizer the code under test sets off itself
still runs where it is dropped, and its exception still reaches
`sys.unraisablehook`; cyclic garbage waits for the first collection after the
block, which runs where frames are plentiful. Because the switch is process-wide, a
deep call the block hands to another thread (a route that checks in a worker
thread) is covered too, as long as the thread's deep work ends before the block
does.

The schema judgments get it from an autouse fixture in each suite that judges
(`_judgments_run_with_the_collector_off`, which wraps
`jsonschema.exceptions.best_match` with this helper); every other test that drives
code to the limit opens the block itself (docs/specs/TESTING.md, "Unit-test harnesses
and conventions").
"""

from __future__ import annotations

import gc
import threading
from collections.abc import Iterator
from contextlib import contextmanager

# The open blocks, counted across every thread and task, and whether the collector
# was on when the first of them opened. Both change only under the lock, together
# with the switch itself, so an entry or an exit is one step to every other block.
_lock = threading.Lock()
_open_blocks = 0
_on_at_first_entry = False


@contextmanager
def collector_off() -> Iterator[None]:
    """Run the block with the cyclic garbage collector off; the last open block to
    close puts it back as the first one found it."""
    global _open_blocks, _on_at_first_entry
    with _lock:
        if _open_blocks == 0:
            _on_at_first_entry = gc.isenabled()
        _open_blocks += 1
        gc.disable()
    try:
        yield
    finally:
        with _lock:
            _open_blocks -= 1
            if _open_blocks == 0 and _on_at_first_entry:
                gc.enable()
            else:
                gc.disable()
