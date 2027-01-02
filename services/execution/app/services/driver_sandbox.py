"""Driver sandbox: execute driver methods in an isolated subprocess."""

import contextlib
import copy
import errno
import json
import logging
import math
import os
import queue
import re
import selectors
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from herd_common.field_masking import any_case_match, folded_key
from sqlalchemy import Integer, String

from app.config import settings
from app.services.driver_text import length_told

logger = logging.getLogger(__name__)

_RUNNER_PATH = str(Path(__file__).parent / "_runner.py")

# The read size for a child's stdout and stderr, the one communicate() uses.
_READ_CHUNK_BYTES = 32768

# The name of the thread that waits for a sandbox child's exit (`_watch_exit`).
_WATCHER_THREAD_NAME = "herd-sandbox-exit-watch"

# The `pip install` child's own timeout, in seconds. The wiring claim budget counts it
# once per driver action while ALLOW_DRIVER_PIP_INSTALL is on (issue #1495,
# wiring_claim.claim_budget), so a change here moves that budget with it.
DRIVER_PIP_INSTALL_TIMEOUT_SECONDS = 60

# What `prepare_driver_dependencies` did (issue #1495). Plain strings, for the log
# and for a caller that wants to know; no caller branches on them today.
DEPS_NOT_NEEDED = "not_needed"
DEPS_INSTALL_DISABLED = "disabled"
DEPS_INSTALLED = "installed"
DEPS_INSTALL_FAILED = "failed"

# The stored errors of a child that exited 0 without a whole answer on stdout (issue
# #1701): fixed text, so nothing the driver wrote reaches a row or an API answer.
ANSWER_MISSING_ERROR = "driver process exited 0 without an answer"
ANSWER_UNPARSABLE_ERROR = "driver process exited 0 with an answer that is not JSON"

# The stored error of a driver call that raised an exception whose class name is not
# recorded (CFG-SBX-7): fixed text, in place of `driver raised <ClassName>`.
UNRECORDED_CLASS_NAME_ERROR = "driver raised an exception whose class name is not recorded"

# The stored error of a driver call that raised because a limit refused it a thread or
# a process (CFG-SBX-10, issue #1747): fixed text, in place of `driver raised
# <ClassName>`, naming the settings that set those limits. The runner marks the
# failure answer (`_runner._refused_by_a_limit`); the class and the message still go
# to the caller, as for any raise.
LIMIT_REFUSED_ERROR = (
    "driver could not start a thread or process: a limit refused it "
    "(EXECUTION_PIDS_LIMIT, DRIVER_RLIMIT_NPROC, DRIVER_RLIMIT_AS_BYTES)"
)

# The stored error of a driver call the service could not start (CFG-SBX-10): the
# thread that watches the child or the child itself was refused (`ChildStartRefused`),
# so no driver code ran. Fixed text, naming the setting of the limit that refuses the
# service, and distinct from LIMIT_REFUSED_ERROR: this call found the container at its
# limit, which another call can have filled.
SERVICE_LIMIT_REFUSED_ERROR = (
    "driver not started: the execution service could not start a thread or process "
    "(EXECUTION_PIDS_LIMIT)"
)

# The longest class name a run records (CFG-SBX-7).
RECORDED_CLASS_NAME_MAX_CHARS = 128

# The first bytes of the runner's failure answer (`_runner.FAILURE_ANSWER_MARKER`,
# the same text): no JSON text starts with `#`, so no encoded return value does.
FAILURE_ANSWER_MARKER = "#driver-raised "

# The whitespace JSON allows around a value (RFC 8259): space, tab, line feed,
# carriage return. The only whitespace the answer channel's reader skips.
_JSON_WHITESPACE = " \t\n\r"


def _kill_group(pgid: int) -> None:
    """SIGKILL every process in the sandbox child's process group (issue #1407).

    `pgid` is the child's pid, which is also its process group id because the
    child starts in a session of its own (`_run_child`). Callers send it only
    while the child is not yet reaped, so the id still names the child's group.
    A group already gone is fine. The kill is refused for an id below 2 (0 would
    be this process's own group, 1 is init) and for this process's own group.
    That refusal is defense in depth: with the new session the id is the child's
    pid and never this process's group, and without one `killpg` of the child's
    pid finds no such group (ESRCH, suppressed here); it is what stands between a
    future change that looks the group up some other way and the service
    killing itself.
    """
    if pgid < 2 or pgid == os.getpgrp():
        logger.error("Refusing to signal process group %d: not a sandbox child's group", pgid)
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGKILL)


def _watch_exit(handoff: queue.SimpleQueue, exit_w: int) -> None:
    """Close `exit_w` once the child has exited, without reaping it.

    Runs on a thread of its own, started before the child is (`_run_child`), so a
    thread start the process limit refuses refuses the call before any child exists.
    The child's pid arrives through `handoff`; None means no child was started, and
    the thread closes `exit_w` and ends. `os.waitid` with WNOWAIT returns when the
    child exits and leaves it a zombie, so its pid, and with it its group id, stays
    reserved until `_run_child` reaps it. A pidfd would do the same without a thread,
    but the python-build-standalone interpreters that uv installs (the 3.12.12 and
    3.14.0 builds were checked) have no `os.pidfd_open`.
    """
    try:
        pid = handoff.get()
        if pid is not None:
            with contextlib.suppress(ChildProcessError):
                os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT)
    finally:
        os.close(exit_w)


class ChildStartRefused(OSError):
    """The service could not start a sandbox child or the thread that watches it.

    Raised by `_run_child`, from the original exception, for exactly two causes, told
    apart by class and errno: the exit watcher's `threading.Thread.start` raised
    `RuntimeError` (it carries no errno), or `subprocess.Popen` raised an `OSError`
    whose errno is EAGAIN (`fork` refused). A process limit refuses both: the
    container's (`EXECUTION_PIDS_LIMIT`) when the container is at it. Nothing was
    started when it is raised. Its errno is EAGAIN.
    """


def _collect(
    proc: subprocess.Popen, exit_r: int, pgid: int, deadline: float
) -> tuple[bytes, bytes] | None:
    """Read the child's stdout and stderr to their end and see it exit, by `deadline`.

    Returns (stdout, stderr) as bytes once the child has exited and both pipes
    are closed, or None when `deadline` (a `time.monotonic` value) passes first.
    The exit is seen as end of file on `exit_r`, whose write end `_watch_exit`
    closes when the child exits and before it is reaped. At that moment the
    child's group is killed, so a process the child started that holds a pipe
    open cannot keep the read waiting until the deadline; its pipe ends close
    when it dies. Nothing here reaps the child.
    """
    assert proc.stdout is not None and proc.stderr is not None
    out_fd = proc.stdout.fileno()
    err_fd = proc.stderr.fileno()
    chunks: dict[int, list[bytes]] = {out_fd: [], err_fd: []}
    with selectors.PollSelector() as selector:
        selector.register(out_fd, selectors.EVENT_READ)
        selector.register(err_fd, selectors.EVENT_READ)
        selector.register(exit_r, selectors.EVENT_READ)
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            for key, _events in selector.select(remaining):
                if key.fd == exit_r:
                    selector.unregister(exit_r)
                    _kill_group(pgid)
                    continue
                data = os.read(key.fd, _READ_CHUNK_BYTES)
                if data:
                    chunks[key.fd].append(data)
                else:
                    selector.unregister(key.fd)
    return b"".join(chunks[out_fd]), b"".join(chunks[err_fd])


