#!/usr/bin/env python3
"""Standalone subprocess entry point for driver execution.

Usage:
    python -I -B _runner.py <driver_path> <action> <context_json_file> [method_kwargs_json_file]

Loads driver.py from driver_path, instantiates Driver(context), calls the
requested method, and writes the JSON result to stdout. Exits 0 on success,
1 on failure.

The answer channel (issue #1701): stdout carries the runner's answer and
nothing else. Before any driver code loads, `_claim_answer_channel` keeps the
real stdout on a descriptor of its own and points descriptor 1, and
`sys.stdout`, at stderr. Whatever the driver, a library it calls, a thread it
starts, or a process it starts writes to stdout therefore lands on stderr, and
stdout carries one of two things: the value the method returned, as one JSON
document, or, when the method raised, the runner's failure answer
(`_failure_answer`), the marker followed by one JSON object, which is never
itself a JSON document. Stderr is shared
with the driver, its threads, and every process it starts, so nothing the
parent decides on travels there. Every ending leaves the same way (`_entry`):
the threading exit hooks and the exit callbacks run once, one garbage collection
runs, the streams are flushed (`_wind_down`), and the process ends with
`os._exit`, never through interpreter shutdown, so no driver thread decides how
or when it ends.

method_kwargs_json_file is the optional path of a JSON file holding the keyword
arguments to pass to the driver method (e.g. {"port_a": "0/0/1", "port_b":
"0/0/2"} for L1 or {"port": "eth1", "vlan_id": 100, "tag": "tagged"} for L2).
The arguments are read from a file, never taken from the command line, for the
same reason the context is: argv is readable by every process in the container.
"""

import _thread
import atexit
import contextlib
import errno
import gc
import importlib.util
import json
import os
import sys
import threading

# The two lists of exit callbacks interpreter shutdown runs, in its order. First
# the threading exit hooks, which `threading._shutdown` runs: `concurrent.futures`
# registers one per executor kind, which tells the executor's workers to stop once
# their queue is empty and joins them. Then the `atexit` handlers, and through them
# every `weakref.finalize` callback still pending (a module-level
# `tempfile.TemporaryDirectory` removes its directory this way),
# `logging.shutdown`, and multiprocessing's join of its child processes. The
# runner ends with `os._exit`, which runs neither list, so `_run_exit_callbacks`
# runs both. Both are private names of the standard library, bound here, at
# import, so an interpreter without either one fails every call at start instead
# of skipping the cleanup in silence.
_threading_exit_hooks = threading._threading_atexits
_run_atexit_callbacks = atexit._run_exitfuncs

# The thread primitives `_thread_start_refused` uses, bound here, before any driver
# code loads, so a driver that rebinds names in `threading` or `_thread` cannot
# change what the probe starts.
_start_probe_thread = _thread.start_new_thread
_allocate_probe_lock = _thread.allocate_lock

# How long `_thread_start_refused` waits for a probe thread that did start to finish.
# It only releases a lock, so the wait ends at once unless the process is starved.
_PROBE_WAIT_SECONDS = 5.0

# How many exceptions `_limit_refusal_candidate` reads in one chain, the exception
# itself included; a longer chain is read no further.
_CHAIN_READ_MAX = 32

# Make the runner's own directory importable, for `import _rlimits` below and
# so loaded drivers can do `from driver_transcript import record_command`. The
# sandbox starts this script with `-I` (issue #1180), which implies `-P`: Python
# does NOT put the script directory on sys.path, so this insert is load-bearing,
# not defensive. It stays at the front, ahead of the package directory that
# _put_package_on_path adds later, so `_rlimits` and `driver_transcript` always
# resolve to the runner's own siblings, never to a package file of that name.
_RUNNER_DIR = os.path.dirname(os.path.abspath(__file__))
if _RUNNER_DIR not in sys.path:
    sys.path.insert(0, _RUNNER_DIR)


