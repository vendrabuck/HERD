"""Every place a driver's text can come back, as one table, and the log as the service
writes it (CFG-SBX-13).

The invariant: no log record holds what a driver, its process, or its package wrote; a
record of a failure holds its class and the text's length, and the run, the device, and the
method it is about. `MARKER` is the text. Each `TextCase` is a driver whose every method,
`config_schema` included, puts it in one place: the returned value, the returned error, an
answer the service cannot read, stderr, stdout, a transcript line, the message of an
exception at each step, and each of these before a non-zero exit, a kill, and a timeout.

`status` and `error` are what the run stores, which the log rule does not change.
`told` is what a record of the failure says beside the ids, None where the run's completion
line alone tells it by status (the driver returned a failure, which the run stores, was
killed, or ran out of time).

`ServiceLog` records what the service's own logging writes at LOG_LEVEL=DEBUG: every logger
at the level `herd_common.logging.setup_logging` gives it, each record as the JSON formatter
writes it and as an object, its exception chain included. `aiosqlite` is left out: it is the
database driver of these tests alone and logs every statement with its values.
"""

from __future__ import annotations

import json
import logging
import textwrap
from dataclasses import dataclass

from herd_common.logging import JSONFormatter, setup_logging

from tests._stray_output_cases import FIND_ANSWER_FD

MARKER = "MARKER-VALUE"

METHODS = (
    "login",
    "logout",
    "status",
    "create_vlan",
    "delete_vlan",
    "create_instance",
    "destroy_instance",
)

# A call of a case that is to run out of time may take this long, and no other may.
SHORT_TIMEOUT_SECONDS = 3


@dataclass(frozen=True)
class TextCase:
    name: str
    body: str
    status: str
    error: str | None
    told: str | None
    module: str = ""
    init: str = "pass"
    # The sandbox call itself raises, by this class, instead of answering a result.
    raises: str | None = None

    @property
    def source(self) -> str:
        """driver.py: every method, and `config_schema`, runs the case's body."""

        def function(signature: str, body: str) -> str:
            return f"    def {signature}:\n" + textwrap.indent(body, " " * 8) + "\n"

        methods = "".join(function(f"{m}(self, **kwargs)", self.body) for m in METHODS)
        return (
            f"import atexit, json, os, signal, sys, time\n{FIND_ANSWER_FD}\n{self.module}\n\n"
            "class Driver:\n"
            + function("__init__(self, context)", self.init)
            + methods
            + "    @classmethod\n"
            + function("config_schema(cls)", self.body)
        )


def _raised(length: int, name: str = "ValueError") -> dict:
    told = f"Driver call raised {name}", f"its message has {length} characters"
    return {"status": "FAILED", "error": f"driver raised {name}", "told": "|".join(told)}


_NOT_JSON = "driver process exited 0 with an answer that is not JSON"
_N = len(MARKER)


def _not_json(kind: str, length: int) -> dict:
    told = f"an answer that is not JSON ({kind}, {length} characters)"
    return {"status": "FAILED", "error": _NOT_JSON, "told": told}


def _wrote(error: str, told: str) -> dict:
    return {"status": "FAILED", "error": error, "told": f"({error}); it wrote {told}"}


def _answer(data: str) -> str:
    """A body that puts bytes on the answer channel itself and ends the process."""
    return (
        f"fd = _find_answer_fd()\ndata = {data}\n"
        "while data:\n    data = data[os.write(fd, data):]\nos._exit(0)"
    )