def _decode(data: bytes, stream, errors: str | None = None) -> str:
    """Decode a pipe's bytes exactly as `subprocess.run(text=True)` does: the
    pipe's own encoding and error handler, then universal newlines. `errors`,
    when given, replaces the pipe's error handler.

    Bytes that do not decode raise a `UnicodeDecodeError` that names the place, the
    reason, and how many bytes there were, and holds none of them (CFG-SBX-13). It is
    raised after the `except` block, so it has no context that does.
    """
    try:
        text = data.decode(stream.encoding, errors or stream.errors)
    except UnicodeDecodeError as exc:
        refused = UnicodeDecodeError(
            exc.encoding,
            b"",
            exc.start,
            exc.end,
            f"{exc.reason} ({len(data)} bytes in all)",
        )
    else:
        return text.replace("\r\n", "\n").replace("\r", "\n")
    raise refused


def _run_child(
    cmd: list[str],
    *,
    env: dict[str, str],
    timeout: float,
    text: bool,
    stderr_errors: str | None = None,
) -> subprocess.CompletedProcess:
    """Run `cmd` with its stdout and stderr captured; nothing it started outlives it.

    The replacement for `subprocess.run(cmd, capture_output=True, timeout=...)`
    for the sandbox child and the `pip install` child (issue #1407): the same
    result (a CompletedProcess whose stdout and stderr are decoded as `text=True`
    decodes them, or bytes), the same `subprocess.TimeoutExpired` when the child
    has not exited, or its stdout or stderr is still open, `timeout` seconds after
    it started, and the same OSError when it cannot be started, except that a start
    a process limit refuses (the exit watcher's thread start, or a `fork` refused
    with EAGAIN) raises `ChildStartRefused`, an OSError, with nothing started: the
    watcher thread starts before the child does. With `text`,
    `stderr_errors` names another error handler for decoding stderr alone (the
    driver child passes "replace", issue #1701); stdout keeps the pipe's own.

    The invariant: however the call ends (the child exits with any status or is
    killed by a signal, the timeout passes, or an exception is raised in this
    thread between the start and the reap), every process in the child's process
    group, the child included, is sent SIGKILL, and then the child is reaped.

    How it holds:
      - The child starts with `start_new_session=True`, so it leads a session and
        a process group of its own, whose id is its pid. The new session is made
        in the child before it executes the command, and Popen returns only after
        that, so no kill is ever sent before the group exists. The kill goes to
        that id only, never to 0 or to this process's group (`_kill_group`).
      - The group is killed only while the child is not yet reaped: when its exit
        is seen (`_collect`, told by `_watch_exit`, which waits for the exit
        without reaping), and in the `finally` below, before `wait()` reaps it.
        An unreaped child keeps its pid, and with it the group id, from being
        reused, so a kill can never reach a process group that a recycled id
        names, another sandbox call's included. The watcher thread is joined
        before the reap for the same reason: it never waits on a pid that is no
        longer the child's.
      - The kill at the exit is what lets a call whose driver left a helper
        holding the child's stdout or stderr end when the child does, rather
        than at the timeout.

    Assumed: nothing else in this process reaps the child. No code in the
    execution service or `herd_common` waits for any child but its own (no
    `waitpid(-1)`, no `os.wait`) or installs a SIGCHLD handler; a change that
    brought one in could reap the child behind this function, after which its
    pid, and the group id the kills use, could be reused.

    Killed is not reaped: a process the child started that is still running when
    the child exits is handed by the kernel to the container's init (PID 1) and
    killed there by the group kill, and only that init can reap it. Until it is
    reaped it holds a slot of the container's process limit. Compose runs the
    execution container with `init: true` (Docker's init reaps every process
    handed to it); a PID 1 that does not reap (the service itself, without it)
    would keep every such process for good.

    Not covered: a descendant that leaves the group (it calls setsid or setpgid,
    as a helper that daemonizes itself does) is not killed, and if it holds the
    child's stdout or stderr open, the call waits for it until the timeout and
    raises TimeoutExpired. A second exception raised in this thread while the
    `finally` is joining the watcher or waiting for the killed child leaves the
    child unreaped (it has been sent SIGKILL; Popen reaps it later) and leaves
    open the child's stdout and stderr pipes and the read end of the exit pipe.
    This runs on a worker thread (`asyncio.to_thread`), and cancelling the
    coroutine that awaits the thread does not stop it: the call still ends in
    one of the ways above.
    """
    exit_r, exit_w = os.pipe()
    handoff: queue.SimpleQueue = queue.SimpleQueue()
    watcher = threading.Thread(
        target=_watch_exit,
        args=(handoff, exit_w),
        name=_WATCHER_THREAD_NAME,
        daemon=True,
    )
    # The watcher starts before the child: a start the process limit refuses then
    # refuses the call while nothing has been started.
    try:
        watcher.start()
    except RuntimeError as exc:
        # The thread never ran, so it never closes its end.
        os.close(exit_w)
        os.close(exit_r)
        raise ChildStartRefused(
            errno.EAGAIN, "the thread that watches the child could not start"
        ) from exc
    # From here only the watcher closes exit_w, so no exception can make it closed
    # twice.
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=text,
            env=env,
            start_new_session=True,
        )
    except BaseException as exc:
        handoff.put(None)
        watcher.join()
        os.close(exit_r)
        if isinstance(exc, OSError) and exc.errno == errno.EAGAIN:
            raise ChildStartRefused(errno.EAGAIN, "the child process could not start") from exc
        raise
    handoff.put(proc.pid)
    # The child leads its own session, so its process group id is its pid.
    pgid = proc.pid
    try:
        deadline = time.monotonic() + timeout
        collected = _collect(proc, exit_r, pgid, deadline)
        if collected is None:
            raise subprocess.TimeoutExpired(cmd, timeout)
        stdout, stderr = collected
        if text:
            stdout = _decode(stdout, proc.stdout)
            stderr = _decode(stderr, proc.stderr, stderr_errors)
    finally:
        _kill_group(pgid)
        # The child itself, whatever became of the group kill: it is not reaped
        # yet, so its pid is still its own.
        with contextlib.suppress(ProcessLookupError):
            os.kill(proc.pid, signal.SIGKILL)
        watcher.join()
        proc.wait()
        assert proc.stdout is not None and proc.stderr is not None
        proc.stdout.close()
        proc.stderr.close()
        os.close(exit_r)
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


