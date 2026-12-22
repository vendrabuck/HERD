"""The ONE way a test runs code near the recursion limit with the collector off (#2036).

Test support, not runtime code: only tests import it, and it imports nothing from
pytest, so the runtime package gains no test dependency (the same footing as
`herd_common.pg_live_suite`). Every service's tests can import it, the config
service's included, since all of them run in the workspace environment.

Why. An automatic cyclic collection runs the finalizers of whatever garbage is
waiting, earlier tests' leftovers included, in the frame that happens to allocate.
When that frame is a few frames under the interpreter's recursion limit, such a
finalizer (a closed event loop's `__del__` calls a method, a `ResourceWarning` goes
through the warnings machinery) raises `RecursionError`, and pytest's
`sys.unraisablehook` either reports it or, with no frame left to format it, fails
itself with `RuntimeError: Failed to process unraisable exception`. Either way the
root `filterwarnings = ["error"]` fails a test that found no defect, at random,
depending on what garbage the tests before it left and when the collector ran.

Use it around the call that drives code to the limit, and around nothing more:

    with collector_off():
        problem = ldap_service.user_filter_problem(DEEP_TEMPLATE)

The collector is off for the block and put back exactly as it was when the block
ends, however it ends: on if it was on, off if it was off, whatever the block did to
it. The thresholds are not touched. Reference counting still runs, so a finalizer
the code under test sets off itself still runs where it is dropped, and its exception
still reaches `sys.unraisablehook`; cyclic garbage waits for the first collection
after the block, which runs where frames are plentiful. The switch is process-wide,
so a deep call the block hands to another thread (a route that checks in a worker
thread) is covered too, as long as it ends before the block does.

The schema judgments get it from an autouse fixture in each suite that judges
(`_judgments_run_with_the_collector_off`, which wraps
`jsonschema.exceptions.best_match` with this helper); every other test that drives
code to the limit opens the block itself (docs/specs/TESTING.md, "Unit-test harnesses
and conventions").
"""

from __future__ import annotations

import gc
from collections.abc import Iterator
from contextlib import contextmanager


@contextmanager
def collector_off() -> Iterator[None]:
    """Run the block with the cyclic garbage collector off; restore it as it was."""
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was_enabled:
            gc.enable()
        else:
            gc.disable()