def _put_package_on_path(driver_path: str) -> None:
    """Make the driver package (and its vendored `_deps`) importable.

    Called from main() only AFTER the resource limits are applied. Invariant
    (issue #1180): nothing under the package directory is importable until the
    caps are in force. The child starts in isolated mode (`-I`), so no package
    file runs at interpreter startup (a package `sitecustomize.py` is never
    found) and none can shadow a module the runner imports before this call:
    the standard library `json` imported at the top of this file is cached in
    sys.modules, so a package `json.py` never replaces it, for the runner or
    for the driver.

    The order a driver sees is the one PYTHONPATH used to give it: the runner
    directory, then the package directory, then `_deps` (when it exists, the
    same existence test the parent uses), then the standard library and
    site-packages. So a package module still shadows a standard library module
    the runner has not imported, exactly as before, but only once the caps
    apply.
    """
    entries = [driver_path]
    deps_dir = os.path.join(driver_path, "_deps")
    if os.path.exists(deps_dir):
        entries.append(deps_dir)
    at = sys.path.index(_RUNNER_DIR) + 1 if _RUNNER_DIR in sys.path else 0
    sys.path[at:at] = entries


def main():
    """Run the requested action and return its answer, the value to send on stdout.

    Writes nothing to stdout itself: `_entry` encodes the returned value and
    writes it to the answer channel, so this function can also be called in
    process.
    """
    if len(sys.argv) < 4:
        print(
            "Usage: _runner.py <driver_path> <action> <context_file> [method_kwargs_file]",
            file=sys.stderr,
        )
        sys.exit(1)

    # Apply the POSIX resource caps the parent handed down BEFORE importing or
    # running any driver code, so a memory- or CPU-abusing driver is still bound
    # by RLIMIT_AS/RLIMIT_CPU/RLIMIT_NOFILE, and by RLIMIT_NPROC when it is set
    # (off by default; the container's process limit bounds the processes and
    # threads instead, issue #1747). These were historically
    # applied via subprocess preexec_fn, but CPython documents preexec_fn as not
    # thread-safe (the child runs Python between fork and exec and can deadlock
    # on a lock held by another thread at fork time). Driver execution now runs
    # under asyncio.to_thread, so multiple threads fork concurrently; applying
    # the identical caps here in the child sidesteps the fork-safety hazard (#307).
    _rlimits_json = os.environ.get("HERD_SANDBOX_RLIMITS")
    if _rlimits_json:
        import _rlimits

        _rlimits.apply_rlimits(json.loads(_rlimits_json))

    driver_path = sys.argv[1]
    # Only now, with the caps applied, does the package become importable. The
    # order is load-bearing: `_rlimits` imports `resource` lazily, inside
    # apply_rlimits, so `resource` must resolve before the package is on the
    # path; a package `resource.py` found first would make that import fail and
    # leave every limit off.
    _put_package_on_path(driver_path)
    action = sys.argv[2]
    context_file = sys.argv[3]
    method_kwargs = {}
    if len(sys.argv) > 4:
        with open(sys.argv[4]) as f:
            method_kwargs = json.load(f)

    # Load context from temp file
    with open(context_file) as f:
        context = json.load(f)

    # Load driver.py
    driver_py = f"{driver_path}/driver.py"
    spec = importlib.util.spec_from_file_location("driver", driver_py)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    # Sentinel action: read the driver's published config schema WITHOUT
    # instantiating Driver(context). config_schema() is a classmethod that
    # describes the driver class, not a device session, so it must not require
    # live credentials. Some drivers' __init__ reads context["HERD_ip_address"]
    # and would crash here; calling on the class object sidesteps that.
    if action == "__config_schema__":
        fn = getattr(module.Driver, "config_schema", None)
        result = {"has_schema": False, "schema": None}
        if callable(fn):
            schema = fn()  # classmethod: no instance, no context
            result = {"has_schema": True, "schema": schema}
        return result

    # Instantiate Driver
    driver = module.Driver(context)

    # Call the requested method
    method = getattr(driver, action)
    if method_kwargs:
        return method(**method_kwargs)
    return method()