class DriverContext(dict):
    """A driver's context as its builder returned it, with the keys the builder wrote.

    The builders (`execution_service.build_context`, `nats_consumer._build_recipe_context`)
    write the template's fields first, as `HERD_<key>`, and then names of their own.
    `written` holds the names of their own that a builder wrote on this call, secret
    entries excepted: under each of them the context holds the builder's value, never
    a field's, so the password exclusion (`withheld_context_keys`) never removes one
    (issue #1785). A plain dict, or a context built anywhere else, has none.

    `written` means written by the builder and untouched since: every method that
    writes or removes an entry (`__setitem__`, `update`, `|=`, `setdefault` when it
    inserts, `__delitem__`, `pop`, `popitem`, `clear`, and `__init__` called again)
    drops the keys it touched from `written`, so a value written after the builder
    returned meets the password exclusion like any field's. `.copy()`, `{**ctx}`, and `ctx | other`
    give a plain dict, which has no `written`; `copy.copy`, `copy.deepcopy`, and a
    pickle round trip keep it.
    """

    written: frozenset[str] = frozenset()

    def __init__(self, entries=(), /, *, written=()):
        super().__init__(entries)
        self.written = frozenset(written)

    def _touched(self, *keys) -> None:
        if self.written.intersection(keys):
            self.written = self.written.difference(keys)

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        self._touched(key)

    def __delitem__(self, key):
        super().__delitem__(key)
        self._touched(key)

    def update(self, *args, **kwargs):
        incoming = dict(*args, **kwargs)
        super().update(incoming)
        self._touched(*incoming)

    def __ior__(self, other):
        self.update(other)
        return self

    def setdefault(self, key, default=None):
        if key not in self:
            self[key] = default
        return self[key]

    def pop(self, key, *default):
        present = key in self
        value = super().pop(key, *default)
        if present:
            self._touched(key)
        return value

    def popitem(self):
        key, value = super().popitem()
        self._touched(key)
        return key, value

    def clear(self):
        super().clear()
        self.written = frozenset()

    def __copy__(self):
        return type(self)(self, written=self.written)

    def __deepcopy__(self, memo):
        return type(self)(copy.deepcopy(dict(self), memo), written=self.written)


def written_context_keys(context: dict) -> frozenset[str]:
    """The keys the context's builder wrote over the fields (empty for a plain dict)."""
    return context.written if isinstance(context, DriverContext) else frozenset()


class PasswordKeys(frozenset):
    """The HERD_-prefixed keys the password exclusion withholds, with the ones it
    matches by their own key only.

    `execution_service.extract_password_keys` builds it. A member is matched in any
    case (`withheld_context_keys`), except a member of `exact`: a field entry of the
    context whose stored key the template does not define as a field, which is
    withheld by its own key only, so a field the template defines as another type,
    under a key that differs from it only in case, keeps its value. A key given as both
    is matched in any case.

    It is a `frozenset`, so it has no method that changes it in place. `keys | other`
    is a `PasswordKeys` whose exact members are those of `keys.exact`, and of
    `other.exact` when `other` is one, that neither side matches in any case; every
    other member of `other` is matched in any case. `keys |= other` rebinds the name to
    that result, and `frozenset | keys` is that result too. Any other set operation, a
    plain `set` on the left of `|` included, and `set(keys)` give a plain set or
    frozenset, whose members are all matched in any case: it withholds more entries,
    never fewer.
    """

    exact: frozenset[str]

    def __new__(cls, any_case=(), exact=()):
        any_case = frozenset(any_case)
        exact = frozenset(exact) - any_case
        keys = super().__new__(cls, any_case | exact)
        keys.exact = exact
        return keys

    def any_case(self) -> frozenset[str]:
        """The members matched in any case."""
        return frozenset(self) - self.exact

    def __or__(self, other):
        if not isinstance(other, set | frozenset):
            return NotImplemented
        other_exact = other.exact if isinstance(other, PasswordKeys) else frozenset()
        return PasswordKeys(self.any_case() | (other - other_exact), self.exact | other_exact)

    __ror__ = __or__


def withheld_context_keys(context: dict, password_keys) -> set[str]:
    """The context keys kept out of the driver child's environment and masked in a
    run's stored input.

    `password_keys` are the HERD_-prefixed keys of the template's password-typed
    fields, the field entries the template does not type (`PasswordKeys.exact`), and
    a recipe's secret entries. An entry is withheld when its key matches one of them in
    any case, as `herd_common.field_masking.any_case_match` compares keys (`str.upper`,
    the form the environment names every entry by, so `HERD_Password` and
    `HERD_password` are one variable there, or `str.casefold`), or, for a member of
    `PasswordKeys.exact`, when its key is that member exactly; never when the context's
    builder wrote it (`DriverContext.written`): that entry holds the builder's own
    value (issue #1785).
    """
    exact = password_keys.exact if isinstance(password_keys, PasswordKeys) else frozenset()
    matches = any_case_match(key for key in password_keys or () if key not in exact)
    written = written_context_keys(context)
    return {key for key in context if key not in written and (key in exact or matches(key))}


def context_to_env_vars(context: dict, exclude: set[str] | None = None) -> dict[str, str]:
    """Convert HERD context dict to uppercase env-var strings.

    All keys are uppercased (e.g. HERD_ip becomes HERD_IP) by
    `herd_common.field_masking.folded_key`, one of the two folds the password
    exclusion's "in another case" joins keys by. Values are coerced to strings so they
    are valid OS environment variable values.

    The entries `withheld_context_keys(context, exclude)` names are dropped from the
    env copy: the password exclusion matches a field's entry in any case (an entry the
    template does not define as a field, by its own key only) and never removes a value
    the context builder wrote. The builder's entries are copied
    after every other entry, so a variable two entries share holds the builder's
    value (issue #1785). The driver still receives every value via the context temp
    file; this only prevents secrets from being duplicated into the child
    environment, where they would be readable via /proc/<pid>/environ.
    """
    withheld = withheld_context_keys(context, exclude)
    written = written_context_keys(context)
    entries = [(k, v) for k, v in context.items() if k not in written]
    entries += [(k, v) for k, v in context.items() if k in written]
    env_vars: dict[str, str] = {}
    for key, value in entries:
        if key in withheld:
            continue
        env_key = folded_key(key)
        if value is None:
            env_vars[env_key] = ""
        elif isinstance(value, bool):
            env_vars[env_key] = str(value).lower()
        elif isinstance(value, (int, float)):
            env_vars[env_key] = str(value)
        elif isinstance(value, str):
            env_vars[env_key] = value
        else:
            # list, dict, or other complex types: serialize as JSON
            env_vars[env_key] = json.dumps(value, default=str)
    return env_vars