TEXT_CASES: tuple[TextCase, ...] = (
    # an answer that was read
    TextCase(
        "good_answer",
        f'return {{"success": True, "note": "{MARKER}", "reachable": True}}',
        status="SUCCESS",
        error=None,
        told=None,
    ),
    TextCase(
        "long_good_answer",
        f'return {{"success": True, "note": "{MARKER}" * 100000}}',
        status="SUCCESS",
        error=None,
        told=None,
    ),
    TextCase(
        "returned_failure",
        f'return {{"success": False, "error": "{MARKER}", "note": "{MARKER}"}}',
        status="FAILED",
        error=MARKER,
        told=None,
    ),
    # an answer that was not
    TextCase("answer_not_json", _answer(f'b"{MARKER}"'), **_not_json("JSONDecodeError", _N)),
    TextCase(
        "long_answer_not_json",
        _answer(f'b"{MARKER}" * 100000'),
        **_not_json("JSONDecodeError", _N * 100000),
    ),
    TextCase(
        "integer_past_the_digit_limit",
        f'sys.set_int_max_str_digits(0)\nreturn {{"note": "{MARKER}", "n": 10**5000}}',
        # the digits, and the newline the runner ends an answer with
        **_not_json("ValueError", len(json.dumps({"note": MARKER, "n": 1})) + 5000 + 1),
    ),
    TextCase(
        "nested_past_the_recursion_limit",
        _answer(f'b"[" * 200000 + b\'"{MARKER}"\''),
        **_not_json("RecursionError", 200000 + _N + 2),
    ),
    TextCase(
        "answer_not_utf8",
        _answer(f"b'\"{MARKER} \\xff\"'"),
        status="FAILED",
        error="execution failed: UnicodeDecodeError",
        told=f"invalid start byte ({_N + 4} bytes in all)",
        raises="UnicodeDecodeError",
    ),
    TextCase(
        "failure_answer_with_text_around_it",
        _answer(
            f'b\'#driver-raised {{"exception_class": "ValueError", "message": "{MARKER}"}} x\''
        ),
        **_not_json(
            "JSONDecodeError",
            len(f'#driver-raised {{"exception_class": "ValueError", "message": "{MARKER}"}} x'),
        ),
    ),
    # an exception at each step
    TextCase("raise_in_the_method", f'raise ValueError("{MARKER}")', **_raised(_N)),
    TextCase(
        "raise_in_the_constructor",
        "pass",
        init=f'raise ValueError("{MARKER}")',
        **_raised(_N),
    ),
    TextCase("raise_at_import", "pass", module=f'raise ValueError("{MARKER}")', **_raised(_N)),
    TextCase(
        "raise_from_a_raise",
        f'try:\n    {{}}["{MARKER}"]\nexcept KeyError as exc:\n'
        f'    raise RuntimeError("{MARKER}") from exc',
        **_raised(_N, "RuntimeError"),
    ),
    TextCase(
        "an_answer_that_cannot_be_written",
        f'answer = {{"note": "{MARKER}"}}\nanswer["{MARKER}"] = answer\nreturn answer',
        **_raised(len("Circular reference detected")),
    ),
    TextCase(
        "raise_after_printing",
        f'print("{MARKER}")\nprint("{MARKER}", file=sys.stderr)\n'
        f'os.write(2, b"\\xff{MARKER}")\nraise ValueError("{MARKER}")',
        **_raised(_N),
    ),
    TextCase(
        "raise_of_a_class_not_recorded",
        f'raise type("{MARKER}", (Exception,), {{}})("{MARKER}")',
        status="FAILED",
        error="driver raised an exception whose class name is not recorded",
        told=None,
    ),
    TextCase(
        "a_limit_refused_it",
        _answer(
            'b\'#driver-raised {"exception_class": "RuntimeError", '
            f'"message": "{MARKER}", "limit_refused": true}}\''
        ),
        status="FAILED",
        error="driver could not start a thread or process: a limit refused it "
        "(EXECUTION_PIDS_LIMIT, DRIVER_RLIMIT_NPROC, DRIVER_RLIMIT_AS_BYTES)",
        told=_raised(_N, "RuntimeError")["told"],
    ),
    # an end of its own
    TextCase(
        "exit_zero_without_an_answer",
        f'print("{MARKER}")\nsys.exit(0)',
        **_wrote("driver process exited 0 without an answer", f"{_N + 1} characters"),
    ),
    TextCase(
        "exit_with_a_text",
        f'sys.exit("{MARKER}")',
        **_wrote("driver process exited with status 1", f"{_N + 1} characters"),
    ),
    TextCase(
        "exit_three_with_stderr",
        f'print("{MARKER}", file=sys.stderr)\nsys.exit(3)',
        **_wrote("driver process exited with status 3", f"{_N + 1} characters"),
    ),
    TextCase(
        "exit_three_after_the_answer",
        f'atexit.register(os._exit, 3)\nreturn {{"note": "{MARKER}"}}',
        **_wrote(
            "driver process exited with status 3",
            f"{len(json.dumps({'note': MARKER})) + 1} characters",
        ),
    ),
    TextCase(
        "exit_three_in_silence",
        "os._exit(3)",
        **_wrote("driver process exited with status 3", "no text"),
    ),
    TextCase(
        "killed",
        f'print("{MARKER}", flush=True)\nos.kill(os.getpid(), signal.SIGKILL)',
        status="FAILED",
        error="driver killed by signal 9 (likely a resource limit)",
        told=None,
    ),
    TextCase(
        "out_of_time",
        f'print("{MARKER}", flush=True)\ntime.sleep(600)',
        status="TIMEOUT",
        error=f"Execution timed out after {SHORT_TIMEOUT_SECONDS}s",
        told=None,
    ),
    # its transcript
    TextCase(
        "transcript_lines",
        "from driver_transcript import record_command\n"
        f'record_command("{MARKER}", response="{MARKER}")\n'
        'with open(os.environ["HERD_TRANSCRIPT_PATH"], "ab") as f:\n'
        f'    f.write(b\'{MARKER}\\n"{MARKER}"\\n{{"response": "{MARKER}"}}\\n\')\n'
        'return {"success": True}',
        status="SUCCESS",
        error=None,
        told=None,
    ),
)


