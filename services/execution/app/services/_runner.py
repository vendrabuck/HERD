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
the one JSON document on stdout is the value the method returned. A failure is
reported on stderr, as the last line the runner writes (`_report_failure`).
Every ending leaves the same way (`_entry`): the exit callbacks run once, the
streams are flushed, and the process ends with `os._exit`, never through
interpreter shutdown, so no driver thread decides how or when it ends.

method_kwargs_json_file is the optional path of a JSON file holding the keyword
arguments to pass to the driver method (e.g. {"port_a": "0/0/1", "port_b":
"0/0/2"} for L1 or {"port": "eth1", "vlan_id": 100, "tag": "tagged"} for L2).
The arguments are read from a file, never taken from the command line, for the
same reason the context is: argv is readable by every process in the container.
"""

import atexit
import contextlib
import importlib.util
import json
import os
import sys

# The exit callbacks interpreter shutdown would run: `atexit` handlers, and
# through them every `weakref.finalize` callback still pending (a module-level
# `tempfile.TemporaryDirectory` removes its directory this way) and
# `logging.shutdown`. The runner ends with `os._exit`, which runs none of them,
# so `_wind_down` runs them itself. Bound here, at import, so an interpreter
# without this function fails every call at start instead of skipping the
# cleanup in silence.
_run_exit_callbacks = atexit._run_exitfuncs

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
    # by RLIMIT_AS/RLIMIT_CPU/RLIMIT_NOFILE/RLIMIT_NPROC. These were historically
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


def _report_failure(exc: BaseException) -> None:
    """Write the structured failure line to stderr (issue #840).

    Structured, not plain text: the parent (driver_sandbox.py) needs to tell
    "the driver call raised" apart from every other failure shape on stderr,
    so it can store only the exception CLASS on a run a user can read, never
    the message (which can carry hosts, paths, or credential-adjacent text) or
    a traceback. The full message still goes out on this same stderr line for
    the parent to log; it just never reaches an API response or a database row
    past that point. An exception whose `str()` itself raises is reported with
    an empty message.

    The parent parses only the last non-empty line of stderr, and since issue
    #1701 stray driver output lands on stderr too, so the line must come after
    it and on a line of its own. `_entry` has already run the exit callbacks and
    flushed Python's streams (`_wind_down`). The line starts with a newline, so
    text the driver left without one cannot share its line, and it is written
    straight to descriptor 2, so a driver that rebound `sys.stderr` cannot
    divert it. A failure to write it (the driver closed descriptor 2) raises to
    `_entry`, which still ends the process with status 1.
    """
    message = ""
    with contextlib.suppress(Exception):
        message = str(exc)
    line = "\n" + json.dumps({"exception_class": type(exc).__name__, "message": message}) + "\n"
    view = memoryview(line.encode("utf-8"))
    while view:
        view = view[os.write(2, view) :]


def _flush_streams() -> None:
    """Flush every Python stream that can hold driver text.

    A stream the driver closed, or whose `flush` raises, is skipped, so it
    cannot keep the next stream from being flushed or the runner from ending
    the way `_entry` says.
    """
    for stream in (sys.__stdout__, sys.stdout, sys.__stderr__, sys.stderr):
        with contextlib.suppress(BaseException):
            stream.flush()


def _wind_down() -> None:
    """Do what interpreter shutdown would, short of joining threads.

    Runs the exit callbacks once (`atexit` handlers and pending
    `weakref.finalize` callbacks; one that raises is reported on stderr by the
    interpreter and skipped, and whatever escapes is suppressed), then flushes
    Python's streams, so text the callbacks print is on stderr before anything
    the runner writes after this. Non-daemon threads are not joined.
    """
    with contextlib.suppress(BaseException):
        _run_exit_callbacks()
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

    One exit rule for every ending (issue #1701), so nothing the driver left
    behind decides how or when the process ends:

    - The method returned: the answer is written whole to the answer channel
      and the descriptor closed, then `_wind_down` runs, then status 0. The
      answer goes first so no exit callback can lose it (a callback that
      closes descriptors, say); one that never returns still holds the process
      until the sandbox timeout, and one that ends the process itself still
      sets the status, which the parent judges before the answer.
    - The driver raised (any exception, `BaseException` included, except
      `SystemExit`): `_wind_down`, then the failure line, then status 1. The
      callbacks run first so the line is the last thing the runner writes.
    - The driver raised `SystemExit` (`sys.exit`): `_wind_down`, then the
      status `_exit_status` gives for its code; no answer.

    Every ending is `os._exit` in a `finally`, so nothing the runner hits on the
    way (an answer descriptor the driver closed, a descriptor 2 it closed) can
    lead back into interpreter shutdown; that ends the process with status 1.
    Interpreter shutdown would join the driver's non-daemon threads (waiting up
    to the sandbox timeout) and can abort on a daemon thread that holds a
    stream's lock (signal 6). Text still in the C library's stdio buffer, and
    text a thread would write after this point, is lost on every path.
    """
    answer_fd = _claim_answer_channel()
    status = 1
    try:
        try:
            answer = _encode_answer(main())
        except SystemExit as exc:
            status = _exit_status(exc)
            _wind_down()
        except BaseException as exc:
            _wind_down()
            _report_failure(exc)
        else:
            try:
                _write_answer(answer_fd, answer)
                status = 0
            finally:
                _wind_down()
    finally:
        os._exit(status)


if __name__ == "__main__":
    _entry()