# Env var carrying the rlimit policy from the parent to the child wrapper. The
# child (_runner.py) reads it and applies the caps BEFORE importing any driver
# code. See _rlimit_pairs and _rlimits.apply_rlimits.
_RLIMITS_ENV_KEY = "HERD_SANDBOX_RLIMITS"


def _rlimit_pairs() -> list[tuple[str, int]]:
    """Build the (RLIMIT_* name, value) pairs the child applies from live settings.

    Each pair maps a resource.RLIMIT_* attribute name to its configured cap;
    the child applies the value as both soft and hard limit. Read from settings
    live so tests can monkeypatch them; a value of 0 leaves that resource
    unlimited (the child skips it). This is the single source of which limits
    the sandbox enforces and their values: RLIMIT_AS (address space, prevents
    OOM-bomb drivers), RLIMIT_CPU (seconds, prevents infinite loops),
    RLIMIT_NOFILE (open files), RLIMIT_NPROC (processes and threads; 0, off, by
    default). RLIMIT_NPROC counts every process and thread of the service's uid
    on the whole host, not only this child's, so it is off by default; the
    execution container's process limit (compose `pids_limit`,
    EXECUTION_PIDS_LIMIT) is the default bound on a runaway driver (issue #1747).
    The child applies them generically, so the policy is not duplicated there.

    The caps are applied inside the child rather than via subprocess preexec_fn:
    CPython documents preexec_fn as not thread-safe (the child runs Python
    between fork and exec and can deadlock on a lock, e.g. the allocator or
    import lock, held by another thread at fork time). Since driver execution
    runs under asyncio.to_thread, multiple worker threads fork concurrently, so
    a preexec_fn hook is unsafe; the child applies the identical caps itself (#307).
    """
    return [
        ("RLIMIT_AS", settings.driver_rlimit_as_bytes),
        ("RLIMIT_CPU", settings.driver_rlimit_cpu_seconds),
        ("RLIMIT_NOFILE", settings.driver_rlimit_nofile),
        ("RLIMIT_NPROC", settings.driver_rlimit_nproc),
    ]


def prepare_driver_dependencies(driver_path: str) -> str:
    """Install a driver package's `requirements.txt` into its `_deps`, when that is due.

    Due only when the package has a `requirements.txt` and no `_deps` directory yet.
    Then, with ALLOW_DRIVER_PIP_INSTALL off (the default), nothing is installed and the
    skip is logged (DEPS_INSTALL_DISABLED): drivers vendor their dependencies into
    `_deps/`. With it on, `python -I -B -m pip install -r requirements.txt --target
    _deps -q` runs through `_run_child` with DRIVER_PIP_INSTALL_TIMEOUT_SECONDS.

    A runtime `pip install` fetches arbitrary code from the network as the service
    uid, which is why the flag gates it. The install child does NOT apply the driver
    rlimits: it does not run the _runner.py wrapper, so the 256MB RLIMIT_AS never bites
    pip. It runs with `-I -B` for the same reasons the driver child does (issue #1180):
    pip must not import a `sitecustomize.py` or a stdlib-shadowing module from the
    package directory or the current directory, and `-B` stands in for the
    PYTHONDONTWRITEBYTECODE that `-I` ignores. It runs through `_run_child`, like the
    driver child, so nothing pip starts outlives it (issue #1407). Its environment is
    PATH only: the device context the driver child gets is no business of pip's.

    Never raises. An install that raises (the timeout included) or exits non-zero is
    logged as a warning and answers DEPS_INSTALL_FAILED; the driver child then runs
    without the missing dependencies, as it always did after a failed install. pip
    may have written a partial `_deps` before it failed, and then no later call
    installs again, since `_deps` exists.

    Issue #1495: this used to run inside `execute_driver_method` on every sandbox
    attempt while `_deps` was missing, so a wiring driver action (three attempts)
    could spend three installs, up to 180 seconds, outside every timer the wiring claim
    budget counts. The wiring path now calls this once per driver action, before the
    first attempt (`nats_consumer._run_driver_with_retry`), and runs its attempts with
    `install_dependencies=False`.
    """
    deps_dir = os.path.join(driver_path, "_deps")
    reqs_file = os.path.join(driver_path, "requirements.txt")
    if not os.path.exists(reqs_file) or os.path.exists(deps_dir):
        return DEPS_NOT_NEEDED
    if not settings.allow_driver_pip_install:
        logger.info(
            "Driver has a requirements.txt but allow_driver_pip_install is off; "
            "skipping install. Vendor deps into _deps/ or enable the flag."
        )
        return DEPS_INSTALL_DISABLED
    env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")}
    try:
        result = _run_child(
            [
                "python",
                "-I",
                "-B",
                "-m",
                "pip",
                "install",
                "-r",
                reqs_file,
                "--target",
                deps_dir,
                "-q",
            ],
            env=env,
            timeout=DRIVER_PIP_INSTALL_TIMEOUT_SECONDS,
            text=False,
        )
    except Exception as e:
        logger.warning("Failed to install driver dependencies: %s", e)
        return DEPS_INSTALL_FAILED
    if result.returncode != 0:
        logger.warning("Driver dependency install exited with status %s", result.returncode)
        return DEPS_INSTALL_FAILED
    return DEPS_INSTALLED


class DryRunRefused(RuntimeError):
    """Raised when a dry-run is requested against a driver that did not opt in.

    The sandbox refuses to spawn the subprocess so an unmodified driver
    cannot ignore context["dry_run"] and hit the wire. Inventory's schedule
    endpoint also gates this at the upstream layer; this is defense in depth.
    """