class ServiceLog(logging.Handler):
    """What the service's logging writes while it is entered: `with ServiceLog() as log:`."""

    NOT_THE_SERVICES = ("aiosqlite",)

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []
        self._formatter = JSONFormatter("herd-execution")

    def emit(self, record: logging.LogRecord) -> None:
        if not record.name.startswith(self.NOT_THE_SERVICES):
            self.records.append(record)

    def __enter__(self) -> "ServiceLog":
        root = logging.getLogger()
        self._before = (root.level, list(root.handlers))
        loggers = [logging.getLogger(name) for name in list(logging.Logger.manager.loggerDict)]
        self._levels = [(logger, logger.level) for logger in loggers]
        setup_logging("herd-execution", "DEBUG")
        root.handlers[:] = [self]
        return self

    def __exit__(self, *_exc) -> None:
        root = logging.getLogger()
        root.setLevel(self._before[0])
        root.handlers[:] = self._before[1]
        for logger, level in self._levels:
            logger.setLevel(level)

    def line(self, record: logging.LogRecord) -> str:
        return self._formatter.format(record)

    def everything(self, record: logging.LogRecord) -> str:
        """The record as it is written and as an object: its arguments, its extra fields, and
        each exception a traceback of it prints."""
        parts = [self.line(record), repr(vars(record))]
        pending = [record.exc_info[1]] if record.exc_info else []
        while pending:
            exc = pending.pop()
            if exc is None:
                continue
            parts += [repr(exc), str(exc), repr(vars(exc))]
            pending += [exc.__cause__, None if exc.__suppress_context__ else exc.__context__]
        return "\n".join(parts)

    def holding(self, text: str) -> list[str]:
        """The lines of the records that hold `text` anywhere."""
        return [self.line(r) for r in self.records if text in self.everything(r)]

    def telling(self, *texts: str, level: int = logging.DEBUG) -> list[str]:
        """The lines, at `level` or above, that hold every one of `texts`."""
        lines = [self.line(r) for r in self.records if r.levelno >= level]
        return [line for line in lines if all(text in line for text in texts)]