def _claim_answer_channel() -> int:
    """Keep the real stdout for the answer and point stdout at stderr (issue #1701).

    Returns a new descriptor on the real stdout, the only place the answer is
    written. Descriptor 1 then becomes a copy of descriptor 2, so a write to
    descriptor 1 by the driver, a C extension, or any process the driver
    starts (which inherits descriptors 1 and 2) reaches stderr. `sys.stdout`
    is rebound to the `sys.stderr` object itself, so text written through
    either one shares one buffer and reaches stderr in the order it was
    written. `os.dup` makes the answer descriptor non-inheritable (PEP 446): a
    program the driver executes does not receive it. A process the driver
    forks without executing a program (multiprocessing's fork start method)
    still holds a copy, as it holds every descriptor of its parent; nothing in
    the runner writes to that copy.

    Must run before any driver code or package path is loaded, which is why
    `_entry` calls it before `main`.
    """
    sys.stdout.flush()
    answer_fd = os.dup(1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    return answer_fd


def _encode_answer(result) -> bytes:
    """The bytes of the answer: one JSON document and a newline.

    `default=str` turns a value JSON cannot hold into its string form, as it
    always has. A value it still cannot encode (a circular reference) raises
    here, before anything is written, so it is reported as a failure and never
    as half an answer.
    """
    return (json.dumps(result, default=str) + "\n").encode("utf-8")


def _write_answer(answer_fd: int, data: bytes) -> None:
    """Write `data` to the answer descriptor, all of it, and close the descriptor.

    `os.write` may write less than asked; the loop writes the rest. Closing
    the descriptor ends the parent's read of stdout as soon as no other process
    holds a copy.
    """
    view = memoryview(data)
    try:
        while view:
            written = os.write(answer_fd, view)
            view = view[written:]
    finally:
        os.close(answer_fd)


# The first bytes of every failure answer (`_failure_answer`). No JSON text starts
# with `#`, so no value a driver method returns can be encoded as a failure answer,
# and a failure answer is never one JSON document: the parent tells the two kinds
# apart by this marker alone, whatever the driver returned. The parent holds the
# same text as `driver_sandbox.FAILURE_ANSWER_MARKER`.
FAILURE_ANSWER_MARKER = "#driver-raised "


def _limit_refusal_candidate(exc: BaseException) -> bool:
    """Whether `exc`, or an exception it was raised from or while handling, is of
    the kind a limit on starting a thread or a process raises (issue #1747).

    Two kinds, told apart by class and errno, never by the message: exactly
    `RuntimeError` (what `threading.Thread.start` and `_thread.start_new_thread`
    raise when the thread cannot be created; it carries no errno), and an
    `OSError` whose errno is EAGAIN (`BlockingIOError`, what `os.fork`,
    `subprocess`, and `os.posix_spawn` raise when the process cannot be
    created). Each kind is raised for other reasons as well (a `RuntimeError` a
    driver raises itself, EAGAIN from a non-blocking socket), so a candidate is
    only recorded as a refusal when `_thread_start_refused` confirms it. The
    chain is read through `__cause__` and `__context__`, each exception once, at
    most `_CHAIN_READ_MAX` of them.
    """
    pending = [exc]
    seen: set[int] = set()
    while pending and len(seen) < _CHAIN_READ_MAX:
        current = pending.pop(0)
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if type(current) is RuntimeError:
            return True
        if isinstance(current, OSError) and current.errno == errno.EAGAIN:
            return True
        pending.extend((current.__cause__, current.__context__))
    return False


def _thread_start_refused() -> bool:
    """Whether this process is refused a new thread right now (issue #1747).

    Starts one thread that only releases a lock, and answers True when the start
    raises `RuntimeError`. Every limit that refuses a thread refuses this one:
    the container's process limit (a cgroup `pids.max`), `RLIMIT_NPROC`, and an
    address space too full for a thread's stack (`RLIMIT_AS`). A probe thread
    that starts is waited for, at most `_PROBE_WAIT_SECONDS`. Any other failure
    of the probe answers False.
    """
    done = _allocate_probe_lock()
    done.acquire()
    try:
        _start_probe_thread(done.release, ())
    except RuntimeError:
        return True
    except BaseException:
        return False
    done.acquire(timeout=_PROBE_WAIT_SECONDS)
    return False


def _refused_by_a_limit(exc: BaseException) -> bool:
    """Whether the driver's raise `exc` is a limit refusing a thread or a process.

    A candidate (`_limit_refusal_candidate`) that the probe confirms: called while
    the driver's threads and the processes it started still run, so a driver that
    filled the limit still fills it when the probe starts. Not recognized: a
    driver that caught the refusal and raised something else without chaining
    it, or returned, or exited; a refusal whose cause had passed by the probe (a
    host-wide `RLIMIT_NPROC` count that dropped in between, or, under the
    container's process limit, short-lived tasks in the container that ended in
    between); and an exception group, whose members are not read.
    """
    return _limit_refusal_candidate(exc) and _thread_start_refused()


def _failure_answer(exc: BaseException, limit_refused: bool = False) -> bytes:
    """The failure answer for `exc` (issue #840), as the bytes to write.

    `FAILURE_ANSWER_MARKER`, then one JSON object,
    `{"exception_class": ..., "message": ...}`, then a newline, written to the
    answer channel in place of an answer (`_entry`). With `limit_refused`, the
    object also carries `"limit_refused": true` (issue #1747), and the parent
    records the fixed `driver_sandbox.LIMIT_REFUSED_ERROR` for it. The class is the
    exception's `__name__` as written; the parent decides whether a run records
    it (`driver_sandbox.is_recordable_class_name`), and does not depend on the
    runner for that. The JSON escapes every character outside ASCII,
    so a message holding text UTF-8 cannot encode (a lone surrogate) still
    leaves a failure answer.
    Structured, not plain text: the parent (driver_sandbox.py) needs to tell
    "the driver call raised" apart from every other failure, so it can store
    only the exception CLASS on a run a user can read, never the message (which
    can carry hosts, paths, or credential-adjacent text) or a traceback. The
    full message goes to the parent for it to log; it never reaches an API
    response or a database row past that point. An exception whose `str()`
    itself raises (anything, a `BaseException` included) is reported with an
    empty message.

    On the answer channel, not on stderr: stderr is shared with the driver, its
    threads, and every process it starts, and a helper still running writes
    there after the runner's last write (until the parent kills the group), so
    no line on it can be known to be the runner's. The answer channel is a
    descriptor no program the driver starts inherits, and nothing but the
    runner writes to it unless the driver goes looking for it.

    Built while `_entry` still handles the exception, so the exception itself,
    its traceback, and the driver's frames and module it keeps alive can be let
    go before the wind-down's garbage collection.
    """
    message = ""
    with contextlib.suppress(BaseException):
        message = str(exc)
    answer = {"exception_class": type(exc).__name__, "message": message}
    if limit_refused:
        answer["limit_refused"] = True
    document = json.dumps(answer)
    return (FAILURE_ANSWER_MARKER + document + "\n").encode("utf-8")


def _flush_streams() -> None:
    """Flush every Python stream that can hold driver text.

    A stream the driver closed, or whose `flush` raises, is skipped, so it
    cannot keep the next stream from being flushed or the runner from ending
    the way `_entry` says.
    """
    for stream in (sys.__stdout__, sys.stdout, sys.__stderr__, sys.stderr):
        with contextlib.suppress(BaseException):
            stream.flush()


def _run_exit_callbacks() -> None:
    """Run the threading exit hooks, then the `atexit` handlers, each list once.

    The threading exit hooks run newest first, as `threading._shutdown` runs
    them; one that raises is skipped. They shut down the `concurrent.futures`
    executors the driver left open: each executor's queued tasks still run, and
    its workers (threads, or processes of a `ProcessPoolExecutor`) are joined, so
    an executor task that never finishes holds the process here, until the
    sandbox timeout. They run first, as at interpreter shutdown, because
    multiprocessing's own `atexit` handler joins the pool's worker processes,
    which only stop once their executor is told to. The `atexit` handlers then
    run in the interpreter's own runner, which reports one that raises on stderr
    and goes on; whatever still escapes it is suppressed. A plain thread the
    driver started is not joined.
    """
    for hook in reversed(list(_threading_exit_hooks)):
        with contextlib.suppress(BaseException):
            hook()
    with contextlib.suppress(BaseException):
        _run_atexit_callbacks()


def _wind_down() -> None:
    """Run what the runner runs in place of interpreter shutdown, never a thread join.

    Three steps, in order, each one run whatever the one before it did:

    1. The exit callbacks (`_run_exit_callbacks`): the threading exit hooks,
       which shut down the executors the driver left open, then the `atexit`
       handlers and pending `weakref.finalize` callbacks.
    2. One garbage collection, so objects freed only by a collection are
       finalized: the driver module is not in `sys.modules`, so its globals (a
       module-level `tempfile.NamedTemporaryFile`, an object whose `__del__`
       closes a session) go only this way. `_entry` has let go of everything it
       held of the driver by now. What one collection cannot free stays
       unfinalized: what a module the driver imported holds (it is in
       `sys.modules`), and what a thread still running holds.
    3. Python's streams are flushed, so text the first two steps print reaches
       stderr before the process ends.

    It does not join a plain thread, and it does not do everything interpreter
    shutdown does: the modules in `sys.modules` are not torn down.
    """
    with contextlib.suppress(BaseException):
        _run_exit_callbacks()
    with contextlib.suppress(BaseException):
        gc.collect()
    _flush_streams()


def _exit_status(exc: SystemExit) -> int:
    """The exit status for `exc`, the code of `sys.exit`.

    No code is 0, an integer code gives its low 8 bits (what the system keeps
    of a status; interpreter shutdown gives the same for any code that fits a
    C long), and any other code is written to stderr and gives 1.
    """
    code = exc.code
    if code is None:
        return 0
    if isinstance(code, int):
        return code & 0xFF
    with contextlib.suppress(BaseException):
        print(code, file=sys.stderr)
    return 1


def _entry() -> None:
    """Run the runner as the sandbox child: claim the channel, run, then end.

    One exit rule for every ending (issue #1701), so a plain thread the driver
    left running (one no `concurrent.futures` executor owns) never decides how or
    when the process ends. What does still decide
    it is driver code the wind-down runs: an exit callback, an executor task, or
    a finalizer that never returns holds the process until the sandbox timeout,
    and one that ends the process itself sets the status.

    - The method returned: the answer is written whole to the answer channel
      and the descriptor closed, then `_wind_down` runs, then status 0. The
      answer goes first so nothing the wind-down runs can lose it (a callback
      that closes descriptors, say); the parent judges the status before the
      answer.
    - The driver raised (any exception, `BaseException` included, except
      `SystemExit`): the failure answer is built, marked when a limit refused
      the driver a thread or a process (`_refused_by_a_limit`, judged while the
      driver's threads and processes still run), `_wind_down` runs, then the
      failure answer is written whole to the answer channel and the descriptor
      closed, then status 1. The wind-down goes first so the exit callbacks
      run before anything is written, as on the other endings. A driver
      thread can still end the process between the write and the exit
      (`os._exit(0)`, say); the parent reads a failure answer at status 0 as a
      raise too, never as an answer, because the marker sets it apart from
      every encoded return value.
    - The driver raised `SystemExit` (`sys.exit`): `_wind_down`, then the
      status `_exit_status` gives for its code; no answer.

    The wind-down runs after the `except` blocks, never inside one: while an
    exception is handled, it, its traceback, and through them the driver's
    frames and module stay alive, and the collection could not free them. When
    writing the answer raises, the wind-down still runs.

    Every ending is `os._exit` in a `finally`, so nothing the runner hits on the
    way (an answer descriptor the driver closed, say) can lead back into
    interpreter shutdown; that ends the process with status 1.
    Interpreter shutdown would join the driver's non-daemon threads (waiting up
    to the sandbox timeout) and can abort on a daemon thread that holds a
    stream's lock (signal 6). A thread still running is cut off where it is:
    what it would still do (a `record_command` row, a file write, a device
    command, text) never happens. Text still in the C library's stdio buffer is
    lost on every path.
    """
    answer_fd = _claim_answer_channel()
    status = 1
    failure = None
    try:
        try:
            try:
                answer = _encode_answer(main())
            except SystemExit as exc:
                status = _exit_status(exc)
            except BaseException as exc:
                limit_refused = False
                with contextlib.suppress(BaseException):
                    limit_refused = _refused_by_a_limit(exc)
                failure = _failure_answer(exc, limit_refused)
            else:
                _write_answer(answer_fd, answer)
                status = 0
        finally:
            _wind_down()
        if failure is not None:
            _write_answer(answer_fd, failure)
    finally:
        os._exit(status)


if __name__ == "__main__":
    _entry()