def execute_driver_method(
    driver_path: str,
    action: str,
    context: dict,
    port_a: str | None = None,
    port_b: str | None = None,
    method_kwargs: dict | None = None,
    timeout: int | None = None,
    dry_run: bool = False,
    driver_metadata: dict | None = None,
    password_keys: set[str] | None = None,
    install_dependencies: bool = True,
) -> dict:
    """Execute a driver method in a sandboxed subprocess.

    Args:
        driver_path: path to the extracted driver directory
        action: method name to call (e.g. "login", "connect_ports", "add_to_vlan")
        context: the context dict to pass to Driver.__init__()
        port_a: first port name (for L1 connect_ports/disconnect_ports; legacy compat)
        port_b: second port name (for L1 connect_ports/disconnect_ports; legacy compat)
        method_kwargs: keyword arguments to pass to the driver method. If port_a/port_b
            are also provided, they are merged in (method_kwargs takes precedence).
        timeout: execution timeout in seconds
        dry_run: when True, the driver is expected to honor context["dry_run"]
            and skip wire I/O. Refuses (DryRunRefused) when the driver's
            metadata does not declare supports_dry_run=True; this prevents an
            unmodified driver from silently pushing the config for real.
        driver_metadata: the driver's parsed driver_metadata.json (or
            DEFAULT_DRIVER_METADATA when absent). Required when dry_run=True;
            ignored otherwise.
        password_keys: HERD_-prefixed context keys that hold secrets (from the
            template's password-typed fields, and a recipe's secret entries). The
            entries they match in any case, except those the context's builder
            wrote (`withheld_context_keys`), are stripped from the child
            environment so credentials are not duplicated into /proc/<pid>/environ;
            the driver still receives them via the context temp file.
        install_dependencies: True (the default) runs `prepare_driver_dependencies`
            before the driver child, outside its timeout. False skips it: the
            wiring path passes False on every attempt of an action, having
            installed once before the first (issue #1495).

    Returns:
        dict with keys: success (bool), output (dict or None), error (str or None),
        duration_ms (int), transcript (list[dict]). Transcript rows come from
        the driver's `record_command` calls; runs whose drivers do not use the
        helper return an empty list. When the driver call (or its
        instantiation, or driver loading inside the child) RAISED (issue
        #840), two extra keys are present: exception_class (str, e.g.
        "AttributeError") and exception_message (str, the raw exception
        text). `error` is then already the safe, class-name-only string
        (f"driver raised {exception_class}"), or the fixed LIMIT_REFUSED_ERROR
        when the runner found that a limit refused the driver a thread or a
        process (CFG-SBX-10); exception_message is for the package
        validator's report (`package_validator._validation_error_text`), and a
        log line holds its length only (CFG-SBX-13). It must never be stored on
        a row or returned to any other API caller. A raise whose class name
        `is_recordable_class_name` refuses fails with UNRECORDED_CLASS_NAME_ERROR
        and carries neither extra key. `output` on success is the value the
        driver method returned, decoded from the child's stdout, which carries
        nothing else (issue #1701). A `stderr` key, when present, holds the
        child's stderr, where any text the driver wrote to stdout or stderr
        lands, or the child's stdout when it exited above 0 and wrote no stderr.
        On a run it is never stored or returned, and a log line holds its length
        only; the package validator's report on a failed call is the one
        reader that shows it, `package_validator._validation_error_text`.
        An exit 0 whose stdout is empty or only JSON whitespace fails with
        ANSWER_MISSING_ERROR, one whose stdout is not one JSON document, or is one
        this process cannot read (an integer past the digit limit, nesting past
        the recursion limit), with ANSWER_UNPARSABLE_ERROR. A child the service could not start
        (`_run_child` raised `ChildStartRefused`: its watcher thread or its fork
        was refused, CFG-SBX-10) fails with SERVICE_LIMIT_REFUSED_ERROR; no
        driver code ran.

    Raises:
        DryRunRefused for a dry run the driver does not support. A failure of the
        driver child (an exception in the driver, a non-zero exit, a signal, the
        timeout) is captured in the return dict. An exception raised in this
        process is not: for example an OSError from the temporary files or the
        spawn (other than `ChildStartRefused`), a UnicodeDecodeError from decoding
        the child's output, or a TypeError from a context that is not JSON. Callers that
        store a run record such a raise by its class name only
        (`execution_service._fail_run_unexpected`,
        `nats_consumer._run_driver_with_retry`, `nats_consumer._run_recipe_step`).
    """
    if timeout is None:
        if action == "status":
            timeout = settings.status_check_timeout_seconds
        else:
            timeout = settings.execution_timeout_seconds

    # Dry-run safety: refuse to spawn if the driver did not opt in. An
    # unmodified driver that ignores context["dry_run"] would push the config
    # for real, which is exactly what a dry-run is supposed to prevent.
    if dry_run:
        meta = driver_metadata or {}
        if not bool(meta.get("supports_dry_run", False)):
            raise DryRunRefused(
                "driver does not advertise dry-run support; "
                "refuse to fire a dry-run that would hit the wire"
            )

    # Inject dry_run into context using the unprefixed key the driver contract
    # specifies. Use a shallow copy so callers' dicts are not mutated.
    if dry_run:
        context = DriverContext({**context, "dry_run": True}, written=written_context_keys(context))

    # Write context to a temp file (not CLI args, to avoid exposing passwords in process list)
    # Every file this call makes is added to `call_files` as soon as it exists,
    # before anything is written to it, and the `finally` below removes each one
    # however the call ends (CFG-SBX-1): a value JSON cannot write (which raises
    # with the file half written), a raise before or while the child runs, a
    # BaseException such as a cancellation, or any end of the child itself.
    call_files: list[str] = []
    transcript_file = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False, prefix="herd_ctx_"
        ) as f:
            call_files.append(f.name)
            context_file = f.name
            json.dump(context, f)

        # Empty file the subprocess will append JSONL rows to via driver_transcript.record_command.
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".jsonl", delete=False, prefix="herd_tx_"
        ) as f:
            call_files.append(f.name)
            transcript_file = f.name

        # Isolated mode (issue #1180). `-I` keeps every package file out of the
        # interpreter's startup: no PYTHONPATH (it implies `-E`, so every
        # PYTHON* variable is ignored), no user site directory, and (since 3.11,
        # it implies `-P`) no script directory on sys.path. Without it the
        # package directory was on sys.path from the first instruction, so a
        # package `sitecustomize.py` ran at startup and a package `json.py`
        # replaced the standard library for the runner's own `import json`,
        # both before _runner.py applied the resource limits. The runner puts
        # the package directory (and `_deps`) on sys.path itself, after the
        # limits. `-B` replaces PYTHONDONTWRITEBYTECODE, which `-I` ignores.
        cmd = ["python", "-I", "-B", _RUNNER_PATH, driver_path, action, context_file]
        # Merge port_a/port_b into method_kwargs for backward compatibility
        effective_kwargs = dict(method_kwargs or {})
        if port_a is not None and "port_a" not in effective_kwargs:
            effective_kwargs["port_a"] = port_a
        if port_b is not None and "port_b" not in effective_kwargs:
            effective_kwargs["port_b"] = port_b
        if effective_kwargs:
            # The keyword arguments travel in their own temp file, like the
            # context and for the same reason: a `configure` call's arguments
            # are the device configuration, and the child's command line is
            # readable by any process in the container (/proc/<pid>/cmdline,
            # ps). Only the file's path is on argv. Same lifecycle and
            # permissions as the context file (mode 0600, removed below).
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".json", delete=False, prefix="herd_kw_"
            ) as f:
                call_files.append(f.name)
                cmd.append(f.name)
                json.dump(effective_kwargs, f)

        # Inject HERD_ context values as env vars for debugging/observability,
        # but strip password-typed entries so device credentials are not duplicated
        # into the child environment (readable via /proc/<pid>/environ). The
        # driver still receives every value, secrets included, via the context
        # temp file written above.
        env = context_to_env_vars(context, exclude=password_keys or set())

        # The sandbox's own variables are set after the context's, so a context
        # key never replaces a variable the sandbox itself sets for the child
        # (issue #1785).
        # No PYTHONPATH or PYTHONDONTWRITEBYTECODE: the child runs with `-I`,
        # which ignores both, so setting them would only mislead a reader.
        env["PATH"] = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
        env["HERD_TRANSCRIPT_PATH"] = transcript_file
        # Hand the rlimit policy to the child wrapper, which applies it before
        # importing any driver code.
        env[_RLIMITS_ENV_KEY] = json.dumps(_rlimit_pairs())

        # Install a driver's requirements.txt when that is due and enabled
        # (prepare_driver_dependencies). A caller that runs several attempts of one
        # action installs once itself and passes install_dependencies=False, so the
        # install is not repeated on every attempt (issue #1495). Before the
        # sandbox's own timer starts, so its time is not the driver's.
        if install_dependencies:
            prepare_driver_dependencies(driver_path)

        # The child finds `_deps` itself (_runner._put_package_on_path, from
        # driver_path and the same existence test), after the resource limits.

        start = time.monotonic()
        try:
            # The child and every process it starts that stays in its process
            # group end with the call, however it ends (issue #1407, _run_child).
            # stderr carries whatever the driver and the processes it starts
            # wrote (issue #1701), so a byte that is not valid text there is
            # replaced rather than failing the call; stdout, the answer, is
            # decoded strictly.
            result = _run_child(cmd, env=env, timeout=timeout, text=True, stderr_errors="replace")
            elapsed_ms = int((time.monotonic() - start) * 1000)

            transcript = _read_transcript(transcript_file)
            # The runner's failure answer on stdout, at status 1 or 0, means a
            # driver method (or its instantiation, or driver loading inside
            # the child) raised (issue #840). It travels on the answer
            # channel, never on stderr, which the driver and every process it
            # starts share, and it starts with FAILURE_ANSWER_MARKER, which no
            # encoded return value starts with. The runner exits 1 after
            # writing it; status 0 beside it means driver code ended the
            # process between the write and that exit (a thread calling
            # os._exit(0)), and the run is still the raise it reports, never a
            # success. Surface only the exception CLASS as 'error' (what a
            # caller may store or return); the exception_message rides along
            # for the package validator's report and for its length in a log
            # line (CFG-SBX-13). A class name
            # that is not an ASCII Python identifier of at most
            # RECORDED_CLASS_NAME_MAX_CHARS characters is not recorded: the
            # error is UNRECORDED_CLASS_NAME_ERROR, and neither the name nor the
            # message is returned, so no caller stores or logs them. Any other
            # status, or a stdout that is not one whole failure answer, is
            # judged below.
            # A failure answer the runner marked `limit_refused` (a limit refused
            # the driver a thread or a process, CFG-SBX-10) records the fixed
            # LIMIT_REFUSED_ERROR in place of the class name, and keeps the class
            # and the message like any other raise.
            failure_answer = (
                _parse_failure_answer(result.stdout) if result.returncode in (0, 1) else None
            )
            if failure_answer is not None:
                exception_class = failure_answer["exception_class"]
                exception_message = failure_answer["message"]
                if not is_recordable_class_name(exception_class):
                    return {
                        "success": False,
                        "output": None,
                        "error": UNRECORDED_CLASS_NAME_ERROR,
                        "duration_ms": elapsed_ms,
                        "transcript": transcript,
                    }
                return {
                    "success": False,
                    "output": None,
                    "error": (
                        LIMIT_REFUSED_ERROR
                        if failure_answer.get("limit_refused") is True
                        else driver_raised_text(exception_class)
                    ),
                    "exception_class": exception_class,
                    "exception_message": exception_message,
                    "duration_ms": elapsed_ms,
                    "transcript": transcript,
                }
            if result.returncode == 0:
                # A failed answer's stderr rides on the 'stderr' key, as on the
                # unstructured failure below.
                output, answer_error = _read_answer(result.stdout, action, context)
                if answer_error is not None:
                    return {
                        "success": False,
                        "output": None,
                        "error": answer_error,
                        "stderr": result.stderr or None,
                        "duration_ms": elapsed_ms,
                        "transcript": transcript,
                    }
                return {
                    "success": True,
                    "output": output,
                    "error": None,
                    "stderr": result.stderr if result.stderr else None,
                    "duration_ms": elapsed_ms,
                    "transcript": transcript,
                }
            else:
                # A negative returncode means the child was killed by a signal,
                # e.g. SIGKILL when RLIMIT_AS is exceeded or SIGXCPU when
                # RLIMIT_CPU is exceeded. stderr is usually empty in that case,
                # so surface the signal instead of a bare "Unknown error".
                if result.returncode < 0:
                    error = (
                        f"driver killed by signal {-result.returncode} (likely a resource limit)"
                    )
                    return {
                        "success": False,
                        "output": None,
                        "error": error,
                        "duration_ms": elapsed_ms,
                        "transcript": transcript,
                    }
                # No failure answer: a driver that called sys.exit, a child
                # that died before the runner answered, or an answer the
                # runner could not write (the driver closed the answer
                # channel). The raw stderr is NOT
                # stored as 'error' (issue #840): a caller may persist or return
                # 'error'. It rides on the separate 'stderr' key, exactly as it
                # does on a clean exit (issue #394); a log line holds its length.
                return {
                    "success": False,
                    "output": None,
                    "error": f"driver process exited with status {result.returncode}",
                    "stderr": result.stderr or result.stdout or None,
                    "duration_ms": elapsed_ms,
                    "transcript": transcript,
                }
        except subprocess.TimeoutExpired:
            elapsed_ms = int((time.monotonic() - start) * 1000)
            return {
                "success": False,
                "output": None,
                "error": f"Execution timed out after {timeout}s",
                "duration_ms": elapsed_ms,
                "transcript": _read_transcript(transcript_file),
            }
        except ChildStartRefused as exc:
            # The service could not start the child or its watcher (CFG-SBX-10):
            # nothing ran. Fixed text; the cause's class goes to this log line only.
            logger.warning(
                "Driver child not started: %s",
                type(exc.__cause__).__name__,
                extra={"action": "driver_child_not_started"},
            )
            return {
                "success": False,
                "output": None,
                "error": SERVICE_LIMIT_REFUSED_ERROR,
                "duration_ms": int((time.monotonic() - start) * 1000),
                "transcript": [],
            }
    finally:
        _remove_call_files(call_files)


