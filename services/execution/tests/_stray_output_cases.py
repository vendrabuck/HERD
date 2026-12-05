"""The stray-output space of the driver answer channel (issue #1701), as one table.

The invariant: the value a driver method returns reaches the parent exactly, whatever
the driver, its libraries, its threads, or its child processes write to stdout or
stderr; stray output never replaces the answer and never decides a run's status.

Each `StrayCase` writes a marker (`STRAY-<name>`) one way a driver, a library, or a
process it starts can write. `driver_source` builds a driver.py around one case: the
case's import-time code at module level, its `__init__` code in the constructor, and
its method code at the top of every method named in `answers`, which then returns its
answer (or raises `ValueError` for a method named in `raises`). The tests that use the
table run each driver in a real child, through `_runner.py` directly
(`test_runner.py`) or through the sandbox (`test_driver_sandbox.py`,
`test_driver_answer_channel.py`), and compare the parsed answer with the value the
method returned.

`kept` says whether the case's marker is on the child's stderr when the child has
ended, and it is the same whether the method returned or raised: the runner ends every
call the same way (`_runner._entry`), running the exit callbacks and flushing Python's
streams and then ending the process at once, without interpreter shutdown. So text
still in the C library's own buffer (`c_stdio_printf`) and text a thread would write
once the main thread is done (`thread_after_answer`) are lost on both paths; every
other case's text is kept. `needs_group_kill` marks a case whose helper process never
ends on its own, so it can run only under the sandbox, which kills the child's process
group when the child exits; `_runner.py` started by `subprocess.run` would wait for it.
Its helper writes a file beside driver.py to say it has started, so the case leaves
nothing outside the driver's own directory.
"""

from __future__ import annotations

import textwrap
from dataclasses import dataclass


@dataclass(frozen=True)
class StrayCase:
    name: str
    module: str = ""
    init: str = ""
    method: str = ""
    kept: bool = True
    needs_group_kill: bool = False

    @property
    def marker(self) -> str:
        return f"STRAY-{self.name}"


def _case(name: str, *, where: str, code: str, **kwargs) -> StrayCase:
    return StrayCase(name=name, **{where: code.replace("MARKER", f"STRAY-{name}")}, **kwargs)


STRAY_CASES: tuple[StrayCase, ...] = (
    _case("print_at_import", where="module", code='print("MARKER")'),
    _case("print_in_init", where="init", code='print("MARKER")'),
    _case("print_in_method", where="method", code='print("MARKER")'),
    _case(
        "logging_handler_on_stdout",
        where="module",
        code=(
            '_stray_log = logging.getLogger("stray_driver")\n'
            "_stray_log.addHandler(logging.StreamHandler(sys.stdout))\n"
            "_stray_log.setLevel(logging.INFO)\n"
            "_stray_log.propagate = False\n"
            '_stray_log.info("MARKER")'
        ),
    ),
    _case("os_write_fd_1", where="method", code='os.write(1, b"MARKER\\n")'),
    _case("original_sys_stdout", where="method", code='print("MARKER", file=sys.__stdout__)'),
    _case(
        "c_stdio_printf",
        where="method",
        code='import ctypes\nctypes.CDLL(None).printf(b"MARKER\\n")',
        kept=False,
    ),
    _case(
        "subprocess_inherits_stdout",
        where="method",
        code='subprocess.run([sys.executable, "-c", "print(\'MARKER\')"], check=True)',
    ),
    _case("shell_child", where="method", code='os.system("echo MARKER")'),
    _case(
        "thread_during_method",
        where="method",
        code=(
            "_t = threading.Thread(target=lambda: [print('MARKER', i) for i in range(50)])\n"
            "_t.start()\n"
            "_t.join()"
        ),
    ),
    _case(
        "thread_after_answer",
        where="method",
        code=(
            "def _late():\n"
            "    while threading.main_thread().is_alive():\n"
            "        time.sleep(0.005)\n"
            '    print("MARKER")\n'
            "threading.Thread(target=_late).start()"
        ),
        kept=False,
    ),
    # A helper that writes once, tells the method so through a file beside
    # driver.py, and keeps writing after the child answered, until the sandbox
    # kills the group.
    _case(
        "helper_still_running",
        where="method",
        code=(
            "_sync = os.path.join(\n"
            "    os.path.dirname(os.path.abspath(__file__)), f'started-{os.getpid()}'\n"
            ")\n"
            "subprocess.Popen([sys.executable, '-c', "
            '\'import sys, time\\nprint("MARKER", flush=True)\\n'
            'open(sys.argv[1], "w").close()\\nwhile True:\\n'
            '    print("MARKER", flush=True)\\n    time.sleep(0.01)\', _sync])\n'
            "_deadline = time.monotonic() + 30\n"
            "while not os.path.exists(_sync) and time.monotonic() < _deadline:\n"
            "    time.sleep(0.005)"
        ),
        needs_group_kill=True,
    ),
    _case("no_trailing_newline", where="method", code='sys.stdout.write("MARKER")'),
    _case(
        "valid_json_on_stdout",
        where="method",
        code=(
            'print(json.dumps({"success": True, "reachable": True, '
            '"instance_ref": "MARKER", "has_schema": False}))'
        ),
    ),
    _case("large_output", where="method", code='sys.stdout.write("MARKER " * 40000)'),
    _case("stderr_write", where="method", code='sys.stderr.write("MARKER\\n")'),
)

# The cases `_runner.py` can run under plain `subprocess.run`.
RUNNER_CASES = tuple(c for c in STRAY_CASES if not c.needs_group_kill)

# Driver-side module code that finds the answer channel the way only a driver that
# goes looking for it can: the one pipe at descriptor 3 or above that is not stderr.
# Defines `_find_answer_fd()`. For the tests of what the parent does with an answer
# the runner did not write.
FIND_ANSWER_FD = """
import os, stat

def _find_answer_fd():
    err = os.fstat(2)
    found = []
    for fd in range(3, 1024):
        try:
            st = os.fstat(fd)
        except OSError:
            continue
        if stat.S_ISFIFO(st.st_mode) and st.st_ino != err.st_ino:
            found.append(fd)
    (fd,) = found
    return fd
"""


def driver_source(
    case: StrayCase,
    answers: dict[str, object],
    *,
    raises: tuple[str, ...] = (),
    config_schema: object | None = None,
) -> str:
    """driver.py for `case`: every method in `answers` (and in `raises`) runs the
    case's method code first, then returns its answer (or raises ValueError).
    With `config_schema`, the class also publishes it from a `config_schema`
    classmethod, which runs the case's method code first too."""
    lines = [
        "import json, logging, os, subprocess, sys, tempfile, threading, time",
        case.module,
        "",
        "class Driver:",
        "    def __init__(self, context):",
        "        self.context = context",
        textwrap.indent(case.init, " " * 8),
    ]
    if config_schema is not None:
        lines += [
            "    @classmethod",
            "    def config_schema(cls):",
            textwrap.indent(case.method, " " * 8),
            f"        return {config_schema!r}",
        ]
    for name in (*answers, *raises):
        lines += [
            f"    def {name}(self, **kwargs):",
            textwrap.indent(case.method, " " * 8),
            (
                '        raise ValueError("raised after stray output")'
                if name in raises
                else f"        return {answers[name]!r}"
            ),
        ]
    return "\n".join(lines) + "\n"