def _call_ids(action: str, context: dict) -> dict[str, str]:
    """The driver method and the ids of a sandbox call, for a log line's `extra`.

    The ids are the ones the context's builder wrote (`DriverContext.written`), never a
    field's value under the same key.
    """
    ids = {"driver_action": action}
    written = written_context_keys(context)
    for name in ("device_id", "request_id", "reservation_id"):
        key = f"HERD_{name}"
        if key in written and context.get(key):
            ids[name] = str(context[key])
    return ids


def _read_answer(stdout: str, action: str, context: dict) -> tuple[object, str | None]:
    """The value a child that exited 0 answered with, and the fixed error of an answer
    that is missing or cannot be read (None when it is read).

    stdout is the answer channel and carries only the runner's one JSON document (issue
    #1701): stray driver output went to stderr in the child
    (`_runner._claim_answer_channel`). An exit 0 whose stdout is empty (a driver that
    called sys.exit(0) or os._exit(0) before the runner answered) or is not one JSON
    document (something other than the runner wrote to the answer channel, or a failure
    answer that is not whole) is a failed run with a fixed error. The log line of an
    answer that cannot be read names the class of the failure, the answer's length, and
    the call's ids (`_call_ids`).
    """
    if not stdout.strip(_JSON_WHITESPACE):
        return None, ANSWER_MISSING_ERROR
    try:
        return json.loads(stdout), None
    except (ValueError, RecursionError) as exc:
        # Not one JSON document, or one this process cannot read: an integer past the
        # digit limit (a driver can lift its own with sys.set_int_max_str_digits(0)) or
        # nesting past the recursion limit. Either way the answer is unusable, never a
        # raise here.
        logger.error(
            "Driver child exited 0 with an answer that is not JSON (%s, %s), from %s",
            type(exc).__name__,
            length_told(stdout),
            action,
            extra={
                "action": "driver_answer_not_read",
                "error_class": type(exc).__name__,
                **_call_ids(action, context),
            },
        )
        return None, ANSWER_UNPARSABLE_ERROR


def _remove_call_files(paths: list[str]) -> None:
    """Remove each file in `paths`, skipping one that is already gone.

    Every removal is tried whatever became of the ones before it, so a file that
    cannot be removed never keeps the others on disk; the first such OSError is
    raised after the last removal (CFG-SBX-1).
    """
    refused: OSError | None = None
    for path in paths:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            if refused is None:
                refused = exc
    if refused is not None:
        raise refused


def extract_config_schema(driver_path: str, timeout: int | None = None) -> dict:
    """Extract a driver's published config schema via the sandbox.

    Invokes the `__config_schema__` sentinel action, which reads
    Driver.config_schema() on the class object without instantiation (so a
    credential-dependent __init__ never runs). The classmethod is still
    untrusted code, so it runs under the same rlimit subprocess and the short
    status timeout, preventing credential leaks even during schema inspection.
    At driver load time execution caches the schema per-SHA256; mismatches
    between driver versions are naturally scoped. Returns the standard
    execute_driver_method result dict; on success `output` is
    {"has_schema": bool, "schema": dict | None}. Callers must treat
    non-dict schema, failed run, or timeout as "no usable schema" and fall
    back to the in-process registry; this helper never raises so extraction
    failures do not block driver load.
    """
    if timeout is None:
        timeout = settings.status_check_timeout_seconds
    return execute_driver_method(
        driver_path,
        action="__config_schema__",
        context={},
        timeout=timeout,
    )


# What a NUL character (U+0000) in driver-produced text becomes before a text column
# stores it: the six characters of its JSON escape, which a reader sees. PostgreSQL
# refuses a NUL in a bound text value (SQLSTATE 22021), so the raw character would
# fail the write that records the run (issue #1764, CFG-EXEC-15).
NUL_MARKER = "\\u0000"

# A character no text column can take as it is: a NUL (PostgreSQL refuses one,
# SQLSTATE 22021) or a surrogate code point, U+D800 to U+DFFF (issue #1804). A Python
# string can hold a surrogate (JSON's `"\ud800"` decodes to one) but no UTF-8 text
# can, so asyncpg cannot send it. Each becomes its six-character JSON escape, which
# for a NUL is `NUL_MARKER`.
_UNSTORABLE_CHARACTER = re.compile("[\x00\ud800-\udfff]")

# One piece of the JSON text `json.dumps` writes with its ASCII escapes: an escape
# (`\u` and four hex digits, or a backslash and one character) or one character.
_JSON_PIECE = re.compile(r"\\u[0-9a-fA-F]{4}|\\.|.", re.DOTALL)

# The values an `integer` column takes (PostgreSQL's int4).
INTEGER_COLUMN_MIN = -(2**31)
INTEGER_COLUMN_MAX = 2**31 - 1


def storable_driver_value(value: object, column) -> object:
    """`value`, which a driver produced, made storable in `column` whatever its type.

    The ONE conversion of a driver-produced value bound for a database column (issue
    #1804, CFG-EXEC-15). A driver writes what it likes into its transcript and the
    error it returns, and the JSON it is read from can carry any of its types, a
    string holding a NUL or a lone surrogate included. `column` is the model's mapped
    column (`ExecutionCommand.duration_ms`), whose type decides:

    - a text column (`Text`, `String(n)`): None stays None; a string is kept; any
      other value becomes its JSON text (`json.dumps` with its default ASCII escapes,
      as a run's `output` is stored). Each NUL becomes `NUL_MARKER` and each surrogate
      code point its six-character JSON escape (`\\ud800`). A `String(n)` column's
      value longer than n characters is then cut after the last whole piece that
      fits in n: a piece is one character of the text or one escape, the helper's
      own or one `json.dumps` wrote, so the cut never splits an escape and the value
      may be shorter than n (`"x" * 19 + NUL` in a `String(20)` is `"x" * 19`);
    - an `integer` column: an int (never a bool) within `INTEGER_COLUMN_MIN` and
      `INTEGER_COLUMN_MAX` is kept, a finite float is rounded to the nearest int and
      kept when that is within them, and every other value becomes None.

    Any other column type raises TypeError. A caller that must store a value exactly
    or not at all (an identity) compares the result with the value instead. A value
    that is sent rather than stored takes `driver_value_text` or
    `sendable_driver_value`, which give the same escapes and never cut.
    """
    column_type = column.type
    if type(column_type) is Integer:
        return _storable_integer(value)
    if isinstance(column_type, String):
        return _storable_text(value, column_type.length)
    raise TypeError(f"no driver value conversion for a {type(column_type).__name__} column")


def driver_value_text(value: object) -> str | None:
    """`value`, which a driver produced, as the text a `Text` column stores for it
    (`storable_driver_value`): None stays None, a string is kept, any other value is
    its JSON text, and each NUL and surrogate code point is its JSON escape. Never
    cut: the text-only entry for a value sent in a response rather than stored (the
    package validation report's errors, CFG-VAL-9)."""
    return _storable_text(value, None)


def sendable_driver_value(value: object) -> object:
    """`value`, which a driver produced, with every string in it, a dict's keys
    included, at any depth, given the escapes `driver_value_text` gives (each NUL and
    surrogate code point as its JSON escape) and everything else kept as it is, so
    the structure is unchanged and a response can always encode it as UTF-8 (the
    package validation report's outputs, transcripts, and schema, CFG-VAL-9).

    Iterative, so a value as deep as the JSON decoder allows never meets the
    recursion limit here."""
    if not isinstance(value, (dict, list)):
        return _sendable_leaf(value)
    root: dict | list = {} if isinstance(value, dict) else []
    pending: list[tuple[dict | list, dict | list]] = [(value, root)]
    while pending:
        source, target = pending.pop()
        items = source.items() if isinstance(source, dict) else enumerate(source)
        for key, item in items:
            if isinstance(item, (dict, list)):
                converted: object = {} if isinstance(item, dict) else []
                pending.append((item, converted))
            else:
                converted = _sendable_leaf(item)
            if isinstance(target, dict):
                target[_sendable_leaf(key)] = converted
            else:
                target.append(converted)
    return root


def _sendable_leaf(value: object) -> object:
    return _escaped(value) if isinstance(value, str) else value


def _json_escape(match: re.Match) -> str:
    return f"\\u{ord(match.group()):04x}"


def _escaped(text: str) -> str:
    return _UNSTORABLE_CHARACTER.sub(_json_escape, text)


def _storable_text(value: object, length: int | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        text = _escaped(value)
        if length is None or len(text) <= length:
            return text
        pieces = map(_escaped, value)
    else:
        text = json.dumps(value, default=str)
        if length is None or len(text) <= length:
            return text
        pieces = (match.group() for match in _JSON_PIECE.finditer(text))
    kept: list[str] = []
    used = 0
    for piece in pieces:
        used += len(piece)
        if used > length:
            break
        kept.append(piece)
    return "".join(kept)


def _storable_integer(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        value = round(value)
    if isinstance(value, int) and INTEGER_COLUMN_MIN <= value <= INTEGER_COLUMN_MAX:
        return value
    return None


def driver_raised_text(exception_class: str) -> str:
    """The stored error of a driver call that raised: `driver raised <ClassName>`.

    The one wording, used by `execute_driver_method` for a driver that raised in its
    child and by the wiring retry (`nats_consumer._run_driver_with_retry`) for a
    sandbox call that raised in the service. Only the class name is stored or
    returned (issue #840).
    """
    return f"driver raised {exception_class}"


def is_recordable_class_name(name: str) -> bool:
    """Whether a run records `name` as the class of the exception a driver raised.

    True only for an ASCII Python identifier (letters, digits, and underscores, not
    starting with a digit) of at most RECORDED_CLASS_NAME_MAX_CHARS characters. A
    non-ASCII identifier, which Python accepts, is not recorded. Any other text
    the failure answer names (CFG-SBX-7) is recorded as UNRECORDED_CLASS_NAME_ERROR.
    """
    return len(name) <= RECORDED_CLASS_NAME_MAX_CHARS and name.isascii() and name.isidentifier()


def _parse_driver_exception(stdout: str | None) -> tuple[str, str] | None:
    """(exception_class, message) of `_parse_failure_answer`, or None."""
    answer = _parse_failure_answer(stdout)
    if answer is None:
        return None
    return answer["exception_class"], answer["message"]


def _parse_failure_answer(stdout: str | None) -> dict | None:
    """Parse _runner.py's failure answer (issue #840).

    When the driver raises, the runner writes its failure answer to the answer
    channel, the child's stdout, and exits 1 (`_runner._entry`):
    FAILURE_ANSWER_MARKER, then one JSON object
    `{"exception_class": ..., "message": ...}` (plus `"limit_refused": true`
    when a limit refused the driver a thread or a process, CFG-SBX-10), then a
    newline. When the whole of `stdout`, JSON whitespace (space, tab, carriage
    return, newline) around it allowed, is the marker followed by one JSON
    object whose `exception_class` and `message` are strings, returns that
    object as parsed (the caller counts `limit_refused` only when it is
    `true`); returns None for anything else (empty, no marker, not JSON after
    it or JSON this process cannot read, more than one document, any other value,
    any other whitespace character around it). The
    class name is returned as written; `execute_driver_method` records it only
    when `is_recordable_class_name` accepts it.

    The marker is what sets a failure answer apart from an answer: an answer is
    one JSON document, and no JSON text starts with the marker, so no value a
    driver method returns is ever read as a raise, and a failure answer is
    never read as a returned value. The answer channel, not stderr, carries
    it: stderr is shared with the driver, its threads, and every process it
    starts, so no line there can be known to be the runner's.
    """
    if not stdout:
        return None
    text = stdout.strip(_JSON_WHITESPACE)
    if not text.startswith(FAILURE_ANSWER_MARKER):
        return None
    try:
        parsed = json.loads(text[len(FAILURE_ANSWER_MARKER) :])
    except (ValueError, RecursionError):
        # Not JSON, or JSON this process cannot read (an integer past the digit limit,
        # nesting past the recursion limit): not a failure answer.
        return None
    if not isinstance(parsed, dict):
        return None
    exception_class = parsed.get("exception_class")
    message = parsed.get("message")
    if not isinstance(exception_class, str) or not isinstance(message, str):
        return None
    return parsed


def _read_transcript(path: str | None) -> list[dict]:
    """Parse the transcript JSONL file the subprocess wrote to.

    Each line is one command-response row from `driver_transcript.record_command`;
    a driver may also write the file itself. The transcript is observational and
    must not fail a run (issue #1804): a byte that is not UTF-8 is read as a
    surrogate code point (`surrogateescape`), and a line that is not one JSON
    document (a decode error, an integer past the digit limit, nesting past the
    recursion limit) is skipped with a warning naming its line number and the
    error's class, never its text. A row is returned as parsed: `insert_command_log`
    makes each value storable in its column (`storable_driver_value`).
    """
    if not path or not os.path.exists(path):
        return []
    rows: list[dict] = []
    try:
        with open(path, encoding="utf-8", errors="surrogateescape") as f:
            for number, line in enumerate(f, start=1):
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except (ValueError, RecursionError) as exc:
                    logger.warning(
                        "Skipping transcript line %d that is not JSON (%s)",
                        number,
                        type(exc).__name__,
                    )
                    continue
                rows.append(row)
    except OSError as exc:
        logger.warning("Failed to read transcript file %s: %s", path, exc)
    return rows
